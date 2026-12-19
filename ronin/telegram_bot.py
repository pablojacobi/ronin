"""Bot de Telegram: tarjetas, comandos y flujo de dos toques."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import Settings
from .i18n import tr
from .notifier import Notifier
from .service import (
    AlreadySent,
    LimitRefused,
    RoninService,
    SearchBusy,
    ServiceError,
)
from .upwork.client import (
    LocalRateLimit,
    OrgUidError,
    UpworkAuthError,
    UpworkError,
    UpworkRateLimit,
)

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
POSTING_MAX_CHARS = 400

# Límite de Telegram, contado en unidades UTF-16 (un emoji cuenta 2).
TELEGRAM_MESSAGE_LIMIT = 4096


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
    where: str,
    exc: BaseException,
    settings: Settings | None = None,
    en_where: str | None = None,
) -> str:
    if settings is not None and settings.ui_language == "en":
        place = en_where or where
        return f"Unexpected error in {place}: {type(exc).__name__}. Check the logs."
    return f"Error inesperado en {where}: {type(exc).__name__}. Revisa los logs."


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


def start_text(settings: Settings) -> str:
    return tr(
        settings,
        "Ronin listo. /buscar [texto], /hn, /wwr, /himalayas, /jobicy, "
        "/pythonorg, /workingnomads, /freelancer, /estado, /pausa, "
        "/reanudar, /nota [texto], /resultado <lead_id> <resultado>, "
        "/reporte [días]. Mándame un enlace de Upwork o pega el "
        "texto de un job. Responde a cualquier mensaje sobre un lead para "
        "conversarlo.",
        "Ronin ready. /demo pushes the synthetic demo cards. You can also "
        "send an Upwork link or paste a job description. Reply to any "
        "message about a lead to talk about it.",
    )


def build_application(
    settings: Settings, service: RoninService, *, scheduling: bool = True
) -> Application:
    if not settings.telegram_bot_token or settings.telegram_chat_id is None:
        raise ServiceError("faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID")

    application = Application.builder().token(settings.telegram_bot_token).build()
    notifier = TelegramNotifier(application, settings.telegram_chat_id)
    service.notifier = notifier
    application.bot_data["service"] = service
    application.bot_data["notifier"] = notifier
    application.bot_data["editing"] = {}
    in_progress: set[tuple[str, int]] = set()

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Un doble toque, o un callback duplicado que reenvía el cliente, llega
        # como una segunda actualización: python-telegram-bot, al correr sin
        # concurrent_updates, la procesa después de la primera, así que el guard
        # en memoria ya no la ve. En main el bloque finally volvía a poner el
        # teclado original y reactivaba Confirmar.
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
                        "Ese envío ya está en curso o terminado.",
                        "That send is already in progress or finished.",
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
        answered = False
        try:
            await _answer(query, toast)
            answered = True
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
        except LocalRateLimit as exc:
            await notifier.send(
                tr(
                    settings,
                    f"límite local, reintenta en {exc.retry_after:.0f} s.",
                    f"local limit, retry in {exc.retry_after:.0f} s.",
                )
            )
        except OrgUidError:
            await service.notify_org_uid_once()
        except AlreadySent as exc:
            logger.info("callback %s ignorado lead=%s: ya enviado", action, lead_id)
            if not answered:
                await _answer(query, str(exc))
            clear_markup = True
        except (LimitRefused, ServiceError) as exc:
            logger.info("callback %s rechazado lead=%s", action, lead_id)
            await notifier.send(
                tr(settings, "No envío:", "Could not do that:") + f" {exc}"
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado en el callback")
            await notifier.send(
                tr(
                    settings,
                    _unexpected("el callback", exc),
                    f"Unexpected error in the callback: "
                    f"{type(exc).__name__}. Check the logs.",
                )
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
                if any("upwork.com" in url for url in urls):
                    await notifier.send(
                        tr(
                            settings,
                            "Leyendo job de Upwork…",
                            "Reading the Upwork job…",
                        )
                    )
                    await service.ingest_link(urls[0])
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
        except UpworkAuthError:
            await service.notify_auth_once()
        except LocalRateLimit as exc:
            await notifier.send(
                tr(
                    settings,
                    f"límite local, reintenta en {exc.retry_after:.0f} s.",
                    f"local limit, retry in {exc.retry_after:.0f} s.",
                )
            )
        except UpworkRateLimit as exc:
            await notifier.send(
                tr(
                    settings,
                    f"Upwork pidió esperar {exc.retry_after or 60:.0f}s; "
                    "no reintento ahora.",
                    f"Upwork asked to wait {exc.retry_after or 60:.0f}s; "
                    "I will not retry now.",
                )
            )
        except OrgUidError:
            await service.notify_org_uid_once()
        except (ServiceError, UpworkError) as exc:
            await notifier.send(
                tr(settings, "No pude procesarlo:", "Could not process it:") + f" {exc}"
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado en el mensaje")
            await notifier.send(_unexpected("el mensaje", exc, settings, "the message"))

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
                await service.run_searches(paced=True)
            await _report_search(manual=True)
        except SearchBusy:
            await notifier.send(
                tr(
                    settings,
                    "Ya hay una búsqueda en curso; espera a que termine.",
                    "A search is already running; wait for it to finish.",
                )
            )
        except UpworkAuthError:
            await service.notify_auth_once()
        except LocalRateLimit as exc:
            await notifier.send(
                tr(
                    settings,
                    f"límite local, reintenta en {exc.retry_after:.0f} s.",
                    f"local limit, retry in {exc.retry_after:.0f} s.",
                )
            )
        except UpworkRateLimit as exc:
            await notifier.send(
                tr(
                    settings,
                    f"Upwork pidió esperar {exc.retry_after or 60:.0f}s.",
                    f"Upwork asked to wait {exc.retry_after or 60:.0f}s.",
                )
            )
        except OrgUidError:
            await service.notify_org_uid_once()
        except UpworkError as exc:
            await notifier.send(
                tr(settings, "Error de Upwork:", "Upwork error:") + f" {exc}"
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado en /buscar")
            await notifier.send(_unexpected("/buscar", exc, settings))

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
                await notifier.send(
                    tr(settings, "No pude buscar:", "Could not search:") + f" {exc}"
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("error inesperado en /%s", name)
                await notifier.send(_unexpected(f"/{name}", exc, settings))

        return handler

    async def on_estado(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        await notifier.send(service.status_text())

    async def on_pausa(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        service.set_paused(True)
        await notifier.send(tr(settings, "Envío pausado.", "Sending paused."))

    async def on_reanudar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        service.set_paused(False)
        await notifier.send(tr(settings, "Envío reanudado.", "Sending resumed."))

    async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_owner(update, settings):
            return
        await notifier.send(start_text(settings))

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
                + f" {exc}"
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
                    "con /resultado <resultado>.",
                    "Usage: /resultado <lead_id> <outcome> or reply to a card with "
                    "/resultado <outcome>.",
                )
            )
            return
        try:
            lead = service.set_outcome_manual(target_id, value)
        except ServiceError as exc:
            await notifier.send(
                tr(
                    settings,
                    "No guardé el resultado:",
                    "I did not save the outcome:",
                )
                + f" {exc}"
            )
            return
        await notifier.send(
            tr(
                settings,
                f"Resultado de «{lead.title}»: {lead.outcome}.",
                f"Outcome for “{lead.title}”: {lead.outcome}.",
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
            await notifier.send(tr(settings, "Nada relevante.", "Nothing relevant."))
            return
        logger.info("búsqueda sin tarjetas; no aviso por Telegram")

    def _schedule_search_retry(
        context: ContextTypes.DEFAULT_TYPE, delay: float
    ) -> None:
        interval = settings.search_interval_minutes
        if interval is not None and delay > interval * 60:
            return
        for job in context.job_queue.get_jobs_by_name("search-retry"):
            job.schedule_removal()
        context.job_queue.run_once(
            run_search, when=timedelta(seconds=delay), name="search-retry"
        )

    async def run_search(context: ContextTypes.DEFAULT_TYPE) -> None:
        await run_invitations(context)
        try:
            await service.redeliver_cards()
            leads = await service.run_searches_if_idle(paced=True)
            if leads is not None:
                await _report_search(manual=False)
        except UpworkAuthError:
            await service.notify_auth_once()
        except LocalRateLimit as exc:
            _schedule_search_retry(context, max(float(exc.retry_after), 1.0))
        except UpworkRateLimit as exc:
            _schedule_search_retry(context, max(float(exc.retry_after or 60), 1.0))
        except OrgUidError:
            await service.notify_org_uid_once()
        except UpworkError as exc:
            await notifier.send(f"Búsqueda falló: {exc}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado en la búsqueda programada")
            await notifier.send(_unexpected("la búsqueda programada", exc))
        await run_client_replies(context)

    async def run_invitations(context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await service.sync_invitations(paced=True)
        except UpworkAuthError:
            await service.notify_auth_once()
        except LocalRateLimit as exc:
            logger.info(
                "límite local en invitaciones, reintento en %.0f s",
                float(exc.retry_after),
            )
        except UpworkRateLimit as exc:
            logger.info(
                "límite de Upwork en invitaciones, reintento en %.0f s",
                float(exc.retry_after or 60),
            )
        except OrgUidError:
            await service.notify_org_uid_once()
        except UpworkError as exc:
            logger.info("invitaciones fallaron: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado al sincronizar invitaciones")
            await notifier.send(_unexpected("la sincronización de invitaciones", exc))

    async def run_client_replies(_context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await service.poll_client_replies()
        except UpworkAuthError:
            await service.notify_auth_once()
        except LocalRateLimit as exc:
            logger.info(
                "límite local en respuestas de clientes, reintento en %.0f s",
                float(exc.retry_after),
            )
        except UpworkRateLimit as exc:
            logger.info(
                "límite de Upwork en respuestas de clientes, reintento en %.0f s",
                float(exc.retry_after or 60),
            )
        except OrgUidError:
            await service.notify_org_uid_once()
        except UpworkError as exc:
            logger.info("respuestas de clientes fallaron: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado al revisar respuestas de clientes")
            await notifier.send(_unexpected("las respuestas de clientes", exc))

    async def run_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
        now = datetime.now(ZoneInfo(settings.timezone))
        if not within_active_hours(settings, now):
            return
        await run_search(context)

    async def run_maintenance(context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await service.maintenance()
        except UpworkError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado en el mantenimiento programado")
            await notifier.send(_unexpected("el mantenimiento programado", exc))

    async def run_weekly_report(context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await notifier.send(service.report())
        except Exception as exc:  # noqa: BLE001
            logger.exception("error inesperado en el reporte semanal")
            await notifier.send(_unexpected("el reporte semanal", exc))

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

    async def on_error(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update is None and isinstance(context.error, NetworkError):
            # Corte de red del polling: PTB reintenta solo, no avisar.
            logger.warning(
                "corte de red en el polling de Telegram: %s",
                type(context.error).__name__,
            )
            return
        logger.error(
            "error no manejado en el bot",
            exc_info=context.error,
        )
        await notifier.send(_unexpected("el bot", context.error, settings, "the bot"))

    application.add_handler(CommandHandler("start", on_start))
    application.add_handler(CommandHandler("help", on_start))
    application.add_handler(CommandHandler("buscar", on_buscar, block=False))
    application.add_handler(CommandHandler("hn", _source_handler("hn"), block=False))
    application.add_handler(CommandHandler("wwr", _source_handler("wwr"), block=False))
    application.add_handler(
        CommandHandler("himalayas", _source_handler("himalayas"), block=False)
    )
    application.add_handler(
        CommandHandler("jobicy", _source_handler("jobicy"), block=False)
    )
    application.add_handler(
        CommandHandler("pythonorg", _source_handler("pythonorg"), block=False)
    )
    application.add_handler(
        CommandHandler("workingnomads", _source_handler("workingnomads"), block=False)
    )
    application.add_handler(
        CommandHandler("freelancer", _source_handler("freelancer"), block=False)
    )
    application.add_handler(CommandHandler("estado", on_estado))
    application.add_handler(CommandHandler("pausa", on_pausa))
    application.add_handler(CommandHandler("reanudar", on_reanudar))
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
    application = build_application(settings, service)
    application.run_polling()


__all__ = ["TelegramNotifier", "build_application", "run", "start_text"]
