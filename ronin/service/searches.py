"""Búsquedas guardadas, fuentes externas y ritmo de consultas."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from functools import partial
from typing import Any

from ..config import searches_of
from ..jobs import proposal_lower_bound
from ..models import Lead
from ..portals.base import (
    AUTH_NOTIFIED_KEY,
    Capability,
    Notice,
    Portal,
    PortalAuthNeeded,
    PortalError,
    PortalJobClosed,
    PortalRateLimited,
    RawJob,
    SearchBatch,
)
from ..portals.registry import CORE_SENDER, portal_context, switched_on
from .common import (
    _JOB_CLOSED_REASON,
    SearchBusy,
    SearchStats,
    ServiceError,
    _next_page,
    await_portal,
    limit_wait,
    logger,
    name_portal,
    portal_call,
    portal_guard,
)

PORTAL_FETCH_TIMEOUT_SECONDS = 1800.0
"""Tope de `fetch()` más `prefilter()` de un portal, que retienen la búsqueda.

El incluido más lento hace 5 consultas seguidas. Con los
20 s por fase de `Http`, cada una puede tardar 120 s: conexión y TLS, el reintento
de ambas, el envío y la respuesta. Son 600 s; el tope es el triple.
"""


LIMIT_STREAK_KEY = "limit_streak"
LIMIT_NOTIFIED_KEY = "rate_limit_notified"
LIMIT_NOTICE_WAIT_SECONDS = 90.0
LIMIT_NOTICE_STREAK = 3
"""Se avisa un límite si la espera es larga o si cortó estas búsquedas seguidas."""


def _checked_jobs(jobs: object, method: str) -> list[RawJob]:
    if not isinstance(jobs, list) or not all(isinstance(raw, dict) for raw in jobs):
        raise TypeError(f"{method}() no devolvió una lista de avisos")
    return jobs


async def _portal_jobs(portal: Portal) -> tuple[int, list[RawJob], int]:
    """Cuántos avisos leyó el portal, los que siguen y cuántos descartó."""

    async def read() -> tuple[int, Any, Any]:
        found = _checked_jobs(await portal.fetch(), "fetch")
        return len(found), *portal.prefilter(found)

    clock = asyncio.get_running_loop().time
    deadline = clock() + PORTAL_FETCH_TIMEOUT_SECONDS
    total, kept, dropped = await await_portal(
        read, seconds=PORTAL_FETCH_TIMEOUT_SECONDS
    )
    if clock() > deadline:
        # prefilter() es síncrono: no se puede cortar, solo contar como error.
        raise TimeoutError("el portal pasó del tope de tiempo")
    if not isinstance(dropped, int):
        raise TypeError("prefilter() no devolvió cuántos avisos descartó")
    return total, _checked_jobs(kept, "prefilter"), dropped


def render_search_stats(stats: SearchStats) -> str:
    line = f"Búsqueda «{stats.label}»: {stats.found} ofertas"
    if stats.prefiltered:
        line += f" · {stats.prefiltered} descartadas por prefiltro"
    line += f" · {stats.seen} ya vistas"
    if stats.saturated:
        line += f" · {stats.saturated} descartadas por saturación"
    line += f" · {stats.filtered} descartadas por filtros"
    if stats.filter_rules:
        detail = ", ".join(
            f"{rule}: {count}" for rule, count in stats.filter_rules.items()
        )
        line += f" ({detail})"
    line += (
        f" · {stats.score_discarded} descartada al puntuar"
        f" · {stats.stored} bajo 50"
        f" · {stats.digest} al resumen diario"
        f" · {stats.carded} tarjetas"
    )
    if stats.lane_cards:
        line += f" · {stats.lane_cards} carril reputación"
    line += f" · {stats.errors} con error"
    if stats.pending:
        noun = "pendiente" if stats.pending == 1 else "pendientes"
        line += f" · {stats.pending} {noun} para la próxima"
    line += "."
    return line


def search_worth_telling(stats: list[SearchStats]) -> bool:
    """True si salió una tarjeta. Un escaneo sin pega buena no se avisa."""
    return any(item.carded for item in stats)


def _counts_toward_cap(lead: Lead) -> bool:
    """True si quedó un puntaje y el lead no terminó en error."""
    return lead.score is not None and lead.status != "error"


def _unseen_jobs(
    find: Callable[[str, str], Lead | None], source: str, jobs: list[dict]
) -> int:
    pending = 0
    for raw in jobs:
        job_id = str(raw.get("id") or raw.get("job_id") or "")
        existing = find(source, job_id) if job_id else None
        if existing is None or existing.status == "new":
            pending += 1
    return pending


class SearchesMixin:
    def _failed_at(self, source: str, raw: dict) -> int:
        """Cuándo falló al puntuar un aviso en espera, o -1. Ordena los reintentos."""
        job_id = str(raw.get("id") or raw.get("job_id") or "")
        lead = self.known_lead(source, job_id) if job_id else None
        if lead is None or lead.status != "new":
            return -1
        return (lead.meta.get("score_retry") or {}).get("failed_at", -1)

    def _only_retries(self, source: str, rows: Sequence[RawJob]) -> bool:
        waiting = [row for row in rows if _unseen_jobs(self.known_lead, source, [row])]
        return bool(waiting) and all(
            self._failed_at(source, row) >= 0 for row in waiting
        )

    # ------------------------------------------------------------------
    # Búsquedas
    # ------------------------------------------------------------------
    def _searches_of(self, name: str) -> list[dict]:
        return searches_of(self.searches, name)

    @property
    def search_in_progress(self) -> bool:
        return self._search_lock.locked()

    async def run_searches(
        self,
        *,
        paced: bool = False,
        resume: bool = False,
        manual: bool = False,
        only: Collection[str] | None = None,
    ) -> list[Lead]:
        if self._search_lock.locked():
            raise SearchBusy()
        async with self._search_lock:
            return await self._run_searches(
                paced=paced, resume=resume, manual=manual, only=only
            )

    async def run_searches_if_idle(
        self,
        *,
        paced: bool = False,
        resume: bool = False,
        only: Collection[str] | None = None,
    ) -> list[Lead] | None:
        """Con `resume` sigue lo que un límite cortó, solo en los portales `only`.

        Una corrida programada que encuentra un reintento espera a que termine: él solo
        pasa por los portales cortados. Con otra búsqueda en curso se omite.
        """
        if self._search_resuming and not resume and not self._search_waiting:
            logger.info("reintento en curso; la búsqueda programada corre al terminar")
            self._search_waiting = True
            try:
                async with self._search_lock:
                    pass
            finally:
                self._search_waiting = False
        if self._search_lock.locked():
            logger.info("búsqueda ya en curso; se omite esta corrida")
            return None
        if not resume:
            return await self.run_searches(paced=paced, only=only)
        self._search_resuming = True
        try:
            return await self.run_searches(paced=paced, resume=True, only=only)
        finally:
            self._search_resuming = False

    def _search_ticks_per_day(self) -> int:
        interval = self.settings.search_interval_minutes
        if interval is None:
            return max(1, len(self.settings.schedule))
        try:
            start = datetime.strptime(self.settings.active_hours[0], "%H:%M")
            end = datetime.strptime(self.settings.active_hours[1], "%H:%M")
        except (IndexError, TypeError, ValueError):
            return max(1, (24 * 60) // max(1, interval))
        minutes = int((end - start).total_seconds() // 60)
        if minutes <= 0:
            minutes += 24 * 60
        return max(1, minutes // max(1, interval) + 1)

    async def _run_searches(
        self,
        *,
        paced: bool = False,
        resume: bool = False,
        manual: bool = False,
        only: Collection[str] | None = None,
    ) -> list[Lead]:
        leads: list[Lead] = []
        all_stats: list[SearchStats] = []
        problems: dict[str, Exception] = {}
        self.last_search_note = None
        for name in self.portals.names_with(Capability.SAVED_SEARCHES):
            if only is not None and name not in only:
                continue
            if not manual:
                # Esta corrida lo cubre: desde aquí ya no queda pendiente.
                self._search_retries.pop(name, None)
            if not self._searches_of(name) or not self.portal_in_use(name):
                continue
            try:
                await self._run_saved_searches(
                    self._portal(name, paced=paced),
                    leads,
                    all_stats,
                    resume=resume,
                    manual=manual,
                )
            except Exception as exc:  # noqa: BLE001
                # Los demás portales siguen; quien llamó se entera al final.
                problems[name] = exc
                if isinstance(exc, PortalRateLimited):
                    await self._note_search_problem(name, exc)
                    if not manual:
                        self._note_search_retry(name, exc)
        if not resume:
            # Al retomar no se repiten: ya corrieron en la búsqueda que se cortó.
            source_leads, source_stats = await self.run_enabled_sources(paced=paced)
            leads.extend(source_leads)
            all_stats.extend(source_stats)
        if all_stats:
            self.last_search_summary = "\n".join(
                render_search_stats(stats) for stats in all_stats
            )
        else:
            self.last_search_summary = None
        self.search_worth_telling = search_worth_telling(all_stats)
        await self._raise_portal_problems(
            problems, scheduled=None if manual else "search", asked=manual
        )
        return leads

    async def _note_search_limit(self, portal: Portal, exc: PortalRateLimited) -> None:
        """Avisa una vez un límite que corta las búsquedas y no se pasa solo.

        El portal puede tener un aviso propio para ese límite; entonces va ese.
        """
        store = portal.ctx.store
        try:
            streak = int(store.get(LIMIT_STREAK_KEY) or 0) + 1
        except ValueError:
            streak = 1
        store.set(LIMIT_STREAK_KEY, str(streak))
        wait = limit_wait(exc)
        if (
            wait is None or wait <= LIMIT_NOTICE_WAIT_SECONDS
        ) and streak < LIMIT_NOTICE_STREAK:
            return
        if await self.notify_portal_problem(exc):
            return
        label = portal.info.label
        es, en = (
            ("en la próxima búsqueda", "in the next search")
            if wait is None
            else ("desde las {until}", "from {until}")
        )
        notice = Notice(
            LIMIT_NOTIFIED_KEY,
            f"Un límite de consultas de {label} cortó la búsqueda. Sigo solo {es}; "
            "mientras tanto puede haber avisos sin revisar.",
            f"A {label} query limit cut the search short. I will continue on my own "
            f"{en}; some jobs may go unread until then.",
        )
        await self._send_notice(portal, notice, exc)

    def _search_worked(self, portal: Portal) -> None:
        """Con una búsqueda completa, el próximo problema se vuelve a avisar."""
        for key in (LIMIT_STREAK_KEY, LIMIT_NOTIFIED_KEY, AUTH_NOTIFIED_KEY):
            if portal.ctx.store.get(key, "0") != "0":
                portal.ctx.store.set(key, "0")
        self._portals_recovered("search", [portal.info.name])

    async def _run_saved_searches(
        self,
        portal: Portal,
        leads: list[Lead],
        all_stats: list[SearchStats],
        *,
        resume: bool,
        manual: bool,
    ) -> None:
        name = portal.info.name
        worked = llm_down = False
        held: list[tuple[SearchBatch, SearchStats]] = []
        with portal_guard():
            run = portal.search_run(manual=manual, resume=resume)
            batches = run.batches()
        if run.skipped:
            self.last_search_note = self._t(
                "La cuota de búsquedas no permitió correr todas las "
                "búsquedas guardadas.",
                "The search budget did not allow every saved search to run.",
            )
        while (batch := await _next_page(batches)) is not None:
            stats = SearchStats(
                label=batch.label, errors=int(batch.failed), llm_down=llm_down
            )
            all_stats.append(stats)
            problem: PortalError | None = None
            waits = (
                not llm_down
                and self._score_outage()
                and self._only_retries(name, batch.rows)
            )
            if waits:
                # Con el modelo caído hay una sola pregunta por corrida: primero va un
                # aviso que nunca falló, aunque lo traiga una búsqueda posterior.
                held.append((batch, stats))
            else:
                problem = await self._review_batch(portal, batch, stats, leads)
                llm_down = stats.llm_down
            with portal_guard():
                # Sin puntuar no cuenta como una búsqueda que no trajo nada.
                batch.finish(
                    stats.new_found, stats.errors + stats.pending + waits, problem
                )
            if problem is not None:
                raise problem
            worked = worked or stats.errors == 0
        for batch, stats in held:
            stats.llm_down = llm_down
            problem = await self._review_batch(portal, batch, stats, leads)
            llm_down = stats.llm_down
            if problem is not None:
                raise problem
        if worked:
            self._search_worked(portal)

    async def _review_batch(
        self,
        portal: Portal,
        batch: SearchBatch,
        stats: SearchStats,
        leads: list[Lead],
    ) -> PortalError | None:
        """Devuelve el problema del portal que corta la corrida, si lo hay."""
        try:
            leads.extend(await self._ingest_batch(portal, batch, stats))
        except (PortalAuthNeeded, PortalRateLimited) as exc:
            return exc
        except PortalError as exc:
            stats.errors += 1
            logger.warning(
                "busqueda guardada falló portal=%s name=%s tipo=%s",
                portal.info.name,
                batch.name,
                type(exc).__name__,
            )
        return None

    async def run_enabled_sources(
        self, *, paced: bool = False
    ) -> tuple[list[Lead], list[SearchStats]]:
        leads: list[Lead] = []
        stats_list: list[SearchStats] = []
        for name, config in self.sources.items():
            if not switched_on(self.sources, name):
                continue
            if Capability.SAVED_SEARCHES in self.portals.traits(name).capabilities:
                continue
            source_leads, stats = await self._run_source(name, config)
            leads.extend(source_leads)
            stats_list.append(stats)
        return leads, stats_list

    async def run_source_now(self, name: str) -> list[Lead]:
        if self._search_lock.locked():
            raise SearchBusy()
        async with self._search_lock:
            return await self._run_source_now(name)

    async def _run_source_now(self, name: str) -> list[Lead]:
        config = self.check_source(name)
        leads, stats = await self._run_source(name, config)
        self.last_search_summary = render_search_stats(stats)
        self.search_worth_telling = search_worth_telling([stats])
        return leads

    def _portal(
        self, name: str, config: dict | None = None, *, paced: bool = False
    ) -> Portal:
        portal = self.portals.get(name)
        if portal is None:
            raise ServiceError(
                self._t(f"fuente desconocida: {name}", f"unknown source: {name}")
            )
        config = dict(self.sources.get(name) or {} if config is None else config)
        if Capability.SAVED_SEARCHES in portal.info.capabilities:
            config["searches"] = self._searches_of(name)
            config["defaults"] = self.search_defaults
        context = portal_context(
            portal.info,
            config=config,
            config_dir=self.settings.config_dir,
            http=self.http,
            clock=self.clock,
            db=self.db,
            session_dir=self.settings.data_dir,
            paced=paced,
            interval_minutes=self.settings.search_interval_minutes,
            ticks_per_day=self._search_ticks_per_day(),
            client=self.upwork if name == CORE_SENDER else None,
            language=self.settings.ui_language,
        )
        with portal_guard():
            return portal(context)

    async def _run_source(
        self, name: str, config: dict
    ) -> tuple[list[Lead], SearchStats]:
        stats = SearchStats(label=self.portals.label(name))
        leads: list[Lead] = []
        try:
            portal = self._portal(name, config)
            max_new = int(config.get("max_new_per_run", 15))
            stats.found, jobs, stats.prefiltered = await _portal_jobs(portal)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fuente %s falló: %s", name, type(exc).__name__)
            stats.errors += 1
            if isinstance(exc, PortalError):
                await self._note_search_problem(name, exc)
            return leads, stats
        self._search_worked(portal)
        max_age_hours = config.get("max_age_hours")
        scored = 0
        jobs = sorted(jobs, key=partial(self._failed_at, name))
        for index, raw in enumerate(jobs):
            job_id = str(raw.get("id") or "")
            existing = self.known_lead(name, job_id) if job_id else None
            if existing is not None and existing.status != "new":
                stats.seen += 1
                continue
            if existing is None and scored >= max_new:
                stats.pending += 1
                continue
            try:
                lead = await self.ingest_job(
                    raw,
                    source=name,
                    stats=stats,
                    max_age_hours=max_age_hours,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "fuente %s error al ingerir job=%s tipo=%s",
                    name,
                    job_id,
                    type(exc).__name__,
                )
                stats.errors += 1
                continue
            leads.append(lead)
            if existing is None and _counts_toward_cap(lead):
                scored += 1
            if stats.llm_down:
                stats.pending += _unseen_jobs(self.known_lead, name, jobs[index + 1 :])
                break
        return leads, stats

    async def _note_search_problem(self, name: str, exc: PortalError) -> None:
        """Avisa sin detener la búsqueda, aunque el aviso no se pueda enviar."""
        name_portal(exc, name)
        try:
            if isinstance(exc, PortalRateLimited):
                await self._note_search_limit(self._portal(name), exc)
            else:
                await self.notify_portal_problem(exc)
        except Exception as failure:  # noqa: BLE001
            logger.warning(
                "aviso del portal %s falló: %s", name, type(failure).__name__
            )

    async def search_query(self, query: str, *, paced: bool = False) -> list[Lead]:
        if self._search_lock.locked():
            raise SearchBusy()
        async with self._search_lock:
            return await self._search_query(query, paced=paced)

    async def _search_query(self, query: str, *, paced: bool = False) -> list[Lead]:
        self.last_search_note = None
        leads: list[Lead] = []
        all_stats: list[SearchStats] = []
        problems: dict[str, Exception] = {}
        names = self._portals_in_use(Capability.QUERY)
        if not names:
            raise ServiceError(self._no_query_text())
        for name in names:
            try:
                portal = self._portal(name, paced=paced)
                batch = await portal_call(partial(portal.query, query))
                logger.info("busqueda query=%s encontrados=%d", query, len(batch.rows))
                stats = SearchStats(label=batch.label)
                leads.extend(await self._ingest_batch(portal, batch, stats))
                all_stats.append(stats)
            except Exception as exc:  # noqa: BLE001
                problems[name] = exc
        if all_stats:
            self.last_search_summary = "\n".join(
                render_search_stats(stats) for stats in all_stats
            )
            self.search_worth_telling = search_worth_telling(all_stats)
        await self._raise_portal_problems(problems, asked=True)
        return leads

    def _no_query_text(self) -> str:
        names = self.search_commands()
        text = self._t(
            "ningún portal en uso busca por texto", "no portal in use searches by text"
        )
        if not names:
            return text + self._t(
                "; prende uno con `sources.<portal>.enabled: true` en searches.yaml",
                "; turn one on with `sources.<portal>.enabled: true` in searches.yaml",
            )
        commands = ", ".join(f"/{name}" for name in names)
        text += self._t(
            f"; usa sus comandos: {commands}", f"; use their commands: {commands}"
        )
        keys = (self._words_key(name) for name in names)
        words = ", ".join(dict.fromkeys(f"`{key}`" for key in keys if key))
        if words:
            text += self._t(
                f". Las palabras que buscan se cambian en searches.yaml: {words}",
                f". The words they search are set in searches.yaml: {words}",
            )
        return text

    def _words_key(self, name: str) -> str:
        """Dónde van en searches.yaml las palabras del portal; vacío si no usa."""
        info = self.portals.get(name).info
        if Capability.SAVED_SEARCHES in info.capabilities:
            return "searches"
        return f"sources.{name}.queries" if "queries" in info.config_keys else ""

    def check_source(self, name: str) -> dict:
        """La configuración de la fuente; ServiceError si no tiene."""
        config = self.sources.get(name)
        if not config:
            raise ServiceError(
                self._t(
                    f"la fuente {name} no está configurada",
                    f"source {name} is not configured",
                )
            )
        return config

    def fixed_search_text(self, name: str) -> str:
        """Lo que se responde a `/<portal> palabras`: ese texto no se usa."""
        if Capability.QUERY in self.portals.get(name).info.capabilities:
            return self._t(
                f"/{name} no lleva texto; para buscar palabras usa /buscar <texto>.",
                f"/{name} takes no text; to search for words use /buscar <text>.",
            )
        key = self._words_key(name)
        if key:
            return self._t(
                f"/{name} no busca el texto que escribas: busca las palabras de "
                f"`{key}` en searches.yaml.",
                f"/{name} does not search the text you type: it searches the words in "
                f"`{key}` in searches.yaml.",
            )
        return self._t(
            f"/{name} no busca el texto que escribas: trae los avisos del portal según "
            f"`sources.{name}` en searches.yaml.",
            f"/{name} does not search the text you type: it brings the portal's posts "
            f"as set in `sources.{name}` in searches.yaml.",
        )

    async def _ingest_batch(
        self, portal: Portal, batch: SearchBatch, stats: SearchStats
    ) -> list[Lead]:
        return await self._ingest_rows(
            batch.rows,
            portal=portal,
            payment_verified=batch.payment_verified,
            stats=stats,
            search_name=batch.name,
            proposals_max=batch.proposals_max,
        )

    async def _ingest_rows(
        self,
        rows: Sequence[RawJob],
        *,
        portal: Portal,
        payment_verified: bool,
        stats: SearchStats,
        search_name: str | None = None,
        proposals_max: int | None = None,
    ) -> list[Lead]:
        source = portal.info.name
        has_detail = Capability.FETCH_JOB in portal.info.capabilities
        leads: list[Lead] = []

        # Los reintentos van al final. Entre los demás, primero los menos disputados y,
        # dentro de cada grupo, en el orden en que llegaron.
        def order(row: dict) -> tuple[int, int]:
            low = proposal_lower_bound(row.get("proposals_tier"))
            group = 1 if low is None else 0 if low < 10 else 2 if low >= 20 else 1
            return self._failed_at(source, row), group

        ordered = sorted(rows, key=order)
        for index, row in enumerate(ordered):
            if stats.llm_down:
                # Ni leer el detalle: gastaría cuota del portal sin poder puntuar.
                rest = ordered[index:]
                stats.found += len(rest)
                stats.pending += _unseen_jobs(self.known_lead, source, rest)
                break
            stats.found += 1
            job_id = str(row.get("id") or row.get("job_id") or "")
            if not job_id:
                stats.seen += 1
                continue
            existing = self.known_lead(source, job_id)
            if existing is not None and existing.meta.get("invited"):
                stats.seen += 1
                continue
            if existing is not None and existing.status != "new":
                stats.seen += 1
                continue
            tier_lower = proposal_lower_bound(row.get("proposals_tier"))
            if (
                proposals_max is not None
                and tier_lower is not None
                and tier_lower > proposals_max
            ):
                stats.saturated += 1
                continue
            try:
                detail = (
                    await portal_call(partial(portal.get_job, job_id))
                    if has_detail
                    else {}
                )
            except (PortalAuthNeeded, PortalRateLimited):
                raise
            except PortalJobClosed:
                existing = self.known_lead(source, job_id)
                if existing is None:
                    existing = Lead(
                        id=None,
                        source=source,
                        job_id=job_id,
                        title=str(row.get("title") or ""),
                        url=row.get("url"),
                    )
                    self.db.add_lead(existing)
                existing.decision = "discard"
                existing.discard_reason = self._shown(_JOB_CLOSED_REASON)
                if existing.status != "discarded":
                    self.db.set_status(existing, "discarded")
                else:
                    self.db.update_lead(existing)
                logger.info(
                    "lead descartado lead=%s job=%s motivo=%s",
                    existing.id,
                    existing.job_id,
                    _JOB_CLOSED_REASON,
                )
                stats.seen += 1
                leads.append(existing)
                continue
            except PortalError:
                detail = {}
            merged = {**row, **detail}
            merged.setdefault("id", job_id)
            leads.append(
                await self.ingest_job(
                    merged,
                    source=source,
                    payment_verified=payment_verified,
                    stats=stats,
                    search_name=search_name,
                )
            )
        return leads
