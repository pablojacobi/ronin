"""Bot de Telegram: tarjetas, comandos y flujo de dos toques."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dtime
from http import HTTPStatus
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import (
    BadRequest,
    Conflict,
    InvalidToken,
    NetworkError,
    TelegramError,
    TimedOut,
)
from telegram.ext import (
    Application,
    BaseUpdateProcessor,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from .config import Settings
from .i18n import localized, tr
from .notifier import Notifier
from .portals.base import (
    Capability,
    PortalAuthNeeded,
    PortalError,
    PortalRateLimited,
)
from .portals.registry import PortalRegistry, builtin_registry
from .service import (
    AlreadySent,
    LimitRefused,
    RoninService,
    SearchBusy,
    ServiceError,
    limit_is_local,
    limit_wait,
    log_failure,
)
from .service.outcomes import settled_send

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
POSTING_MAX_CHARS = 400

# Límite de Telegram, contado en unidades UTF-16 (un emoji cuenta 2).
TELEGRAM_MESSAGE_LIMIT = 4096

_LINKS = Capability.FETCH_JOB


# python-telegram-bot 20+ usa 0 = domingo ... 6 = sábado; el reporte va el lunes.
WEEKLY_REPORT_DAYS = (1,)

logger = logging.getLogger(__name__)


def _looks_like_posting(text: str) -> bool:
    if len(text) > POSTING_MAX_CHARS:
        return True
    lines = [line for line in text.splitlines() if line.strip()]
    return len(lines) >= 4 and len(text) > 200


_DISCARD_PROTECTED = "Esta propuesta ya se envió (o está en envío); no se descarta."
_DISCARD_PROTECTED_EN = (
    "This proposal was already sent (or is being sent); it cannot be discarded."
)


def _unexpected(
    settings: Settings, exc: BaseException, where: str, en_where: str = ""
) -> str:
    kind = type(exc).__name__
    return tr(
        settings,
        f"Error inesperado en {where}: {kind}. Revisa los logs.",
        f"Unexpected error in {en_where or where}: {kind}. Check the logs.",
    )


async def _clear_reply_markup(query) -> None:
    try:
        await query.edit_message_reply_markup()
    except (BadRequest, TimedOut, NetworkError) as exc:
        logger.info(
            "no se pudo quitar el teclado de la tarjeta descartada (%s)",
            type(exc).__name__,
        )


_SPANISH_TOASTS = {
    "prepare": "⏳ Preparando envío…",
    "terms": "⏳ Preparando…",
    "confirm": "⏳ Enviando…",
    "followup": "⏳ Enviando…",
}
_ENGLISH_TOASTS = {
    "prepare": "⏳ Preparing proposal…",
    "terms": "⏳ Preparing…",
    "confirm": "⏳ Sending…",
    "followup": "⏳ Sending…",
}


def _slow_toasts(settings: Settings) -> dict[str, str]:
    return _ENGLISH_TOASTS if settings.ui_language == "en" else _SPANISH_TOASTS


_IN_PROGRESS_TOAST_ES = "⏳ Ya está en curso…"
_IN_PROGRESS_TOAST_EN = "⏳ Already in progress…"


def _working_markup(text: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, callback_data="noop")]])


async def _set_reply_markup(query, markup) -> bool:
    edit = getattr(query, "edit_message_reply_markup", None)
    if edit is None:
        return False
    try:
        await edit(reply_markup=markup)
    except (BadRequest, TimedOut, NetworkError) as exc:
        logger.info(
            "no se pudo actualizar el teclado del callback (%s); sigo",
            type(exc).__name__,
        )
        return False
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "no se pudo actualizar el teclado del callback (%s); sigo",
            type(exc).__name__,
        )
        return False
    return True


async def _answer(query, text: str | None = None) -> None:
    try:
        if text is None:
            await query.answer()
        else:
            await query.answer(text)
    except (BadRequest, TimedOut, NetworkError) as exc:
        logger.info(
            "answer de callback no disponible (%s); sigo con la acción",
            type(exc).__name__,
        )


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _split_message(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    """Parte el texto en trozos de a lo sumo `limit` unidades UTF-16."""
    chunks: list[str] = []
    remaining = text
    while _utf16_units(remaining) > limit:
        used = 0
        cut = 0
        for index, char in enumerate(remaining):
            size = 2 if ord(char) > 0xFFFF else 1
            if used + size > limit:
                break
            used += size
            cut = index + 1
        newline = remaining.rfind("\n", 0, cut)
        if newline > 0:
            cut = newline + 1
        chunk = remaining[:cut]
        remaining = remaining[cut:]
        if chunk.strip():
            chunks.append(chunk)
    if remaining.strip():
        chunks.append(remaining)
    return chunks


class TelegramNotifier(Notifier):
    def __init__(self, application: Application, chat_id: int) -> None:
        self.application = application
        self.chat_id = chat_id

    async def send(
        self,
        text: str,
        buttons: list[list[tuple[str, str]]] | None = None,
        url_buttons: list[tuple[str, str]] | None = None,
    ) -> int | None:
        rows = [
            [InlineKeyboardButton(label, callback_data=data) for label, data in row]
            for row in buttons or []
        ]
        for label, url in url_buttons or []:
            rows.append([InlineKeyboardButton(label, url=url)])
        markup = InlineKeyboardMarkup(rows) if rows else None
        message_id: int | None = None
        chunks = _split_message(text)
        for index, chunk in enumerate(chunks):
            chunk_markup = markup if index == len(chunks) - 1 else None
            try:
                sent = await self.application.bot.send_message(
                    chat_id=self.chat_id,
                    text=chunk,
                    reply_markup=chunk_markup,
                    parse_mode=ParseMode.MARKDOWN,
                    disable_web_page_preview=True,
                )
            except BadRequest:
                sent = await self.application.bot.send_message(
                    chat_id=self.chat_id,
                    text=chunk,
                    reply_markup=chunk_markup,
                    disable_web_page_preview=True,
                )
            message_id = sent.message_id
        return message_id


class _UpdateLanes(BaseUpdateProcessor):
    """Atiende las actualizaciones de a una, salvo los comandos que no esperan.

    Un toque en Confirmar dura lo que tarde el portal. `/pausa` no puede quedar en
    esa fila; lo demás sí, porque cuenta con que lo anterior ya terminó.
    """

    def __init__(self) -> None:
        # Las que esperan ocupan un cupo: con un tope bajo frenarían a `/pausa`.
        super().__init__(max_concurrent_updates=1_000_000)
        self.immediate: list[CommandHandler] = []
        self._one_by_one = asyncio.Lock()

    async def do_process_update(
        self, update: object, coroutine: Awaitable[object]
    ) -> None:
        if any(handler.check_update(update) for handler in self.immediate):
            await coroutine
            return
        async with self._one_by_one:
            await coroutine

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass


def _is_owner(update: Update, settings: Settings) -> bool:
    chat = update.effective_chat
    return (
        settings.telegram_chat_id is not None
        and chat is not None
        and chat.id == settings.telegram_chat_id
    )


def _lead_id(data: str) -> int | None:
    parts = data.split(":")
    try:
        return int(parts[1])
    except (IndexError, ValueError):
        return None


def _hhmm(value: str) -> dtime | None:
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
        return dtime(hour=hour, minute=minute)
    except (TypeError, ValueError):
        return None


def within_active_hours(settings: Settings, now: datetime) -> bool:
    hours = settings.active_hours
    if not hours or len(hours) != 2:
        return True
    start = _hhmm(hours[0])
    end = _hhmm(hours[1])
    if start is None or end is None:
        return True
    current = now.timetz().replace(tzinfo=None)
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


def _limit_text(
    settings: Settings,
    portals: PortalRegistry,
    exc: PortalRateLimited,
    es: str = "",
    en: str = "",
) -> str:
    """`es` y `en` siguen a la frase cuando el límite es del portal."""
    wait = limit_wait(exc)
    label = portals.label(exc.portal)
    if wait is None:
        return tr(
            settings,
            f"{label} puso un límite de consultas{es}.",
            f"{label} set a query limit{en}.",
        )
    seconds = f"{wait:.0f}"
    if limit_is_local(exc):
        return tr(
            settings,
            f"límite local, reintenta en {seconds} s.",
            f"local limit, retry in {seconds} s.",
        )
    return tr(
        settings,
        f"{label} pidió esperar {seconds}s{es}.",
        f"{label} asked to wait {seconds}s{en}.",
    )


def start_text(
    settings: Settings,
    portals: PortalRegistry | None = None,
    links: list[str] | None = None,
    searches: list[str] | None = None,
) -> str:
    """La ayuda, con los mismos comandos en los dos idiomas.

    `links` son los portales de los que se puede mandar un enlace y `searches`, los
    que tienen un comando propio y están en uso.
    """
    registry = portals if portals is not None else builtin_registry()
    if links is None:
        links = [registry.label(name) for name in registry.names_with(_LINKS)]
    if searches is None:
        searches = registry.search_names()
    # La demo no configura portales: su ayuda no ofrece esos comandos.
    names = ["demo"] if settings.demo else searches
    own = "".join(f"/{name}, " for name in names)
    paste_es, paste_en = "Pega el texto de un job.", "Paste"
    if links:
        paste_es = (
            f"Mándame un enlace de {' o '.join(links)} o pega el texto de un job."
        )
        article = "an" if links[0][:1] in "AEIOU" else "a"
        paste_en = f"Send me {article} {' or '.join(links)} link or paste"
    return tr(
        settings,
        f"Ronin listo. /buscar [texto], {own}/estado, /pausa, "
        "/reanudar, /nota [texto], /resultado <lead_id> <resultado> "
        "(enviado|no_enviado si un envío quedó en duda), "
        f"/reporte [días]. {paste_es} Responde a cualquier mensaje sobre un lead "
        "para conversarlo.",
        f"Ronin ready. /buscar [text], {own}/estado, /pausa, "
        "/reanudar, /nota [text], /resultado <lead_id> <outcome> "
        "(sent|not_sent if a send is in doubt), "
        f"/reporte [days]. {paste_en} a job description. Reply to any message about "
        "a lead to talk about it.",
    )


@dataclass(slots=True)
class _Startup:
    """El arranque termina con la primera respuesta buena a getUpdates."""

    answered: bool = False
    failure: TelegramError | None = None


class _UpdatesRequest(HTTPXRequest):
    def __init__(self, startup: _Startup) -> None:
        super().__init__(connection_pool_size=1)
        self._startup = startup

    async def do_request(self, *args, **kwargs) -> tuple[int, bytes]:
        code, payload = await super().do_request(*args, **kwargs)
        if code == HTTPStatus.OK:
            self._startup.answered = True
        return code, payload


def _server_failed(exc: BaseException | None) -> bool:
    """Un 5xx de Telegram. PTB no guarda el código, solo su frase."""
    return type(exc) is NetworkError and any(
        status.phrase in str(exc) for status in HTTPStatus if status >= 500
    )


def build_application(
    settings: Settings, service: RoninService, *, scheduling: bool = True
) -> Application:
    if not settings.telegram_bot_token or settings.telegram_chat_id is None:
        raise ServiceError(
            tr(
                settings,
                "faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID; escríbelos en {path}, "
                "uno por línea como NOMBRE=valor",
                "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing; write them in "
                "{path}, one per line as NAME=value",
                path=settings.config_dir / "telegram.env",
            )
        )

    startup = _Startup()
    lanes = _UpdateLanes()
    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .get_updates_request(_UpdatesRequest(startup))
        .concurrent_updates(lanes)
        .build()
    )
    notifier = TelegramNotifier(application, settings.telegram_chat_id)
    service.notifier = notifier
    application.bot_data["service"] = service
    application.bot_data["notifier"] = notifier
    application.bot_data["editing"] = {}
    application.bot_data["startup"] = startup
    in_progress: set[tuple[str, int]] = set()
    pause_replies = asyncio.Lock()

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Un doble toque, o un callback duplicado que reenvía el cliente, llega
        # como una segunda actualización: `_UpdateLanes` la procesa después de la
        # primera, así que el guard en memoria ya no la ve. En main el bloque finally
        # volvía a poner el teclado original y reactivaba Confirmar.
        # Por eso el estado del lead, no el guard, decide si ya se envió.
        if not _is_owner(update, settings):
            return
        query = update.callback_query
        if query is None or query.data is None:
            return
        parts = query.data.split(":")
        action = parts[0]
        if action == "noop":
            await _answer(query)
            return
        toast = _slow_toasts(settings).get(action)
        lead_id = _lead_id(query.data)
        if action == "confirm" and lead_id is not None:
            db = getattr(service, "db", None)
            current = db.get_lead(lead_id) if db is not None else None
            if current is not None and current.status in {
                "sending",
                "sent",
                "send_unknown",
            }:
                if current.status == "send_unknown":
                    message = tr(
                        settings,
                        f"No sé si ese envío salió. Revísalo y dímelo con "
                        f"/resultado {lead_id} enviado o no_enviado.",
                        "I do not know whether that send went out. Check and tell me "
                        f"with /resultado {lead_id} sent or not_sent.",
                    )
                else:
                    message = tr(settings, "Ya se envió.", "Already sent.")
                await _answer(query, message)
                await _clear_reply_markup(query)
                return
        reserved: tuple[str, int] | None = None
        if toast is not None and lead_id is not None:
            pair = (action, lead_id)
            if pair in in_progress:
                await _answer(
                    query,
                    tr(settings, _IN_PROGRESS_TOAST_ES, _IN_PROGRESS_TOAST_EN),
                )
                return
            in_progress.add(pair)
            reserved = pair
        restore_markup = False
        clear_markup = False
        original_markup = None
        try:
            await _answer(query, toast)
            if lead_id is None:
                return
            if toast is not None:
                message = getattr(query, "message", None)
                if message is not None:
                    original_markup = getattr(message, "reply_markup", None)
                    restore_markup = await _set_reply_markup(
                        query, _working_markup(toast)
                    )
            if action == "terms":
                if len(parts) < 3:
                    return
                await service.prepare(
                    lead_id, query.from_user.id, payment_mode=parts[2]
                )
            elif action == "research":
                if len(parts) < 3:
                    return
                await service.research(lead_id, int(parts[2]))
            elif action == "portfolio" and len(parts) in (2, 3):
                await service.choose_portfolio(
                    lead_id, parts[2] if len(parts) == 3 else None
                )
            elif action == "prepare":
                await service.start_prepare(lead_id, query.from_user.id)
            elif action == "edit":
                context.application.bot_data["editing"][query.from_user.id] = lead_id
                await notifier.send(
                    tr(
                        settings,
                        "Envía la nueva carta (o «monto N» para cambiar el monto).",
                        "Send the new letter (or “amount N” to change the amount).",
                    )
                )
            elif action == "discard":
                result = await service.discard(lead_id)
                if result.outcome == "already_discarded":
                    await notifier.send(
                        tr(
                            settings,
                            "Ya estaba descartado.",
                            "It was already discarded.",
                        )
                    )
                elif result.outcome == "protected":
                    await notifier.send(
                        tr(settings, _DISCARD_PROTECTED, _DISCARD_PROTECTED_EN)
                    )
                else:
                    await notifier.send(tr(settings, "Descartado.", "Discarded."))
                    await _clear_reply_markup(query)
            elif action == "useproposal":
                await service.apply_proposal(lead_id)
            elif action == "dropproposal":
                await service.discard_proposal(lead_id)
            elif action == "confirm":
                if len(parts) == 3:
                    confirmed = await service.confirm(
                        lead_id,
                        query.from_user.id,
                        preview_token=parts[2],
                        silent_if_sent=True,
                    )
                else:
                    confirmed = await service.confirm(
                        lead_id, query.from_user.id, silent_if_sent=True
                    )
                if getattr(confirmed, "status", None) in {
                    "sending",
                    "sent",
                    "send_unknown",
                }:
                    clear_markup = True
            elif action == "followup":
                await service.confirm_followup(lead_id, query.from_user.id)
            elif action == "followup_cancel":
                await service.cancel_followup(lead_id)
                await _clear_reply_markup(query)
            elif action == "cancel":
                await service.cancel(lead_id)
        except PortalRateLimited as exc:
            await notifier.send(_limit_text(settings, service.portals, exc))
        except PortalAuthNeeded as exc:
            await service.notify_portal_problem(exc, always=True)
        except AlreadySent:
            logger.info("callback %s ignorado lead=%s: ya enviado", action, lead_id)
            clear_markup = True
        except (LimitRefused, ServiceError) as exc:
            logger.info("callback %s rechazado lead=%s", action, lead_id)
            await notifier.send(
                tr(settings, "No envío:", "Could not do that:")
                + f" {localized(settings, exc)}"
            )
        except Exception as exc:  # noqa: BLE001
            log_failure(logger, "error inesperado en el callback", exc)
            await notifier.send(
                _unexpected(settings, exc, "el callback", "the callback")
            )
        finally:
            if reserved is not None:
                in_progress.discard(reserved)
            if clear_markup:
                await _clear_reply_markup(query)
            elif restore_markup:
                await _set_reply_markup(query, original_markup)

    async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        message = update.effective_message
        if message is None or not message.text:
            return
        editing = context.application.bot_data["editing"]
        lead_id = editing.pop(message.from_user.id, None)
        text = message.text.strip()
        try:
            if lead_id is not None:
                await service.apply_edit(lead_id, text)
                return
            reply = getattr(message, "reply_to_message", None)
            if reply is not None:
                mapped = service.lead_for_reply(getattr(reply, "message_id", None))
                if mapped is None:
                    await notifier.send(
                        tr(
                            settings,
                            "No encuentro el lead de ese mensaje; responde a una "
                            "tarjeta.",
                            "I cannot find the lead for that message; reply to a card.",
                        )
                    )
                    return
                await service.converse(mapped, text)
                return
            urls = URL_RE.findall(text)
            if urls:
                readable = [url for url in urls if service.portals.for_url(url)]
                if readable:
                    url = readable[0]
                    label = service.portals.label(service.portals.for_url(url))
                    await notifier.send(
                        tr(
                            settings,
                            f"Leyendo job de {label}…",
                            f"Reading the {label} job…",
                        )
                    )
                    await service.ingest_link(url)
                else:
                    await notifier.send(
                        tr(
                            settings,
                            "No abro enlaces externos. Pega el texto del job y lo "
                            "evalúo.",
                            "I do not open external links. Paste the job text and I "
                            "will evaluate it.",
                        )
                    )
                return
            if _looks_like_posting(text):
                await notifier.send(
                    tr(
                        settings,
                        "Evaluando texto pegado…",
                        "Evaluating pasted text…",
                    )
                )
                await service.ingest_pasted(text)
                return
            latest = service.latest_lead()
            if latest is None:
                await notifier.send(
                    tr(
                        settings,
                        "Responde al mensaje del trabajo del que quieres hablar.",
                        "Reply to the job message you want to talk about.",
                    )
                )
                return
            await service.converse(latest, text)
        except PortalAuthNeeded as exc:
            await service.notify_portal_problem(exc, always=True)
        except PortalRateLimited as exc:
            await notifier.send(
                _limit_text(
                    settings,
                    service.portals,
                    exc,
                    "; no reintento ahora",
                    "; I will not retry now",
                )
            )
        except (ServiceError, PortalError) as exc:
            await notifier.send(
                tr(settings, "No pude procesarlo:", "Could not process it:")
                + f" {service.portal_error_text(exc)}"
            )
        except Exception as exc:  # noqa: BLE001
            log_failure(logger, "error inesperado en el mensaje", exc)
            await notifier.send(_unexpected(settings, exc, "el mensaje", "the message"))

    async def on_buscar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        query = " ".join(context.args).strip()
        if service.search_in_progress:
            await notifier.send(
                tr(
                    settings,
                    "Ya hay una búsqueda en curso; espera a que termine.",
                    "A search is already running; wait for it to finish.",
                )
            )
            return
        await notifier.send(tr(settings, "Buscando…", "Searching…"))
        try:
            if query:
                await service.search_query(query)
            else:
                await service.run_searches(paced=True, manual=True)
            await _report_search(manual=True)
        except SearchBusy:
            await notifier.send(
                tr(
                    settings,
                    "Ya hay una búsqueda en curso; espera a que termine.",
                    "A search is already running; wait for it to finish.",
                )
            )
        except PortalAuthNeeded as exc:
            await service.notify_portal_problem(exc, always=True)
        except PortalRateLimited as exc:
            await notifier.send(_limit_text(settings, service.portals, exc))
        except PortalError as exc:
            label = service.portals.label(exc.portal)
            await notifier.send(
                tr(settings, f"Error de {label}:", f"{label} error:")
                + f" {service.portal_error_text(exc)}"
            )
        except ServiceError as exc:
            await notifier.send(
                tr(settings, "No pude buscar:", "Could not search:")
                + f" {localized(settings, exc)}"
            )
        except Exception as exc:  # noqa: BLE001
            log_failure(logger, "error inesperado en /buscar", exc)
            await notifier.send(_unexpected(settings, exc, "/buscar"))

    def could_not_search(exc: ServiceError) -> str:
        prefix = tr(settings, "No pude buscar:", "Could not search:")
        return f"{prefix} {localized(settings, exc)}"

    def _source_handler(name: str):
        async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not _is_owner(update, settings):
                return
            if service.search_in_progress:
                await notifier.send(
                    tr(
                        settings,
                        "Ya hay una búsqueda en curso; espera a que termine.",
                        "A search is already running; wait for it to finish.",
                    )
                )
                return
            try:
                service.check_source(name)
            except ServiceError as exc:
                await notifier.send(could_not_search(exc))
                return
            if context.args:
                await notifier.send(service.fixed_search_text(name))
            await notifier.send(
                tr(
                    settings,
                    f"Buscando en {name.upper()}…",
                    f"Searching {name.upper()}…",
                )
            )
            try:
                await service.run_source_now(name)
                await _report_search(manual=True)
            except SearchBusy:
                await notifier.send(
                    tr(
                        settings,
                        "Ya hay una búsqueda en curso; espera a que termine.",
                        "A search is already running; wait for it to finish.",
                    )
                )
            except ServiceError as exc:
                await notifier.send(could_not_search(exc))
            except Exception as exc:  # noqa: BLE001
                log_failure(logger, f"error inesperado en /{name}", exc)
                await notifier.send(_unexpected(settings, exc, f"/{name}"))

        return handler

    async def on_estado(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        await notifier.send(service.status_text())

    async def on_pausa(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        # Sin esperas antes de guardarla: vale desde ya y en el orden en que llegó.
        service.set_paused(True)
        text = tr(settings, "Envío pausado.", "Sending paused.")
        if service.send_in_progress:
            text += " " + tr(
                settings,
                "Lo que ya se estaba enviando no lo puedo detener; después de eso no "
                "sale nada más.",
                "I cannot stop what was already being sent; nothing else goes out "
                "after it.",
            )
        async with pause_replies:
            await notifier.send(text)

    async def on_reanudar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        service.set_paused(False)
        async with pause_replies:
            await notifier.send(tr(settings, "Envío reanudado.", "Sending resumed."))

    async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        await notifier.send(
            start_text(
                settings,
                service.portals,
                service.link_labels(),
                service.search_commands(),
            )
        )

    async def on_nota(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        text = " ".join(context.args or []).strip()
        if not text:
            await notifier.send(
                tr(settings, "Uso: /nota <texto>.", "Usage: /nota <text>.")
            )
            return
        try:
            await service.add_note(text)
        except ServiceError as exc:
            await notifier.send(
                tr(settings, "No guardé la nota:", "I did not save the note:")
                + f" {localized(settings, exc)}"
            )
            return
        await notifier.send(tr(settings, "Anotado.", "Noted."))

    async def on_resultado(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        message = update.effective_message
        args = list(context.args or [])
        target_id: int | None = None
        value = ""
        if len(args) >= 2 and args[0].isdigit():
            target_id = int(args[0])
            value = " ".join(args[1:])
        elif args:
            reply = getattr(message, "reply_to_message", None)
            if reply is not None:
                target_id = service.lead_for_reply(getattr(reply, "message_id", None))
            value = " ".join(args)
        if target_id is None:
            await notifier.send(
                tr(
                    settings,
                    "Uso: /resultado <lead_id> <resultado> o responde a una tarjeta "
                    "con /resultado <resultado>. Para un envío en duda: /resultado "
                    "<lead_id> enviado|no_enviado.",
                    "Usage: /resultado <lead_id> <outcome> or reply to a card with "
                    "/resultado <outcome>. For a send in doubt: /resultado <lead_id> "
                    "sent|not_sent.",
                )
            )
            return
        settled = settled_send(value)
        try:
            if settled is None:
                lead = service.set_outcome_manual(target_id, value)
            else:
                lead = service.settle_send(target_id, sent=settled)
        except ServiceError as exc:
            await notifier.send(
                tr(
                    settings,
                    "No guardé el resultado:",
                    "I did not save the outcome:",
                )
                + f" {localized(settings, exc)}"
            )
            return
        title = lead.shown_title
        if settled is not None:
            await notifier.send(
                tr(
                    settings,
                    f"«{title}» queda como enviada, con la fecha del intento.",
                    f"“{title}” is now marked as sent, on the day of the attempt.",
                )
                if settled
                else tr(
                    settings,
                    f"«{title}» queda como no enviada. No reintento nada.",
                    f"“{title}” is now marked as not sent. I will not retry it.",
                )
                + f" {service.not_sent_hint(lead)}"
            )
            return
        await notifier.send(
            tr(
                settings,
                f"Resultado de «{title}»: {lead.outcome}.",
                f"Outcome for “{title}”: {lead.outcome}.",
            )
        )

    async def on_reporte(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        days = 28
        args = list(context.args or [])
        if args:
            try:
                days = int(args[0])
            except ValueError:
                await notifier.send(
                    tr(settings, "Uso: /reporte [días].", "Usage: /reporte [days].")
                )
                return
        if days <= 0:
            await notifier.send(
                tr(
                    settings,
                    "Los días deben ser mayores que cero.",
                    "Days must be greater than zero.",
                )
            )
            return
        await notifier.send(service.report(days=days))

    async def _report_search(*, manual: bool) -> None:
        if service.search_worth_telling:
            return
        if manual:
            if service.last_search_note:
                await notifier.send(service.last_search_note)
            else:
                await notifier.send(
                    tr(settings, "Nada relevante.", "Nothing relevant.")
                )
            return
        logger.info("búsqueda sin tarjetas; no aviso por Telegram")

    def _schedule_search_retry(context: ContextTypes.DEFAULT_TYPE) -> None:
        for job in context.job_queue.get_jobs_by_name("search-retry"):
            job.schedule_removal()
        delay = service.search_retry_wait()
        interval = settings.search_interval_minutes
        if delay is None or (interval is not None and delay > interval * 60):
            return
        context.job_queue.run_once(
            run_search,
            when=timedelta(seconds=delay),
            name="search-retry",
            data={"resume_search": True},
        )

    async def run_search(context: ContextTypes.DEFAULT_TYPE) -> None:
        job = getattr(context, "job", None)
        data = getattr(job, "data", None) if job is not None else None
        resume = isinstance(data, dict) and data.get("resume_search") is True
        # Un reintento solo pasa por los portales que un límite cortó.
        only = service.take_search_retries() if resume else None
        if resume and not only:
            _schedule_search_retry(context)
            return
        await run_invitations(only)
        try:
            await service.redeliver_cards()
            kwargs: dict[str, object] = {"paced": True}
            if resume:
                kwargs.update(resume=True, only=only)
            leads = await service.run_searches_if_idle(**kwargs)
            if leads is not None:
                await _report_search(manual=False)
        except PortalAuthNeeded as exc:
            await service.notify_portal_problem(exc)
        except PortalRateLimited as exc:
            logger.info("búsqueda cortada por un límite de %s s", limit_wait(exc))
        except PortalError as exc:
            if not getattr(exc, "told", False):
                await notifier.send(
                    tr(
                        settings,
                        f"Búsqueda falló: {service.portal_error_text(exc)}",
                        f"Search failed: {service.portal_error_text(exc)}",
                    )
                )
        except Exception as exc:  # noqa: BLE001
            log_failure(logger, "error inesperado en la búsqueda programada", exc)
            if not getattr(exc, "told", False):
                await notifier.send(
                    _unexpected(
                        settings, exc, "la búsqueda programada", "the scheduled search"
                    )
                )
        finally:
            _schedule_search_retry(context)
        await service.notify_waiting_jobs()
        await run_client_replies(only)

    async def run_invitations(only: Collection[str] | None) -> None:
        try:
            await service.sync_invitations(paced=True, only=only)
        except PortalAuthNeeded as exc:
            await service.notify_portal_problem(exc)
        except PortalRateLimited as exc:
            logger.info(
                "límite %s en invitaciones, reintento en %s s",
                "local"
                if limit_is_local(exc)
                else f"de {service.portals.label(exc.portal)}",
                limit_wait(exc),
            )
        except PortalError as exc:
            logger.info("invitaciones fallaron: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            log_failure(logger, "error inesperado al sincronizar invitaciones", exc)
            if not getattr(exc, "told", False):
                await notifier.send(
                    _unexpected(
                        settings,
                        exc,
                        "la sincronización de invitaciones",
                        "the invitation sync",
                    )
                )

    async def run_client_replies(only: Collection[str] | None) -> None:
        try:
            await service.poll_client_replies(only=only)
        except PortalAuthNeeded as exc:
            await service.notify_portal_problem(exc)
        except PortalRateLimited as exc:
            logger.info(
                "límite %s en respuestas de clientes, reintento en %s s",
                "local"
                if limit_is_local(exc)
                else f"de {service.portals.label(exc.portal)}",
                limit_wait(exc),
            )
        except PortalError as exc:
            logger.info("respuestas de clientes fallaron: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            log_failure(
                logger, "error inesperado al revisar respuestas de clientes", exc
            )
            if not getattr(exc, "told", False):
                await notifier.send(
                    _unexpected(
                        settings,
                        exc,
                        "las respuestas de clientes",
                        "the client replies",
                    )
                )

    async def run_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
        now = datetime.now(ZoneInfo(settings.timezone))
        if not within_active_hours(settings, now):
            return
        await run_search(context)

    async def run_maintenance(context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await service.maintenance()
        except PortalError as exc:
            logger.info("mantenimiento incompleto: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            log_failure(logger, "error inesperado en el mantenimiento programado", exc)
            await notifier.send(
                _unexpected(
                    settings,
                    exc,
                    "el mantenimiento programado",
                    "the scheduled maintenance",
                )
            )

    async def run_weekly_report(context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await notifier.send(service.report())
        except Exception as exc:  # noqa: BLE001
            log_failure(logger, "error inesperado en el reporte semanal", exc)
            await notifier.send(
                _unexpected(settings, exc, "el reporte semanal", "the weekly report")
            )

    async def on_startup(application: Application) -> None:
        try:
            await service.recover_sending()
        except Exception:  # noqa: BLE001
            await notifier.send(
                tr(
                    settings,
                    "No pude verificar envíos pendientes al arrancar.",
                    "I could not check pending sends on startup.",
                )
            )
        await service.tell_switch_problems()

    async def on_error(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        error = context.error
        if (
            update is None
            and not startup.answered
            and (isinstance(error, Conflict) or _server_failed(error))
        ):
            # poll() lo dice en una línea. Si la aplicación todavía no corre no se
            # puede detener: PTB reintenta y, si vuelve a fallar, se detiene ahí.
            if application.running:
                startup.failure = error
                application.stop_running()
            return
        if update is None and isinstance(error, NetworkError):
            # Corte de red del polling: PTB reintenta solo, no avisar.
            logger.warning(
                "corte de red en el polling de Telegram: %s",
                type(context.error).__name__,
            )
            return
        log_failure(logger, "error no manejado en el bot", context.error)
        await notifier.send(_unexpected(settings, context.error, "el bot", "the bot"))

    lanes.immediate = [
        CommandHandler("start", on_start),
        CommandHandler("help", on_start),
        CommandHandler("estado", on_estado),
        CommandHandler("pausa", on_pausa),
        CommandHandler("reanudar", on_reanudar),
    ]
    application.add_handlers(lanes.immediate)
    application.add_handler(CommandHandler("buscar", on_buscar, block=False))
    for name in service.portals.search_names():
        application.add_handler(
            CommandHandler(name, _source_handler(name), block=False)
        )
    application.add_handler(CommandHandler("nota", on_nota))
    application.add_handler(CommandHandler("resultado", on_resultado))
    application.add_handler(CommandHandler("reporte", on_reporte))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    application.add_error_handler(on_error)

    tz = ZoneInfo(settings.timezone)
    maintenance_time = dtime(hour=3, tzinfo=tz)
    if scheduling:
        application.job_queue.run_daily(run_maintenance, time=maintenance_time)
        if settings.search_interval_minutes is not None:
            interval = timedelta(minutes=settings.search_interval_minutes)
            application.job_queue.run_repeating(
                run_tick, interval=interval, first=interval, name="search-tick"
            )
        else:
            for item in settings.schedule:
                try:
                    hour, minute = (int(part) for part in item.split(":", 1))
                except ValueError:
                    continue
                application.job_queue.run_daily(
                    run_search, time=dtime(hour=hour, minute=minute, tzinfo=tz)
                )
        application.job_queue.run_daily(
            run_weekly_report,
            time=dtime(hour=9, tzinfo=tz),
            days=WEEKLY_REPORT_DAYS,
        )
    application.post_init = on_startup
    return application


def run(settings: Settings, service: RoninService) -> None:
    poll(build_application(settings, service), settings)


def poll(application: Application, settings: Settings) -> None:
    """Atiende el bot. Un arranque fallido es un ServiceError de una línea."""

    startup = application.bot_data.setdefault("startup", _Startup())

    def running(record: logging.LogRecord) -> bool:
        return application.running and startup.failure is None

    def answered(record: logging.LogRecord) -> bool:
        return startup.answered

    # Durante el arranque, PTB registra el mismo error con su traceback.
    quiet = (
        ("telegram.ext", running),
        ("telegram.ext.Updater", running),
        ("telegram.request.BaseRequest", answered),
    )
    for name, rule in quiet:
        logging.getLogger(name).addFilter(rule)
    try:
        application.run_polling()
        if startup.failure is not None:
            raise startup.failure
    except InvalidToken:
        # Su texto trae el token entero.
        raise ServiceError(
            tr(
                settings,
                "Telegram no reconoce el token del bot: pide uno nuevo a @BotFather y "
                "cambia TELEGRAM_BOT_TOKEN",
                "Telegram does not recognize the bot token: get a new one from "
                "@BotFather and change TELEGRAM_BOT_TOKEN",
            )
        ) from None
    except Conflict:
        raise ServiceError(
            tr(
                settings,
                "otra copia de Ronin ya atiende este bot (Telegram respondió 409): "
                "detén esa copia o usa otro TELEGRAM_BOT_TOKEN",
                "another copy of Ronin is already serving this bot (Telegram answered "
                "409): stop that copy or use another TELEGRAM_BOT_TOKEN",
            )
        ) from None
    except NetworkError as exc:
        if _server_failed(exc):
            raise ServiceError(
                tr(
                    settings,
                    "Telegram respondió con un error de su servidor (5xx): espera unos "
                    "minutos y vuelve a correr",
                    "Telegram answered with a server error (5xx): wait a few minutes "
                    "and run again",
                )
            ) from None
        kind = type(exc).__name__
        raise ServiceError(
            tr(
                settings,
                f"no se pudo conectar con Telegram ({kind}): revisa la red y vuelve a "
                "correr",
                f"Telegram could not be reached ({kind}): check the network and run "
                "again",
            )
        ) from None
    finally:
        for name, rule in quiet:
            logging.getLogger(name).removeFilter(rule)


__all__ = ["TelegramNotifier", "build_application", "poll", "run", "start_text"]
