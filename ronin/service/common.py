"""Constantes, errores y ayudas que comparten varias partes del servicio."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..errors import BilingualError, BilingualText
from ..models import Lead
from ..portals.base import PortalError, PortalRateLimited, known_wait
from ..portals.upwork.client import UpworkError
from ..pricing import amount_text

logger = logging.getLogger("ronin.service")


def _lead_kwargs(func: Any, lead: Lead, **extra: Any) -> dict[str, Any]:
    """Los argumentos del lead que `func` acepta; de `extra`, los que nombra."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    has_kwargs = any(
        item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()
    )
    values = {key: value for key, value in extra.items() if key in params}
    if "source" not in params and not has_kwargs:
        return values
    values["source"] = lead.source
    if "lead_id" in params or has_kwargs:
        values["lead_id"] = lead.id
    return values


def _email_domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower() if "@" in address else "desconocido"


def _format_amount(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    number = float(value)
    if number.is_integer():
        return f"{int(number)}"
    # Con más de dos decimales se muestra entero: es lo que se envía.
    text = f"{number:.2f}"
    return text if float(text) == number else amount_text(number)


class AlreadyApplied(BilingualError):
    pass


class LimitRefused(BilingualError):
    pass


class ServiceError(BilingualError):
    pass


class SearchBusy(ServiceError):
    """Otra búsqueda guardada ya está en curso."""


class AlreadySent(ServiceError):
    pass


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _meta_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _as_utc(parsed)


def _preview_is_expired(preview: dict | None, now: datetime) -> bool:
    if not isinstance(preview, dict):
        return False
    raw = preview.get("expires_at")
    if not isinstance(raw, str) or not raw.strip():
        return False
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        expires = datetime.fromisoformat(text)
    except ValueError:
        return False
    return _as_utc(expires) <= _as_utc(now)


_JOB_UNAVAILABLE = BilingualText(
    "Upwork dice que el job ya no está disponible; "
    "no se envió nada ni se gastaron Connects.",
    "Upwork says the job is no longer available; "
    "nothing was sent and no Connects were spent.",
)


_JOB_CLOSED_REASON = BilingualText(
    "cerrado o privado por el cliente", "closed or made private by the client"
)
_JOB_CLOSED = BilingualText(
    "Ese job ya está cerrado o privado por el cliente; no postulo.",
    "That job is closed or was made private by the client; I will not apply.",
)
_LINK_REMOVED_WARNING = BilingualText(
    "Se quitó un enlace no permitido; revisa el texto antes de enviar",
    "A link that is not allowed was removed; review the text before sending",
)


def _job_no_longer_available(exc: UpworkError) -> bool:
    text = f"{exc.code or ''} {exc}".lower().replace("_", " ")
    return "no longer available" in text


@dataclass
class SearchStats:
    """Conteos de una búsqueda, sin títulos ni texto de jobs."""

    label: str = ""
    found: int = 0
    prefiltered: int = 0
    saturated: int = 0
    seen: int = 0
    filtered: int = 0
    filter_rules: dict[str, int] = field(default_factory=dict)
    score_discarded: int = 0
    stored: int = 0
    digest: int = 0
    carded: int = 0
    lane_cards: int = 0
    errors: int = 0
    pending: int = 0
    new_found: int = 0
    llm_down: bool = False
    """El modelo no contesta: en esta corrida no se le pregunta más."""

    def note_filter(self, hits: list[tuple[str, str]]) -> None:
        self.filtered += 1
        for rule, _ in hits:
            self.filter_rules[rule] = self.filter_rules.get(rule, 0) + 1


class PortalExit(BilingualError):
    """Un portal pidió cerrar el proceso. Cuenta como un fallo de ese portal."""


@contextmanager
def portal_guard() -> Iterator[None]:
    """Rodea cada llamada a un portal: `SystemExit` no puede cerrar el servicio.

    No repite su texto, que puede traer secretos. A lo demás le deja una marca para
    que `log_failure` tampoco lo repita. `KeyboardInterrupt` y la cancelación pasan
    de largo.
    """
    try:
        yield
    except SystemExit:
        raise PortalExit(
            "el portal pidió cerrar el proceso", "the portal asked to close the process"
        ) from None
    except Exception as exc:
        _mark(exc, from_portal=True)
        raise


def _mark(exc: BaseException, **marks: object) -> None:
    """Anota algo en un error, también si su clase no deja cambiarlo."""
    for name, value in marks.items():
        with suppress(Exception):
            object.__setattr__(exc, name, value)


def _portal_value(read: Callable[[], Any]) -> Any:
    """Lo que devuelve `read`, o None si el código del portal falla al leerlo."""
    try:
        with portal_guard():
            return read()
    except Exception:  # noqa: BLE001
        return None


def name_portal(exc: PortalError, name: str) -> None:
    """Pone en el error el portal que falló, si no trae uno."""
    current = _portal_value(lambda: exc.portal)
    if not isinstance(current, str) or not current:
        _mark(exc, portal=name)


def limit_wait(exc: PortalRateLimited) -> float | None:
    """Los segundos que pide un límite, o None si no se sabe.

    El portal pudo cambiar `wait_seconds` después, o calcularlo al leerlo.
    """
    return known_wait(_portal_value(lambda: exc.wait_seconds))


def limit_is_local(exc: PortalRateLimited) -> bool:
    return bool(_portal_value(lambda: bool(exc.local)))


def _from_portal(exc: BaseException | None) -> bool:
    """True si el error, o uno de los que lo causaron, salió de un portal."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, PortalError) or getattr(exc, "from_portal", False):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def log_failure(log: logging.Logger, where: str, exc: BaseException) -> None:
    """Registra un error inesperado con su traceback.

    Si salió de un portal, sin su texto ni el de sus causas: puede traer secretos,
    datos de contacto o el aviso.
    """
    if not _from_portal(exc):
        log.error(where, exc_info=exc)
        return
    frames = "".join(traceback.format_tb(exc.__traceback__))
    log.error("%s: %s\n%s", where, type(exc).__name__, frames.rstrip())


SCORE_NOTICE_GAP = timedelta(hours=6)
"""Entre dos avisos de un corte del modelo, y entre dos de jobs que esperan puntaje."""

PORTAL_CALL_TIMEOUT_SECONDS = 3600.0
"""Tope de cada llamada a un portal que no es `fetch()` ni un envío.

La más larga de los incluidos es una búsqueda de Upwork de 3 páginas. Una página
espera su turno hasta 90 s, y si la red falla se repite hasta 3 veces: 4 turnos y
14 s de pausas. Con una respuesta que usa sus 300 s completos son unos 700 s por
página, y unos 2300 s las tres con las conexiones. Lo que pasa de esto es un fallo.
"""


async def _next_page[T](pages: AsyncIterator[T]) -> T | None:
    """La página siguiente de un portal, o None si no hay más."""
    return await portal_call(lambda: anext(pages, None))


async def await_portal[T](call: Callable[[], Awaitable[T]], *, seconds: float) -> T:
    """Espera un método del portal hasta `seconds`; pasado el tope, `TimeoutError`.

    Solo corta en un `await`. Si al cortarlo el portal lanza otro error, igual cuenta
    como tope: a medias no puede asegurar qué alcanzó a hacer. Lo mismo si cancelan
    la tarea desde fuera: el portal no puede callarlo, ni con un error ni con un
    resultado.
    """
    limit = asyncio.timeout(seconds)
    task = asyncio.current_task()
    already = task.cancelling()
    try:
        with portal_guard():
            async with limit:
                result = await call()
    except Exception:
        if task.cancelling() > already:
            raise asyncio.CancelledError from None
        if limit.expired():
            raise TimeoutError from None
        raise
    if task.cancelling() > already:
        raise asyncio.CancelledError
    return result


async def portal_call[T](call: Callable[[], Awaitable[T]]) -> T:
    """Espera un método del portal con el tope común."""
    return await await_portal(call, seconds=PORTAL_CALL_TIMEOUT_SECONDS)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def json_safe(value: Any) -> Any:
    """Copia serializable a JSON: fechas ISO 8601 y el resto como texto."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


_DETAIL_LABELS = {
    "experience": ("experiencia", "experience"),
    "cost": ("costo", "cost"),
    "timeline": ("plazo", "timeline"),
    "start_date": ("fecha de inicio", "start date"),
    "availability": ("disponibilidad", "availability"),
    "portfolio": ("portafolio", "portfolio"),
    "other": ("otro dato", "other detail"),
}
