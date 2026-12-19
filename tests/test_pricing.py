from __future__ import annotations

import pytest

from ronin.pricing import decide_amount

PRICING = {"floor_hourly": 45, "small_job_hours_max": 20, "small_fixed_budget_max": 500}


def _hourly(low, high):
    return {"job_type": "hourly", "hourly_min": low, "hourly_max": high}


def _fixed(amount):
    return {"job_type": "fixed", "fixed_amount": amount}


@pytest.mark.parametrize(
    ("job", "hours", "amount", "small"),
    [
        (_hourly(25, 29), 14, 29, True),
        (_hourly(30, 60), 10, 45, True),
        (_hourly(20, 30), None, 30, True),
        (_hourly(50, 80), 40, 50, False),
        (_fixed(200), None, 200, True),
        (_fixed(2000), None, 2000, False),
        (_hourly(None, None), None, 45, False),
        (_hourly(None, 28), 10, 28, True),
        (_hourly(26, None), 10, 26, True),
        (_hourly(30, 40), 40, 45, False),
    ],
)
def test_decide_amount(job, hours, amount, small) -> None:
    got, reason, is_small = decide_amount(job, hours, PRICING, rate_min=25)
    assert got == amount
    assert is_small is small
    assert reason


def test_fixed_without_budget_uses_llm_amount() -> None:
    got, _, _ = decide_amount(
        _fixed(None), None, PRICING, rate_min=25, llm_amount=321.4
    )
    assert got == 321
