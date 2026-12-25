from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ronin.config import Rubric, load_search_defaults, load_searches
from ronin.jobs import (
    merge_job,
    parse_get,
    parse_search,
    proposal_lower_bound,
)
from ronin.owner import Owner
from ronin.prompting import render
from ronin.rubric import (
    DraftContactError,
    RubricError,
    Site,
    hard_filters,
    normalize_job,
    parse_score,
    validate_draft,
)
from ronin.rules import drafts
from ronin.rules.contact_text import contact_in_english
from tests.conftest import REPO, draft_payload, job_detail, job_raw, score_payload
from tests.ui_catalog import template


@pytest.fixture
def rubric() -> Rubric:
    return Rubric.load(REPO / "config" / "rubric.yaml")


def perfect_job(**overrides) -> dict:
    job = {
        "job_type": "hourly",
        "hourly_min": 60,
        "hourly_max": 60,
        "client_record": {
            "hire_rate_percent": 80,
            "feedback_score": 4.9,
            "feedback_count": 10,
            "contracts_total": 12,
            "jobs_with_hires": 12,
        },
        "proposals_tier": "Less than 5",
        "connects_cost": 4,
        "published_at": datetime.now(UTC),
    }
    job.update(overrides)
    return job


def test_hard_filters_pass(rubric: Rubric) -> None:
    job = normalize_job(job_raw())
    assert hard_filters(job, rubric) == []


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"applied": True}, "propuesta"),
        ({"can_apply": False}, "no permite postular"),
        (
            {"job_type": "hourly", "budget": "$18.00-$22.00/hr"},
            "tarifa",
        ),
        ({"budget": "$40.00"}, "presupuesto"),
        ({"proposals_tier": "50+"}, "propuestas"),
        (
            {"created_date": (datetime.now(UTC) - timedelta(hours=72)).isoformat()},
            "publicado",
        ),
        ({"connects_cost": 21}, "Connects"),
    ],
)
def test_hard_filters_reject(rubric: Rubric, overrides: dict, needle: str) -> None:
    job = normalize_job(job_raw(**overrides))
    reasons = hard_filters(job, rubric)
    assert any(needle in reason for reason in reasons), reasons


def test_small_hourly_and_fixed_jobs_pass_filters(rubric: Rubric) -> None:
    hourly = normalize_job(job_raw(job_type="hourly", budget="$30.00/hr"))
    fixed = normalize_job(job_raw(budget="$60.00"))
    assert hard_filters(hourly, rubric) == []
    assert hard_filters(fixed, rubric) == []


def test_jobs_below_the_floors_are_filtered(rubric: Rubric) -> None:
    hourly = normalize_job(job_raw(job_type="hourly", budget="$22.00/hr"))
    fixed = normalize_job(job_raw(budget="$40.00"))
    assert any("tarifa" in reason for reason in hard_filters(hourly, rubric))
    assert any("presupuesto" in reason for reason in hard_filters(fixed, rubric))


def test_twenty_connects_passes_and_twenty_one_is_filtered(rubric: Rubric) -> None:
    allowed = normalize_job(job_raw(connects_cost=20))
    over = normalize_job(job_raw(connects_cost=21))
    assert hard_filters(allowed, rubric) == []
    assert any("Connects" in reason for reason in hard_filters(over, rubric))


def test_proposals_tier_at_least_30_is_filtered(rubric: Rubric) -> None:
    job = normalize_job(job_raw(proposals_tier=">= 30"))
    assert any("propuestas" in reason for reason in hard_filters(job, rubric))


def test_score_60_is_card_and_59_is_digest(rubric: Rubric) -> None:
    card = parse_score(
        score_payload(autonomy=10, fit=0, rate=10, client=0, competition=0),
        rubric,
        perfect_job(),
    )
    digest = parse_score(
        score_payload(autonomy=9, fit=0, rate=10, client=0, competition=0),
        rubric,
        perfect_job(),
    )
    assert card["score"] == 60
    assert card["decision"] == "card"
    assert digest["score"] == 59
    assert digest["decision"] == "digest"


def test_code_rate_and_client_ignore_llm_points(rubric: Rubric) -> None:
    result = parse_score(
        score_payload(autonomy=0, fit=0, rate=20, client=0, competition=0),
        rubric,
        perfect_job(),
    )
    assert result["breakdown"]["rate"]["points"] == 10
    assert result["breakdown"]["rate"]["max"] == 10
    assert result["breakdown"]["client"]["points"] == 30
    assert result["breakdown"]["client"]["max"] == 30


def test_score_prompt_reads_reasons_and_maxima_from_the_rubric(rubric: Rubric) -> None:
    prompt = render("score.md", {}, owner=Owner(), rubric=rubric.raw)
    for reason in rubric.raw["scoring"]["discard_reasons"]:
        assert f'"{reason}"' in prompt
    assert "tarifa efectiva menor a 45 USD/h con más de ~20 h de trabajo" in prompt
    assert '"autonomy": {"points": 0-30' in prompt
    assert '"fit": {"points": 0-20' in prompt


def test_score_prompt_no_longer_asks_for_code_criteria() -> None:
    prompt = " ".join(
        (REPO / "ronin" / "prompts" / "score.md").read_text(encoding="utf-8").split()
    )
    assert '"rate"' not in prompt
    assert '"client"' not in prompt
    assert '"competition"' not in prompt
    assert "hire_rate_percent" not in prompt


def test_example_searches_use_round_floors() -> None:
    path = REPO / "examples" / "searches" / "software.yaml"
    defaults = load_search_defaults(path)
    searches = load_searches(path)
    assert defaults["proposals_max"] == 30
    assert {item["rate_min"] for item in searches if "rate_min" in item} == {50}
    lane = [item for item in searches if item.get("lane") == "reputation"]
    assert [(item["budget_min"], item["budget_max"]) for item in lane] == [(100, 300)]
    budgets = {
        item["budget_min"]
        for item in searches
        if "budget_min" in item and item not in lane
    }
    assert budgets == {1000}


def test_default_searches_stay_within_the_call_budget() -> None:
    searches = load_searches(REPO / "examples" / "searches" / "software.yaml")
    calls = sum(item.get("pages", 1) for item in searches)

    assert calls == 11
    assert calls * 32 < 750
    best_match = next(item for item in searches if item["name"] == "best-match")
    assert "days_posted" not in best_match
    recent = next(item for item in searches if item["name"] == "recent-feed")
    assert recent["action"] == "smart_search"
    assert recent["mode"] == "most_recent"
    assert recent["days_posted"] == 3
    assert recent.get("pages", 1) == 1


def test_missing_data_is_never_a_hard_discard(rubric: Rubric) -> None:
    job = merge_job(parse_search({"id": "1", "title": "x", "job_type": "fixed"}), {})
    assert job["fixed_amount"] is None
    assert job["published_at"] is None
    assert job["connects_cost"] is None
    assert hard_filters(job, rubric) == []


def test_search_maps_real_shape() -> None:
    job = parse_search(job_raw())
    assert job["job_id"] == "1234567890"
    assert job["fixed_amount"] == 500
    assert job["published_at"] is not None
    assert job["client_country"] == "Freedonia"
    assert job["skills"] == ["Python", "FastAPI"]


def test_get_maps_client_record_and_screening() -> None:
    job = parse_get(job_detail())
    assert job["applied"] is False
    assert job["can_apply"] is True
    assert job["connects_cost"] == 8
    assert job["client_record"]["hire_rate_percent"] == 80
    assert job["screening_questions"] == ["¿Qué horario tienes?"]
    assert job["client_country"] == "Freedonia"
    assert job["fixed_amount"] == 500


def test_get_overrides_search_only_when_present_and_not_null() -> None:
    search = parse_search(
        {
            "id": "7",
            "title": "Old title",
            "url": "https://old",
            "budget": "$200.00",
            "job_type": "fixed",
        }
    )
    detail = parse_get(
        {
            "applied": False,
            "data": {
                "marketplaceJobPosting": {
                    "id": "7",
                    "url": "https://new",
                    "content": {"title": "New title", "description": "New body"},
                    "contractTerms": {
                        "contractType": "FIXED",
                        "fixedPriceContractTerms": {"amount": {"rawValue": "900.00"}},
                    },
                }
            },
        }
    )
    job = merge_job(search, detail)
    assert job["title"] == "New title"
    assert job["url"] == "https://new"
    assert job["fixed_amount"] == 900
    assert job["description"] == "New body"


def test_get_missing_fields_keep_search_values() -> None:
    search = parse_search(job_raw(title="Keep me"))
    job = merge_job(search, parse_get({"data": {"marketplaceJobPosting": {}}}))
    assert job["title"] == "Keep me"
    assert job["fixed_amount"] == 500


@pytest.mark.parametrize(
    ("tier", "lower"),
    [
        ("Less than 5", 0),
        ("Fewer than 5", 0),
        ("5 to 10", 5),
        ("20 to 50", 20),
        ("50+", 50),
        (None, None),
    ],
)
def test_proposal_lower_bound(tier, lower) -> None:
    assert proposal_lower_bound(tier) == lower


def test_normalize_hourly_rate_and_client_record() -> None:
    job = normalize_job(
        job_raw(
            job_type="hourly",
            budget="$45.00-$55.00/hr",
            client_record={"hire_rate_percent": 80, "jobs_with_hires": 4},
        )
    )
    assert job["hourly_min"] == 45
    assert job["hourly_max"] == 55
    assert job["client_record"]["hire_rate_percent"] == 80
    assert job["client_record"]["jobs_with_hires"] == 4


def test_score_clamps_and_sums(rubric: Rubric) -> None:
    data = score_payload(autonomy=999, fit=-5, rate=20, client=15, competition=8)
    result = parse_score(data, rubric, perfect_job())
    assert result["breakdown"]["autonomy"]["points"] == 30
    assert result["breakdown"]["fit"]["points"] == 0
    assert result["breakdown"]["rate"]["points"] == 10
    assert result["breakdown"]["client"]["points"] == 30
    assert result["score"] == 30 + 0 + 10 + 30 + 10
    assert result["decision"] == "card"


def test_score_bonus_and_thresholds(rubric: Rubric) -> None:
    weak_job = {
        "job_type": "hourly",
        "hourly_max": 30,
        "client_record": {},
    }
    result = parse_score(
        score_payload(autonomy=20, fit=10, rate=10, client=5, competition=3),
        rubric,
        weak_job,
    )
    assert result["score"] == 46
    assert result["decision"] == "stored"
    digest = parse_score(
        score_payload(
            autonomy=20, fit=10, rate=10, client=5, competition=3, recurring=5
        ),
        rubric,
        weak_job,
    )
    assert digest["score"] == 51
    assert digest["decision"] == "digest"


def test_score_discard_reason_wins(rubric: Rubric) -> None:
    result = parse_score(score_payload(discard_reason="pide full-time"), rubric)
    assert result["decision"] == "discard"
    assert result["discard_reason"] == "pide full-time"


def test_score_missing_criterion_raises(rubric: Rubric) -> None:
    data = score_payload()
    del data["criteria"]["fit"]
    with pytest.raises(RubricError):
        parse_score(data, rubric, perfect_job())


@pytest.mark.parametrize(
    ("budget", "points"),
    [
        ({"hourly_max": 60}, 10),
        ({"hourly_max": 50}, 10),
        ({"hourly_max": 49}, 7),
        ({"hourly_max": 35}, 7),
        ({"hourly_max": 34}, 4),
        ({"hourly_max": 25}, 4),
        ({"hourly_max": 24}, 0),
        ({"hourly_max": None, "hourly_min": 40}, 7),
        ({"hourly_max": 0, "hourly_min": 40}, 7),
        ({"hourly_max": -5, "hourly_min": 40}, 7),
    ],
)
def test_rate_bands(rubric: Rubric, budget: dict, points: int) -> None:
    result = parse_score(
        score_payload(autonomy=0, fit=0), rubric, perfect_job(**budget)
    )
    assert result["breakdown"]["rate"]["points"] == points


@pytest.mark.parametrize(
    ("job", "hours", "points"),
    [
        ({"job_type": "fixed", "fixed_amount": 500}, 10, 10),
        ({"job_type": "fixed", "fixed_amount": 300}, 10, 4),
        ({"job_type": "fixed", "fixed_amount": 100}, 10, 0),
        ({"job_type": "fixed", "fixed_amount": 500}, None, 4),
        ({"job_type": "fixed", "fixed_amount": 500}, 0, 4),
    ],
)
def test_rate_fixed_uses_budget_over_estimated_hours(
    rubric: Rubric, job: dict, hours: float | None, points: int
) -> None:
    data = score_payload(autonomy=0, fit=0)
    data["estimated_hours"] = hours
    result = parse_score(data, rubric, perfect_job(**job))
    assert result["breakdown"]["rate"]["points"] == points


def test_rate_without_data_is_neutral_with_reason(rubric: Rubric) -> None:
    data = score_payload(autonomy=0, fit=0)
    result = parse_score(data, rubric, {"job_type": "hourly"})
    entry = result["breakdown"]["rate"]
    assert entry["points"] == 4
    assert entry["reason"] == "sin tarifa declarada"


def test_effective_rate_rounds_to_one_decimal(rubric: Rubric) -> None:
    data = score_payload(autonomy=0, fit=0)
    data["estimated_hours"] = 12
    job = perfect_job(
        job_type="fixed", fixed_amount=700, hourly_min=None, hourly_max=None
    )

    spanish = parse_score(data, rubric, job, language="es")
    assert spanish["breakdown"]["rate"]["reason"] == "tarifa efectiva 58.3 USD/h"

    english = parse_score(data, rubric, job, language="en")
    assert english["breakdown"]["rate"]["reason"] == "effective rate 58.3 USD/h"


def test_whole_effective_rate_has_no_trailing_zero(rubric: Rubric) -> None:
    data = score_payload(autonomy=0, fit=0)

    whole = parse_score(
        data, rubric, perfect_job(hourly_min=50, hourly_max=50), language="es"
    )
    assert whole["breakdown"]["rate"]["reason"] == "tarifa efectiva 50 USD/h"

    fractional = parse_score(
        data, rubric, perfect_job(hourly_min=47.3, hourly_max=47.3), language="es"
    )
    assert fractional["breakdown"]["rate"]["reason"] == "tarifa efectiva 47.3 USD/h"


def test_client_full_profile_scores_30(rubric: Rubric) -> None:
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, perfect_job())
    entry = result["breakdown"]["client"]
    assert entry["points"] == 30
    assert "contratación 80%" in entry["reason"]
    assert "feedback 4.9" in entry["reason"]


def test_client_partial_profile_degrades_proportionally(rubric: Rubric) -> None:
    job = perfect_job(
        client_record={
            "hire_rate_percent": 80,
            "feedback_score": 4.0,
            "feedback_count": 10,
            "contracts_total": 2,
            "jobs_with_hires": 1,
        }
    )
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, job)
    assert result["breakdown"]["client"]["points"] == 10


def test_client_ignores_zero_feedback_but_keeps_other_signals(rubric: Rubric) -> None:
    job = perfect_job(
        client_record={
            "hire_rate_percent": 100,
            "feedback_score": 0,
            "feedback_count": 10,
            "contracts_total": 5,
            "jobs_with_hires": 5,
        }
    )
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, job)
    assert result["breakdown"]["client"]["points"] == 16


def test_client_single_review_feedback_is_weighted_by_confidence(
    rubric: Rubric,
) -> None:
    job = perfect_job(
        client_record={
            "hire_rate_percent": 100,
            "feedback_score": 5.0,
            "feedback_count": 1,
            "contracts_total": 1,
            "jobs_with_hires": 1,
        }
    )
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, job)
    assert result["breakdown"]["client"]["points"] == 12


def test_client_ideal_profile_scores_30(rubric: Rubric) -> None:
    job = perfect_job(
        client_record={
            "hire_rate_percent": 70,
            "feedback_score": 4.9,
            "feedback_count": 20,
            "contracts_total": 10,
            "jobs_with_hires": 10,
        }
    )
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, job)
    assert result["breakdown"]["client"]["points"] == 30


def test_client_bad_feedback_is_capped_with_reason(rubric: Rubric) -> None:
    job = perfect_job(client_record={"feedback_score": 3.6, "feedback_count": 8})
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, job)
    entry = result["breakdown"]["client"]
    assert entry["points"] == 4
    assert entry["reason"] == "cliente con feedback bajo (3.6)"


def test_client_feedback_count_without_score_is_not_no_history(
    rubric: Rubric,
) -> None:
    job = perfect_job(client_record={"feedback_count": 12})
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, job)
    entry = result["breakdown"]["client"]
    assert entry["points"] == 0
    assert "sin historial" not in entry["reason"]


def test_client_without_history_is_low_but_not_zero(rubric: Rubric) -> None:
    result = parse_score(
        score_payload(autonomy=0, fit=0), rubric, perfect_job(client_record={})
    )
    entry = result["breakdown"]["client"]
    assert entry["points"] == 6
    assert entry["reason"] == "cliente nuevo sin historial"


def test_client_external_source_uses_neutral(rubric: Rubric) -> None:
    result = parse_score(
        score_payload(autonomy=0, fit=0),
        rubric,
        perfect_job(client_record={}),
        client_signals=False,
        signals_site="Upwork",
    )
    entry = result["breakdown"]["client"]
    assert entry["points"] == 12
    assert "fuente externa" in entry["reason"]


@pytest.mark.parametrize(
    ("overrides", "age_hours", "points"),
    [
        ({}, 1, 10),
        ({"proposals_tier": "5 to 10", "connects_cost": 10}, 5, 7),
        ({"proposals_tier": "50+", "connects_cost": 20}, 48, 0),
    ],
)
def test_competition_bands(
    rubric: Rubric, overrides: dict, age_hours: int, points: int
) -> None:
    now = datetime.now(UTC)
    job = perfect_job(published_at=now, **overrides)
    result = parse_score(
        score_payload(autonomy=0, fit=0),
        rubric,
        job,
        now=now + timedelta(hours=age_hours),
    )
    assert result["breakdown"]["competition"]["points"] == points


def test_competition_missing_data_is_neutral(rubric: Rubric) -> None:
    result = parse_score(score_payload(autonomy=0, fit=0), rubric, {})
    entry = result["breakdown"]["competition"]
    assert entry["points"] == 6
    assert "sin dato" in entry["reason"]


def test_competition_external_source_uses_published_date(rubric: Rubric) -> None:
    result = parse_score(
        score_payload(autonomy=0, fit=0),
        rubric,
        perfect_job(),
        client_signals=False,
        signals_site="Upwork",
    )
    entry = result["breakdown"]["competition"]
    assert entry["points"] == 7
    assert "propuestas sin dato" in entry["reason"]
    assert "0 h de antigüedad" in entry["reason"]
    assert "Connects sin dato" in entry["reason"]


def test_competition_external_without_date_uses_missing(rubric: Rubric) -> None:
    now = datetime.now(UTC)
    job = perfect_job(published_at=None)
    result = parse_score(
        score_payload(autonomy=0, fit=0),
        rubric,
        job,
        client_signals=False,
        signals_site="Upwork",
        now=now,
    )
    entry = result["breakdown"]["competition"]
    assert entry["points"] == 6
    assert "fecha sin dato" in entry["reason"]


def test_competition_freelancer_uses_bid_count_and_date(rubric: Rubric) -> None:
    now = datetime.now(UTC)
    job = perfect_job(
        published_at=now - timedelta(hours=1),
        bid_count=12,
        connects_cost=2,
    )
    result = parse_score(
        score_payload(autonomy=0, fit=0),
        rubric,
        job,
        client_signals=False,
        signals_site="Upwork",
        now=now,
    )
    entry = result["breakdown"]["competition"]
    assert entry["points"] == 7
    assert "12 propuestas" in entry["reason"]
    assert "1 h de antigüedad" in entry["reason"]
    assert "Connects sin dato" in entry["reason"]


def test_merged_breakdown_keeps_five_spanish_criteria(rubric: Rubric) -> None:
    result = parse_score(score_payload(rate=0, client=0, competition=0), rubric)
    breakdown = result["breakdown"]
    assert list(breakdown) == ["autonomy", "fit", "rate", "client", "competition"]
    assert breakdown["autonomy"]["reason"] == "async y testeable"
    assert breakdown["rate"]["reason"] == "sin tarifa declarada"
    assert breakdown["client"]["reason"] == "cliente nuevo sin historial"
    assert "sin dato" in breakdown["competition"]["reason"]


AI_LINE = (
    "P.S. I use AI tools in my workflow, including to draft this note. "
    "I review everything myself, and it's part of how I deliver fast."
)


def test_draft_appends_ai_line_once() -> None:
    result = validate_draft(
        {
            "cover_letter": "Texto corto",
            "answers": [],
            "proposed_charged_amount": 300,
        },
        AI_LINE,
    )
    assert result["cover_letter"].count(AI_LINE) == 1
    assert result["cover_letter"].endswith(AI_LINE)
    again = validate_draft(
        {
            "cover_letter": result["cover_letter"],
            "answers": [],
            "proposed_charged_amount": 300,
        },
        AI_LINE,
    )
    assert again["cover_letter"] == result["cover_letter"]


@pytest.mark.parametrize(
    "extra",
    [
        "EscrÃbeme a persona@example.com",
        "Llámame al +56 9 1234 5678",
        "O al (555) 123-4567",
        "Mira https://example.com/portfolio",
        "Mira www.example.com",
        "Mira example.com/portfolio",
        "Mi portafolio: name.dev",
        "Habla conmigo por wa.me/56912345678",
        "O por t.me/myname",
        "Escríbeme a @john on Telegram",
        "Mi usuario es @john_doe en WhatsApp",
    ],
)
def test_draft_rejects_offplatform_contact(extra: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            {
                "cover_letter": f"Texto {extra}",
                "answers": [],
                "proposed_charged_amount": 300,
            },
            AI_LINE,
        )


@pytest.mark.parametrize(
    "answer",
    [
        "Mi correo es persona@example.com",
        "Mi teléfono es 555 123 4567",
        "Mi web es https://example.com",
        "Mi web es example.com",
        "Mi web es name.dev",
        "Escríbeme a @john on Skype",
    ],
)
def test_screening_answers_use_the_same_check(answer: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            {
                "cover_letter": "Texto limpio",
                "answers": [{"question": "¿Contacto?", "answer": answer}],
                "proposed_charged_amount": 300,
            },
            AI_LINE,
        )


@pytest.mark.parametrize(
    "text",
    [
        "Experiencia (2021-2024) en backend.",
        "Trabajé de 2019-2023 con Kafka.",
        "Trabajé de 2019–2023 con Kafka.",
        "Trabajé de 2019 - 2023 con Kafka.",
        "Fecha de inicio: 2026-12-18.",
        "Fecha de inicio: 2026/12/18.",
        "Fecha de inicio: 18/12/2026.",
        "Fecha de inicio: 12/18/2026.",
        "Actualizo la versión v3.12.1 cada semana.",
        "Actualizo la versión 3.12.1 cada semana.",
        "Actualizo la versión 1.0.0 cada semana.",
        "El proyecto mueve 1000000 registros.",
        "El proyecto mueve 1,000,000 registros.",
        "El proyecto mueve 1.000.000 registros.",
        "El presupuesto es 100k al año.",
        "El presupuesto es $1,000,000.",
        "El presupuesto es $50,000.",
        "Crecimos 12.5% este año.",
        "Cumplimos el 100% de los plazos.",
    ],
)
def test_phone_like_false_positives_pass(text: str) -> None:
    result = validate_draft(
        {
            "cover_letter": f"Texto limpio. {text}",
            "answers": [],
            "proposed_charged_amount": 300,
        },
        AI_LINE,
    )
    assert text in result["cover_letter"]


@pytest.mark.parametrize(
    "phone",
    [
        "+56 9 1234 5678",
        "(555) 123-4567",
        "555 123 4567",
        "+1-202-555-0143",
        "555-123-4567",
        "555.123.4567",
        "+1 (555) 123-4567",
        "912345678",
        "5551234567",
    ],
)
def test_real_phones_still_rejected(phone: str) -> None:
    with pytest.raises(DraftContactError) as info:
        validate_draft(
            {
                "cover_letter": f"Llámame al {phone} y conversamos.",
                "answers": [],
                "proposed_charged_amount": 300,
            },
            AI_LINE,
        )
    assert info.value.fragment == phone
    assert phone in str(info.value)


def test_contact_error_truncates_long_fragment() -> None:
    long_email = "contacto.con.un.nombre.muy.largo@example.com"
    with pytest.raises(DraftContactError) as info:
        validate_draft(
            {
                "cover_letter": f"Escríbeme a {long_email}",
                "answers": [],
                "proposed_charged_amount": 300,
            },
            AI_LINE,
        )
    assert info.value.fragment == long_email
    message = str(info.value)
    assert long_email not in message
    assert "…" in message


def test_find_contact_reports_fragment_for_other_kinds() -> None:
    from ronin.rubric import find_contact

    email = find_contact("Escribe a persona@example.com")
    assert email is not None and "persona@example.com" in email
    url = find_contact("Portafolio: https://example.com/portfolio")
    assert url is not None and "https://example.com/portfolio" in url
    domain = find_contact("Web: example.com")
    assert domain is not None and "example.com" in domain
    handle = find_contact("Telegram: @john_doe")
    assert handle is not None and "@john_doe" in handle


def test_draft_allows_technology_names() -> None:
    result = validate_draft(
        {
            "cover_letter": (
                "Trabajo con Node.js, Next.js, Vue.js, ASP.NET y socket.io."
            ),
            "answers": [
                {
                    "question": "¿Stack?",
                    "answer": "Node.js, Next.js y socket.io.",
                }
            ],
            "proposed_charged_amount": 300,
        },
        AI_LINE,
    )
    assert "Node.js" in result["cover_letter"]


@pytest.mark.parametrize(
    "duration",
    [
        "less_than_1_month",
        "1_to_3_months",
        "3_to_6_months",
        "more_than_6_months",
    ],
)
def test_fixed_draft_accepts_valid_estimated_duration(duration: str) -> None:
    result = validate_draft(
        {
            "cover_letter": "Texto limpio",
            "answers": [],
            "proposed_charged_amount": 300,
            "estimated_duration": duration,
        },
        AI_LINE,
        job_type="fixed",
    )
    assert result["estimated_duration"] == duration


def test_fixed_draft_requires_and_validates_estimated_duration() -> None:
    with pytest.raises(RubricError):
        validate_draft(
            {
                "cover_letter": "Texto limpio",
                "answers": [],
                "proposed_charged_amount": 300,
            },
            AI_LINE,
            job_type="fixed",
        )
    with pytest.raises(RubricError):
        validate_draft(
            {
                "cover_letter": "Texto limpio",
                "answers": [],
                "proposed_charged_amount": 300,
                "estimated_duration": "forever",
            },
            AI_LINE,
            job_type="fixed",
        )


def test_hourly_draft_does_not_need_estimated_duration() -> None:
    result = validate_draft(
        {
            "cover_letter": "Texto limpio",
            "answers": [],
            "proposed_charged_amount": 300,
        },
        AI_LINE,
        job_type="hourly",
    )
    assert result["estimated_duration"] is None


def test_draft_allows_upwork_link() -> None:
    result = validate_draft(
        {
            "cover_letter": "Más en https://www.upwork.com/freelancers/~abc",
            "answers": [],
            "proposed_charged_amount": 300,
        },
        AI_LINE,
        site=Site("Upwork", ("upwork.com",)),
    )
    assert "upwork.com" in result["cover_letter"]


def test_draft_rejects_long_cover() -> None:
    with pytest.raises(RubricError):
        validate_draft(
            {
                "cover_letter": "x" * 1801,
                "answers": [],
                "proposed_charged_amount": 300,
            },
            AI_LINE,
        )


def test_profile_example_exists() -> None:
    assert (Path(REPO) / "config" / "profile.example.md").exists()


def test_llm_extract_json_rejects_garbage() -> None:
    from ronin.llm import LlmError, _extract_json

    with pytest.raises(LlmError):
        _extract_json("esto no es json")
    assert _extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_filters_use_only_real_fields(rubric: Rubric) -> None:
    assert "languages" not in rubric.filters
    assert "require_verified_payment" not in rubric.filters
    prompt = (REPO / "ronin" / "prompts" / "score.md").read_text(encoding="utf-8")
    assert "client_record" not in prompt


def test_contact_in_a_milestone_is_told_in_english() -> None:
    data = {
        **draft_payload(),
        "proposed_charged_amount": 500,
        "estimated_duration": "less_than_1_month",
        "milestones": [
            {"description": "Primera entrega", "amount": 200},
            {"description": "Llámame al +56 9 8765 4321", "amount": 300},
        ],
    }
    with pytest.raises(RubricError) as caught:
        validate_draft(data, "P.S. AI", job_type="fixed")
    assert str(caught.value).startswith("el hito 2 contiene un teléfono: ")
    assert caught.value.en.startswith("milestone 2 contains a phone number: ")


def test_every_place_with_contact_has_its_english() -> None:
    """Las etiquetas que `drafts.py` le pasa a `_check_contact`."""
    tree = ast.parse(Path(drafts.__file__).read_text(encoding="utf-8"))
    places = [
        template(node.args[1])
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "_check_contact"
    ]
    assert len(places) == 5
    for place in places:
        text = f'{place.replace("{}", "3")} contiene un teléfono: "x"'
        assert contact_in_english(text).endswith(' contains a phone number: "x"')
