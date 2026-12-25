from __future__ import annotations

from ronin.pricing import decide_amount

PRICING = {"floor_hourly": 45, "small_job_hours_max": 20, "small_fixed_budget_max": 500}


def test_non_small_hourly_without_high_uses_base_or_min() -> None:
    amount, reason, small = decide_amount(
        {"job_type": "hourly", "hourly_min": 50, "hourly_max": None},
        40,
        PRICING,
        rate_min=25,
    )
    assert amount == 50
    assert small is False
    assert "base o mínimo" in reason


def test_hourly_without_low_uses_floor() -> None:
    amount, reason, small = decide_amount(
        {"job_type": "hourly", "hourly_min": None, "hourly_max": 80},
        40,
        PRICING,
        rate_min=25,
    )
    assert amount == 45
    assert small is False
    assert "dentro del rango" in reason


def test_invalid_numeric_values_are_ignored() -> None:
    amount, reason, small = decide_amount(
        {"job_type": "hourly", "hourly_min": "abc", "hourly_max": "def"},
        "many",
        PRICING,
        rate_min=25,
    )
    assert amount == 45
    assert small is False
    assert "Sin tarifa" in reason

    fixed, fixed_reason, fixed_small = decide_amount(
        {"job_type": "fixed", "fixed_amount": "bad"},
        None,
        PRICING,
        rate_min=25,
    )
    assert fixed == 45
    assert fixed_small is False
    assert "monto propuesto" in fixed_reason


def test_small_hourly_clamps_to_customer_high() -> None:
    amount, reason, small = decide_amount(
        {"job_type": "hourly", "hourly_min": 15, "hourly_max": 30},
        5,
        PRICING,
        rate_min=40,
    )
    assert amount == 30
    assert small is True
    assert "reseñas" in reason
