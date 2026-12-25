from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ronin.config import ConfigError, load_searches
from ronin.llm import LlmError
from ronin.models import Lead
from ronin.pricing import decide_amount
from ronin.rubric import REPUTATION_LANE, reputation_eligibility
from ronin.service import LimitRefused, SearchStats, render_search_stats
from tests.conftest import job_raw, score_payload, use_upwork


def lane_config(**overrides) -> dict:
    config = {
        "enabled": True,
        "auto_send": False,
        "until_hired": 5,
        "budget_min": 50,
        "budget_max": 300,
        "hours_max": 10,
        "proposals_max": 10,
        "autonomy_min": 24,
        "fit_min": 15,
        "client_min_hires": 1,
        "per_week": 3,
        "connects_per_month": 40,
        "cards_per_day": 3,
    }
    config.update(overrides)
    return config


def unit_job(**overrides) -> dict:
    job = {
        "job_type": "fixed",
        "fixed_amount": 100,
        "hourly_max": None,
        "proposals_tier": "5 to 10",
        "client_record": {"jobs_with_hires": 2, "contracts_total": 2},
    }
    job.update(overrides)
    return job


def unit_scored(**overrides) -> dict:
    scored = {
        "decision": "stored",
        "discard_reason": None,
        "estimated_hours": 5,
        "breakdown": {
            "autonomy": {"points": 24},
            "fit": {"points": 15},
        },
    }
    scored.update(overrides)
    return scored


def check(
    job: dict | None = None,
    scored: dict | None = None,
    *,
    client_signals: bool = True,
    payment_verified: bool = True,
    config: dict | None = None,
) -> tuple[bool, list[str]]:
    return reputation_eligibility(
        job or unit_job(),
        scored or unit_scored(),
        client_signals=client_signals,
        payment_verified=payment_verified,
        reputation=config or lane_config(),
    )


def test_base_lead_is_eligible() -> None:
    eligible, unmet = check()
    assert eligible is True
    assert unmet == []


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"client_signals": False}, "no_client_signals"),
        ({"scored": unit_scored(discard_reason="mobile app")}, "discard_reason"),
        ({"scored": unit_scored(decision="card")}, "decision"),
        ({"job": unit_job(fixed_amount=20)}, "budget"),
        ({"job": unit_job(fixed_amount=500)}, "budget"),
        ({"job": unit_job(fixed_amount=None)}, "budget"),
        ({"scored": unit_scored(estimated_hours=None)}, "estimated_hours"),
        ({"scored": unit_scored(estimated_hours=11)}, "estimated_hours"),
        (
            {"job": unit_job(job_type="hourly", hourly_max=None)},
            "hourly_max",
        ),
        ({"scored": unit_scored(breakdown={"fit": {"points": 15}})}, "autonomy"),
        (
            {
                "scored": unit_scored(
                    breakdown={
                        "autonomy": {"points": 23},
                        "fit": {"points": 15},
                    }
                )
            },
            "autonomy",
        ),
        (
            {
                "scored": unit_scored(
                    breakdown={
                        "autonomy": {"points": 24},
                        "fit": {"points": 14},
                    }
                )
            },
            "fit",
        ),
        ({"job": unit_job(proposals_tier="20 to 50")}, "proposals"),
        ({"payment_verified": False}, "payment_verified"),
        ({"job": unit_job(client_record={"jobs_with_hires": 0})}, "client_hires"),
        ({"job": unit_job(client_record={})}, "client_hires"),
        ({"job": unit_job(job_type="task")}, "budget"),
    ],
)
def test_each_condition_can_fail(overrides: dict, reason: str) -> None:
    params = {
        "job": overrides.get("job"),
        "scored": overrides.get("scored"),
        "client_signals": overrides.get("client_signals", True),
        "payment_verified": overrides.get("payment_verified", True),
        "config": overrides.get("config"),
    }
    eligible, unmet = check(**params)
    assert eligible is False
    assert reason in unmet


def test_condition_edges_are_eligible() -> None:
    assert check(job=unit_job(proposals_tier=None))[0] is True
    assert check(job=unit_job(proposals_tier="less than 5"))[0] is True
    assert check(job=unit_job(client_record={"contracts_total": 1}))[0] is True
    assert check(job=unit_job(fixed_amount=50))[0] is True
    assert check(job=unit_job(fixed_amount=300))[0] is True
    assert (
        check(
            job=unit_job(job_type="hourly", hourly_max=60),
            scored=unit_scored(estimated_hours=10),
        )[0]
        is True
    )


def test_lane_pricing_never_bids_above_the_budget() -> None:
    pricing = {
        "floor_hourly": 45,
        "small_job_hours_max": 20,
        "small_fixed_budget_max": 500,
    }
    fixed, reason, _ = decide_amount(
        {"job_type": "fixed", "fixed_amount": 120},
        4,
        pricing,
        rate_min=25,
        lane=True,
    )
    assert fixed == 120
    assert "Carril reputación: ofrezco el presupuesto del cliente" in reason

    hourly, reason, _ = decide_amount(
        {"job_type": "hourly", "hourly_min": 20, "hourly_max": 40},
        4,
        pricing,
        rate_min=25,
        lane=True,
    )
    assert hourly == 40
    assert "tarifa máxima del cliente" in reason

    fractional_fixed, _, _ = decide_amount(
        {"job_type": "fixed", "fixed_amount": 75.5},
        4,
        pricing,
        rate_min=25,
        lane=True,
    )
    assert fractional_fixed == 75

    fractional_hourly, _, _ = decide_amount(
        {"job_type": "hourly", "hourly_min": 20, "hourly_max": 75.5},
        4,
        pricing,
        rate_min=25,
        lane=True,
    )
    assert fractional_hourly == 75


def test_lane_is_validated_and_not_sent_to_upwork(tmp_path) -> None:
    path = tmp_path / "searches.yaml"
    path.write_text(
        "searches:\n  - name: lane\n    lane: other\n    query: python\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="lane desconocida"):
        load_searches(path)

    path.write_text(
        "searches:\n  - name: lane\n    lane: reputation\n    query: python\n",
        encoding="utf-8",
    )
    loaded = load_searches(path)
    assert loaded[0]["lane"] == "reputation"


async def test_lane_search_does_not_send_the_lane_key(env) -> None:
    env.service.search_defaults = {"verified_payment_only": True, "proposals_max": 30}
    env.service.searches = [
        {
            "name": "lane",
            "lane": "reputation",
            "query": "python script automation",
            "job_type": "fixed",
        }
    ]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    await env.service.run_searches()

    args = next(args for tool, args in env.mcp.calls if tool == "upwork__find_jobs")
    assert "lane" not in args["params"]
    assert args["params"]["query"] == "python script automation"


def _lane_score() -> dict:
    data = score_payload(autonomy=24, fit=16)
    data["estimated_hours"] = 5
    return data


def _lane_job(**overrides) -> dict:
    values = {
        "budget": "$200.00",
        "client_record": {"jobs_with_hires": 1, "contracts_total": 1},
        "connects_cost": 8,
        "proposals_tier": "5 to 10",
    }
    values.update(overrides)
    return job_raw(**values)


def set_lane_config(env, **overrides) -> dict:
    config = lane_config(**overrides)
    env.service.rubric.raw["reputation"] = config
    return config


class _FailingNotifier:
    async def send(self, text: str, buttons=None, url_buttons=None) -> int:
        raise RuntimeError("telegram caído")


def add_lane_sent(
    env,
    job_id: str,
    *,
    connects: int = 5,
    when: datetime | None = None,
    outcome: str | None = None,
) -> Lead:
    lead = Lead(
        id=None,
        source="upwork",
        job_id=job_id,
        meta={"lane": REPUTATION_LANE},
    )
    env.db.add_lead(lead)
    lead.status = "sent"
    lead.connects_cost = connects
    lead.sent_at = when or datetime.now(UTC)
    env.db.update_lead(lead)
    if outcome is not None:
        env.db.set_outcome(lead, outcome, source="owner", when=lead.sent_at)
    return lead


async def test_lane_card_bids_the_client_budget(env) -> None:
    set_lane_config(env)
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(), source="upwork", payment_verified=True
    )

    assert lead.decision == REPUTATION_LANE
    assert lead.meta["lane"] == REPUTATION_LANE
    assert lead.status == "carded"
    assert lead.charged_amount == 200
    assert "Carril reputación" in env.notifier.messages[-1]
    assert "ofrezco el presupuesto del cliente" in env.notifier.messages[-1]


async def test_normal_card_is_left_unchanged(env) -> None:
    set_lane_config(env)
    lead = await env.service.ingest_job(
        job_raw(), source="upwork", payment_verified=True
    )

    assert lead.decision == "card"
    assert "lane" not in lead.meta
    assert "Carril reputación" not in env.notifier.messages[-1]


async def test_invited_lead_keeps_its_normal_path(env, monkeypatch) -> None:
    set_lane_config(env)
    monkeypatch.setattr(
        "ronin.service.ingest.reputation_eligibility",
        lambda *args, **kwargs: (True, []),
    )
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(id="invited-lane"),
        source="upwork",
        payment_verified=True,
        invited=True,
    )

    assert lead.decision == "card"
    assert lead.status == "carded"
    assert "lane" not in lead.meta
    assert "lane_carded_at" not in lead.meta
    assert not env.notifier.messages[-1].startswith("Carril reputación")


async def test_discard_is_never_overridden(env) -> None:
    set_lane_config(env)
    data = _lane_score()
    data["discard_reason"] = "mobile apps"
    env.llm.score_data = data

    lead = await env.service.ingest_job(
        _lane_job(), source="upwork", payment_verified=True
    )

    assert lead.decision == "discard"
    assert lead.status == "discarded"
    assert "lane" not in lead.meta


async def test_until_hired_cap_keeps_the_normal_decision(env) -> None:
    set_lane_config(env, until_hired=1)
    add_lane_sent(env, "lane-hired", outcome="hired")
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(id="cap-hired"), source="upwork", payment_verified=True
    )

    assert lead.decision == "digest"
    assert "lane" not in lead.meta


async def test_per_week_cap_keeps_the_normal_decision(env) -> None:
    set_lane_config(env, per_week=1)
    add_lane_sent(env, "lane-week")
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(id="cap-week"), source="upwork", payment_verified=True
    )

    assert lead.decision == "digest"
    assert "lane" not in lead.meta


async def test_lane_connects_cap_keeps_the_normal_decision(env) -> None:
    set_lane_config(env, connects_per_month=40)
    add_lane_sent(env, "lane-connects", connects=40)
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(id="cap-connects"), source="upwork", payment_verified=True
    )

    assert lead.decision == "digest"
    assert "lane" not in lead.meta


async def test_global_connects_cap_keeps_the_normal_decision(env) -> None:
    set_lane_config(env, connects_per_month=1000)
    env.service.rubric.raw.setdefault("limits", {})["monthly_connects"] = 120
    add_lane_sent(env, "lane-global", connects=116)
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(id="cap-global"), source="upwork", payment_verified=True
    )

    assert lead.decision == "digest"
    assert "lane" not in lead.meta


async def test_until_hired_notice_is_sent_once(env) -> None:
    set_lane_config(env, until_hired=1)
    add_lane_sent(env, "lane-done", outcome="hired")

    await env.service._notify_reputation_closed()
    await env.service._notify_reputation_closed()

    notices = [m for m in env.notifier.messages if "Carril reputación cerrado" in m]
    assert len(notices) == 1
    assert env.db.get_kv("reputation_lane_closed_notified") == "1"


async def test_lane_does_not_auto_send_when_disabled(env) -> None:
    set_lane_config(env, auto_send=False)
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(), source="upwork", payment_verified=True
    )

    assert lead.status == "carded"
    assert env.mcp.count("create_proposal_preview") == 0


def test_status_text_shows_the_lane(env) -> None:
    use_upwork(env)
    set_lane_config(env)
    text = env.service.status_text()
    assert "Carril reputación: abierto" in text
    assert "Carril reputación enviadas esta semana: 0/3" in text
    assert "Carril reputación Connects este mes: 0/40" in text
    assert "Carril reputación contrataciones: 0/5" in text

    set_lane_config(env, until_hired=1)
    add_lane_sent(env, "lane-status", outcome="hired")
    closed = env.service.status_text()
    assert "Carril reputación: cerrado (ya cumplió sus contrataciones)" in closed
    assert "Carril reputación contrataciones: 1/1" in closed


def test_search_stats_counts_lane_cards_only_when_present() -> None:
    plain = render_search_stats(SearchStats(label="x", found=1, carded=2))
    assert "carril reputación" not in plain

    with_lane = render_search_stats(
        SearchStats(label="x", found=1, carded=3, lane_cards=1)
    )
    assert "1 carril reputación" in with_lane


def _write_rubric(tmp_path, reputation: str):
    path = tmp_path / "rubric.yaml"
    path.write_text(
        "filters:\n  fixed_budget_min: 50\n"
        "pricing:\n  floor_hourly: 45\n  small_job_hours_max: 20\n"
        "  small_fixed_budget_max: 500\n"
        f"reputation:\n{reputation}",
        encoding="utf-8",
    )
    return path


def test_config_errors_name_the_reputation_key(tmp_path) -> None:
    from ronin.config import Rubric

    order = _write_rubric(tmp_path, "  budget_min: 200\n  budget_max: 100\n")
    with pytest.raises(ConfigError, match="reputation.budget_min"):
        Rubric.load(order)

    wrong_type = _write_rubric(tmp_path, '  per_week: "3"\n')
    with pytest.raises(ConfigError, match="reputation.per_week"):
        Rubric.load(wrong_type)

    below_filter = _write_rubric(
        tmp_path, "  enabled: true\n  budget_min: 30\n  budget_max: 300\n"
    )
    with pytest.raises(ConfigError, match="reputation.budget_min"):
        Rubric.load(below_filter)


def test_disabled_lane_skips_the_filter_budget_cross_check(tmp_path) -> None:
    from ronin.config import Rubric

    disabled = _write_rubric(
        tmp_path, "  enabled: false\n  budget_min: 30\n  budget_max: 300\n"
    )
    assert Rubric.load(disabled).reputation["budget_min"] == 30

    enabled = _write_rubric(
        tmp_path, "  enabled: true\n  budget_min: 30\n  budget_max: 300\n"
    )
    with pytest.raises(ConfigError, match="reputation.budget_min"):
        Rubric.load(enabled)


async def test_hourly_lane_draft_pricing_matches_the_bid(env) -> None:
    set_lane_config(env, budget_min=50)
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(
            id="hourly-lane",
            job_type="hourly",
            budget="$30.00-$70.00/hr",
            proposals_tier=None,
            client_record={"jobs_with_hires": 1},
        ),
        source="upwork",
        payment_verified=True,
    )

    assert lead.decision == REPUTATION_LANE
    assert lead.charged_amount == 70
    assert env.llm.draft_jobs[-1]["pricing"]["amount"] == lead.charged_amount


async def test_fixed_lane_draft_pricing_matches_the_bid(env) -> None:
    set_lane_config(env, budget_min=50)
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(id="fixed-lane"), source="upwork", payment_verified=True
    )

    assert lead.decision == REPUTATION_LANE
    assert lead.charged_amount == 200
    assert env.llm.draft_jobs[-1]["pricing"]["amount"] == lead.charged_amount


def _lower_auto_send_floors(env) -> None:
    env.service.rubric.raw.setdefault("scoring", {}).setdefault("decisions", {})[
        "auto_send_floors"
    ] = {"client": 1, "fit": 1, "autonomy": 1}


async def test_lane_auto_send_requires_both_switches(env) -> None:
    set_lane_config(env, auto_send=False)
    _lower_auto_send_floors(env)
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = {
        "status": "preview",
        "type": "proposal",
        "preview_id": "pv-1",
        "expires_at": "2099-01-01T00:00:00Z",
        "preview": {"connects_cost": 8, "connects_balance": 90},
    }

    env.llm.score_data = _lane_score()
    lead = await env.service.ingest_job(
        _lane_job(id="gate-off"), source="upwork", payment_verified=True
    )
    assert lead.decision == REPUTATION_LANE
    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0

    set_lane_config(env, auto_send=True)
    env.llm.score_data = _lane_score()
    auto = await env.service.ingest_job(
        _lane_job(id="gate-on"), source="upwork", payment_verified=True
    )
    assert auto.decision == REPUTATION_LANE
    assert env.mcp.count("manage_proposals") == 1


async def test_lane_cap_closed_before_confirm_refuses(env) -> None:
    set_lane_config(env, per_week=1)
    env.llm.score_data = _lane_score()
    lead = await env.service.ingest_job(
        _lane_job(id="confirm-lane"), source="upwork", payment_verified=True
    )
    add_lane_sent(env, "lane-closes-confirm")
    lead = env.db.get_lead(lead.id)
    lead.status = "preview_ready"
    lead.preview_id = "pv-1"
    env.db.update_lead(lead)
    env.settings.mode = "live"

    with pytest.raises(LimitRefused) as error:
        await env.service.confirm(lead.id, None)

    assert "carril reputación cerrado" in str(error.value)
    assert env.mcp.count("manage_proposals") == 0


async def test_sunday_send_is_not_counted_on_monday(env) -> None:
    set_lane_config(env, per_week=1)
    env.settings.timezone = "Etc/GMT+3"
    env.service.clock = lambda: datetime(2026, 12, 14, 3, 30, tzinfo=UTC)
    add_lane_sent(
        env,
        "lane-sunday",
        when=datetime(2026, 12, 14, 2, 0, tzinfo=UTC),
    )
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(
            id="monday-lane",
            created_date="2026-12-14T02:30:00+00:00",
            published_date="2026-12-14T02:30:00+00:00",
        ),
        source="upwork",
        payment_verified=True,
    )

    assert lead.decision == REPUTATION_LANE


async def test_lane_card_first_line_is_the_lane_sentence(env) -> None:
    set_lane_config(env)
    env.llm.score_data = _lane_score()

    await env.service.ingest_job(
        _lane_job(id="first-line"), source="upwork", payment_verified=True
    )

    first_line = env.notifier.messages[-1].splitlines()[0]
    assert first_line == (
        "Carril reputación: trabajo chico y automatizable para sumar reseñas."
    )


async def test_lane_cards_cap_keeps_the_normal_decision(env) -> None:
    set_lane_config(env, cards_per_day=1)
    env.llm.score_data = _lane_score()
    first = await env.service.ingest_job(
        _lane_job(id="card-one"), source="upwork", payment_verified=True
    )
    assert first.decision == REPUTATION_LANE

    env.llm.score_data = _lane_score()
    second = await env.service.ingest_job(
        _lane_job(id="card-two"), source="upwork", payment_verified=True
    )

    assert second.decision in {"stored", "digest"}
    assert second.status == "digest"
    assert "lane" not in second.meta
    assert env.llm.draft_calls == 1
    assert (
        sum(
            "Carril reputación: trabajo chico" in message
            for message in env.notifier.messages
        )
        == 1
    )


async def test_lane_cards_cap_resets_the_next_day(env) -> None:
    set_lane_config(env, cards_per_day=1)
    env.settings.timezone = "UTC"
    env.service.clock = lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    old = Lead(
        id=None,
        source="upwork",
        job_id="old-lane-card",
        status="carded",
        decision=REPUTATION_LANE,
        meta={"lane": REPUTATION_LANE},
        created_at=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
    )
    env.db.add_lead(old)
    env.llm.score_data = _lane_score()

    lead = await env.service.ingest_job(
        _lane_job(
            id="new-day-lane",
            created_date="2026-12-15T11:00:00+00:00",
            published_date="2026-12-15T11:00:00+00:00",
        ),
        source="upwork",
        payment_verified=True,
    )

    assert lead.decision == REPUTATION_LANE


async def test_lane_cards_cap_counts_by_carding_time_not_creation(env) -> None:
    set_lane_config(env, cards_per_day=1)
    backlog = Lead(
        id=None,
        source="upwork",
        job_id="backlog-lane",
        status="new",
        created_at=datetime.now(UTC) - timedelta(hours=26),
    )
    env.db.add_lead(backlog)
    env.llm.score_data = _lane_score()

    first = await env.service.ingest_job(
        _lane_job(id="backlog-lane"), source="upwork", payment_verified=True
    )
    assert first.decision == REPUTATION_LANE

    env.llm.score_data = _lane_score()
    second = await env.service.ingest_job(
        _lane_job(id="fresh-after-backlog"), source="upwork", payment_verified=True
    )

    assert second.decision in {"stored", "digest"}
    assert "lane" not in second.meta
    assert env.llm.draft_calls == 1
    assert (
        sum(
            "Carril reputación: trabajo chico" in message
            for message in env.notifier.messages
        )
        == 1
    )


async def test_lane_daily_cap_holds_during_send_outage(env) -> None:
    set_lane_config(env, cards_per_day=3)
    env.service.notifier = _FailingNotifier()

    leads = []
    for index in range(5):
        env.llm.score_data = _lane_score()
        leads.append(
            await env.service.ingest_job(
                _lane_job(id=f"lane-outage-{index}"),
                source="upwork",
                payment_verified=True,
            )
        )

    assert sum(lead.status == "carded" for lead in leads) == 3
    assert (
        sum(lead.meta.get("lane_carded_at") is not None for lead in env.db.list_leads())
        == 3
    )


async def test_failed_lane_draft_does_not_use_a_daily_slot(env) -> None:
    set_lane_config(env, cards_per_day=1)
    env.llm.score_data = _lane_score()
    env.llm.draft_error = LlmError("sin borrador")

    failed = await env.service.ingest_job(
        _lane_job(id="lane-draft-fails"), source="upwork", payment_verified=True
    )
    assert failed.status == "error"
    assert "lane_carded_at" not in failed.meta
    assert (
        sum(
            "Carril reputación: trabajo chico" in message
            for message in env.notifier.messages
        )
        == 0
    )

    env.llm.draft_error = None
    env.llm.score_data = _lane_score()
    retry = await env.service.ingest_job(
        _lane_job(id="lane-draft-retry"), source="upwork", payment_verified=True
    )

    assert retry.decision == REPUTATION_LANE
    assert retry.status == "carded"


async def test_prepare_refuses_when_the_lane_is_closed(env) -> None:
    set_lane_config(env, per_week=1)
    env.llm.score_data = _lane_score()
    lead = await env.service.ingest_job(
        _lane_job(id="prepare-lane"), source="upwork", payment_verified=True
    )
    assert lead.decision == REPUTATION_LANE
    add_lane_sent(env, "lane-closes-prepare")

    with pytest.raises(LimitRefused) as error:
        await env.service.prepare(lead.id, None)

    assert "carril reputación cerrado" in str(error.value)


async def test_prepare_lane_cap_runs_before_the_upwork_checks(env) -> None:
    set_lane_config(env, per_week=1)
    env.llm.score_data = _lane_score()
    lead = await env.service.ingest_job(
        _lane_job(id="prepare-no-reads"), source="upwork", payment_verified=True
    )
    assert lead.decision == REPUTATION_LANE
    add_lane_sent(env, "lane-closes-before-reads")
    calls_before = len(env.mcp.calls)

    with pytest.raises(LimitRefused) as error:
        await env.service.prepare(lead.id, None)

    assert "carril reputación cerrado" in str(error.value)
    assert len(env.mcp.calls) == calls_before


def test_status_text_is_unchanged_when_the_lane_is_off(env) -> None:
    use_upwork(env)
    env.service.rubric.raw.pop("reputation", None)
    absent = env.service.status_text()
    env.service.rubric.raw["reputation"] = lane_config(enabled=False)
    disabled = env.service.status_text()

    expected = "\n".join(
        [
            "Modo: dry_run",
            "Enviadas hoy: 0",
            "Email: no configurado",
            "Enviadas hoy por fuente: ninguna",
            "Connects este mes: 0",
            "Pausado: no",
        ]
    )
    assert absent == expected
    assert disabled == absent
