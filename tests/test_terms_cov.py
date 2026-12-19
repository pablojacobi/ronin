from __future__ import annotations

import pytest

from ronin.terms import (
    TermsError,
    propose_milestones,
    rescale_milestones,
    validate_milestones,
)


@pytest.mark.parametrize("bad", ["50", True, None, [50]])
def test_validate_milestones_rejects_non_numeric_amount(bad) -> None:
    with pytest.raises(TermsError, match="amount debe ser un número"):
        validate_milestones([{"description": "a", "amount": bad}], 50)


def test_validate_milestones_requires_charged_amount() -> None:
    with pytest.raises(TermsError, match="falta charged_amount"):
        validate_milestones([{"description": "a", "amount": 50}], None)


def test_validate_milestones_rejects_non_object_item() -> None:
    with pytest.raises(TermsError, match="milestone 1 debe ser un objeto"):
        validate_milestones(["not-a-dict"], 50)


def test_validate_milestones_ignores_empty_due_date() -> None:
    cleaned = validate_milestones(
        [{"description": "a", "amount": 50, "due_date": ""}], 50
    )
    assert "due_date" not in cleaned[0]


@pytest.mark.parametrize("amount", [None, 0, -10])
def test_propose_milestones_returns_empty_for_missing_or_non_positive(amount) -> None:
    assert propose_milestones(amount) == []


def test_rescale_milestones_without_input_uses_proposal() -> None:
    assert rescale_milestones(None, 100) == propose_milestones(100)
    assert rescale_milestones([], 100) == propose_milestones(100)


@pytest.mark.parametrize("amount", [None, 0, -5])
def test_rescale_milestones_clears_when_amount_not_positive(amount) -> None:
    milestones = [{"description": "a", "amount": 100}]
    assert rescale_milestones(milestones, amount) == []


def test_rescale_milestones_zero_total_falls_back_to_proposal() -> None:
    milestones = [{"description": "a", "amount": 0}]
    assert rescale_milestones(milestones, 100) == propose_milestones(100)


def test_rescale_milestones_blank_description_falls_back_to_proposal() -> None:
    milestones = [
        {"description": "a", "amount": 50},
        {"description": "  ", "amount": 50},
    ]
    assert rescale_milestones(milestones, 100) == propose_milestones(100)


def test_rescale_milestones_keeps_due_date() -> None:
    scaled = rescale_milestones(
        [{"description": "a", "amount": 100, "due_date": "2026-01-01"}], 50
    )
    assert scaled == [{"description": "a", "amount": 50, "due_date": "2026-01-01"}]
