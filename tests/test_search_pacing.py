from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from ronin.models import Lead
from ronin.portals.base import PortalError
from ronin.portals.upwork.client import OrgUidError, UpworkError, UpworkRateLimit
from ronin.portals.upwork.ratelimit import LocalRateLimit, RateLimiter
from ronin.portals.upwork.searches import (
    CYCLE_KEY,
    DAILY_BUDGET,
    QUOTA_PAUSED_KEY,
    STATE_KEY,
    SavedSearches,
)
from ronin.service import SEARCH_ROOM_FAILURES_META, SEARCH_ROOM_MAX_FAILURES
from tests.conftest import job_raw, use_upwork

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _set_state(env, name: str, **state) -> None:
    env.db.set_kv(STATE_KEY + name, json.dumps(state))


def _state(env, name: str) -> dict:
    raw = env.db.get_kv(STATE_KEY + name)
    return json.loads(raw) if raw else {}


def _run(env) -> SavedSearches:
    """Las búsquedas del servicio, sin empezar una corrida."""
    return env.service._portal("upwork").search_run(manual=True)


def _cycle(env) -> dict | None:
    """La corrida programada que quedó a medias."""
    return json.loads(env.db.get_kv(CYCLE_KEY) or "null")


def _queries(env) -> list[str]:
    return [
        str(arguments.get("params", {}).get("query"))
        for tool, arguments in env.mcp.calls
        if tool == "upwork__find_jobs" and arguments.get("action") == "search"
    ]


def _fixed_clock(env) -> None:
    env.service.clock = lambda: NOW


async def test_retry_resumes_the_cycle_without_restarting_at_the_top(
    env, monkeypatch
) -> None:
    env.service.searches = [
        {"name": f"s{index}", "query": f"q{index}"} for index in range(5)
    ]
    calls: list[str] = []

    async def first(params, **kwargs):
        calls.append(params["query"])
        if len(calls) == 2:
            raise LocalRateLimit(30, "search")
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", first)
    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)
    assert calls == ["q0", "q1"]

    async def resumed(params, **kwargs):
        calls.append(params["query"])
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", resumed)
    await env.service.run_searches(paced=True, resume=True)

    assert calls == ["q0", "q1", "q1", "q2", "q3", "q4"]


async def test_regular_tick_does_not_restart_completed_searches(
    env, monkeypatch
) -> None:
    env.service.searches = [
        {"name": f"s{index}", "query": f"q{index}"} for index in range(4)
    ]
    calls: list[str] = []

    async def first(params, **kwargs):
        calls.append(params["query"])
        if len(calls) == 2:
            raise LocalRateLimit(4000, "search")
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", first)
    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)
    assert calls == ["q0", "q1"]

    async def ok(params, **kwargs):
        calls.append(params["query"])
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", ok)
    await env.service.run_searches(paced=True)

    assert calls == ["q0", "q1", "q1", "q2", "q3"]


async def test_short_minute_wait_is_paced_within_the_cycle(env) -> None:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    env.upwork.limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    env.service.searches = [
        {"name": f"s{index}", "query": f"q{index}"} for index in range(17)
    ]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    await env.service.run_searches(paced=True)

    assert env.mcp.count("find_jobs") == 17
    assert len(slept) == 1
    assert 60.0 <= slept[0] <= 61.0
    assert _cycle(env) is None


async def test_search_backoff_skips_until_due_and_persists(env) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "quiet", "query": "quiet"},
        {"name": "fresh", "query": "fresh"},
    ]
    _set_state(
        env,
        "quiet",
        failures=1,
        last_run=(NOW - timedelta(minutes=10)).isoformat(),
        last_new=0,
    )
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    await env.service.run_searches()

    assert _queries(env) == ["fresh"]
    assert _state(env, "fresh")["failures"] == 1
    assert _state(env, "quiet")["failures"] == 1


def test_search_backoff_grows_caps_and_resets(env) -> None:
    _fixed_clock(env)
    spec = {"name": "quiet", "query": "quiet"}
    env.service.search_defaults = {}

    for _ in range(6):
        _run(env).record(spec, 0)

    state = _state(env, "quiet")
    assert state["failures"] == 6
    assert _run(env).interval_minutes(state) == 240

    _run(env).record(spec, 2)

    state = _state(env, "quiet")
    assert state["failures"] == 0
    assert state["last_new"] == 2
    assert _run(env).interval_minutes(state) == 45


async def test_most_overdue_search_runs_first_and_recent_yield_breaks_ties(
    env,
) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "idle", "query": "q-idle"},
        {"name": "older", "query": "q-older"},
        {"name": "recent", "query": "q-recent"},
        {"name": "yield", "query": "q-yield"},
    ]
    _set_state(
        env,
        "idle",
        failures=0,
        last_run=(NOW - timedelta(minutes=5)).isoformat(),
        last_new=0,
    )
    _set_state(
        env,
        "older",
        failures=0,
        last_run=(NOW - timedelta(minutes=120)).isoformat(),
        last_new=0,
    )
    _set_state(
        env,
        "recent",
        failures=0,
        last_run=(NOW - timedelta(minutes=100)).isoformat(),
        last_new=0,
    )
    _set_state(
        env,
        "yield",
        failures=0,
        last_run=(NOW - timedelta(minutes=100)).isoformat(),
        last_new=3,
    )
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    await env.service.run_searches()

    assert _queries(env) == ["q-older", "q-yield", "q-recent"]


async def test_search_budget_caps_a_tick_and_defers_the_rest(env, monkeypatch) -> None:
    _fixed_clock(env)
    env.settings.search_interval_minutes = 45
    env.settings.active_hours = ["00:00", "23:59"]
    env.service.searches = [
        {"name": f"s{index}", "query": f"q{index}"} for index in range(25)
    ]
    calls: list[str] = []

    async def fake_rows(self, action, params, pages, **kwargs):
        calls.append(params["query"])
        return []

    monkeypatch.setattr(SavedSearches, "read_pages", fake_rows)
    budget = _run(env).tick_budget()
    assert budget == 21

    await env.service.run_searches()
    assert len(calls) == budget

    await env.service.run_searches()
    assert len(calls) == 25


async def test_daily_headroom_stops_new_cycles(env, monkeypatch) -> None:
    _fixed_clock(env)
    for _ in range(int(750 * 0.9)):
        env.db.audit(tool="find_jobs", action="search", args_hash="h", outcome="ok")
    env.service.searches = [{"name": "s0", "query": "q0"}]
    calls: list[str] = []

    async def fake_rows(self, action, params, pages, **kwargs):
        calls.append(params["query"])
        return []

    monkeypatch.setattr(SavedSearches, "read_pages", fake_rows)

    assert _run(env).tick_budget() == 0
    await env.service.run_searches()
    assert calls == []


async def test_cycle_limit_logs_and_notifies_once_per_episode(
    env, monkeypatch, caplog
) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": f"s{index}", "query": f"q{index}"} for index in range(3)
    ]

    async def limited(params, **kwargs):
        raise LocalRateLimit(4000, "search")

    monkeypatch.setattr(env.upwork, "search_jobs_page", limited)
    with caplog.at_level(logging.INFO), pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)

    assert "ventana=diaria" in caplog.text
    assert "retry_after=4000" in caplog.text
    assert "restantes=3" in caplog.text
    assert len(env.notifier.messages) == 1
    assert "Upwork en pausa hasta 13:06" in env.notifier.messages[0]
    assert "cuota local de búsquedas" in env.notifier.messages[0]
    assert env.db.get_kv(QUOTA_PAUSED_KEY) == "1"

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True, resume=True)
    assert len(env.notifier.messages) == 1

    async def ok(params, **kwargs):
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", ok)
    await env.service.run_searches()
    assert env.db.get_kv(QUOTA_PAUSED_KEY) == "0"

    for index in range(3):
        _set_state(env, f"s{index}", failures=0)
    monkeypatch.setattr(env.upwork, "search_jobs_page", limited)
    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)
    assert len(env.notifier.messages) == 2


async def test_short_search_limit_does_not_notify(env, monkeypatch) -> None:
    _fixed_clock(env)
    env.service.searches = [{"name": "s0", "query": "q0"}]

    async def limited(params, **kwargs):
        raise LocalRateLimit(30, "search")

    monkeypatch.setattr(env.upwork, "search_jobs_page", limited)
    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)

    assert env.notifier.messages == []


def _sent_lead(env, job_id: str = "room-job") -> Lead:
    lead = Lead(id=None, source="upwork", job_id=job_id)
    env.db.add_lead(lead)
    lead.status = "sent"
    lead.sent_at = datetime.now(UTC) - timedelta(hours=2)
    lead.meta["proposal_id"] = "prop-1"
    env.db.update_lead(lead)
    return lead


async def test_proposal_room_gives_up_after_three_failures(env, caplog) -> None:
    lead = _sent_lead(env)
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = UpworkError(
        "sala rota"
    )

    with caplog.at_level(logging.INFO):
        for _ in range(SEARCH_ROOM_MAX_FAILURES):
            await env.service.poll_client_replies(force=True)
        assert "se deja de reintentar" in caplog.text

    calls_before = env.mcp.count("list_freelancer_proposals")
    await env.service.poll_client_replies(force=True)

    assert env.mcp.count("list_freelancer_proposals") == calls_before
    fresh = env.db.get_lead(lead.id)
    assert fresh.meta[SEARCH_ROOM_FAILURES_META] == SEARCH_ROOM_MAX_FAILURES


async def test_proposal_room_success_resets_failure_count(env) -> None:
    lead = _sent_lead(env, job_id="room-ok")
    lead.meta[SEARCH_ROOM_FAILURES_META] = 2
    env.db.update_lead(lead)
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = {}

    await env.service.poll_client_replies(force=True)

    fresh = env.db.get_lead(lead.id)
    assert SEARCH_ROOM_FAILURES_META not in fresh.meta

    env.mcp.responses[("list_freelancer_proposals", "get_room")] = UpworkError(
        "sala rota"
    )
    await env.service.poll_client_replies(force=True)

    fresh = env.db.get_lead(lead.id)
    assert fresh.meta[SEARCH_ROOM_FAILURES_META] == 1


async def test_boolean_query_is_forwarded_verbatim(env) -> None:
    query = "(Rails OR Sidekiq) AND (fix OR bug OR debug OR maintenance)"
    env.service.searches = [
        {
            "name": "rails-repair-hourly",
            "query": query,
            "job_type": "hourly",
            "duration": "less_than_1_month",
            "rate_min": 25,
        }
    ]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    await env.service.run_searches()

    arguments = env.mcp.calls[0][1]
    assert arguments["params"]["query"] == query
    assert arguments["params"]["job_type"] == "hourly"
    assert arguments["params"]["duration"] == "less_than_1_month"
    assert arguments["params"]["rate_min"] == 25


async def test_empty_reason_is_logged_once_per_search_per_day(env, caplog) -> None:
    env.mcp.responses[("find_jobs", "search")] = {
        "jobs": [],
        "empty_reason": "filters_no_match",
        "filters_applied": {"job_type": "hourly", "rate_min": 25},
    }

    with caplog.at_level(logging.INFO):
        await env.upwork.search_jobs_page(
            {"query": "Rails"}, paced=False, search_name="rails-repair-hourly"
        )
        await env.upwork.search_jobs_page(
            {"query": "Rails"}, paced=False, search_name="rails-repair-hourly"
        )

    assert caplog.text.count("empty_reason=filters_no_match") == 1
    assert "name=rails-repair-hourly" in caplog.text
    assert "filtros_aplicados=job_type,rate_min" in caplog.text


async def test_saved_search_empty_reason_uses_the_search_name(env, caplog) -> None:
    env.service.searches = [{"name": "rails-repair-hourly", "query": "Rails"}]
    env.mcp.responses[("find_jobs", "search")] = {
        "jobs": [],
        "empty_reason": "filters_no_match",
        "filters_applied": {"duration": "less_than_1_month"},
    }

    with caplog.at_level(logging.INFO):
        await env.service.run_searches()

    assert "name=rails-repair-hourly" in caplog.text
    assert "empty_reason=filters_no_match" in caplog.text
    assert "filtros_aplicados=duration" in caplog.text


async def test_empty_reason_is_not_logged_when_rows_come_back(env, caplog) -> None:
    env.mcp.responses[("find_jobs", "search")] = {
        "jobs": [{"id": "1"}],
        "empty_reason": "filters_no_match",
    }

    with caplog.at_level(logging.INFO):
        await env.upwork.search_jobs_page(
            {"query": "Rails"}, paced=False, search_name="rails-repair-hourly"
        )

    assert "empty_reason" not in caplog.text


def test_status_text_reports_search_quota_and_new_leads(env) -> None:
    use_upwork(env)
    env.db.audit(tool="find_jobs", action="search", args_hash="h", outcome="ok")
    env.db.add_lead(Lead(id=None, source="upwork", job_id="status-job"))

    text = env.service.status_text()

    assert "Búsquedas 24 h: 1/750" in text
    assert "leads nuevos: 1" in text
    assert "tarjetas: 0" in text


async def test_slow_search_still_runs_on_the_next_regular_tick(
    env, monkeypatch
) -> None:
    now = [NOW]
    env.service.clock = lambda: now[0]
    env.service.searches = [{"name": "s0", "query": "q0"}]
    calls: list[str] = []

    async def slow(self, action, params, pages, **kwargs):
        calls.append(params["query"])
        now[0] += timedelta(minutes=3)
        return [{"id": "job-q0"}]

    async def ingest(*args, **kwargs):
        kwargs["stats"].new_found += 1
        return []

    monkeypatch.setattr(SavedSearches, "read_pages", slow)
    monkeypatch.setattr(env.service, "_ingest_rows", ingest)

    await env.service.run_searches()
    assert calls == ["q0"]

    now[0] += timedelta(minutes=2)
    await env.service.run_searches()
    assert calls == ["q0"]

    now[0] = NOW + timedelta(minutes=45)
    await env.service.run_searches()
    assert calls == ["q0", "q0"]


async def test_partial_cycle_success_does_not_rearm_the_quota_notice(
    env, monkeypatch
) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "s0", "query": "q0"},
        {"name": "s1", "query": "q1"},
    ]
    calls: list[str] = []

    async def limited(params, **kwargs):
        calls.append(params["query"])
        if len(calls) == 1 or params["query"] == "q1":
            raise LocalRateLimit(4000, "search")
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", limited)

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)
    assert len(env.notifier.messages) == 1

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True, resume=True)
    assert len(env.notifier.messages) == 1


async def test_smart_search_logs_empty_reason_once_with_a_single_key(
    env, caplog
) -> None:
    env.mcp.responses[("find_jobs", "smart_search")] = {
        "jobs": [],
        "empty_reason": "filters_no_match",
        "filters_applied": {"mode": "best_match"},
    }
    env.upwork._pending_search_name = "smart-name"

    with caplog.at_level(logging.INFO):
        env.upwork._pending_search_name = "smart-name"
        await env.upwork.smart_search_page({"query": "Rails"}, paced=False)
        env.upwork._pending_search_name = "smart-name"
        await env.upwork.smart_search_page({"query": "Rails"}, paced=False)

    assert caplog.text.count("empty_reason=filters_no_match") == 1
    assert "name=smart-name" in caplog.text
    day = datetime.now(UTC).date().isoformat()
    assert env.db.get_kv("empty_search_log:smart-name") == day
    assert env.db.get_kv(f"empty_search_log:smart-name:{day}") is None


@pytest.mark.parametrize(
    "error",
    [UpworkRateLimit("slow", retry_after=60), OrgUidError("uid")],
)
async def test_transient_room_errors_do_not_exhaust_the_room(env, error) -> None:
    lead = _sent_lead(env)
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = error

    for _ in range(SEARCH_ROOM_MAX_FAILURES + 1):
        with pytest.raises(type(error)):
            await env.service.poll_client_replies(force=True)

    fresh = env.db.get_lead(lead.id)
    assert SEARCH_ROOM_FAILURES_META not in fresh.meta
    assert env.mcp.count("list_freelancer_proposals") == SEARCH_ROOM_MAX_FAILURES + 1


async def test_manual_search_ignores_cadence_and_backoff(env, monkeypatch) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "s0", "query": "q0"},
        {"name": "s1", "query": "q1"},
    ]
    _set_state(env, "s0", failures=2, last_run=NOW.isoformat(), last_new=0)
    _set_state(
        env,
        "s1",
        failures=1,
        last_run=(NOW - timedelta(minutes=1)).isoformat(),
        last_new=0,
    )
    calls: list[str] = []

    async def fake_rows(self, action, params, pages, **kwargs):
        calls.append(params["query"])
        return []

    monkeypatch.setattr(SavedSearches, "read_pages", fake_rows)

    await env.service.run_searches(paced=True, manual=True)

    assert sorted(calls) == ["q0", "q1"]


async def test_manual_search_reports_when_the_budget_blocks_it(
    env, monkeypatch
) -> None:
    _fixed_clock(env)
    for _ in range(int(DAILY_BUDGET * 0.9)):
        env.db.audit(tool="find_jobs", action="search", args_hash="h", outcome="ok")
    env.service.searches = [{"name": "s0", "query": "q0"}]
    calls: list[str] = []

    async def fake_rows(self, action, params, pages, **kwargs):
        calls.append(params["query"])
        return []

    monkeypatch.setattr(SavedSearches, "read_pages", fake_rows)

    await env.service.run_searches(paced=True, manual=True)

    assert calls == []
    assert env.service.last_search_note is not None


async def test_non_fatal_upwork_error_does_not_grow_backoff(env, monkeypatch) -> None:
    _fixed_clock(env)
    env.service.searches = [{"name": "s0", "query": "q0"}]
    _set_state(
        env,
        "s0",
        failures=1,
        last_run=(NOW - timedelta(minutes=120)).isoformat(),
        last_new=0,
    )

    async def bad(params, **kwargs):
        raise UpworkError("boom")

    monkeypatch.setattr(env.upwork, "search_jobs_page", bad)

    await env.service.run_searches()

    state = _state(env, "s0")
    assert state["failures"] == 1
    assert state["last_run"] == NOW.isoformat()


async def test_local_limit_during_ingest_does_not_repeat_the_search(
    env, monkeypatch
) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "s0", "query": "q0"},
        {"name": "s1", "query": "q1"},
    ]
    search_calls: list[str] = []

    async def fake_rows(self, action, params, pages, **kwargs):
        search_calls.append(params["query"])
        return [{"id": "job-" + params["query"]}]

    monkeypatch.setattr(SavedSearches, "read_pages", fake_rows)
    ingest_calls: list[int] = []

    async def fake_ingest(*args, **kwargs):
        ingest_calls.append(1)
        if len(ingest_calls) == 1:
            raise LocalRateLimit(4000, "search")
        return []

    monkeypatch.setattr(env.service, "_ingest_rows", fake_ingest)

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)
    assert search_calls == ["q0"]
    assert _state(env, "s0")["last_run"] == NOW.isoformat()

    await env.service.run_searches(paced=True, resume=True)
    assert search_calls == ["q0", "q1"]


def test_search_ticks_per_day_counts_inclusive_ticks(env) -> None:
    env.settings.search_interval_minutes = 45
    env.settings.active_hours = ["00:00", "23:59"]

    assert env.service._search_ticks_per_day() == 32


async def test_search_pause_notice_has_no_hardcoded_timezone(env, monkeypatch) -> None:
    _fixed_clock(env)
    env.service.searches = [{"name": "s0", "query": "q0"}]

    async def limited(params, **kwargs):
        raise LocalRateLimit(4000, "search")

    monkeypatch.setattr(env.upwork, "search_jobs_page", limited)

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)

    assert "Freedonia" not in env.notifier.messages[0]


async def test_manual_search_is_not_capped_by_the_per_tick_budget(
    env, monkeypatch
) -> None:
    _fixed_clock(env)
    env.settings.search_interval_minutes = 45
    env.settings.active_hours = ["00:00", "23:59"]
    env.service.searches = [
        {"name": f"s{index}", "query": f"q{index}"} for index in range(25)
    ]
    calls: list[str] = []

    async def fake_rows(self, action, params, pages, **kwargs):
        calls.append(params["query"])
        return []

    monkeypatch.setattr(SavedSearches, "read_pages", fake_rows)

    assert _run(env).tick_budget() == 21
    await env.service.run_searches(manual=True)

    assert len(calls) == 25


async def test_fifteen_minute_cycle_still_runs_every_search_next_tick(
    env, monkeypatch
) -> None:
    now = [NOW]
    env.service.clock = lambda: now[0]
    env.settings.search_interval_minutes = 45
    env.service.searches = [
        {"name": "s0", "query": "q0"},
        {"name": "s1", "query": "q1"},
    ]
    calls: list[str] = []

    async def slow(self, action, params, pages, **kwargs):
        calls.append(params["query"])
        now[0] += timedelta(minutes=7, seconds=30)
        return [{"id": "job-" + params["query"]}]

    async def ingest(*args, **kwargs):
        kwargs["stats"].new_found += 1
        return []

    monkeypatch.setattr(SavedSearches, "read_pages", slow)
    monkeypatch.setattr(env.service, "_ingest_rows", ingest)

    await env.service.run_searches()
    assert calls == ["q0", "q1"]
    assert _state(env, "s0")["last_run"] == NOW.isoformat()
    assert _state(env, "s1")["last_run"] == NOW.isoformat()

    now[0] = NOW + timedelta(minutes=17)
    await env.service.run_searches()
    assert calls == ["q0", "q1"]

    now[0] = NOW + timedelta(minutes=45)
    await env.service.run_searches()
    assert calls == ["q0", "q1", "q0", "q1"]


async def test_manual_search_keeps_the_paused_scheduled_cycle(env, monkeypatch) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": f"s{index}", "query": f"q{index}"} for index in range(3)
    ]
    calls: list[str] = []

    async def limited_second(params, **kwargs):
        calls.append(params["query"])
        if params["query"] == "q1":
            raise LocalRateLimit(4000, "search")
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", limited_second)
    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)
    assert calls == ["q0", "q1"]
    assert _cycle(env)["position"] == 1

    async def limited(params, **kwargs):
        calls.append(params["query"])
        raise LocalRateLimit(4000, "search")

    monkeypatch.setattr(env.upwork, "search_jobs_page", limited)
    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True, manual=True)
    assert _cycle(env)["position"] == 1
    before_resume = list(calls)

    async def ok(params, **kwargs):
        calls.append(params["query"])
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", ok)
    await env.service.run_searches(paced=True, resume=True)

    assert calls == before_resume + ["q1", "q2"]
    assert _cycle(env) is None


def test_new_leads_reset_backoff_even_when_failure_is_not_counted(env) -> None:
    _fixed_clock(env)
    spec = {"name": "s0", "query": "q0"}
    _set_state(env, "s0", failures=2, last_new=0)

    _run(env).record(spec, 1, count_failure=False)

    state = _state(env, "s0")
    assert state["failures"] == 0
    assert state["last_new"] == 1


async def test_backoff_counts_seen_and_filtered_jobs_and_resets_on_new_leads(
    env, monkeypatch
) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "discover", "query": "q-discover"},
        {"name": "later", "query": "q-later"},
        {"name": "seen", "query": "q-seen"},
        {"name": "filtered", "query": "q-filtered"},
        {"name": "fresh", "query": "q-fresh"},
    ]
    _set_state(env, "discover", failures=2, last_new=0)
    _set_state(env, "later", failures=0, last_new=0)
    _set_state(env, "seen", failures=1, last_new=0)
    _set_state(env, "filtered", failures=1, last_new=0)
    _set_state(env, "fresh", failures=4, last_new=0)

    seen = Lead(id=None, source="upwork", job_id="seen-job")
    env.db.add_lead(seen)
    env.db.set_status(seen, "discarded")

    rows_by_query = {
        "q-discover": [job_raw(id="shared-job", created_date=NOW.isoformat())],
        "q-later": [{"id": "shared-job"}],
        "q-seen": [{"id": "seen-job"}],
        "q-filtered": [
            job_raw(id="filtered-job", created_date=NOW.isoformat(), connects_cost=99)
        ],
        "q-fresh": [job_raw(id="fresh-job", created_date=NOW.isoformat())],
    }

    async def fake_search(params, **kwargs):
        return rows_by_query[params["query"]], None

    async def fake_get_job(job_id, *, paced=False):
        overrides = {"connects_cost": 99} if job_id == "filtered-job" else {}
        return job_raw(id=job_id, created_date=NOW.isoformat(), **overrides)

    monkeypatch.setattr(env.upwork, "search_jobs_page", fake_search)
    monkeypatch.setattr(env.upwork, "get_job", fake_get_job)

    await env.service.run_searches()

    assert _state(env, "discover")["failures"] == 0
    assert _state(env, "later")["failures"] == 1
    assert _state(env, "seen")["failures"] == 2
    assert _state(env, "filtered")["failures"] == 2
    assert _state(env, "fresh")["failures"] == 0


@pytest.mark.parametrize(
    "saved",
    [
        {"started": NOW.isoformat(), "cycle": [0, 7], "position": 1},
        {"started": "ayer", "cycle": [0], "position": 1},
    ],
    ids=["busqueda que ya no existe", "hora ilegible"],
)
async def test_a_half_done_cycle_that_no_longer_fits_starts_again(
    env, monkeypatch, saved
) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "s0", "query": "q0"},
        {"name": "s1", "query": "q1"},
    ]
    env.db.set_kv(CYCLE_KEY, json.dumps(saved))
    calls: list[str] = []

    async def search(params, **kwargs):
        calls.append(params["query"])
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", search)
    await env.service.run_searches(paced=True, resume=True)

    assert calls == ["q0", "q1"]


def test_a_last_run_without_a_zone_counts_as_utc(env) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "s0", "query": "q0"},
        {"name": "s1", "query": "q1"},
    ]
    _set_state(env, "s0", last_run="2026-01-01T11:59:00")
    _set_state(env, "s1", last_run="2025-12-31T12:00:00")

    assert env.service._portal("upwork").search_run().cycle == [1]


async def test_a_batch_that_fails_does_not_stop_the_other_searches(
    env, monkeypatch
) -> None:
    _fixed_clock(env)
    env.service.searches = [
        {"name": "s0", "query": "q0"},
        {"name": "s1", "query": "q1"},
    ]
    calls: list[str] = []

    async def search(params, **kwargs):
        calls.append(params["query"])
        return [], None

    ingest = env.service._ingest_batch

    async def broken(portal, batch, stats):
        if batch.name == "s0":
            raise PortalError("detalle roto")
        return await ingest(portal, batch, stats)

    monkeypatch.setattr(env.upwork, "search_jobs_page", search)
    monkeypatch.setattr(env.service, "_ingest_batch", broken)
    await env.service.run_searches(paced=True)

    assert calls == ["q0", "q1"]
    # Un error no cuenta como búsqueda sin novedades: no alarga el intervalo.
    assert _state(env, "s0")["failures"] == 0
    assert _state(env, "s1")["failures"] == 1
