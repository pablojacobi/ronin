"""Reglas del anuncio y guardas de la base de datos."""

from __future__ import annotations

import pytest

from ronin.db import Database
from ronin.models import Lead
from ronin.posting_rules import (
    resolve_core_experience,
    resolve_opening,
    resolve_requested_details,
)


@pytest.mark.parametrize("evidence", ["", "x" * 401])
def test_unusable_evidence_leaves_the_detail_unanswered(evidence) -> None:
    request = [
        {
            "kind": "cost",
            "quote": "your rate",
            "answered": True,
            "evidence": evidence,
        }
    ]

    missing = resolve_requested_details(
        request, "Tell us your rate.", "x" * 500, trusted_model=True
    )

    assert [(item.kind, item.quote) for item in missing] == [("cost", "your rate")]


@pytest.mark.parametrize(
    ("skill", "quote"),
    [(None, None), ("   ", "   "), (7, "x" * 201)],
)
def test_core_experience_drops_unusable_skill_and_quote(skill, quote) -> None:
    rule = resolve_core_experience(
        {"missing": True, "skill": skill, "quote": quote}, "x" * 300
    )

    assert rule is not None
    assert (rule.skill, rule.quote, rule.unchecked) == (None, None, False)


def test_blank_lines_around_the_opening_word_are_ignored() -> None:
    posting = "Start your letter with MANGO\n\n\nThanks"

    rule = resolve_opening(
        {"kind": "insert", "word": "MANGO"}, posting, trusted_model=True
    )

    assert rule is not None
    assert (rule.kind, rule.phrase) == ("insert", "MANGO")


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        ("won", "resultado desconocido: won"),
        ("hired", "solo un lead enviado"),
    ],
)
def test_set_outcome_refuses_and_keeps_the_stored_lead(
    tmp_path, outcome, message
) -> None:
    db = Database(tmp_path / "ronin.sqlite3")
    lead = db.add_lead(Lead(id=None, source="upwork", job_id="1"))

    with pytest.raises(ValueError, match=message):
        db.set_outcome(lead, outcome, source="manual")

    assert db.get_lead(lead.id).outcome == "none"
    db.close()
