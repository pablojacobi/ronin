from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ronin.portals.upwork.ratelimit import LocalRateLimit, RateLimiter
from tests.conftest import build_env, job_raw, use_upwork


def _hourly_read_window(env, *, oldest_offset: float):
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    now[0] = -oldest_offset
    limiter.record("read")
    now[0] = 0.0
    for _ in range(249):
        limiter.record("read")
    env.upwork.limiter = limiter
    return now, slept


async def test_automatic_prepare_guard_fails_closed_within_the_bound(tmp_path) -> None:
    env = build_env(tmp_path)
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    now, slept = _hourly_read_window(env, oldest_offset=3509.0)

    prepared = await env.service.prepare(lead.id, None, automatic=True)

    assert slept == []
    assert now[0] == 0.0
    assert any("límite local" in text for text in env.notifier.messages)
    assert prepared.status == "carded"
    assert not env.service._prepare_lock.locked()
    assert env.db.list_leads(status="sent") == []


async def test_scheduled_search_stops_at_the_bound_and_releases_the_lock(
    tmp_path,
) -> None:
    env = build_env(tmp_path)
    now, slept = _hourly_read_window(env, oldest_offset=3509.0)
    env.service.searches = [{"name": "python", "query": "python"}]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw(id="1")]}

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)

    assert slept == []
    assert now[0] == 0.0
    assert not env.service.search_in_progress
    assert env.db.list_leads(status="sent") == []


async def test_scheduled_invitations_stop_at_the_bound(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    now, slept = _hourly_read_window(env, oldest_offset=3509.0)

    with pytest.raises(LocalRateLimit):
        await env.service.sync_invitations(paced=True)

    assert slept == []
    assert now[0] == 0.0
    assert env.db.list_leads(status="sent") == []


async def test_read_cap_still_runs_the_other_sources(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    now, slept = _hourly_read_window(env, oldest_offset=3509.0)
    env.service.searches = [{"name": "python", "query": "python"}]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw(id="1")]}
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 5}}
    fetched: list[str] = []

    async def fake_fetch(http, config):
        fetched.append("hn")
        return [
            {
                "id": "ext-1",
                "title": "Backend contract",
                "url": "https://example.test/ext-1",
                "description": "Remote contract role. Write to jobs@example.test",
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", fake_fetch)

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches(paced=True)

    assert fetched == ["hn"]
    assert slept == []
    assert now[0] == 0.0
    assert not env.service.search_in_progress
    assert [lead.source for lead in env.db.list_leads()] == ["hn"]


async def test_lane_search_run_paces_once_within_the_bound(tmp_path) -> None:
    env = build_env(tmp_path)
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    env.upwork.limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    env.service.searches = [
        {"name": f"lane-{index}", "query": "python"} for index in range(18)
    ]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    leads = await env.service.run_searches(paced=True)

    assert leads == []
    assert env.mcp.count("find_jobs") == 18
    assert len(slept) == 1
    assert 60.0 <= slept[0] <= 61.0
    assert now[0] < 90.0
    assert not env.service.search_in_progress
