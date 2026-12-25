"""Qué se hace cuando falla un portal: reintento, aviso al dueño y texto limpio."""

from __future__ import annotations

import json
import math
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta

from ..portals.base import PortalAuthNeeded, PortalError, PortalRateLimited
from ..portals.registry import switch_problem
from .common import (
    ServiceError,
    _mark,
    _portal_value,
    _sha,
    limit_is_local,
    limit_wait,
    log_failure,
    logger,
    name_portal,
)
from .portal_send import PortalSendMixin

FAILURE_TOLD_KEY = "failure_told:"
FAILURE_REPEAT = timedelta(hours=24)
"""Un fallo que dura se vuelve a avisar recién después de este plazo."""

RETRY_MAX_WAIT_SECONDS = 86_400.0
RETRY_TOGETHER = timedelta(seconds=5)
"""Los portales que esperan casi lo mismo se retoman en un solo reintento."""
RETRY_AGAIN = timedelta(seconds=60)
"""Lo que espera un reintento que encontró otra búsqueda en curso."""

_OPERATIONS = {
    "search": ("la búsqueda", "the search"),
    "invitations": ("las invitaciones", "the invitations"),
    "replies": ("las respuestas de clientes", "the client replies"),
}


def _failure_kind(exc: Exception) -> str:
    """Distingue un fallo de otro sin su texto, que puede cambiar en cada vuelta."""
    code = _portal_value(lambda: str(getattr(exc, "code", None) or ""))
    return _sha(f"{type(exc).__name__}:{code}")[:16]


class PortalFailuresMixin:
    # Reintentos: viven en memoria, igual que el trabajo que los corre.
    def _note_search_retry(self, name: str, exc: PortalRateLimited) -> None:
        # Una espera mayor, o que no se conoce, la toma la búsqueda siguiente.
        wait = limit_wait(exc)
        if wait is not None and wait <= RETRY_MAX_WAIT_SECONDS:
            due = self.clock() + timedelta(seconds=max(1.0, wait))
            self._search_retries[name] = due

    def search_retry_wait(self) -> float | None:
        """Segundos hasta retomar el portal cortado que espera menos, si hay uno."""
        if not self._search_retries:
            return None
        due = min(self._search_retries.values())
        return max(1.0, (due - self.clock()).total_seconds())

    def take_search_retries(self) -> frozenset[str]:
        """Los portales cortados que toca retomar ahora. Los demás siguen esperando.

        Cada uno sigue pendiente hasta que su búsqueda empieza. Si no llega a empezar,
        se intenta de nuevo en `RETRY_AGAIN`. Con otra búsqueda en curso no hay ninguno.
        """
        if not self._search_retries:
            return frozenset()
        now = self.clock()
        until = max(now, min(self._search_retries.values())) + RETRY_TOGETHER
        names = {name for name, due in self._search_retries.items() if due <= until}
        for name in names:
            due = self._search_retries[name]
            self._search_retries[name] = max(due, now + RETRY_AGAIN)
        return frozenset() if self.search_in_progress else frozenset(names)

    def portal_error_text(self, exc: Exception) -> str:
        """El texto de un error, en el idioma del dueño, para mostrarlo o guardarlo.

        El de un portal va sin sus secretos ni datos de contacto. No va al log.
        """
        if not isinstance(exc, PortalError):
            return self._shown(exc)
        portal = _portal_value(lambda: self._portal(exc.portal))
        if portal is None:
            return type(exc).__name__
        return PortalSendMixin._portal_error_text(portal, exc)

    async def _tell_portal_problem(self, name: str, exc: PortalError) -> None:
        """Avisa lo que el portal pide, sin que un aviso que falle detenga nada."""
        name_portal(exc, name)
        try:
            await self.notify_portal_problem(exc)
        except Exception as failure:  # noqa: BLE001
            logger.warning(
                "aviso del portal %s falló: %s", name, type(failure).__name__
            )

    async def _raise_portal_problems(
        self,
        problems: Mapping[str, Exception],
        *,
        scheduled: str | None = None,
        asked: bool = False,
    ) -> None:
        """Avisa y registra lo que falló en cada portal y lanza uno, si hubo.

        Con `asked` el dueño espera una respuesta, y la da quien reciba el error: si
        fallaron varios portales, es un `ServiceError` que los nombra a todos.

        Va primero el límite que espera menos. `scheduled` es la operación de una
        corrida programada: sus fallos se avisan aquí, porque solo se lanza uno.
        """
        limits = [e for e in problems.values() if isinstance(e, PortalRateLimited)]
        chosen = min(
            limits,
            key=lambda exc: math.inf if (wait := limit_wait(exc)) is None else wait,
            default=next(iter(problems.values()), None),
        )
        several = asked and len(problems) > 1
        answered = chosen if asked and not several else None
        for name, exc in problems.items():
            if isinstance(exc, PortalError):
                name_portal(exc, name)
                if not (exc is answered and isinstance(exc, PortalAuthNeeded)):
                    await self._tell_portal_problem(name, exc)
            if scheduled and not isinstance(exc, (PortalAuthNeeded, PortalRateLimited)):
                _mark(exc, told=True)
                await self._tell_failure(scheduled, name, exc)
            if several and not isinstance(exc, (PortalError, ServiceError)):
                log_failure(logger, f"error inesperado en el portal {name}", exc)
            elif several or exc is not chosen:
                logger.warning("portal %s falló: %s", name, type(exc).__name__)
        if several:
            lines = (
                f"\n{self.portals.label(name)}: {self._problem_text(exc)}"
                for name, exc in problems.items()
            )
            raise ServiceError("".join(lines))
        if chosen is not None:
            raise chosen

    def _problem_text(self, exc: Exception) -> str:
        """Lo que le pasó a un portal, en pocas palabras y sin su texto crudo."""
        if isinstance(exc, PortalRateLimited):
            wait = limit_wait(exc)
            if wait is None:
                return self._t("límite de consultas", "query limit")
            if limit_is_local(exc):
                return self._t(
                    "límite local, reintenta en {s:.0f} s",
                    "local limit, retry in {s:.0f} s",
                    s=wait,
                )
            return self._t("pidió esperar {s:.0f} s", "asked to wait {s:.0f} s", s=wait)
        text = ""
        if isinstance(exc, (PortalError, ServiceError)):
            # En una línea: así se ve dónde termina un portal y empieza el otro.
            text = " ".join(self.portal_error_text(exc).split())
        return text or type(exc).__name__

    # Un `enabled` que no se entiende
    def switch_problem_texts(self) -> list[str]:
        """Los portales que quedaron apagados por un `enabled` que no se entiende."""
        problems = [switch_problem(name, cfg) for name, cfg in self.sources.items()]
        return [
            self._t("Portal {name} apagado: ", "Portal {name} is off: ", name=item.name)
            + self._t(item.es, item.en)
            for item in problems
            if item is not None
        ]

    async def tell_switch_problems(self) -> None:
        """Al arrancar los dice por Telegram. Si no sale, el bot arranca igual."""
        if not (texts := self.switch_problem_texts()):
            return
        try:
            await self.notifier.send("\n".join(texts))
        except Exception as failure:  # noqa: BLE001
            logger.warning(
                "aviso de configuración no salió: %s", type(failure).__name__
            )

    # Fallos que no son un límite ni una sesión vencida
    def _failures_told(self, key: str) -> dict[str, str]:
        """Los fallos avisados en las últimas 24 horas, con su hora."""
        now = self.clock()
        try:
            saved = json.loads(self.db.get_kv(key) or "{}")
            return {
                kind: when
                for kind, when in saved.items()
                if timedelta() <= now - datetime.fromisoformat(when) < FAILURE_REPEAT
            }
        except (AttributeError, TypeError, ValueError):
            return {}

    async def _tell_failure(self, operation: str, name: str, exc: Exception) -> None:
        """Avisa el fallo de un portal una vez, y de nuevo cada 24 horas si sigue."""
        if operation != "search" and isinstance(exc, PortalError):
            # En las invitaciones y las respuestas esto queda solo en el log.
            return
        key = f"{FAILURE_TOLD_KEY}{operation}:{name}"
        told = self._failures_told(key)
        kind = _failure_kind(exc)
        if kind in told:
            return
        label = self.portals.label(name)
        if isinstance(exc, PortalError):
            text = self._t(
                "Búsqueda falló en {label}: {error}",
                "Search failed on {label}: {error}",
                label=label,
                error=self.portal_error_text(exc),
            )
        else:
            text = self._t(
                "Error inesperado en {where} de {label}: {error}. Revisa los logs.",
                "Unexpected error in {where} of {label}: {error}. Check the logs.",
                where=self._t(*_OPERATIONS[operation]),
                label=label,
                error=type(exc).__name__,
            )
        try:
            await self.notifier.send(text)
        except Exception as failure:  # noqa: BLE001
            # Sin marcarlo: la próxima vuelta lo intenta de nuevo.
            logger.warning(
                "aviso del fallo de %s no salió: %s", name, type(failure).__name__
            )
            return
        told[kind] = self.clock().isoformat()
        self.db.set_kv(key, json.dumps(told))

    def _portals_recovered(self, operation: str, names: Collection[str]) -> None:
        """Lo que falle después de esto es un episodio nuevo y se avisa."""
        for name in names:
            key = f"{FAILURE_TOLD_KEY}{operation}:{name}"
            if self.db.get_kv(key):
                self.db.set_kv(key, "")
