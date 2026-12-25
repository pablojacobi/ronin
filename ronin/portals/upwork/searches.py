"""Búsquedas guardadas: turnos, espera creciente, cuota diaria y páginas."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from ...config import SMART_SEARCH_KEYS
from ..base import (
    PortalAuthNeeded,
    PortalContext,
    PortalError,
    PortalRateLimited,
    SearchBatch,
    SearchRun,
)
from .client import LocalRateLimit, UpworkClient, UpworkError
from .ratelimit import DAILY

logger = logging.getLogger("ronin.service")

PAGE_LIMIT = 10
MAX_PAGES = 3
META_KEYS = frozenset({"name", "action", "mode", "days_posted", "pages", "lane"})

STATE_KEY = "search_state:"
CYCLE_KEY = "search_cycle"
RESTART = "restart"
"""En `CYCLE_KEY`: se retoma con una corrida nueva, a la hora de la que se cortó."""
QUOTA_PAUSED_KEY = "search_quota_paused"

DEFAULT_INTERVAL_MINUTES = 45
MAX_BACKOFF_MINUTES = 240

DAILY_BUDGET = DAILY["search"][1]
BUDGET_HEADROOM = 0.9
PAUSE_MAX_WAIT_SECONDS = 90.0


def search_action(spec: Mapping[str, Any]) -> str:
    action = spec.get("action", "search")
    return str(action) if action in {"search", "smart_search"} else "search"


def search_pages(spec: Mapping[str, Any]) -> int:
    pages = spec.get("pages", 1)
    if isinstance(pages, bool) or not isinstance(pages, int):
        return 1
    return max(1, min(pages, MAX_PAGES))


def search_identity(spec: Mapping[str, Any]) -> str:
    name = spec.get("name")
    if name not in (None, ""):
        return str(name)
    return json.dumps(spec, sort_keys=True, ensure_ascii=False, default=str)


def proposals_limit(params: Mapping[str, Any]) -> int | None:
    value = params.get("proposals_max")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def limit_window(exc: LocalRateLimit) -> str:
    if exc.retry_after > 3600:
        return "diaria"
    if exc.retry_after > 60:
        return "por hora"
    return "por minuto"


def _count(state: Mapping[str, Any], key: str) -> int:
    try:
        return max(0, int(state.get(key, 0)))
    except (TypeError, ValueError):
        return 0


def _time(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    if when.tzinfo is None:
        return when.replace(tzinfo=UTC)
    return when.astimezone(UTC)


class SavedSearches(SearchRun):
    def __init__(
        self,
        ctx: PortalContext,
        client: UpworkClient,
        *,
        manual: bool = False,
        resume: bool = False,
    ) -> None:
        self.ctx = ctx
        self.client = client
        self.manual = manual
        self.searches: list[dict] = list(ctx.config.get("searches") or [])
        self.defaults: dict = dict(ctx.config.get("defaults") or {})
        self.started = ctx.clock()
        self.position = 0
        self._any_ok = False
        if resume:
            if self._load_cycle():
                return
            if not ctx.store.get(CYCLE_KEY):
                # Ningún límite cortó una corrida: no hay nada que retomar.
                self.cycle: list[int] = []
                return
            self.started = self._cut_at() or self.started
        self.cycle = self.due()
        if manual:
            self.skipped = len(self.searches) - len(self.cycle)
        else:
            self._save_cycle()

    # Turnos y cuota
    def state(self, spec: Mapping[str, Any]) -> dict:
        try:
            state = json.loads(
                self.ctx.store.get(STATE_KEY + search_identity(spec)) or "{}"
            )
        except (TypeError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def interval_minutes(self, state: Mapping[str, Any]) -> int:
        base = self.ctx.interval_minutes or DEFAULT_INTERVAL_MINUTES
        exponent = min(_count(state, "failures"), 10)
        return min(base * (2**exponent), MAX_BACKOFF_MINUTES)

    def headroom(self) -> int:
        since = self.ctx.clock() - timedelta(hours=24)
        used = self.client.db.search_calls_since(since)
        return max(0, int(DAILY_BUDGET * BUDGET_HEADROOM) - used)

    def tick_budget(self) -> int:
        per_tick = max(1, int(DAILY_BUDGET * BUDGET_HEADROOM / self.ctx.ticks_per_day))
        return max(0, min(per_tick, self.headroom()))

    def due(self) -> list[int]:
        """Posiciones de las búsquedas que tocan, de la más atrasada a la menos."""
        now = self.ctx.clock()
        ranked: list[tuple[float, int, int]] = []
        for index, spec in enumerate(self.searches):
            state = self.state(spec)
            interval = self.interval_minutes(state)
            last_run = _time(state.get("last_run"))
            if not self.manual and last_run is not None:
                grace = timedelta(minutes=min(5.0, interval * 0.1))
                if now + grace < last_run + timedelta(minutes=interval):
                    continue
            if last_run is None:
                overdue = float("inf")
            else:
                overdue = (now - last_run).total_seconds() / (interval * 60)
            ranked.append((-overdue, -_count(state, "last_new"), index))
        budget = self.headroom() if self.manual else self.tick_budget()
        spent = 0
        cycle: list[int] = []
        for *_, index in sorted(ranked):
            pages = search_pages(self.searches[index])
            if spent + pages > budget:
                continue
            spent += pages
            cycle.append(index)
        return cycle

    def record(
        self,
        spec: Mapping[str, Any],
        new_found: int,
        errors: int = 0,
        *,
        count_failure: bool = True,
    ) -> None:
        state = self.state(spec)
        failures = _count(state, "failures")
        if new_found > 0:
            failures = 0
        elif count_failure and errors == 0:
            failures += 1
        state["failures"] = failures
        state["last_run"] = self.started.isoformat()
        state["last_new"] = int(new_found)
        self.ctx.store.set(
            STATE_KEY + search_identity(spec), json.dumps(state, ensure_ascii=False)
        )

    # Corrida a medias, para retomarla después de un límite
    def _load_cycle(self) -> bool:
        try:
            saved = json.loads(self.ctx.store.get(CYCLE_KEY) or "null")
            started = _time(saved["started"])
            cycle = [int(index) for index in saved["cycle"]]
            position = int(saved["position"])
        except (KeyError, TypeError, ValueError):
            return False
        total = len(self.searches)
        if started is None or not all(0 <= index < total for index in cycle):
            return False
        self.started, self.cycle, self.position = started, cycle, position
        return True

    def _cut_at(self) -> datetime | None:
        """Cuándo empezó la corrida que un límite cortó.

        Con la hora del reintento, la búsqueda programada siguiente no las vería
        vencidas y se las saltaría.
        """
        try:
            saved = json.loads(self.ctx.store.get(CYCLE_KEY) or "null")
            return _time(saved[RESTART])
        except (KeyError, TypeError, ValueError):
            return None

    def _save_cycle(self) -> None:
        if self.manual:
            return
        saved = {
            "started": self.started.isoformat(),
            "cycle": self.cycle,
            "position": self.position,
        }
        self.ctx.store.set(CYCLE_KEY, json.dumps(saved))

    def _drop_cycle(self) -> None:
        if not self.manual:
            self.ctx.store.set(CYCLE_KEY, "")

    def _abandon_cycle(self, exc: PortalError) -> None:
        """Un límite de Upwork deja pedida una corrida nueva; una sesión vencida, no."""
        if isinstance(exc, PortalAuthNeeded):
            self._drop_cycle()
        elif not self.manual:
            saved = {RESTART: self.started.isoformat()}
            self.ctx.store.set(CYCLE_KEY, json.dumps(saved))

    # Consultas
    def params(self, spec: Mapping[str, Any], action: str) -> dict:
        params = {
            **self.defaults,
            **{key: value for key, value in spec.items() if key not in META_KEYS},
        }
        if action == "smart_search":
            params = {k: v for k, v in params.items() if k in SMART_SEARCH_KEYS}
            params["mode"] = spec.get("mode") or "best_match"
            if "days_posted" in spec:
                params["days_posted"] = spec["days_posted"]
        limit = params.get("limit", PAGE_LIMIT)
        if isinstance(limit, bool) or not isinstance(limit, int):
            limit = PAGE_LIMIT
        params["limit"] = max(1, min(limit, PAGE_LIMIT))
        return params

    async def read_pages(
        self, action: str, params: dict, pages: int, *, name: str | None = None
    ) -> list[dict]:
        rows: list[dict] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for page_index in range(pages):
            page_params = dict(params)
            if cursor:
                page_params["cursor"] = cursor
            read = (
                self.client.smart_search_page
                if action == "smart_search"
                else self.client.search_jobs_page
            )
            try:
                self.client._pending_search_name = name
                page_rows, next_cursor = await read(
                    page_params,
                    paced=self.ctx.paced,
                    expect_cursor=pages > 1 and page_index == 0,
                )
            except (PortalRateLimited, PortalAuthNeeded):
                raise
            except UpworkError as exc:
                if page_index == 0:
                    raise
                logger.warning(
                    "busqueda pagina falló name=%s action=%s pagina=%d code=%s",
                    name,
                    action,
                    page_index + 1,
                    exc.code or "",
                )
                break
            if not page_rows:
                break
            rows.extend(page_rows)
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return rows

    def _finish(
        self, spec: dict, new_found: int, errors: int, exc: PortalError | None
    ) -> None:
        if exc is not None and not isinstance(exc, LocalRateLimit):
            self._abandon_cycle(exc)
            return
        # Un límite local corta la revisión, pero la búsqueda ya se hizo.
        self.record(spec, new_found, errors, count_failure=exc is None)
        self.position += 1
        self._any_ok = self._any_ok or errors == 0
        self._save_cycle()
        if exc is not None:
            self._log_limit(exc)

    def _log_limit(self, exc: LocalRateLimit) -> None:
        logger.info(
            "ciclo de busquedas detenido por limite local ventana=%s "
            "retry_after=%.0f restantes=%d",
            limit_window(exc),
            exc.retry_after,
            len(self.cycle) - self.position,
        )

    async def batches(self) -> AsyncIterator[SearchBatch]:
        while self.position < len(self.cycle):
            spec = self.searches[self.cycle[self.position]]
            name = spec.get("name")
            action = search_action(spec)
            params = self.params(spec, action)
            rows: list[dict] = []
            failed = False
            try:
                rows = await self.read_pages(
                    action, params, search_pages(spec), name=name
                )
            except LocalRateLimit as exc:
                self._log_limit(exc)
                raise
            except (PortalRateLimited, PortalAuthNeeded) as exc:
                self._abandon_cycle(exc)
                raise
            except UpworkError as exc:
                failed = True
                logger.warning(
                    "busqueda guardada falló name=%s action=%s code=%s",
                    name,
                    action,
                    exc.code or "",
                )
            else:
                logger.info(
                    "busqueda guardada name=%s action=%s query=%s encontrados=%d",
                    name,
                    action,
                    params.get("query"),
                    len(rows),
                )
            yield SearchBatch(
                label=str(name or params.get("query") or params.get("title") or ""),
                name=name,
                rows=rows,
                payment_verified=bool(params.get("verified_payment_only")),
                proposals_max=proposals_limit({**self.defaults, **spec}),
                failed=failed,
                finish=lambda new, errors, exc=None, spec=spec: self._finish(
                    spec, new, errors, exc
                ),
            )
        self._drop_cycle()
        if self._any_ok:
            self.ctx.store.set(QUOTA_PAUSED_KEY, "0")
