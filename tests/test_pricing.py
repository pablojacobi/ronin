from __future__ import annotations

import pytest

from ronin import pricing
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


@pytest.mark.parametrize(
    "value", [0, 1, 45, 45.0, 45.5, 750.25, 1500, 1500.0, 99999.5, 999999.0, 0.5, 1e-07]
)
def test_ordinary_amount_prints_as_before(value) -> None:
    assert pricing.amount_text(value) == f"{value:g}"


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (1234567.5, "1234567.5"),
        (1000000, "1000000"),
        (2500000.0, "2500000"),
        (12345.678, "12345.678"),
        (12345678901234567, "12345678901234567"),
        (1e15, "1000000000000000"),
        (1e22, "1e+22"),
    ],
)
def test_amount_is_printed_exactly(value, text) -> None:
    assert pricing.amount_text(value) == text
    assert type(value)(text) == value


@pytest.mark.parametrize("lane", [False, True])
@pytest.mark.parametrize("floor", [17.33, 17.5, 44.01, 45.5])
@pytest.mark.parametrize("hours", [None, 5, 60])
@pytest.mark.parametrize(
    "job", [_hourly(None, None), _hourly(10, 90), _hourly(None, 90), _fixed(None)]
)
def test_an_offer_is_never_below_a_floor_with_cents(job, hours, floor, lane) -> None:
    pricing_ = {**PRICING, "floor_hourly": floor}
    got, _, _ = decide_amount(job, hours, pricing_, rate_min=10, lane=lane)
    assert got >= floor


def test_a_floor_with_cents_wins_over_the_cents_of_the_client() -> None:
    pricing_ = {**PRICING, "floor_hourly": 17.33}
    for lane in (False, True):
        job = _hourly(None, 17.4)
        assert decide_amount(job, 60, pricing_, rate_min=10, lane=lane)[0] == 18
    # Un trabajo pequeño puede bajar de la base, no de la tarifa mínima.
    assert decide_amount(_hourly(5, 12.4), 5, pricing_, rate_min=12.3)[0] == 13


def test_the_reason_names_the_raised_amount() -> None:
    pricing_ = {**PRICING, "floor_hourly": 17.33}
    _, reason, _ = decide_amount(_hourly(10, 90), 60, pricing_, rate_min=10)
    assert "Tarifa 18 USD/h" in reason


@pytest.mark.parametrize("floor", [17.33, 17.5, 17.8])
@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize(
    ("low", "high", "hours"),
    [
        (None, None, 60),
        (10, 90, 5),
        (10, 90, 60),
        (10, 12, 60),
        (10, None, 60),
        (17.6, 90, 60),
        (5, 12.4, 5),
    ],
)
def test_with_cents_in_the_floor_the_reason_names_the_offer(
    floor, language, low, high, hours
) -> None:
    pricing_ = {**PRICING, "floor_hourly": floor}
    amount, reason, _ = decide_amount(
        _hourly(low, high), hours, pricing_, rate_min=10, language=language
    )
    assert f"{amount} USD/h" in reason
    assert str(floor) not in reason


def test_with_a_whole_floor_the_reason_keeps_the_cents_of_the_client() -> None:
    pricing_ = {**PRICING, "floor_hourly": 17}
    amount, reason, _ = decide_amount(_hourly(25.5, 90), 60, pricing_, rate_min=10)
    assert amount == 26
    assert reason == "Tarifa 25.5 USD/h dentro del rango del cliente."
