from __future__ import annotations

import pytest

from ronin.terms import (
    TermsError,
    propose_milestones,
    rescale_milestones,
    validate_milestones,
)


def test_propose_milestones_sums_to_amount() -> None:
    split = propose_milestones(200)
    assert [item["amount"] for item in split] == [60, 140]
    assert split[0]["description"] == "Verifiable first milestone"
    assert split[1]["description"] == "Final delivery"


def test_rescale_milestones_keeps_descriptions_and_last_absorbs_rounding() -> None:
    split = rescale_milestones(
        [
            {"description": "Research scope", "amount": 150},
            {"description": "Deliver the API", "amount": 350},
        ],
        200,
    )
    assert [item["description"] for item in split] == [
        "Research scope",
        "Deliver the API",
    ]
    assert [item["amount"] for item in split] == [60, 140]
    assert round(sum(item["amount"] for item in split), 2) == 200


def test_rescale_milestones_falls_back_when_proportions_are_zero() -> None:
    split = rescale_milestones(
        [
            {"description": "Uno", "amount": 100},
            {"description": "Dos", "amount": 100},
        ],
        0.01,
    )
    assert split
    assert all(item["amount"] > 0 for item in split)
    assert round(sum(item["amount"] for item in split), 2) == 0.01


@pytest.mark.parametrize("amount", [1, 0.5, 2, 99.99])
def test_propose_milestones_never_splits_into_invalid_amounts(amount: float) -> None:
    split = propose_milestones(amount)
    assert split
    assert all(item["amount"] > 0 for item in split)
    assert round(sum(item["amount"] for item in split), 2) == round(amount, 2)


def test_validate_milestones_accepts_valid_split() -> None:
    split = validate_milestones(
        [
            {"description": "Primero", "amount": 60, "due_date": "2026-01-01"},
            {"description": "Segundo", "amount": 140},
        ],
        200,
    )
    assert split[0]["due_date"] == "2026-01-01"
    assert split[1]["amount"] == 140


@pytest.mark.parametrize(
    "milestones",
    [
        [],
        [{"description": "a", "amount": 10}] * 6,
        [{"description": "", "amount": 10}, {"description": "b", "amount": 190}],
        [{"description": "a", "amount": 0}, {"description": "b", "amount": 200}],
        [{"description": "a", "amount": -5}, {"description": "b", "amount": 205}],
        [{"description": "a", "amount": 50}, {"description": "b", "amount": 50}],
        [
            {"description": "a", "amount": 100, "due_date": "2026-13-01"},
            {"description": "b", "amount": 100},
        ],
    ],
)
def test_validate_milestones_rejects_invalid(milestones) -> None:
    with pytest.raises(TermsError):
        validate_milestones(milestones, 200)


def test_validate_milestones_rejects_non_list() -> None:
    with pytest.raises(TermsError):
        validate_milestones({"description": "a", "amount": 200}, 200)
