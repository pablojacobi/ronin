"""Caminos poco frecuentes de la rúbrica: puntuación, carril y contacto."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest
import yaml

from ronin.config import Rubric
from ronin.rubric import (
    Site,
    find_contact,
    parse_score,
    posting_permitted_links,
    reputation_eligibility,
    split_sentences,
    validate_email_draft,
)
from tests.conftest import REPO, score_payload

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
AI_LINE = "P.S. AI helped."
UPWORK = Site("Upwork", ("upwork.com",))
BASE = yaml.safe_load((REPO / "config" / "rubric.yaml").read_text(encoding="utf-8"))
RECORD = {"feedback_count": 5, "feedback_score": 4.4, "contracts_total": 0}


def load_rubric(tmp_path, mutate=None) -> Rubric:
    data = copy.deepcopy(BASE)
    if mutate:
        mutate(data["scoring"])
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return Rubric.load(path)


def hand_built(mutate) -> Rubric:
    """Rúbrica armada a mano, con formas que Rubric.load rechaza."""
    data = copy.deepcopy(BASE)
    mutate(data["scoring"])
    return Rubric(raw=data)


def criterion(rubric: Rubric, key: str, job: dict) -> dict:
    return parse_score(score_payload(), rubric, job, now=NOW)["breakdown"][key]


def test_unreadable_hourly_max_falls_back_to_hourly_min(tmp_path) -> None:
    job = {"job_type": "hourly", "hourly_max": "a convenir", "hourly_min": "40"}

    rate = criterion(load_rubric(tmp_path), "rate", job)

    assert rate["points"] == 7
    assert rate["reason"] == "tarifa efectiva 40 USD/h"


def test_unknown_job_type_gets_the_neutral_rate(tmp_path) -> None:
    job = {"job_type": "retainer", "fixed_amount": 5000}

    rate = criterion(load_rubric(tmp_path), "rate", job)

    assert (rate["points"], rate["reason"]) == (4, "sin tarifa declarada")


def test_rate_below_every_band_scores_zero(tmp_path) -> None:
    rubric = load_rubric(
        tmp_path, lambda s: s["rate"].update(bands=[{"min": 50, "points": 10}])
    )

    rate = criterion(rubric, "rate", {"job_type": "hourly", "hourly_max": 10})

    assert (rate["points"], rate["reason"]) == (0, "tarifa efectiva 10 USD/h")


def test_rate_band_that_is_not_an_object_is_skipped() -> None:
    rubric = hand_built(
        lambda s: s["rate"].update(bands=["x", {"min": 0, "points": 6}])
    )

    rate = criterion(rubric, "rate", {"job_type": "hourly", "hourly_max": 10})

    assert rate["points"] == 6


@pytest.mark.parametrize(
    ("bands", "points"),
    [
        ([{"max": 1, "points": 5}], 0),
        (None, 0),
        (["x", {"max": None, "points": 5}], 5),
    ],
)
def test_competition_proposal_bands(bands, points) -> None:
    def only_proposals(scoring: dict) -> None:
        scoring["competition"] = {
            "proposals": {"bands": bands},
            "age": {"missing": 0},
            "connects": {"missing": 0},
        }

    job = {"proposals_tier": "20 to 50"}

    competition = criterion(hand_built(only_proposals), "competition", job)

    assert competition["points"] == points


def test_publication_date_without_timezone_is_read_as_utc(tmp_path) -> None:
    job = {"published_at": datetime(2026, 1, 10, 7, 0)}

    competition = criterion(load_rubric(tmp_path), "competition", job)

    assert "5 h de antigüedad" in competition["reason"]


def test_boolean_spend_does_not_cap_the_client(tmp_path) -> None:
    record = {**RECORD, "feedback_score": 4.8, "hours_total": 500}
    rubric = load_rubric(tmp_path)

    plain = criterion(rubric, "client", {"client_record": record})
    flagged = criterion(
        rubric, "client", {"client_record": {**record, "spend_total": True}}
    )

    assert flagged == plain
    assert flagged["points"] == 14


def test_signal_entries_without_shape_or_target_add_nothing(tmp_path) -> None:
    rubric = load_rubric(
        tmp_path,
        lambda s: s["client"].update(
            signals={
                "junk": 5,
                "no_full": {"field": "feedback_count", "weight": 9, "full": 0},
            }
        ),
    )
    record = {**RECORD, "feedback_score": 4.8}

    client = criterion(rubric, "client", {"client_record": record})

    assert client["points"] == 14


def test_null_feedback_scale_uses_the_default_range(tmp_path) -> None:
    rubric = load_rubric(
        tmp_path,
        lambda s: s["client"]["feedback"].update(min_score=None, full_score=None),
    )

    client = criterion(rubric, "client", {"client_record": RECORD})

    # Mitad del rango 4.0 a 4.8 con peso 14.
    assert client["points"] == 7


@pytest.mark.parametrize(
    "low_rate",
    [
        {"caps": [{"below": 15, "cap": 2}]},
        {"min_hours": 100, "caps": "x"},
        {"min_hours": 100, "caps": ["x", {"below": None, "cap": 2}]},
        {"min_hours": 100, "caps": [{"below": 15, "cap": None}]},
    ],
)
def test_malformed_low_rate_block(low_rate) -> None:
    rubric = hand_built(lambda s: s["client"].update(low_rate=low_rate))
    record = {**RECORD, "spend_total": "$500", "hours_total": 100}

    client = criterion(rubric, "client", {"client_record": record})

    # Sin min_hours se exigen 100 horas y el tope de 2 se aplica.
    expected = 2 if "min_hours" not in low_rate else 7
    assert client["points"] == expected


def test_reputation_without_client_record_lacks_hires() -> None:
    scored = {
        "decision": "stored",
        "estimated_hours": 3,
        "breakdown": {"autonomy": {"points": 30}, "fit": {"points": 20}},
    }
    job = {"fixed_amount": 100, "client_record": "sin datos"}

    ok, unmet = reputation_eligibility(
        job,
        scored,
        client_signals=True,
        payment_verified=True,
        reputation=BASE["reputation"],
    )

    assert (ok, unmet) == (False, ["client_hires"])


@pytest.mark.parametrize(
    "text",
    [
        "Our flows run on make.com/zapier.com today.",
        "Ver https://upwork.com/a%41 hoy",
    ],
)
def test_tool_names_and_plain_upwork_links_pass(text) -> None:
    assert find_contact(text, site=UPWORK) is None


@pytest.mark.parametrize(
    ("text", "allowed", "expected"),
    [
        ("escribe a make.com@acme", None, "un dominio fuera de Upwork"),
        (
            "https://upwork.com/a%25252525252525252541",
            None,
            "un canal de contacto fuera de Upwork",
        ),
        ("write mailto:someone", None, "un canal de contacto fuera de Upwork"),
        ("call tel:office", None, "un canal de contacto fuera de Upwork"),
        ("open https://. now", None, "un enlace fuera de Upwork"),
        ("open https://acme.dev", ["https://"], "un enlace fuera de Upwork"),
        (
            "see https://acme.dev/work/../admin",
            ["https://acme.dev/work"],
            "un enlace fuera de Upwork",
        ),
        (
            "see acme.dev/x?u=https%3A%2F%2Ft.me",
            ["https://acme.dev"],
            "un dominio fuera de Upwork",
        ),
    ],
)
def test_contact_is_reported(text, allowed, expected) -> None:
    hit = find_contact(text, allowed, posting_links=["https://other.dev"], site=UPWORK)

    assert hit is not None
    assert hit.startswith(expected + ":")


def test_posting_links_ignore_non_list_questions_duplicates_and_code() -> None:
    job = {
        "description": "Stack node.js. Docs https://a.dev/x and https://a.dev/x",
        "screening_questions": "https://b.dev",
    }

    links = posting_permitted_links(job)

    assert links.count("https://a.dev/x") == 1
    assert "node.js" not in links
    assert not any("b.dev" in link for link in links)


def email(body: str, **kwargs) -> dict:
    return validate_email_draft({"subject": "Hello", "body": body}, AI_LINE, **kwargs)


@pytest.mark.parametrize(
    "body",
    [
        "See [my work](https://acme.dev/work) today.",
        "My portfolio is at acme.dev/work today.",
    ],
)
def test_email_keeps_allowed_links(body) -> None:
    result = email(body, allowed_links=["https://acme.dev"])

    assert result["body"] == f"{body}\n\n{AI_LINE}"
    assert result["removed_links"] is False


@pytest.mark.parametrize(
    ("body", "allowed", "cleaned"),
    [
        ("Read [the notes](...) first.", [], "Read the notes first."),
        ("https://bad.dev is down.", [], "is down."),
        ("Write mailto:nobody please.", [], "Write please."),
        ("Look: https://a.dev now.", ["https://"], "Look: now."),
    ],
)
def test_email_strips_unlisted_links(body, allowed, cleaned) -> None:
    result = email(body, allowed_links=allowed)

    assert result["body"] == f"{cleaned}\n\n{AI_LINE}"
    assert result["removed_links"] is True


def test_split_sentences_with_trailing_space() -> None:
    assert split_sentences("Hola.   ") == ["Hola."]


def test_split_sentences_of_blank_text() -> None:
    assert split_sentences("   ") == []
