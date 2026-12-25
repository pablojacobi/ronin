from __future__ import annotations

import pytest

from ronin.portals.upwork.ratelimit import MAX_WAIT_SECONDS, LocalRateLimit, RateLimiter


def test_record_counts_toward_window() -> None:
    limiter = RateLimiter(clock=lambda: 0.0)
    for _ in range(15):
        limiter.record("search")
    with pytest.raises(LocalRateLimit) as error:
        limiter.acquire("search")
    assert error.value.category == "search"
    assert error.value.retry_after == error.value.wait_seconds
    assert error.value.retry_after > 0


def test_wait_returns_waited_time() -> None:
    now = [0.0]

    async def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    for _ in range(15):
        limiter.record("search")
    assert limiter._wait("search", 0.0) > 0


def test_hourly_cap_applies_after_the_minute_window() -> None:
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    for _ in range(250):
        limiter.record("read")
        now[0] += 3.1

    with pytest.raises(LocalRateLimit) as error:
        limiter.acquire("read")

    assert error.value.category == "read"
    assert error.value.wait_seconds > 1000


def test_daily_cap_applies_after_the_hour_window() -> None:
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    for _ in range(750):
        limiter.record("read")
        now[0] += 60.0

    with pytest.raises(LocalRateLimit) as error:
        limiter.acquire("read")

    assert error.value.category == "read"
    assert error.value.wait_seconds > 3600


def test_wait_raises_instead_of_sleeping_past_the_bound_when_daily_cap_binds() -> None:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    for _ in range(750):
        limiter.record("read")
        now[0] += 60.0

    with pytest.raises(LocalRateLimit) as error:
        asyncio_run(limiter.wait("read"))

    assert error.value.category == "read"
    assert error.value.retry_after > MAX_WAIT_SECONDS
    assert slept == []


def _fill_hour_window(limiter: RateLimiter, now, oldest_offset: float) -> None:
    now[0] = -oldest_offset
    limiter.record("read")
    now[0] = 0.0
    for _ in range(249):
        limiter.record("read")


def test_wait_sleeps_when_the_hourly_wait_is_under_the_bound() -> None:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    _fill_hour_window(limiter, now, 3511.0)

    waited = asyncio_run(limiter.wait("read"))

    assert 88.0 <= waited <= MAX_WAIT_SECONDS
    assert slept
    assert all(seconds <= MAX_WAIT_SECONDS for seconds in slept)


def test_wait_raises_when_the_hourly_wait_exceeds_the_bound() -> None:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    _fill_hour_window(limiter, now, 3509.0)

    with pytest.raises(LocalRateLimit) as error:
        asyncio_run(limiter.wait("read"))

    assert error.value.category == "read"
    assert error.value.retry_after > MAX_WAIT_SECONDS
    assert slept == []


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
