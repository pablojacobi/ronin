from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ronin.config import Rubric
from ronin.jobs import normalize_job
from ronin.portals.upwork.client import LocalRateLimit, UpworkAuthError, UpworkError
from ronin.rubric import hard_filters
from tests.conftest import REPO, build_env, job_raw, score_payload


def _external_job(job_id: str, *, hours_old: float = 1) -> dict:
    created = datetime.now(UTC) - timedelta(hours=hours_old)
    return {
        "id": job_id,
        "title": f"Backend job {job_id}",
        "url": f"https://example.test/{job_id}",
        "description": "Remote contract. Write to jobs@example.test",
        "created_at": created.isoformat(),
    }


def test_age_filter_uses_source_max_age() -> None:
    rubric = Rubric.load(REPO / "config" / "rubric.yaml")
    job = normalize_job(_external_job("old", hours_old=100))
    assert any("publicado" in reason for reason in hard_filters(job, rubric))
    assert hard_filters(job, rubric, max_age_hours=168) == []
    assert any(
        "publicado" in reason for reason in hard_filters(job, rubric, max_age_hours=72)
    )


def test_unknown_rate_or_budget_never_filters() -> None:
    rubric = Rubric.load(REPO / "config" / "rubric.yaml")
    job = normalize_job(
        {
            "id": "no-budget",
            "title": "No budget",
            "description": "Remote contract",
        }
    )
    assert job["fixed_amount"] is None
    assert job["hourly_min"] is None
    assert hard_filters(job, rubric) == []


async def test_max_new_per_run_leaves_rest_for_next_run(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 2}}
    jobs = [_external_job(str(index)) for index in range(3)]

    async def fake_fetch(http, config):
        return jobs

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", fake_fetch)
    first = await env.service.run_source_now("hn")
    assert len(first) == 2
    assert len(env.db.list_leads()) == 2
    second = await env.service.run_source_now("hn")
    assert len(second) == 1
    assert len(env.db.list_leads()) == 3


async def test_cap_ignores_age_drops_and_reports_pending(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.sources = {
        "hn": {"enabled": True, "max_new_per_run": 15, "max_age_hours": 48}
    }

    jobs = [_external_job(f"old-{index}", hours_old=100) for index in range(15)]
    jobs += [_external_job(f"new-{index}", hours_old=1) for index in range(15)]

    async def fake_fetch(http, config):
        return jobs

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", fake_fetch)
    await env.service.run_source_now("hn")
    assert [job["job_id"] for job in env.llm.score_jobs] == [
        f"new-{index}" for index in range(15)
    ]

    jobs = [_external_job(f"ok-{index}", hours_old=1) for index in range(20)]
    env.llm.score_jobs.clear()
    await env.service.run_source_now("hn")
    assert [job["job_id"] for job in env.llm.score_jobs] == [
        f"ok-{index}" for index in range(15)
    ]
    stored = {lead.job_id for lead in env.db.list_leads()}
    assert {f"ok-{index}" for index in range(15)} <= stored
    assert not stored.intersection(f"ok-{index}" for index in range(15, 20))
    summary = env.service.last_search_summary or ""
    assert "5 pendientes para la próxima" in summary


async def test_external_ingest_passes_source_to_score(tmp_path) -> None:
    env = build_env(tmp_path)
    await env.service.ingest_job(_external_job("score-src"), source="hn")
    assert env.llm.score_jobs[-1]["source"] == "hn"


async def test_one_source_fails_and_others_run(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.sources = {
        "hn": {"enabled": True, "max_new_per_run": 5},
        "wwr": {"enabled": True, "max_new_per_run": 5},
    }

    async def boom(http, config):
        raise RuntimeError("caída")

    async def ok(http, config):
        return [_external_job("w1")]

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", boom)
    monkeypatch.setattr("ronin.portals.wwr.fetch_wwr", ok)
    leads, stats = await env.service.run_enabled_sources()
    assert len(leads) == 1
    by_label = {stat.label: stat for stat in stats}
    assert by_label["Hacker News"].errors == 1
    assert by_label["We Work Remotely"].found == 1


async def test_scheduled_run_summary_has_one_line_per_source(
    monkeypatch, tmp_path
) -> None:
    env = build_env(tmp_path)
    env.service.sources = {
        "hn": {"enabled": True, "max_new_per_run": 5},
        "wwr": {"enabled": True, "max_new_per_run": 5},
    }

    async def hn(http, config):
        return [_external_job("h1")]

    async def wwr(http, config):
        return []

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", hn)
    monkeypatch.setattr("ronin.portals.wwr.fetch_wwr", wwr)
    await env.service.run_searches()
    summary = env.service.last_search_summary or ""
    assert "Hacker News" in summary
    assert "We Work Remotely" in summary
    assert summary.count("Búsqueda") == 2


async def test_disabled_source_is_not_run(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.sources = {"hn": {"enabled": False}}

    async def boom(http, config):  # pragma: no cover
        raise AssertionError("no debía ejecutarse")

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", boom)
    leads, stats = await env.service.run_enabled_sources()
    assert leads == []
    assert stats == []


async def test_himalayas_and_jobicy_are_wired(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.sources = {
        "himalayas": {"enabled": True, "max_new_per_run": 5},
        "jobicy": {"enabled": True, "max_new_per_run": 5},
    }

    async def himalayas(http, config, language):
        return [_external_job("h1")]

    async def jobicy(http, config, language):
        return [_external_job("j1")]

    monkeypatch.setattr("ronin.portals.himalayas.fetch_himalayas", himalayas)
    monkeypatch.setattr("ronin.portals.jobicy.fetch_jobicy", jobicy)
    leads, stats = await env.service.run_enabled_sources()
    assert len(leads) == 2
    assert {stat.label for stat in stats} == {"Himalayas", "Jobicy"}


async def test_fixed_rate_floor_discards_low_effective_rate(tmp_path) -> None:
    env = build_env(tmp_path)
    env.llm.score_data = score_payload()
    env.llm.score_data["estimated_hours"] = 8
    lead = await env.service.ingest_job(
        job_raw(id="low-rate", budget="$100.00", job_type="fixed"), source="upwork"
    )
    assert lead.status == "discarded"
    assert lead.discard_reason == "tarifa estimada USD 12.5/h < 25/h"


async def test_fixed_rate_floor_keeps_rate_at_the_minimum(tmp_path) -> None:
    env = build_env(tmp_path)
    env.llm.score_data = score_payload()
    env.llm.score_data["estimated_hours"] = 10
    lead = await env.service.ingest_job(
        job_raw(id="at-min", budget="$250.00", job_type="fixed"), source="upwork"
    )
    assert lead.status == "carded"


async def test_fixed_rate_floor_ignores_unknown_hours(tmp_path) -> None:
    env = build_env(tmp_path)
    env.llm.score_data = score_payload()
    env.llm.score_data["estimated_hours"] = None
    lead = await env.service.ingest_job(
        job_raw(id="no-hours", budget="$100.00", job_type="fixed"), source="upwork"
    )
    assert lead.status == "carded"


async def test_fixed_rate_floor_ignores_hourly_jobs(tmp_path) -> None:
    env = build_env(tmp_path)
    env.llm.score_data = score_payload()
    env.llm.score_data["estimated_hours"] = 1
    lead = await env.service.ingest_job(
        job_raw(id="hourly", budget="$25.00-$30.00/hr", job_type="hourly"),
        source="upwork",
    )
    assert lead.status == "carded"


async def test_hn_prefilter_counts_skipped_comments(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 5}}
    jobs = [
        {
            "id": "work",
            "kind": "hiring",
            "title": "Freelancer ad",
            "url": "https://news.ycombinator.com/item?id=1",
            "description": "SEEKING WORK | Remote | Contract",
        },
        {
            "id": "full",
            "kind": "hiring",
            "title": "Full time",
            "url": "https://news.ycombinator.com/item?id=2",
            "description": "Full-time onsite role, fixed salary",
        },
        {
            "id": "contract",
            "kind": "hiring",
            "title": "Contract role",
            "url": "https://news.ycombinator.com/item?id=3",
            "description": "Remote contract, 20 h/week",
        },
    ]

    async def fake_fetch(http, config):
        return jobs

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", fake_fetch)
    leads = await env.service.run_source_now("hn")
    assert [lead.job_id for lead in leads] == ["contract"]
    summary = env.service.last_search_summary or ""
    assert "3 ofertas" in summary
    assert "2 descartadas por prefiltro" in summary


async def test_pythonorg_is_wired(monkeypatch, tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.sources = {"pythonorg": {"enabled": True, "max_new_per_run": 5}}

    async def fake_fetch(http, config):
        return [_external_job("py1")]

    monkeypatch.setattr("ronin.portals.pythonorg.fetch_pythonorg", fake_fetch)
    leads, stats = await env.service.run_enabled_sources()
    assert [lead.job_id for lead in leads] == ["py1"]
    assert [stat.label for stat in stats] == ["python.org Jobs"]


async def test_pythonorg_without_date_skips_max_age(tmp_path, monkeypatch) -> None:
    env = build_env(tmp_path)
    env.service.sources = {
        "pythonorg": {"enabled": True, "max_new_per_run": 5, "max_age_hours": 1}
    }
    job = _external_job("py-old", hours_old=500)
    job.pop("created_at")

    async def fake_fetch(http, config):
        return [job]

    monkeypatch.setattr("ronin.portals.pythonorg.fetch_pythonorg", fake_fetch)
    leads, _ = await env.service.run_enabled_sources()
    assert [lead.job_id for lead in leads] == ["py-old"]
    assert leads[0].status != "discarded"


async def test_one_saved_search_failure_does_not_abort_run(
    monkeypatch, tmp_path
) -> None:
    env = build_env(tmp_path)
    env.service.searches = [
        {"name": "bad", "query": "bad"},
        {"name": "good", "query": "good"},
    ]

    def search(arguments):
        if arguments["params"].get("query") == "bad":
            raise UpworkError("tool refused", code="INVALID_PARAMS")
        return {"jobs": [job_raw(id="good-1")]}

    env.mcp.responses[("find_jobs", "search")] = search
    env.mcp.responses[("find_jobs", "get")] = job_raw(id="good-1")
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 5}}

    async def fake_fetch(http, config):
        return [_external_job("hn-1")]

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", fake_fetch)

    leads = await env.service.run_searches()

    assert {lead.job_id for lead in leads} >= {"good-1", "hn-1"}
    summary = env.service.last_search_summary or ""
    assert "«bad»" in summary
    assert "1 con error" in summary
    assert "Hacker News" in summary


async def test_failed_later_page_keeps_earlier_rows(tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.searches = [{"name": "paged", "query": "python", "pages": 2}]
    calls: list[int] = []

    def search(arguments):
        calls.append(1)
        if len(calls) == 1:
            return {
                "jobs": [job_raw(id="page-1")],
                "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
            }
        raise UpworkError("second page failed", code="SERVER")

    env.mcp.responses[("find_jobs", "search")] = search
    env.mcp.responses[("find_jobs", "get")] = job_raw(id="page-1")

    leads = await env.service.run_searches()

    assert [lead.job_id for lead in leads] == ["page-1"]
    assert len(calls) == 2


async def test_rate_limit_from_saved_search_still_propagates(tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.searches = [{"name": "slow", "query": "python"}]
    env.mcp.responses[("find_jobs", "search")] = LocalRateLimit(3, "search")

    with pytest.raises(LocalRateLimit):
        await env.service.run_searches()


async def test_auth_error_from_saved_search_still_propagates(tmp_path) -> None:
    env = build_env(tmp_path)
    env.service.searches = [{"name": "auth", "query": "python"}]
    env.mcp.responses[("find_jobs", "search")] = UpworkAuthError("expired")

    with pytest.raises(UpworkAuthError):
        await env.service.run_searches()
