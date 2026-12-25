from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

from ronin.config import ConfigError, Rubric
from ronin.jobs import (
    has_unknown_openings,
    is_job_filled,
    merge_job,
    parse_get,
    parse_search,
)
from ronin.models import Lead
from ronin.portals.upwork.client import UpworkError
from ronin.portals.upwork.oauth import McpToolError
from ronin.rubric import REPUTATION_LANE, _client_criterion
from ronin.service import ServiceError
from tests.conftest import (
    draft_payload,
    job_detail,
    job_raw,
    nested_task_group,
    score_payload,
)
from tests.test_reputation import _lane_job, _lane_score, set_lane_config
from tests.test_service import _arm_send, _ingest

_PERMISSION_CLOSED = {
    "error_code": "PERMISSION",
    "reason": (
        "This job can't be opened right now. It may be private or invite-only, "
        "or jobs are being opened too quickly. Slow down and try again later, "
        "and don't retry the same job repeatedly."
    ),
}


def detail_with_activity(*, hired: int | None, openings: int | None) -> dict:
    detail = job_detail()
    posting = detail["data"]["marketplaceJobPosting"]
    if hired is None:
        posting.pop("activityStat", None)
    else:
        posting["activityStat"] = {"jobActivity": {"totalHired": hired}}
    if openings is None:
        posting["contractTerms"].pop("personsToHire", None)
    else:
        posting["contractTerms"]["personsToHire"] = openings
    return detail


def raw_with_activity(*, hired: int | None, openings: int | None) -> dict:
    raw = job_raw()
    if hired is None:
        raw.pop("job_activity", None)
        raw["data"]["marketplaceJobPosting"].pop("activityStat", None)
    else:
        raw["job_activity"] = {"total_hired": hired}
        raw["data"]["marketplaceJobPosting"]["activityStat"] = {
            "jobActivity": {"totalHired": hired}
        }
    if openings is None:
        raw.pop("freelancers_to_hire", None)
        raw["data"]["marketplaceJobPosting"]["contractTerms"].pop("personsToHire", None)
    else:
        raw["freelancers_to_hire"] = openings
        raw["data"]["marketplaceJobPosting"]["contractTerms"]["personsToHire"] = (
            openings
        )
    return raw


def _rubric_path(tmp_path: Path, mutate=None) -> Path:
    source = Path(__file__).resolve().parents[1] / "config" / "rubric.yaml"
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    if mutate is not None:
        mutate(data)
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def record(**overrides) -> dict:
    data = {
        "contracts_total": 12,
        "feedback_count": 10,
        "feedback_score": 4.9,
        "hire_rate_percent": 80,
        "hours_total": 1000,
        "jobs_with_hires": 12,
        "spend_total": 11800.0,
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# Gate 3: anuncios llenos
# ---------------------------------------------------------------------------


def test_parse_search_maps_job_activity_and_openings() -> None:
    search = parse_search(
        {
            "id": "1",
            "job_activity": {"total_hired": 1},
            "freelancers_to_hire": 2,
        }
    )
    assert search["total_hired"] == 1
    assert search["persons_to_hire"] == 2


def test_parse_get_maps_job_activity_and_openings() -> None:
    detail = detail_with_activity(hired=1, openings=2)
    mapped = parse_get(detail)
    assert mapped["total_hired"] == 1
    assert mapped["persons_to_hire"] == 2


@pytest.mark.parametrize("value", [0, -1, "0", None])
def test_parse_search_treats_non_positive_openings_as_unknown(value) -> None:
    search = parse_search({"id": "1", "freelancers_to_hire": value})
    assert search["persons_to_hire"] is None


def test_parse_get_treats_non_positive_openings_as_unknown() -> None:
    mapped = parse_get(detail_with_activity(hired=1, openings=0))
    assert "persons_to_hire" not in mapped


def test_zero_get_openings_do_not_override_a_positive_search_value() -> None:
    job = merge_job(
        parse_search({"id": "1", "freelancers_to_hire": 3}),
        parse_get(detail_with_activity(hired=1, openings=0)),
    )
    assert job["persons_to_hire"] == 3
    assert is_job_filled(job["total_hired"], job["persons_to_hire"]) is False


async def test_re_read_zero_openings_do_not_override_a_positive_value(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = detail_with_activity(hired=1, openings=0)

    lead = await env.service.ingest_job(
        raw_with_activity(hired=1, openings=3), source="upwork"
    )

    assert lead.status == "sent"
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.meta["job"]["persons_to_hire"] == 3
    assert stored.meta["job"]["total_hired"] == 1
    assert env.mcp.count("confirm_preview") == 1


def test_merge_prefers_the_detail_activity() -> None:
    job = merge_job(
        {"id": "1", "total_hired": 0, "persons_to_hire": 2},
        {"total_hired": 2, "persons_to_hire": 2},
    )
    assert job["total_hired"] == 2
    assert is_job_filled(job["total_hired"], job["persons_to_hire"]) is True


@pytest.mark.parametrize(
    ("hired", "openings", "filled"),
    [
        (0, 1, False),
        (1, 1, True),
        (1, 2, False),
        (2, 2, True),
        (1, 0, False),
        (1, None, False),
        (None, 1, False),
        ("x", 1, False),
        (0, None, False),
    ],
)
def test_job_filled_boundaries(hired, openings, filled) -> None:
    assert is_job_filled(hired, openings) is filled


@pytest.mark.parametrize(
    ("hired", "openings", "unknown"),
    [
        (1, None, True),
        (1, 0, True),
        (2, 0, True),
        (0, None, False),
        (None, None, False),
        (1, 2, False),
        (1, 1, False),
    ],
)
def test_hired_with_unknown_openings(hired, openings, unknown) -> None:
    assert has_unknown_openings(hired, openings) is unknown


async def test_filled_posting_is_discarded_at_intake(env) -> None:
    lead = await env.service.ingest_job(
        raw_with_activity(hired=1, openings=1), source="upwork"
    )

    assert lead.status == "discarded"
    assert "ya contrató" in (lead.discard_reason or "")
    assert env.llm.score_calls == 0


async def test_invited_filled_posting_skips_the_hard_filter(env) -> None:
    lead = await env.service.ingest_job(
        raw_with_activity(hired=1, openings=1), source="upwork", invited=True
    )

    assert lead.status != "discarded"
    assert lead.meta.get("invited") is True


async def test_filled_between_intake_and_auto_send_holds(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = detail_with_activity(hired=1, openings=1)

    lead = await _ingest(env)

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.meta["job"]["total_hired"] == 1
    assert "ya contrató" in env.notifier.messages[-1]


async def test_hired_with_unknown_openings_is_carded_and_held(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)

    lead = await env.service.ingest_job(
        raw_with_activity(hired=1, openings=None), source="upwork"
    )

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0
    assert "no sé si quedan cupos" in env.notifier.messages[-1]

    await env.service.prepare(lead.id, None)
    sent = await env.service.confirm(lead.id, None)

    assert sent.status == "sent"
    assert env.mcp.count("confirm_preview") == 1


async def test_fresh_read_failure_does_not_block_the_auto_send(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = UpworkError("temporary failure")

    lead = await _ingest(env)

    assert lead.status == "sent"
    assert env.mcp.count("confirm_preview") == 1


async def test_fresh_read_failure_is_logged_without_posting_text(env, caplog) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = UpworkError("temporary failure")

    with caplog.at_level(logging.WARNING):
        lead = await _ingest(env)

    assert lead.status == "sent"
    lines = [record.getMessage() for record in caplog.records]
    logged = next(line for line in lines if "no pude releer el job" in line)
    assert f"lead={lead.id}" in logged
    assert f"job={lead.job_id}" in logged
    assert "UpworkError" in logged
    assert "async API" not in "\n".join(lines)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("can_apply", False, "cerrado o privado por el cliente"),
        ("applied", True, "ya existe una propuesta para este job"),
    ],
)
async def test_fresh_read_discards_before_creating_a_preview(
    env, field, value, reason
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    fresh = job_detail()
    fresh[field] = value
    env.mcp.responses[("find_jobs", "get")] = fresh

    lead = await _ingest(env)

    assert lead.status == "discarded"
    assert lead.discard_reason == reason
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


async def test_fresh_read_missing_applied_and_can_apply_still_sends(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    fresh = job_detail()
    fresh.pop("applied")
    fresh.pop("can_apply")
    env.mcp.responses[("find_jobs", "get")] = fresh

    lead = await _ingest(env)

    assert lead.status == "sent"
    assert env.mcp.count("confirm_preview") == 1


@pytest.mark.parametrize("payload", [{}, {"error": "x"}, {"data": None}])
async def test_fresh_read_without_job_data_is_a_failed_read(
    env, payload, caplog
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = payload

    with caplog.at_level(logging.WARNING):
        lead = await _ingest(env)

    assert lead.status == "sent"
    assert any(
        "no pude releer el job" in record.getMessage() for record in caplog.records
    )


async def test_fresh_flat_job_payload_still_counts_as_a_read(env, caplog) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = {"id": "1234567890"}

    with caplog.at_level(logging.WARNING):
        lead = await _ingest(env)

    assert lead.status == "sent"
    assert not any(
        "no pude releer el job" in record.getMessage() for record in caplog.records
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "NaN", "inf", "-inf"])
async def test_non_finite_total_hired_at_intake_is_unknown(env, bad) -> None:
    raw = raw_with_activity(hired=1, openings=1)
    raw["job_activity"] = {"total_hired": bad}
    raw["data"]["marketplaceJobPosting"]["activityStat"] = {
        "jobActivity": {"totalHired": bad}
    }

    lead = await env.service.ingest_job(raw, source="upwork")

    assert lead.status != "discarded"
    assert lead.score is not None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "NaN", "inf", "-inf"])
async def test_non_finite_total_hired_in_the_fresh_read_is_ignored(env, bad) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    fresh = job_detail()
    fresh["data"]["marketplaceJobPosting"]["activityStat"] = {
        "jobActivity": {"totalHired": bad}
    }
    env.mcp.responses[("find_jobs", "get")] = fresh

    lead = await _ingest(env)

    assert lead.status == "sent"
    assert env.mcp.count("confirm_preview") == 1


@pytest.mark.parametrize("payload", [[1, 2], "not a job"])
async def test_unusable_fresh_payload_is_a_failed_read(env, payload, caplog) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = payload

    with caplog.at_level(logging.WARNING):
        lead = await _ingest(env)

    assert lead.status == "sent"
    assert any(
        "no pude releer el job" in record.getMessage() for record in caplog.records
    )


async def test_odd_fresh_nesting_does_not_crash_the_send(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = {
        "data": {"marketplaceJobPosting": {"activityStat": "weird"}}
    }

    lead = await _ingest(env)

    assert lead.status == "sent"
    assert env.mcp.count("confirm_preview") == 1


async def test_fresh_read_closed_discards_before_preview(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = nested_task_group(
        McpToolError(_PERMISSION_CLOSED)
    )

    lead = await _ingest(env)

    assert lead.status == "discarded"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


# ---------------------------------------------------------------------------
# Gate 1: anuncios con muchas propuestas
# ---------------------------------------------------------------------------


async def test_crowded_tier_holds_the_auto_send(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)

    lead = await _ingest(env, proposals_tier="20 to 50")

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert lead.meta["job"]["proposals_tier"] == "20 to 50"
    assert "propuestas" in env.notifier.messages[-1]


async def test_tier_below_the_gate_still_sends(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)

    lead = await _ingest(env, proposals_tier="15 to 20")

    assert lead.status == "sent"
    assert env.mcp.count("confirm_preview") == 1


async def test_fresh_tier_can_hold_the_auto_send(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    fresh = job_detail()
    fresh["proposals_tier"] = "20 to 50"
    env.mcp.responses[("find_jobs", "get")] = fresh

    lead = await _ingest(env, proposals_tier="5 to 10")

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0
    assert lead.meta["job"]["proposals_tier"] == "20 to 50"
    assert "propuestas" in env.notifier.messages[-1]


async def test_fresh_read_without_a_tier_keeps_the_stored_one(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.mcp.responses[("find_jobs", "get")] = job_detail()

    lead = await _ingest(env, proposals_tier="5 to 10")

    assert lead.status == "sent"
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.meta["job"]["proposals_tier"] == "5 to 10"
    assert env.mcp.count("confirm_preview") == 1


async def test_missing_threshold_defaults_to_twenty(env) -> None:
    env.service.rubric.raw["filters"].pop("auto_send_proposals_below", None)
    crowded = Lead(
        id=None,
        source="upwork",
        job_id="crowded",
        meta={"job": {"proposals_tier": "20 to 50"}},
    )
    roomy = Lead(
        id=None,
        source="upwork",
        job_id="roomy",
        meta={"job": {"proposals_tier": "15 to 20"}},
    )
    assert env.service._crowded_hold(crowded) is True
    assert env.service._crowded_hold(roomy) is False


async def test_crowded_tier_holds_the_reputation_lane(env) -> None:
    set_lane_config(env, auto_send=True, proposals_max=50)
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.service.rubric.raw["scoring"]["decisions"]["auto_send_floors"] = {
        "client": 0,
        "fit": 0,
        "autonomy": 0,
    }
    env.llm.score_data = _lane_score()
    _arm_send(env)

    lead = await env.service.ingest_job(
        _lane_job(id="crowded-lane", proposals_tier="20 to 50"),
        source="upwork",
        payment_verified=True,
    )

    assert lead.decision == REPUTATION_LANE
    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert "propuestas" in env.notifier.messages[-1]

    control = await env.service.ingest_job(
        _lane_job(id="control-lane", proposals_tier="5 to 10"),
        source="upwork",
        payment_verified=True,
    )

    assert control.decision == REPUTATION_LANE
    assert control.status == "sent"
    assert env.mcp.count("confirm_preview") == 1


# ---------------------------------------------------------------------------
# Gate 2: clientes que pagan poco
# ---------------------------------------------------------------------------


def points(rubric, record_data, language="es"):
    return _client_criterion({"client_record": record_data}, rubric, True, language)


@pytest.mark.parametrize(
    ("spend", "hours", "expected"),
    [
        (1499.0, 100, 8),
        (1500.0, 100, 18),
        (2499.0, 100, 18),
        (2500.0, 100, 30),
    ],
)
def test_low_rate_caps_at_each_cut(env, spend, hours, expected) -> None:
    value, reason = points(
        env.service.rubric, record(spend_total=spend, hours_total=hours)
    )
    assert value == expected
    if expected < 30:
        assert "promedio" in reason


def test_low_rate_never_raises_points(env) -> None:
    value, _ = points(
        env.service.rubric,
        record(
            spend_total=11800,
            hours_total=1000,
            hire_rate_percent=0,
            contracts_total=1,
            jobs_with_hires=1,
            feedback_score=0,
            feedback_count=10,
        ),
    )
    assert value == 2


def test_low_rate_needs_min_hours(env) -> None:
    below, _ = points(env.service.rubric, record(spend_total=100, hours_total=99))
    exact, reason = points(env.service.rubric, record(spend_total=100, hours_total=100))
    assert below == 30
    assert exact == 8
    assert "USD/h" in reason


def test_low_rate_parses_the_money_string(env) -> None:
    value, reason = points(
        env.service.rubric,
        record(spend_total="$33,385.88", hours_total=3000),
    )
    assert value == 8
    assert "11.1" in reason


@pytest.mark.parametrize(
    "client_record",
    [
        record(spend_total=None),
        record(hours_total=None),
        record(hours_total=0),
        record(spend_total="garbage"),
        record(spend_total=float("nan")),
        record(spend_total=float("inf")),
        record(hours_total="nope"),
    ],
)
def test_low_rate_missing_data_has_no_penalty(env, client_record) -> None:
    value, reason = points(env.service.rubric, client_record)
    assert value == 30
    assert "promedio" not in reason


def test_low_rate_english_reason(env) -> None:
    _, reason = points(
        env.service.rubric,
        record(spend_total=11800, hours_total=1000),
        language="en",
    )
    assert "pays" in reason
    assert "11.8" in reason


def test_bad_feedback_cap_still_wins_when_it_is_lower(env) -> None:
    value, reason = points(
        env.service.rubric,
        record(spend_total=11800, hours_total=1000, feedback_score=3.5),
    )
    assert value == 4
    assert "feedback bajo" in reason


def test_low_rate_cap_wins_when_it_is_lower(env) -> None:
    env.service.rubric.raw["scoring"]["client"]["bad"]["cap"] = 18
    value, reason = points(
        env.service.rubric,
        record(spend_total=11800, hours_total=1000, feedback_score=3.5),
    )
    assert value == 8
    assert "11.8" in reason


def test_low_rate_block_absent_has_no_penalty(env) -> None:
    env.service.rubric.raw["scoring"]["client"].pop("low_rate", None)
    value, reason = points(
        env.service.rubric,
        record(spend_total=11800, hours_total=1000),
    )
    assert value == 30
    assert "promedio" not in reason


def test_old_rubric_without_new_blocks_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "old_rubric.yaml"
    path.write_text(
        "filters:\n"
        "  proposals_max: 30\n"
        "pricing:\n"
        "  floor_hourly: 45\n"
        "  small_job_hours_max: 20\n"
        "  small_fixed_budget_max: 500\n",
        encoding="utf-8",
    )

    rubric = Rubric.load(path)

    assert rubric.filters.get("auto_send_proposals_below") is None
    assert "scoring" not in rubric.raw


def test_old_rubric_without_low_rate_inherits_the_default_cuts(
    tmp_path: Path,
) -> None:
    def mutate(data):
        del data["scoring"]["client"]["low_rate"]

    rubric = Rubric.load(_rubric_path(tmp_path, mutate))

    assert rubric.raw["scoring"]["client"]["low_rate"]["caps"] == [
        {"below": 15, "cap": 8},
        {"below": 25, "cap": 18},
    ]
    value, reason = points(rubric, record(spend_total=11800, hours_total=1000))
    assert value == 8
    assert "11.8" in reason


def test_explicit_empty_caps_disable_low_rate_after_backfill(
    tmp_path: Path,
) -> None:
    def mutate(data):
        data["scoring"]["client"]["low_rate"]["caps"] = []

    rubric = Rubric.load(_rubric_path(tmp_path, mutate))

    assert rubric.raw["scoring"]["client"]["low_rate"]["caps"] == []
    value, reason = points(rubric, record(spend_total=11800, hours_total=1000))
    assert value == 30
    assert "promedio" not in reason


@pytest.mark.parametrize("value", [True, -1, "20", 20.5, None])
def test_auto_send_proposals_below_validation(tmp_path: Path, value) -> None:
    def mutate(data):
        data["filters"]["auto_send_proposals_below"] = value

    with pytest.raises(ConfigError, match="auto_send_proposals_below"):
        Rubric.load(_rubric_path(tmp_path, mutate))


def test_auto_send_proposals_below_accepts_zero(tmp_path: Path) -> None:
    def mutate(data):
        data["filters"]["auto_send_proposals_below"] = 0

    rubric = Rubric.load(_rubric_path(tmp_path, mutate))

    assert rubric.filters["auto_send_proposals_below"] == 0


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (
            lambda d: d["scoring"]["client"].__setitem__("low_rate", "x"),
            "low_rate debe ser un objeto",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__("min_hours", -1),
            "min_hours",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__("min_hours", True),
            "min_hours",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__(
                "min_hours", "100"
            ),
            "min_hours",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__("caps", "x"),
            "caps debe ser una lista",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__("caps", ["x"]),
            r"caps\[0\] debe ser un objeto",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__(
                "caps", [{"below": "15", "cap": 8}]
            ),
            r"caps\[0\]\.below",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__(
                "caps", [{"below": 15, "cap": "8"}]
            ),
            r"caps\[0\]\.cap",
        ),
        (
            lambda d: d["scoring"]["client"]["low_rate"].__setitem__(
                "caps", [{"below": True, "cap": 8}]
            ),
            r"caps\[0\]\.below",
        ),
    ],
)
def test_low_rate_validation(tmp_path: Path, mutate, match) -> None:
    with pytest.raises(ConfigError, match=match):
        Rubric.load(_rubric_path(tmp_path, mutate))


# ---------------------------------------------------------------------------
# Gate 4: experiencia central ausente
# ---------------------------------------------------------------------------


def _core(missing: bool, *, skill=None, quote=None) -> dict:
    return {"missing": missing, "skill": skill, "quote": quote}


async def test_missing_core_experience_holds_the_auto_send(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.llm.draft_data = draft_payload(
        core_experience=_core(
            True,
            skill="Kubernetes",
            quote="Build a small async API with FastAPI.",
        )
    )

    lead = await _ingest(env)

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.meta["core_experience"]["missing"] is True
    assert stored.meta["core_experience"]["skill"] == "Kubernetes"
    assert "Build a small async API with FastAPI." in env.notifier.messages[-1]


async def test_core_experience_false_does_not_hold(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)

    lead = await _ingest(env)

    assert lead.status == "sent"
    assert "core_experience" not in lead.meta


async def test_malformed_core_experience_holds_unchecked(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.llm.draft_data = draft_payload(core_experience={"missing": "maybe"})

    lead = await _ingest(env)

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0
    assert lead.meta["core_experience"]["unchecked"] is True
    assert "No pude comprobar" in env.notifier.messages[-1]


async def test_absent_core_experience_holds_unchecked(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    data = draft_payload()
    data.pop("core_experience")
    env.llm.draft_data = data

    lead = await _ingest(env)

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0
    assert lead.meta["core_experience"]["unchecked"] is True


async def test_core_experience_quote_must_appear_in_the_posting(env) -> None:
    env.llm.draft_data = draft_payload(
        core_experience=_core(True, skill="Kubernetes", quote="Not in the posting")
    )

    lead = await _ingest(env)

    assert lead.meta["core_experience"]["missing"] is True
    assert "quote" not in lead.meta["core_experience"]
    assert "Not in the posting" not in env.notifier.messages[-1]


async def test_core_experience_holds_with_a_fallback_provider(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.llm.last_fallback_provider = "fallback-provider"
    env.llm.draft_data = draft_payload(
        core_experience=_core(True, skill="Kubernetes", quote=None)
    )

    lead = await _ingest(env)

    assert lead.status == "carded"
    assert env.mcp.count("manage_proposals") == 0


async def test_a_new_draft_clears_a_previous_core_experience(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="1",
        meta={"core_experience": {"missing": True, "skill": "Kubernetes"}},
    )
    env.service._resolve_draft_core_experience(
        lead,
        {"description": "Build an API with Python."},
        {"core_experience": _core(False)},
    )
    assert "core_experience" not in lead.meta


async def test_failed_retry_restores_core_experience(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="1",
        meta={"core_experience": {"missing": True, "skill": "Kubernetes"}},
    )
    env.db.add_lead(lead)
    env.llm.draft_data = draft_payload(cover_letter="word " * 200)
    job = job_raw()
    scored = {"breakdown": score_payload()["criteria"], "estimated_hours": 10}

    result = await env.service._draft_with_retry(job, scored, lead)

    assert result is None
    assert lead.meta["core_experience"] == {
        "missing": True,
        "skill": "Kubernetes",
    }


async def test_lead_without_the_key_is_not_held(env) -> None:
    lead = Lead(id=None, source="upwork", job_id="1", meta={"job": {}})
    assert env.service._core_experience_holds(lead) is False


async def test_manual_send_still_works_on_a_held_lead(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    env.llm.draft_data = draft_payload(
        core_experience=_core(True, skill="Kubernetes", quote=None)
    )

    lead = await _ingest(env)
    assert lead.status == "carded"
    assert env.mcp.count("find_jobs") == 0

    await env.service.prepare(lead.id, None)
    sent = await env.service.confirm(lead.id, None)

    assert sent.status == "sent"
    assert env.mcp.count("find_jobs") == 0
    assert env.mcp.count("confirm_preview") == 1


async def test_manual_edit_does_not_clear_the_new_holds(env) -> None:
    env.llm.draft_data = draft_payload(
        core_experience=_core(True, skill="Kubernetes", quote=None)
    )
    lead = await _ingest(env, proposals_tier="20 to 50")
    assert lead.meta["core_experience"]["missing"] is True

    edited = await env.service.apply_edit(lead.id, "Una carta reescrita a mano.")

    stored = env.db.get_lead(edited.id)
    assert stored is not None
    assert stored.meta["core_experience"]["missing"] is True
    assert env.service._auto_send_hold(stored) == "crowded"


async def test_prepare_refuses_a_held_lead_only_automatically(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="1",
        status="carded",
        meta={"core_experience": {"missing": True, "skill": "Kubernetes"}},
    )
    env.db.add_lead(lead)

    with pytest.raises(ServiceError):
        await env.service._prepare(lead.id, None, None, True, True)
