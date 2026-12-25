"""Limitador de tasa del lado del cliente por categoría de Upwork."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable

from ..base import PortalRateLimited

WINDOWS: dict[str, tuple[int, int]] = {
    "search": (60, 15),
    "read": (60, 20),
    "proposals": (60, 20),
}
DAILY: dict[str, tuple[int, int]] = {
    "search": (86400, 750),
    "read": (86400, 750),
    "proposals": (86400, 150),
}
HOURLY: dict[str, tuple[int, int]] = {
    "search": (3600, 150),
    "read": (3600, 250),
    "proposals": (3600, 60),
}

# Upper bound for `RateLimiter.wait`: above it fail instead of sleeping.
# 90 s always lets the minute window through (waits <= 60 s) and cuts any
# hour or day wait, which could last thousands of seconds.
MAX_WAIT_SECONDS = 90.0


class LocalRateLimit(PortalRateLimited):
    portal = "upwork"
    local = True

    def __init__(self, wait_seconds: float, category: str) -> None:
        super().__init__(
            f"límite local de {category}: esperar {wait_seconds:.0f}s",
            f"local {category} limit: wait {wait_seconds:.0f}s",
            wait_seconds=float(wait_seconds),
        )
        self.category = category
        self.retry_after = self.wait_seconds


class RateLimiter:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.clock = clock
        self.sleep = sleep or asyncio.sleep
        self._events: dict[str, deque[float]] = {
            "search": deque(),
            "read": deque(),
            "proposals": deque(),
        }

    def _wait(self, category: str, now: float) -> float:
        limits = [WINDOWS[category], HOURLY[category], DAILY[category]]
        events = self._events[category]
        longest = max(window for window, _ in limits)
        while events and events[0] <= now - longest:
            events.popleft()
        wait = 0.0
        for window, count in limits:
            inside = [moment for moment in events if moment > now - window]
            if len(inside) >= count:
                wait = max(wait, window - (now - inside[0]) + 0.001)
        return wait

    def acquire(self, category: str) -> None:
        now = self.clock()
        wait = self._wait(category, now)
        if wait > 0:
            raise LocalRateLimit(wait, category)
        self._events[category].append(now)

    async def wait(self, category: str) -> float:
        """Espera lo necesario para respetar los presupuestos y registra."""
        waited = 0.0
        while True:
            delay = self._wait(category, self.clock())
            if delay <= 0:
                break
            if delay > MAX_WAIT_SECONDS:
                raise LocalRateLimit(delay, category)
            waited += delay
            await self.sleep(delay)
        self._events[category].append(self.clock())
        return waited

    def record(self, category: str) -> None:
        self._events[category].append(self.clock())
