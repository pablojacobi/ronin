from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ronin.config import Rubric
from ronin.rubric import (
    DraftContactError,
    RubricError,
    Site,
    _is_phone_match,
    _looks_like_date,
    _short_fragment,
    find_contact,
    fixed_rate_reason,
    hard_filter_hits,
    hard_filters,
    normalize_job,
    parse_score,
    validate_draft,
    validate_email_draft,
)
from ronin.rules.links import NO_SITE, _offending_domain_matches
from tests.conftest import REPO, job_raw, score_payload


@pytest.fixture
def rubric() -> Rubric:
    return Rubric.load(REPO / "config" / "rubric.yaml")


AI_LINE = "P.S. I use AI tools in my workflow."


def draft(**overrides) -> dict:
    data = {
        "cover_letter": "Texto limpio",
        "answers": [],
        "proposed_charged_amount": 300,
    }
    data.update(overrides)
    return data


def test_future_publication_date_is_filtered(rubric: Rubric) -> None:
    future = datetime.now(UTC) + timedelta(hours=3)
    job = normalize_job(job_raw(created_date=future.isoformat()))
    hits = hard_filter_hits(job, rubric)
    assert ("fecha futura", "fecha de publicación en el futuro") in hits


def test_fixed_rate_reason_checks_effective_rate(rubric: Rubric) -> None:
    low = {"job_type": "fixed", "fixed_amount": 100}
    assert fixed_rate_reason(low, 10, rubric) == "tarifa estimada USD 10/h < 25/h"
    assert fixed_rate_reason(low, 2, rubric) is None
    assert fixed_rate_reason({"job_type": "hourly"}, 10, rubric) is None


@pytest.mark.parametrize(
    ("job", "hours"),
    [
        ({"job_type": "fixed", "fixed_amount": None}, 10),
        ({"job_type": "fixed", "fixed_amount": True}, 10),
        ({"job_type": "fixed", "fixed_amount": 100}, None),
        ({"job_type": "fixed", "fixed_amount": 100}, True),
        ({"job_type": "fixed", "fixed_amount": 100}, 0),
        ({"job_type": "fixed", "fixed_amount": 100}, -2),
        ({"job_type": "fixed", "fixed_amount": "abc"}, 10),
        ({"job_type": "fixed", "fixed_amount": 100}, "abc"),
    ],
)
def test_fixed_rate_reason_ignores_invalid_inputs(rubric, job, hours) -> None:
    assert fixed_rate_reason(job, hours, rubric) is None


def test_parse_score_accepts_scalar_and_list_criteria(rubric: Rubric) -> None:
    scalar = {
        "criteria": {
            "autonomy": 20,
            "fit": 15,
            "rate": 10,
            "client": 20,
            "competition": 5,
        }
    }
    result = parse_score(scalar, rubric)
    assert result["score"] == 51
    assert result["breakdown"]["autonomy"]["reason"] == ""
    assert result["breakdown"]["rate"]["points"] == 4

    mixed = {
        "criteria": {
            "autonomy": 20,
            "fit": 15,
            "rate": 10,
            "client": 20,
            "competition": 5,
            "unused": "texto",
        }
    }
    result = parse_score(mixed, rubric)
    assert result["breakdown"]["autonomy"]["points"] == 20

    listed = {
        "criteria": [
            {"key": "autonomy", "points": 20, "reason": "ok"},
            {"key": "fit", "points": 15},
            {"key": "rate", "points": 10},
            {"key": "client", "points": 20},
            {"key": "competition", "points": 5},
            "not a dict",
            {"points": 99},
        ]
    }
    result = parse_score(listed, rubric)
    assert result["breakdown"]["fit"]["points"] == 15


def test_parse_score_accepts_scalar_and_list_bonus(rubric: Rubric) -> None:
    data = score_payload(recurring=0)
    rubric.raw["scoring"]["bonus"]["own_sector"] = {"points": 5, "when": "rubro"}
    data["bonus"] = {"recurring": 5, "own_sector": 0}
    result = parse_score(data, rubric)
    assert result["bonus"]["recurring"]["points"] == 5
    assert result["bonus"]["own_sector"]["points"] == 0

    data["bonus"] = [
        {"key": "own_sector", "points": 4, "reason": "mismo rubro"},
        {"points": 99},
    ]
    result = parse_score(data, rubric)
    assert result["bonus"]["own_sector"]["points"] == 4
    assert result["bonus"]["recurring"]["points"] == 0


def test_parse_score_rejects_non_object_and_bad_points(rubric: Rubric) -> None:
    with pytest.raises(RubricError, match="no es un objeto"):
        parse_score(["no"], rubric)
    data = score_payload()
    data["criteria"]["fit"] = {"points": "muchos"}
    with pytest.raises(RubricError, match="puntos inválidos en fit"):
        parse_score(data, rubric)
    data = score_payload()
    data["bonus"]["recurring"] = {"points": [1]}
    with pytest.raises(RubricError, match="bonus inválido en recurring"):
        parse_score(data, rubric)


def test_parse_score_clamps_total_to_max_total(rubric: Rubric) -> None:
    job = {
        "job_type": "hourly",
        "hourly_max": 60,
        "proposals_tier": "Less than 5",
        "connects_cost": 4,
        "published_at": datetime.now(UTC),
        "client_record": {
            "hire_rate_percent": 80,
            "feedback_score": 4.9,
            "feedback_count": 10,
            "contracts_total": 12,
            "jobs_with_hires": 12,
        },
    }
    result = parse_score(
        score_payload(autonomy=30, fit=25, rate=0, client=0, competition=0),
        rubric,
        job,
    )
    assert result["score"] == 100
    assert result["decision"] == "card"


def test_parse_score_empty_reason_and_notes(rubric: Rubric) -> None:
    data = score_payload()
    data["criteria"]["fit"] = {"points": 10}
    data["risks"] = None
    data["autonomy_notes"] = "  "
    result = parse_score(data, rubric)
    assert result["breakdown"]["fit"]["reason"] == ""
    assert result["risks"] == ""
    assert result["autonomy_notes"] == ""


def _offending_domain(text: str, site: Site = NO_SITE) -> str | None:
    match = next(_offending_domain_matches(text, site=site), None)
    return match.group(0) if match else None


def test_offending_domain_ignores_allowed_tlds_and_unknown_tlds() -> None:
    assert _offending_domain("archivo script.py listo") is None
    assert _offending_domain("dominio example.zzz raro") is None
    assert _offending_domain("mira example.com") == "example.com"
    assert (
        _offending_domain(
            "agenda https://upwork.com/jobs/1", site=Site("Upwork", ("upwork.com",))
        )
        is None
    )


def test_looks_like_date_table() -> None:
    assert _looks_like_date(["2021", "2024"]) is True
    assert _looks_like_date(["12"]) is False
    assert _looks_like_date(["2026", "12", "18"]) is True
    assert _looks_like_date(["18", "12", "2026"]) is True
    assert _looks_like_date(["45", "99", "2026"]) is False
    assert _looks_like_date(["555", "123", "4567"]) is False


class _FakeMatch:
    def __init__(self, text: str, fragment: str) -> None:
        self._text = text
        self._fragment = fragment

    def group(self, _index: int = 0) -> str:
        return self._fragment

    def span(self) -> tuple[int, int]:
        start = self._text.index(self._fragment)
        return start, start + len(self._fragment)


def test_is_phone_match_rejects_comma_grouping() -> None:
    text = "Monto 1,000,000 anual"
    assert _is_phone_match(text, _FakeMatch(text, "1,000,000")) is False


@pytest.mark.parametrize(
    "text",
    [
        "+1 23",
        "1.23.45.678",
        "555 123 4567.8",
        "$555 123 4567",
        "USD 555 123 4567",
        "555 123 4567%",
        "555 123 4567:30",
        "555 123 4567 k",
        "12.34.56.78",
        "123.456.789",
        "12-18-2026",
    ],
)
def test_phone_like_fragments_are_not_contacts(text: str) -> None:
    assert find_contact(text) is None


def test_short_fragment_collapses_whitespace_and_truncates() -> None:
    assert _short_fragment("  hola   mundo ") == "hola mundo"
    assert _short_fragment("a" * 50) == ("a" * 39) + "…"


def test_validate_draft_rejects_non_object() -> None:
    with pytest.raises(RubricError, match="no es un objeto"):
        validate_draft(["x"], AI_LINE)


def test_validate_draft_rejects_bad_answers() -> None:
    with pytest.raises(RubricError, match="answers debe ser una lista"):
        validate_draft(draft(answers="x"), AI_LINE)
    with pytest.raises(RubricError, match="cada respuesta"):
        validate_draft(draft(answers=["x"]), AI_LINE)
    with pytest.raises(RubricError, match="sin pregunta o sin texto"):
        validate_draft(draft(answers=[{"question": "¿?", "answer": "  "}]), AI_LINE)


def test_validate_draft_validates_amount() -> None:
    with pytest.raises(RubricError, match="proposed_charged_amount inválido"):
        validate_draft(draft(proposed_charged_amount="abc"), AI_LINE)
    with pytest.raises(RubricError, match="debe ser positivo"):
        validate_draft(draft(proposed_charged_amount=0), AI_LINE)


def test_validate_draft_drops_invalid_milestones() -> None:
    result = validate_draft(
        draft(milestones=[{"description": "a", "amount": 1}]),
        AI_LINE,
    )
    assert result["milestones"] == []


def test_validate_draft_rejects_too_long_final_letter() -> None:
    with pytest.raises(RubricError, match="la carta final supera"):
        validate_draft(draft(cover_letter="x" * 50), AI_LINE, max_total=40)


def test_validate_draft_rejects_duplicate_ai_line() -> None:
    with pytest.raises(RubricError, match="exactamente una vez"):
        validate_draft(
            draft(cover_letter=f"{AI_LINE} texto {AI_LINE}"),
            AI_LINE,
        )


def test_validate_draft_trims_trailing_ai_line() -> None:
    result = validate_draft(draft(cover_letter=f"Hola\n\n{AI_LINE}"), AI_LINE)
    assert result["cover_letter"] == f"Hola\n\n{AI_LINE}"


def test_validate_draft_strips_amount_reason() -> None:
    result = validate_draft(draft(amount_reason="  razón  "), AI_LINE)
    assert result["amount_reason"] == "razón"
    assert validate_draft(draft(), AI_LINE)["amount_reason"] == ""


def test_validate_draft_rejects_contact_in_answers_and_cover() -> None:
    with pytest.raises(DraftContactError, match="una respuesta"):
        validate_draft(
            draft(answers=[{"question": "¿Contacto?", "answer": "a@b.com"}]),
            AI_LINE,
        )


def test_validate_email_draft_rejects_non_object() -> None:
    with pytest.raises(RubricError, match="no es un objeto"):
        validate_email_draft(["x"], AI_LINE)


def test_validate_email_draft_requires_subject_and_body() -> None:
    with pytest.raises(RubricError, match="falta subject"):
        validate_email_draft({"body": "hola"}, AI_LINE)
    with pytest.raises(RubricError, match="falta body"):
        validate_email_draft({"subject": "hola", "body": "  "}, AI_LINE)


def test_validate_email_draft_trims_duplicate_ai_line() -> None:
    result = validate_email_draft(
        {"subject": "Hola", "body": f"Cuerpo\n\n{AI_LINE}"},
        AI_LINE,
    )
    assert result["body"] == f"Cuerpo\n\n{AI_LINE}"


def test_validate_email_draft_rejects_too_long_and_duplicate_marker() -> None:
    with pytest.raises(RubricError, match="el correo final supera"):
        validate_email_draft(
            {"subject": "Hola", "body": "x" * 50}, AI_LINE, max_total=40
        )
    with pytest.raises(RubricError, match="exactamente una vez"):
        validate_email_draft(
            {"subject": "Hola", "body": f"{AI_LINE} y {AI_LINE}"},
            AI_LINE,
        )


def test_hard_filters_returns_reasons_only(rubric: Rubric) -> None:
    job = normalize_job(job_raw(applied=True, connects_cost=99))
    reasons = hard_filters(job, rubric)
    assert len(reasons) == 2
    assert all(isinstance(reason, str) for reason in reasons)


def test_parse_score_rejects_non_collection_criteria(rubric: Rubric) -> None:
    with pytest.raises(RubricError, match="falta el criterio"):
        parse_score({"criteria": "not-a-collection"}, rubric)
