from datetime import UTC, datetime, timedelta

import pytest

from ronin.config import ConfigError, load_portfolio, load_searches
from ronin.service import ServiceError, render_report
from ronin.upwork.client import UpworkPolicyError
from tests.conftest import REPO, draft_payload, job_raw, make_sent
from tests.test_service import proposal_preview


async def test_manual_project_selection_and_preview(env):
    env.settings.mode = "live"
    env.service.portfolio = {"123": "Rails case"}
    lead = await env.service.ingest_job(job_raw(job_type="hourly"))
    assert env.notifier.buttons[-1][-1][0][1] == f"portfolio:{lead.id}"
    await env.service.choose_portfolio(lead.id, None)
    assert env.notifier.buttons[-1][0][0][1] == f"portfolio:{lead.id}:123"
    with pytest.raises(ServiceError):
        await env.service.choose_portfolio(lead.id, "999")
    await env.service.choose_portfolio(lead.id, "123")
    await env.service.choose_portfolio(lead.id, "none")
    assert "portfolio_id" not in env.db.get_lead(lead.id).meta
    await env.service.choose_portfolio(lead.id, "123")
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview()
    result = await env.service.start_prepare(lead.id, 42)
    assert result.status == "preview_ready"
    params = next(
        args["params"]
        for name, args in env.mcp.calls
        if name.endswith("manage_proposals")
    )
    assert params["portfolio_project_ids"] == ["123"]
    assert "Rails case" in env.service.render_preview(result)
    assert env.mcp.count("confirm_preview") == 0
    with pytest.raises(ServiceError):
        await env.service.choose_portfolio(lead.id, "none")


async def test_priority_preparation_uses_no_project(env):
    env.settings.mode = "live"
    env.settings.prepare_priority = True
    env.service.portfolio = {"123": "Python"}
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview()
    await env.service.ingest_job(job_raw(job_type="hourly"))
    params = next(
        args["params"]
        for name, args in env.mcp.calls
        if name.endswith("manage_proposals")
    )
    assert "portfolio_project_ids" not in params


@pytest.mark.parametrize("ids", [[], ["1", "2"], ["../"], [False], None, "123"])
def test_portfolio_policy_denies_arbitrary_params(env, ids):
    with pytest.raises(UpworkPolicyError):
        env.upwork._check_policy(
            "manage_proposals",
            "create",
            dict(
                job_reference="1",
                charged_amount=31,
                answers=[],
                cover_letter="Hi",
                portfolio_project_ids=ids,
            ),
            approved=False,
        )


def test_bad_portfolio_configuration(tmp_path):
    p = tmp_path / "portfolio.yaml"
    p.write_text("abc: invalid")
    with pytest.raises(ConfigError):
        load_portfolio(p)


async def test_oversize_cover_retried_and_never_truncated(env):
    env.llm.draft_responses = [
        draft_payload(cover_letter="word " * 111),
        draft_payload(cover_letter="Test one case."),
    ]
    lead = await env.service.ingest_job(job_raw())
    assert env.llm.draft_calls == 2
    assert lead.cover_letter.startswith("Test one case.")


async def test_funnel_survives_purge_without_job_content(env):
    env.llm.score_data["estimated_hours"] = 4
    lead = await env.service.ingest_job(job_raw(proposals_tier="5 to 10"))
    lead.status = "sent"
    lead.sent_at = datetime.now(UTC) - timedelta(hours=1)
    lead.meta["viewed_by_client"] = True
    lead.outcome = "interview"
    env.db.update_lead(lead)
    make_sent(env.db, "other")
    env.db.purge_derived(datetime.now(UTC) + timedelta(hours=1))
    assert "job" not in env.db.get_lead(lead.id).meta
    report = render_report(env.db)
    assert "Competencia <10 · 1 envíos · 1/1 · 1 entrevistas" in report
    assert "Horas estimadas ≤5 · 1 envíos · 1/1" in report
    assert "Competencia ? · 1 envíos · —" in report


def test_short_hourly_searches_come_first():
    searches = load_searches(REPO / "config" / "searches.yaml")
    for query in searches[:2]:
        assert query["job_type"] == "hourly"
        assert query["duration"] == "less_than_1_month"
        assert query["proposals_max"] < 10


async def test_low_competition_processed_first_in_batch(env):
    from ronin.service import SearchStats

    rows = [
        job_raw(id=str(i), proposals_tier=t)
        for i, t in enumerate(["20 to 50", "Less than 5", "10 to 15", "5 to 10"], 1)
    ]
    result = await env.service._ingest_rows(
        rows, payment_verified=True, paced=False, stats=SearchStats(label="test")
    )
    assert [lead.job_id for lead in result] == ["2", "4", "3", "1"]
