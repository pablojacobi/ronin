from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, TimedOut

from ronin.portals.registry import builtin_registry
from ronin.service import LimitRefused
from ronin.telegram_bot import build_application
from tests.conftest import build_env, job_raw, make_settings, owner_notice

OWNER = 123
OTHER = 999


class StubService:
    send_in_progress = False

    def __init__(self) -> None:
        self.portals = builtin_registry()
        self.calls: list[str] = []
        self.last_search_summary: str | None = None
        self.search_worth_telling = False
        self.last_search_note: str | None = None
        self.search_in_progress = False
        self.latest_lead_id: int | None = 9

    def _hit(self, name: str) -> None:
        self.calls.append(name)
        raise AssertionError(f"{name} no debía ejecutarse")

    async def sync_invitations(self, **kwargs) -> None:
        self.calls.append("sync_invitations")

    async def run_searches(self, **kwargs) -> None:
        self._hit("run_searches")

    async def run_searches_if_idle(self, **kwargs) -> None:
        await self.run_searches(**kwargs)

    def search_retry_wait(self) -> float | None:
        return None

    async def redeliver_cards(self, **kwargs) -> list:
        self.calls.append("redeliver_cards")
        return []

    async def notify_waiting_jobs(self) -> None:
        pass

    async def poll_client_replies(self, **kwargs) -> int:
        self.calls.append("poll_client_replies")
        return 0

    def check_source(self, name: str) -> dict:
        return {"enabled": True}

    async def run_source_now(self, name: str) -> list:
        self.calls.append(f"run_source_now:{name}")
        self.last_search_summary = f"Búsqueda «{name}»: 0 ofertas."
        return []

    async def search_query(self, query: str, **kwargs) -> None:
        self._hit("search_query")

    async def ingest_link(self, url: str) -> None:
        self._hit("ingest_link")

    async def ingest_pasted(self, text: str) -> None:
        self._hit("ingest_pasted")

    async def start_prepare(self, lead_id: int, user_id: int) -> None:
        self.calls.append(f"start_prepare:{lead_id}")

    async def prepare(self, lead_id: int, user_id: int, **kwargs) -> None:
        mode = kwargs.get("payment_mode")
        self.calls.append(f"prepare:{lead_id}:{mode}")

    def lead_for_reply(self, message_id: int | None) -> int | None:
        return 5 if message_id == 777 else None

    def latest_lead(self) -> int | None:
        return self.latest_lead_id

    async def converse(self, lead_id: int, text: str) -> None:
        self.calls.append(f"converse:{lead_id}:{text}")

    async def research(self, lead_id: int, index: int) -> None:
        self.calls.append(f"research:{lead_id}:{index}")

    async def apply_proposal(self, lead_id: int) -> None:
        self.calls.append(f"apply_proposal:{lead_id}")

    async def discard_proposal(self, lead_id: int) -> None:
        self.calls.append(f"discard_proposal:{lead_id}")

    async def add_note(self, text: str) -> None:
        self.calls.append(f"add_note:{text}")

    async def apply_edit(self, lead_id: int, text: str) -> None:
        self._hit("apply_edit")

    async def discard(self, lead_id: int) -> None:
        self._hit("discard")

    async def confirm(self, lead_id: int, user_id: int, **kwargs) -> None:
        self._hit("confirm")

    async def cancel(self, lead_id: int) -> None:
        self._hit("cancel")

    async def notify_portal_problem(self, exc, *, always: bool = False) -> None:
        self._hit(owner_notice(exc))

    def link_labels(self) -> list[str]:
        return ["Upwork"]

    async def tell_switch_problems(self) -> None:
        return None

    async def recover_sending(self) -> None:
        self._hit("recover_sending")

    async def maintenance(self) -> None:
        self._hit("maintenance")

    def status_text(self) -> str:
        self._hit("status_text")
        return ""

    def set_paused(self, paused: bool) -> None:
        self._hit("set_paused")


def _app(tmp_path, service=None):
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    service = service or StubService()
    application = build_application(settings, service)
    return application, service


def _handlers(application):
    return [handler for group in application.handlers.values() for handler in group]


def _command(application, name: str):
    for handler in _handlers(application):
        if getattr(handler, "commands", None) and name in handler.commands:
            return handler
    raise AssertionError(f"falta el comando {name}")


def _message(application):
    for handler in _handlers(application):
        if type(handler).__name__ == "MessageHandler":
            return handler
    raise AssertionError("falta el MessageHandler")


def _callback(application):
    for handler in _handlers(application):
        if type(handler).__name__ == "CallbackQueryHandler":
            return handler
    raise AssertionError("falta el CallbackQueryHandler")


def _context(application, args=None):
    return SimpleNamespace(
        application=application,
        bot_data=application.bot_data,
        job_queue=application.job_queue,
        args=args or [],
    )


@pytest.mark.parametrize(
    "name", ["start", "help", "buscar", "estado", "pausa", "reanudar"]
)
async def test_commands_ignore_other_chat(tmp_path, name: str) -> None:
    application, service = _app(tmp_path)
    handler = _command(application, name)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=OTHER))
    await handler.callback(update, _context(application, args=["python"]))
    assert service.calls == []


async def test_text_handler_ignores_other_chat(tmp_path) -> None:
    application, service = _app(tmp_path)
    handler = _message(application)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OTHER),
        effective_message=SimpleNamespace(
            text="https://www.upwork.com/jobs/~1", from_user=SimpleNamespace(id=OTHER)
        ),
    )
    await handler.callback(update, _context(application))
    assert service.calls == []


@pytest.mark.parametrize(
    "data", ["prepare:1", "edit:1", "discard:1", "confirm:1", "cancel:1"]
)
async def test_callbacks_ignore_other_chat(tmp_path, data: str) -> None:
    application, service = _app(tmp_path)
    handler = _callback(application)

    async def answer() -> None:
        return None

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OTHER),
        callback_query=SimpleNamespace(
            data=data, from_user=SimpleNamespace(id=OTHER), answer=answer
        ),
    )
    await handler.callback(update, _context(application))
    assert service.calls == []


class BoomService(StubService):
    async def search_query(self, query: str, **kwargs) -> None:
        raise TypeError("boom")


async def test_buscar_unexpected_error_notifies_and_logs(
    tmp_path, monkeypatch, caplog
) -> None:
    from ronin import telegram_bot

    application, _ = _app(tmp_path, BoomService())
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _command(application, "buscar")
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER))
    await handler.callback(update, _context(application, args=["python"]))

    assert "Error inesperado en /buscar: TypeError. Revisa los logs." in sent
    assert "TypeError" in caplog.text
    assert "Traceback" in caplog.text


class SearchService(StubService):
    def __init__(self, summary: str, *, worth_telling: bool = False) -> None:
        super().__init__()
        self.summary = summary
        self.worth_telling = worth_telling

    async def run_searches(self, **kwargs) -> None:
        self.last_search_summary = self.summary
        self.search_worth_telling = self.worth_telling

    async def search_query(self, query: str, **kwargs) -> None:
        self.last_search_summary = self.summary
        self.search_worth_telling = self.worth_telling


async def test_buscar_stays_short_without_relevant_offers(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    summary = "Búsqueda «python»: 0 ofertas · 0 ya vistas."
    application, _ = _app(tmp_path, SearchService(summary))
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _command(application, "buscar")
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER))
    await handler.callback(update, _context(application, args=["python"]))

    assert sent == ["Buscando…", "Nada relevante."]


async def test_buscar_does_not_send_the_scan_when_there_is_a_card(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    summary = "Búsqueda «python»: 1 ofertas · 0 ya vistas · 1 tarjetas."
    application, _ = _app(tmp_path, SearchService(summary, worth_telling=True))
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _command(application, "buscar")
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER))
    await handler.callback(update, _context(application, args=["python"]))

    assert sent == ["Buscando…"]


async def test_scheduled_search_stays_silent_without_relevant_offers(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    summary = "Búsqueda «python»: 0 ofertas · 0 ya vistas."
    application, _ = _app(tmp_path, SearchService(summary))
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    run_search = next(
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_search"
    )
    await run_search.callback(_context(application))

    assert sent == []


async def test_scheduled_search_stays_silent_when_the_card_already_went_out(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    summary = "Búsqueda «python»: 1 ofertas · 0 ya vistas · 1 tarjetas."
    application, _ = _app(tmp_path, SearchService(summary, worth_telling=True))
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    run_search = next(
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_search"
    )
    await run_search.callback(_context(application))

    assert sent == []


@pytest.mark.parametrize(
    ("command", "source"),
    [("hn", "hn"), ("wwr", "wwr"), ("pythonorg", "pythonorg")],
)
async def test_source_commands_run_source_and_send_summary(
    tmp_path, monkeypatch, command: str, source: str
) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path)
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _command(application, command)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER))
    await handler.callback(update, _context(application))

    assert service.calls == [f"run_source_now:{source}"]
    assert sent == [f"Buscando en {source.upper()}…", "Nada relevante."]


def test_application_registers_error_handler(tmp_path) -> None:
    application, _ = _app(tmp_path)
    assert application.error_handlers


class RefusingService(StubService):
    async def confirm(self, lead_id: int, user_id: int, **kwargs) -> None:
        raise LimitRefused("límite diario de propuestas alcanzado")


async def test_callback_limit_refused_is_not_unexpected(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    application, _ = _app(tmp_path, RefusingService())
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    async def answer(text=None) -> None:
        return None

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _callback(application)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        callback_query=SimpleNamespace(
            data="confirm:1", from_user=SimpleNamespace(id=OWNER), answer=answer
        ),
    )
    await handler.callback(update, _context(application))

    assert sent == ["No envío: límite diario de propuestas alcanzado"]


class QuietService(StubService):
    async def prepare(self, lead_id: int, user_id: int) -> None:
        self.calls.append(f"prepare:{lead_id}")

    async def confirm(self, lead_id: int, user_id: int, **kwargs) -> None:
        self.calls.append(f"confirm:{lead_id}")


@pytest.mark.parametrize(
    "error",
    [
        BadRequest(
            "Query is too old and response timeout expired or query id is invalid"
        ),
        TimedOut("timed out"),
        NetworkError("network"),
    ],
)
async def test_stale_callback_answer_is_not_unexpected(
    tmp_path, monkeypatch, caplog, error: Exception
) -> None:
    from ronin import telegram_bot

    caplog.set_level(logging.INFO)
    application, service = _app(tmp_path, QuietService())
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    async def answer(text=None) -> None:
        raise error

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _callback(application)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        callback_query=SimpleNamespace(
            data="confirm:7", from_user=SimpleNamespace(id=OWNER), answer=answer
        ),
    )
    await handler.callback(update, _context(application))

    assert service.calls == ["confirm:7"]
    assert all("Error inesperado" not in text for text in sent)
    assert type(error).__name__ in caplog.text


async def _run_on_error(tmp_path, monkeypatch, update, error):
    from ronin import telegram_bot

    application, _ = _app(tmp_path)
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = next(iter(application.error_handlers))
    context = SimpleNamespace(error=error)
    await handler(update, context)
    return sent


@pytest.mark.parametrize("error_cls", [NetworkError, TimedOut])
async def test_polling_network_error_is_silent(
    tmp_path, monkeypatch, caplog, error_cls
) -> None:
    with caplog.at_level(logging.WARNING):
        sent = await _run_on_error(tmp_path, monkeypatch, None, error_cls("x"))
    assert sent == []
    records = [r for r in caplog.records if r.name.endswith("telegram_bot")]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].exc_info is None
    assert error_cls.__name__ in caplog.text
    assert "Traceback" not in caplog.text


async def test_polling_non_network_error_still_notifies(tmp_path, monkeypatch) -> None:
    sent = await _run_on_error(tmp_path, monkeypatch, None, RuntimeError("x"))
    assert sent == ["Error inesperado en el bot: RuntimeError. Revisa los logs."]


async def test_network_error_with_update_still_notifies(tmp_path, monkeypatch) -> None:
    sent = await _run_on_error(tmp_path, monkeypatch, object(), NetworkError("x"))
    assert sent == ["Error inesperado en el bot: NetworkError. Revisa los logs."]


def _callback_update(data: str):
    async def answer(text=None) -> None:
        return None

    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        callback_query=SimpleNamespace(
            data=data, from_user=SimpleNamespace(id=OWNER), answer=answer
        ),
    )


async def test_prepare_callback_asks_through_start_prepare(tmp_path) -> None:
    application, service = _app(tmp_path)
    handler = _callback(application)
    await handler.callback(_callback_update("prepare:3"), _context(application))
    assert service.calls == ["start_prepare:3"]


@pytest.mark.parametrize("mode", ["by_milestone", "by_project"])
async def test_terms_callback_creates_with_chosen_mode(tmp_path, mode: str) -> None:
    application, service = _app(tmp_path)
    handler = _callback(application)
    await handler.callback(_callback_update(f"terms:3:{mode}"), _context(application))
    assert service.calls == [f"prepare:3:{mode}"]


async def test_research_and_proposal_callbacks(tmp_path) -> None:
    application, service = _app(tmp_path)
    handler = _callback(application)
    await handler.callback(_callback_update("research:3:0"), _context(application))
    await handler.callback(_callback_update("useproposal:3"), _context(application))
    await handler.callback(_callback_update("dropproposal:3"), _context(application))
    assert service.calls == [
        "research:3:0",
        "apply_proposal:3",
        "discard_proposal:3",
    ]


async def test_reply_to_a_card_goes_to_the_lead(tmp_path) -> None:
    application, service = _app(tmp_path)
    handler = _message(application)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        effective_message=SimpleNamespace(
            text="hazla más vendida",
            from_user=SimpleNamespace(id=OWNER),
            reply_to_message=SimpleNamespace(message_id=777),
        ),
    )
    await handler.callback(update, _context(application))
    assert service.calls == ["converse:5:hazla más vendida"]


async def test_reply_to_unknown_message_does_not_ingest(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path)
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _message(application)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        effective_message=SimpleNamespace(
            text="texto suelto",
            from_user=SimpleNamespace(id=OWNER),
            reply_to_message=SimpleNamespace(message_id=123),
        ),
    )
    await handler.callback(update, _context(application))
    assert service.calls == []
    assert sent and "lead" in sent[-1]


async def test_nota_command_stores_note(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path)
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _command(application, "nota")
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER))
    await handler.callback(update, _context(application, args=["mejorar", "tono"]))
    assert service.calls == ["add_note:mejorar tono"]
    assert sent == ["Anotado."]


def _text_update(text: str):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        effective_message=SimpleNamespace(
            text=text, from_user=SimpleNamespace(id=OWNER)
        ),
    )


async def test_short_text_without_reply_goes_to_latest_lead(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path)
    service.latest_lead_id = 9
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _message(application)
    text = "puedo elegir o el cliente solo quiere por milestone?"
    await handler.callback(_text_update(text), _context(application))

    assert service.calls == [f"converse:9:{text}"]
    assert sent == []


async def test_short_text_without_lead_asks_to_reply(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path)
    service.latest_lead_id = None
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _message(application)
    await handler.callback(_text_update("hola"), _context(application))

    assert service.calls == []
    assert sent == ["Responde al mensaje del trabajo del que quieres hablar."]


class RoutingService(StubService):
    def __init__(self) -> None:
        super().__init__()
        self.latest_lead_id = 9

    async def ingest_pasted(self, text: str) -> None:
        self.calls.append(f"ingest_pasted:{len(text)}")

    async def ingest_link(self, url: str) -> None:
        self.calls.append(f"ingest_link:{url}")


_FOUR_LINE_POSTING = (
    "Línea uno del job con detalles del proyecto\n"
    "Línea dos con requisitos técnicos claros\n"
    "Línea tres sobre plazos y presupuesto\n"
    "Línea cuatro con más contexto del cliente " + "x" * 80
)


@pytest.mark.parametrize("text", ["x" * 401, _FOUR_LINE_POSTING])
async def test_long_or_multiline_text_still_ingests_as_pasted(
    tmp_path, monkeypatch, text: str
) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path, RoutingService())
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _message(application)
    await handler.callback(_text_update(text), _context(application))

    assert service.calls == [f"ingest_pasted:{len(text)}"]
    assert sent == ["Evaluando texto pegado…"]


async def test_two_line_short_question_goes_to_converse(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path)
    service.latest_lead_id = 9
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _message(application)
    text = "puedo elegir\no el cliente solo quiere por milestone?"
    await handler.callback(_text_update(text), _context(application))

    assert service.calls == [f"converse:9:{text}"]
    assert sent == []


async def test_job_url_still_goes_to_link_ingest(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path, RoutingService())
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _message(application)
    url = "https://www.upwork.com/jobs/~123"
    await handler.callback(_text_update(f"mira este job {url}"), _context(application))

    assert service.calls == [f"ingest_link:{url}"]
    assert sent == ["Leyendo job de Upwork…"]


class DiscardService(StubService):
    def __init__(self, outcomes: list[str]) -> None:
        super().__init__()
        self.outcomes = outcomes

    async def discard(self, lead_id: int):
        self.calls.append(f"discard:{lead_id}")
        return SimpleNamespace(outcome=self.outcomes.pop(0))


def _discard_update(edit) -> SimpleNamespace:
    async def answer() -> None:
        return None

    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        callback_query=SimpleNamespace(
            data="discard:5",
            from_user=SimpleNamespace(id=OWNER),
            answer=answer,
            edit_message_reply_markup=edit,
        ),
    )


async def test_double_discard_callback_has_no_unexpected_error(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    application, service = _app(
        tmp_path, DiscardService(["discarded", "already_discarded"])
    )
    sent: list[str] = []
    edits: list[dict] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    async def edit(**kwargs) -> None:
        edits.append(kwargs)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _callback(application)
    for _ in range(2):
        await handler.callback(_discard_update(edit), _context(application))

    assert service.calls == ["discard:5", "discard:5"]
    assert sent == ["Descartado.", "Ya estaba descartado."]
    assert edits == [{}]
    assert all("Error inesperado" not in text for text in sent)


async def test_discarding_a_protected_lead_says_why(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    application, _service = _app(tmp_path, DiscardService(["protected"]))
    sent: list[str] = []
    edits: list[dict] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    async def edit(**kwargs) -> None:
        edits.append(kwargs)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    await _callback(application).callback(_discard_update(edit), _context(application))

    assert sent == [telegram_bot._DISCARD_PROTECTED]
    assert edits == []


async def test_discard_protected_lead_does_not_say_discarded(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    application, service = _app(tmp_path, DiscardService(["protected"]))
    sent: list[str] = []
    edits: list[dict] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    async def edit(**kwargs) -> None:
        edits.append(kwargs)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _callback(application)
    await handler.callback(_discard_update(edit), _context(application))

    assert service.calls == ["discard:5"]
    assert sent == ["Esta propuesta ya se envió (o está en envío); no se descarta."]
    assert edits == []


@pytest.mark.parametrize(
    "error",
    [
        BadRequest("Message is not modified"),
        TimedOut("timed out"),
        NetworkError("network"),
    ],
)
async def test_discard_keyboard_removal_failure_is_swallowed(
    tmp_path, monkeypatch, caplog, error: Exception
) -> None:
    from ronin import telegram_bot

    caplog.set_level(logging.INFO)
    application, _ = _app(tmp_path, DiscardService(["discarded"]))
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    async def edit(**kwargs) -> None:
        raise error

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    handler = _callback(application)
    await handler.callback(_discard_update(edit), _context(application))

    assert sent == ["Descartado."]
    assert "Error inesperado" not in caplog.text
    assert type(error).__name__ in caplog.text


ORIGINAL_MARKUP = InlineKeyboardMarkup(
    [[InlineKeyboardButton("Preparar envío", callback_data="prepare:3")]]
)


class RecordingQuery:
    def __init__(self, data, events, original=ORIGINAL_MARKUP) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=OWNER)
        self.events = events
        self.answers: list[str | None] = []
        self.edits: list = []
        self.message = SimpleNamespace(reply_markup=original)

    async def answer(self, text=None) -> None:
        if self.answers:
            raise BadRequest("query is too old or query ID is invalid")
        self.answers.append(text)
        self.events.append(("answer", text))

    async def edit_message_reply_markup(self, reply_markup=None) -> None:
        self.edits.append(reply_markup)
        self.events.append(("edit", reply_markup))


class SlowService(StubService):
    def __init__(self, events, *, error=None, gate=None) -> None:
        super().__init__()
        self.events = events
        self.error = error
        self.gate = gate

    async def start_prepare(self, lead_id: int, user_id: int) -> None:
        self.calls.append(f"start_prepare:{lead_id}")
        self.events.append(("service", f"start_prepare:{lead_id}"))
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error

    async def prepare(self, lead_id: int, user_id: int, **kwargs) -> None:
        mode = kwargs.get("payment_mode")
        self.calls.append(f"prepare:{lead_id}:{mode}")
        self.events.append(("service", f"prepare:{lead_id}:{mode}"))
        if self.error is not None:
            raise self.error

    async def confirm(self, lead_id: int, user_id: int, **kwargs) -> None:
        self.calls.append(f"confirm:{lead_id}")
        self.events.append(("service", f"confirm:{lead_id}"))
        if self.error is not None:
            raise self.error


def _update_for(query):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER), callback_query=query
    )


@pytest.mark.parametrize(
    "data,toast",
    [
        ("prepare:3", "⏳ Preparando envío…"),
        ("terms:3:by_project", "⏳ Preparando…"),
        ("confirm:3", "⏳ Enviando…"),
    ],
)
async def test_slow_callback_answers_with_toast(
    tmp_path, data: str, toast: str
) -> None:
    events: list = []
    application, _ = _app(tmp_path, SlowService(events))
    query = RecordingQuery(data, events)
    await _callback(application).callback(_update_for(query), _context(application))
    assert query.answers == [toast]


async def test_keyboard_replaced_before_slow_service_call(tmp_path) -> None:
    events: list = []
    application, _ = _app(tmp_path, SlowService(events))
    query = RecordingQuery("prepare:3", events)
    await _callback(application).callback(_update_for(query), _context(application))

    assert query.edits[0] is not ORIGINAL_MARKUP
    assert query.edits[0].inline_keyboard[0][0].text == "⏳ Preparando envío…"
    assert query.edits[0].inline_keyboard[0][0].callback_data == "noop"
    assert query.edits[-1] is ORIGINAL_MARKUP
    first_edit = next(i for i, event in enumerate(events) if event[0] == "edit")
    service_call = next(i for i, event in enumerate(events) if event[0] == "service")
    assert first_edit < service_call


async def test_keyboard_restored_when_slow_service_raises(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    events: list = []
    application, _ = _app(tmp_path, SlowService(events, error=RuntimeError("boom")))
    query = RecordingQuery("prepare:3", events)
    await _callback(application).callback(_update_for(query), _context(application))

    assert query.edits[-1] is ORIGINAL_MARKUP
    assert len(query.edits) == 2
    assert sent == ["Error inesperado en el callback: RuntimeError. Revisa los logs."]


async def test_noop_callback_is_ignored(tmp_path) -> None:
    events: list = []
    application, service = _app(tmp_path, SlowService(events))
    query = RecordingQuery("noop", events)
    await _callback(application).callback(_update_for(query), _context(application))

    assert query.answers == [None]
    assert query.edits == []
    assert service.calls == []


async def test_double_press_while_in_progress_calls_service_once(tmp_path) -> None:
    events: list = []
    gate = asyncio.Event()
    application, service = _app(tmp_path, SlowService(events, gate=gate))
    handler = _callback(application)
    first = RecordingQuery("prepare:3", events)
    second = RecordingQuery("prepare:3", events)

    async def press(query) -> None:
        await handler.callback(_update_for(query), _context(application))

    both = asyncio.gather(press(first), press(second))
    for _ in range(100):
        if second.answers:
            break
        await asyncio.sleep(0)
    gate.set()
    await both

    assert service.calls == ["start_prepare:3"]
    assert second.answers == ["⏳ Ya está en curso…"]


async def test_confirm_sends_one_message_and_clears_the_preview_keyboard(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    env = build_env(tmp_path, mode="live")
    env.mcp.responses[("manage_proposals", "create")] = {
        "status": "preview",
        "type": "proposal",
        "preview_id": "pv-1",
        "expires_at": "2099-01-01T00:00:00Z",
        "preview": {
            "connects_cost": 8,
            "connects_balance": 90,
            "charged_amount": 50,
            "can_apply": True,
        },
    }
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    lead = await env.service.ingest_job(
        job_raw(job_type="hourly", budget="$45.00-$60.00/hr"), source="upwork"
    )
    application, service = _app(tmp_path, env.service)
    sent: list[tuple[str, object]] = []

    async def fake_send(self, text, buttons=None, url_buttons=None):
        sent.append((text, buttons))
        return 2000 + len(sent)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    await service.prepare(lead.id, 42)
    preview = next(item for item in sent if item[0].startswith("Preview de propuesta:"))
    data = next(
        data
        for row in preview[1]
        for _label, data in row
        if data.startswith("confirm:")
    )
    handler = _callback(application)

    query = RecordingQuery(data, [])
    await handler.callback(_update_for(query), _context(application))

    texts = [text for text, _ in sent]
    assert texts.count("Propuesta enviada a Upwork.") == 1
    assert query.edits[-1] is None

    second = RecordingQuery(data, [])
    await handler.callback(_update_for(second), _context(application))

    assert second.answers == ["Ya se envió."]
    assert "Ya se envió." not in [text for text, _ in sent]
    assert second.edits[-1] is None
    assert env.mcp.count("confirm_preview") == 1


class StatusService(StubService):
    def __init__(self, status: str) -> None:
        super().__init__()
        self.db = SimpleNamespace(
            get_lead=lambda lead_id: SimpleNamespace(status=status)
        )


@pytest.mark.parametrize(
    "ui_language,expected",
    [
        (
            "es",
            "No sé si ese envío salió. Revísalo y dímelo con "
            "/resultado 3 enviado o no_enviado.",
        ),
        (
            "en",
            "I do not know whether that send went out. Check and tell me with "
            "/resultado 3 sent or not_sent.",
        ),
    ],
)
async def test_confirm_unknown_send_answers_once_without_confirming(
    tmp_path, monkeypatch, ui_language: str, expected: str
) -> None:
    from ronin import telegram_bot

    settings = make_settings(tmp_path)
    settings.ui_language = ui_language
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    service = StatusService("send_unknown")
    application = build_application(settings, service)
    sent: list[str] = []

    async def fake_send(self, text, buttons=None, url_buttons=None):
        sent.append(text)
        return 1

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    query = RecordingQuery("confirm:3", [])

    await _callback(application).callback(_update_for(query), _context(application))

    assert query.answers == [expected]
    assert service.calls == []
    assert sent == []
    assert query.edits == [None]
