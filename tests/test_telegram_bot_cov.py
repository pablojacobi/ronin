from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

from ronin.portals.registry import builtin_registry
from ronin.portals.upwork.client import (
    LocalRateLimit,
    OrgUidError,
    UpworkAuthError,
    UpworkError,
    UpworkRateLimit,
)
from ronin.service import LimitRefused, SearchBusy, ServiceError
from ronin.telegram_bot import (
    TELEGRAM_MESSAGE_LIMIT,
    TelegramNotifier,
    build_application,
    within_active_hours,
)
from tests.conftest import make_settings, owner_notice

OWNER = 123
OTHER = 999


class StubService:
    send_in_progress = False

    def __init__(self) -> None:
        self.portals = builtin_registry()
        self.calls: list[str] = []
        self.kwargs: list[dict] = []
        self.errors: dict[str, Exception] = {}
        self._busy = False
        self.latest_lead_id: int | None = 9
        self.search_worth_telling = False
        self.last_search_note: str | None = None
        self.status_text_value = "estado ok"
        self.paused: list[bool] = []

    @property
    def search_in_progress(self) -> bool:
        return self._busy

    def search_commands(self) -> list[str]:
        return []

    def _maybe(self, name: str) -> None:
        exc = self.errors.get(name)
        if exc is not None:
            raise exc

    async def sync_invitations(self, **kwargs) -> None:
        self.calls.append("sync_invitations")
        self._maybe("sync_invitations")

    async def run_searches(self, **kwargs) -> None:
        self.calls.append("run_searches")
        self.kwargs.append(kwargs)
        self._maybe("run_searches")

    async def run_searches_if_idle(self, **kwargs) -> None:
        await self.run_searches(**kwargs)

    def search_retry_wait(self) -> float | None:
        return getattr(self.errors.get("run_searches"), "wait_seconds", None)

    def take_search_retries(self) -> frozenset[str]:
        return frozenset({"upwork"})

    def portal_error_text(self, exc: Exception) -> str:
        return str(exc)

    async def redeliver_cards(self, **kwargs) -> list:
        self.calls.append("redeliver_cards")
        return []

    async def notify_waiting_jobs(self) -> None:
        self.calls.append("notify_waiting_jobs")

    async def poll_client_replies(self, **kwargs) -> int:
        self.calls.append("poll_client_replies")
        self._maybe("poll_client_replies")
        return 0

    async def search_query(self, query: str, **kwargs) -> None:
        self.calls.append(f"search_query:{query}")
        self._maybe("search_query")

    def check_source(self, name: str) -> dict:
        return {"enabled": True}

    async def run_source_now(self, name: str) -> None:
        self.calls.append(f"run_source_now:{name}")
        self._maybe("run_source_now")

    async def discard(self, lead_id: int):
        self.calls.append(f"discard:{lead_id}")
        self._maybe("discard")
        return SimpleNamespace(outcome="discarded")

    async def prepare(self, lead_id: int, user_id: int, **kwargs) -> None:
        mode = kwargs.get("payment_mode")
        self.calls.append(f"prepare:{lead_id}:{mode}")
        self._maybe("prepare")

    async def research(self, lead_id: int, index: int) -> None:
        self.calls.append(f"research:{lead_id}:{index}")

    async def start_prepare(self, lead_id: int, user_id: int) -> None:
        self.calls.append(f"start_prepare:{lead_id}")

    async def confirm(self, lead_id: int, user_id: int, **kwargs) -> None:
        token = kwargs.get("preview_token")
        self.calls.append(f"confirm:{lead_id}:{token}")
        self._maybe("confirm")

    async def cancel(self, lead_id: int) -> None:
        self.calls.append(f"cancel:{lead_id}")

    async def apply_proposal(self, lead_id: int) -> None:
        self.calls.append(f"apply_proposal:{lead_id}")

    async def discard_proposal(self, lead_id: int) -> None:
        self.calls.append(f"discard_proposal:{lead_id}")

    async def apply_edit(self, lead_id: int, text: str) -> None:
        self.calls.append(f"apply_edit:{lead_id}:{text}")

    async def ingest_link(self, url: str) -> None:
        self.calls.append(f"ingest_link:{url}")
        self._maybe("ingest_link")

    async def ingest_pasted(self, text: str) -> None:
        self.calls.append(f"ingest_pasted:{len(text)}")

    def lead_for_reply(self, message_id: int | None) -> int | None:
        return 5 if message_id == 777 else None

    def latest_lead(self) -> int | None:
        return self.latest_lead_id

    async def converse(self, lead_id: int, text: str) -> None:
        self.calls.append(f"converse:{lead_id}:{text}")
        self._maybe("converse")

    async def add_note(self, text: str) -> None:
        self.calls.append(f"add_note:{text}")
        self._maybe("add_note")

    async def notify_portal_problem(self, exc, *, always: bool = False) -> None:
        self.calls.append(owner_notice(exc))

    def link_labels(self) -> list[str]:
        return ["Upwork"]

    async def tell_switch_problems(self) -> None:
        return None

    async def recover_sending(self) -> None:
        self.calls.append("recover_sending")
        self._maybe("recover_sending")

    async def maintenance(self) -> None:
        self.calls.append("maintenance")
        self._maybe("maintenance")

    def status_text(self) -> str:
        return self.status_text_value

    def set_paused(self, paused: bool) -> None:
        self.paused.append(paused)

    def set_outcome_manual(self, lead_id: int, value: str):
        self.calls.append(f"set_outcome_manual:{lead_id}:{value}")
        return SimpleNamespace(outcome=value.replace(" ", "_"), shown_title="Lead")

    def report(self, *, days: int = 28) -> str:
        self.calls.append(f"report:{days}")
        return f"reporte {days}"


def _app(tmp_path, service=None, *, schedule=None):
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    if schedule is not None:
        settings.schedule = schedule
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


def _job(application, name: str):
    return next(
        job for job in application.job_queue.jobs() if job.callback.__name__ == name
    )


def _context(application, args=None):
    return SimpleNamespace(
        application=application,
        bot_data=application.bot_data,
        job_queue=application.job_queue,
        args=args or [],
    )


def _patch_send(monkeypatch):
    from ronin import telegram_bot

    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    return sent


def _owner_update(**extra):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER), **extra)


def _callback_update(data: str, *, answer=None, edit=None):
    async def default_answer(text=None) -> None:
        return None

    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        callback_query=SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=OWNER),
            answer=answer or default_answer,
            edit_message_reply_markup=edit,
        ),
    )


def _text_update(text: str | None = "hola", **extra):
    message = SimpleNamespace(text=text, from_user=SimpleNamespace(id=OWNER), **extra)
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER), effective_message=message
    )


class FakeBot:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


async def test_notifier_send_builds_markup_and_returns_message_id() -> None:
    bot = FakeBot([SimpleNamespace(message_id=41), SimpleNamespace(message_id=42)])
    application = SimpleNamespace(bot=bot)
    notifier = TelegramNotifier(application, OWNER)

    first = await notifier.send("hola", [[("Abrir", "view:1")]])
    second = await notifier.send("sin botones")

    assert first == 41
    assert second == 42
    assert bot.calls[0]["chat_id"] == OWNER
    assert bot.calls[0]["text"] == "hola"
    assert bot.calls[0]["parse_mode"] == "Markdown"
    keyboard = bot.calls[0]["reply_markup"].inline_keyboard
    assert keyboard[0][0].text == "Abrir"
    assert keyboard[0][0].callback_data == "view:1"
    assert bot.calls[1]["reply_markup"] is None


async def test_notifier_send_retries_plain_after_bad_request() -> None:
    bot = FakeBot([BadRequest("cant parse markdown"), SimpleNamespace(message_id=7)])
    application = SimpleNamespace(bot=bot)
    notifier = TelegramNotifier(application, OWNER)

    message_id = await notifier.send("texto *roto", [[("Ver", "view:1")]])

    assert message_id == 7
    assert len(bot.calls) == 2
    assert bot.calls[0]["parse_mode"] == "Markdown"
    assert "parse_mode" not in bot.calls[1]
    assert bot.calls[1]["reply_markup"] is not None


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


async def test_notifier_splits_long_text_and_keeps_buttons_on_last() -> None:
    text = "a" * 3000 + "\n" + "b" * 3000
    bot = FakeBot([SimpleNamespace(message_id=11), SimpleNamespace(message_id=12)])
    notifier = TelegramNotifier(SimpleNamespace(bot=bot), OWNER)

    message_id = await notifier.send(text, [[("Abrir", "view:1")]])

    assert message_id == 12
    assert len(bot.calls) == 2
    for call in bot.calls:
        assert _utf16_units(call["text"]) <= TELEGRAM_MESSAGE_LIMIT
    assert "".join(call["text"] for call in bot.calls) == text
    assert bot.calls[0]["reply_markup"] is None
    assert bot.calls[1]["reply_markup"] is not None


async def test_notifier_never_splits_a_surrogate_pair() -> None:
    text = "a" * 4095 + "😀" + "b" * 20
    bot = FakeBot([SimpleNamespace(message_id=1), SimpleNamespace(message_id=2)])
    notifier = TelegramNotifier(SimpleNamespace(bot=bot), OWNER)

    message_id = await notifier.send(text)

    assert message_id == 2
    assert bot.calls[0]["text"] == "a" * 4095
    assert bot.calls[1]["text"] == "😀" + "b" * 20
    for call in bot.calls:
        assert _utf16_units(call["text"]) <= TELEGRAM_MESSAGE_LIMIT
    assert "".join(call["text"] for call in bot.calls) == text


async def test_notifier_hard_cuts_text_without_newlines() -> None:
    text = "x" * 5000
    bot = FakeBot([SimpleNamespace(message_id=1), SimpleNamespace(message_id=2)])
    notifier = TelegramNotifier(SimpleNamespace(bot=bot), OWNER)

    await notifier.send(text)

    assert [call["text"] for call in bot.calls] == [
        "x" * TELEGRAM_MESSAGE_LIMIT,
        "x" * (5000 - TELEGRAM_MESSAGE_LIMIT),
    ]


async def test_notifier_falls_back_to_plain_per_broken_chunk() -> None:
    text = "a" * 3000 + "\n" + "b" * 3000
    bot = FakeBot(
        [
            BadRequest("cant parse markdown"),
            SimpleNamespace(message_id=1),
            SimpleNamespace(message_id=2),
        ]
    )
    notifier = TelegramNotifier(SimpleNamespace(bot=bot), OWNER)

    message_id = await notifier.send(text, [[("Ver", "view:1")]])

    assert message_id == 2
    assert len(bot.calls) == 3
    assert bot.calls[0]["parse_mode"] == "Markdown"
    assert "parse_mode" not in bot.calls[1]
    assert bot.calls[1]["reply_markup"] is None
    assert bot.calls[2]["parse_mode"] == "Markdown"
    assert bot.calls[2]["reply_markup"] is not None


async def test_notifier_short_text_stays_one_message() -> None:
    bot = FakeBot([SimpleNamespace(message_id=5)])
    notifier = TelegramNotifier(SimpleNamespace(bot=bot), OWNER)

    message_id = await notifier.send("hola")

    assert message_id == 5
    assert len(bot.calls) == 1


@pytest.mark.parametrize(
    ("token", "chat_id"),
    [(None, OWNER), ("123:token", None)],
)
def test_build_application_requires_token_and_chat(tmp_path, token, chat_id) -> None:
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = token
    settings.telegram_chat_id = chat_id
    with pytest.raises(ServiceError, match="TELEGRAM_BOT_TOKEN"):
        build_application(settings, StubService())


def test_build_application_schedules_valid_times_only(tmp_path) -> None:
    application, _ = _app(tmp_path, schedule=["09:30", "not-a-time", "18:45"])
    search_jobs = [
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_search"
    ]
    assert len(search_jobs) == 2
    hours_minutes = sorted(
        (
            str(job.trigger.fields[5]),
            str(job.trigger.fields[6]),
        )
        for job in search_jobs
    )
    assert hours_minutes == [("18", "45"), ("9", "30")]


def test_build_application_registers_repeating_tick(tmp_path) -> None:
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    settings.search_interval_minutes = 45
    application = build_application(settings, StubService())

    tick = [
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_tick"
    ]
    assert len(tick) == 1
    assert tick[0].trigger.interval.total_seconds() == 45 * 60
    assert not [
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_search"
    ]


def test_legacy_schedule_still_registers_daily_jobs(tmp_path) -> None:
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    settings.search_interval_minutes = None
    settings.schedule = ["10:15"]
    application = build_application(settings, StubService())

    assert [
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_search"
    ]
    assert not [
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_tick"
    ]


@pytest.fixture
def at_noon(monkeypatch) -> None:
    """El bot ve siempre mediodía: "23:59" cierra la franja a las 23:59:00."""

    class Noon(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 12, 0, tzinfo=tz)

    monkeypatch.setattr("ronin.telegram_bot.datetime", Noon)


@pytest.mark.usefixtures("at_noon")
async def test_tick_runs_invitations_before_searches(tmp_path) -> None:
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    settings.search_interval_minutes = 45
    settings.active_hours = ["00:00", "23:59"]
    service = StubService()
    application = build_application(settings, service)

    await _job(application, "run_tick").callback(_context(application))

    assert service.calls == [
        "sync_invitations",
        "redeliver_cards",
        "run_searches",
        "notify_waiting_jobs",
        "poll_client_replies",
    ]


async def test_legacy_schedule_runs_invitations_before_searches(tmp_path) -> None:
    application, service = _app(tmp_path, schedule=["10:15"])
    await _job(application, "run_search").callback(_context(application))

    assert service.calls == [
        "sync_invitations",
        "redeliver_cards",
        "run_searches",
        "notify_waiting_jobs",
        "poll_client_replies",
    ]


def test_within_active_hours(tmp_path) -> None:
    settings = make_settings(tmp_path)
    settings.active_hours = ["07:00", "23:30"]
    assert within_active_hours(settings, datetime(2026, 1, 1, 8, 0))
    assert within_active_hours(settings, datetime(2026, 1, 1, 23, 30))
    assert not within_active_hours(settings, datetime(2026, 1, 1, 2, 0))
    settings.active_hours = ["22:00", "06:00"]
    assert within_active_hours(settings, datetime(2026, 1, 1, 23, 0))
    assert within_active_hours(settings, datetime(2026, 1, 1, 5, 0))
    assert not within_active_hours(settings, datetime(2026, 1, 1, 12, 0))


async def test_owner_commands_send_status_and_toggle_pause(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)

    await _command(application, "start").callback(
        _owner_update(), _context(application)
    )
    await _command(application, "estado").callback(
        _owner_update(), _context(application)
    )
    await _command(application, "pausa").callback(
        _owner_update(), _context(application)
    )
    await _command(application, "reanudar").callback(
        _owner_update(), _context(application)
    )

    assert service.paused == [True, False]
    assert sent[1] == "estado ok"
    assert sent[2] == "Envío pausado."
    assert sent[3] == "Envío reanudado."
    assert "Ronin listo." in sent[0]


async def test_owner_commands_ignore_missing_chat(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    update = SimpleNamespace(effective_chat=None)
    for name in ["start", "estado", "pausa", "reanudar"]:
        await _command(application, name).callback(update, _context(application))
    assert service.calls == []
    assert sent == []


@pytest.mark.parametrize("name", ["hn", "wwr", "freelancer", "himalayas", "jobicy"])
async def test_source_commands_ignore_other_chat(tmp_path, monkeypatch, name) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    handler = _command(application, name)
    await handler.callback(
        SimpleNamespace(effective_chat=SimpleNamespace(id=OTHER)),
        _context(application),
    )
    assert service.calls == []
    assert sent == []


async def test_source_command_service_error_is_reported(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    service.errors["run_source_now"] = ServiceError("fuente caída")
    sent = _patch_send(monkeypatch)
    await _command(application, "hn").callback(_owner_update(), _context(application))
    assert service.calls == ["run_source_now:hn"]
    assert sent == ["Buscando en HN…", "No pude buscar: fuente caída"]


async def test_source_command_unexpected_error_is_reported(
    tmp_path, monkeypatch, caplog
) -> None:
    application, service = _app(tmp_path)
    service.errors["run_source_now"] = RuntimeError("raro")
    sent = _patch_send(monkeypatch)
    with caplog.at_level(logging.ERROR):
        await _command(application, "hn").callback(
            _owner_update(), _context(application)
        )
    assert sent == [
        "Buscando en HN…",
        "Error inesperado en /hn: RuntimeError. Revisa los logs.",
    ]
    assert "RuntimeError" in caplog.text


async def test_nota_ignores_other_chat(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    await _command(application, "nota").callback(
        SimpleNamespace(effective_chat=SimpleNamespace(id=OTHER)),
        _context(application, args=["algo"]),
    )
    assert service.calls == []
    assert sent == []


async def test_nota_empty_and_service_error(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    handler = _command(application, "nota")
    await handler.callback(_owner_update(), _context(application, args=[]))
    assert sent == ["Uso: /nota <texto>."]
    service.errors["add_note"] = ServiceError("db caída")
    await handler.callback(_owner_update(), _context(application, args=["algo"]))
    assert service.calls == ["add_note:algo"]
    assert sent[-1] == "No guardé la nota: db caída"


async def test_buscar_without_query_runs_all_searches(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    await _command(application, "buscar").callback(
        _owner_update(), _context(application)
    )
    assert service.calls == ["run_searches"]
    assert sent == ["Buscando…", "Nada relevante."]


async def test_buscar_skips_nothing_to_report_when_worth_telling(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    service.search_worth_telling = True
    sent = _patch_send(monkeypatch)
    await _command(application, "buscar").callback(
        _owner_update(), _context(application, args=["python"])
    )
    assert service.calls == ["search_query:python"]
    assert sent == ["Buscando…"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (UpworkAuthError("auth"), "session_notice"),
        (LocalRateLimit(12, "reads"), "límite local, reintenta en 12 s."),
        (UpworkRateLimit("slow", retry_after=30), "Upwork pidió esperar 30s."),
        (UpworkRateLimit("slow"), "Upwork pidió esperar 60s."),
        (OrgUidError("uid"), "organization_notice"),
        (UpworkError("boom"), "Error de Upwork: boom"),
    ],
)
async def test_buscar_handles_expected_errors(
    tmp_path, monkeypatch, error, expected
) -> None:
    application, service = _app(tmp_path)
    service.errors["search_query"] = error
    sent = _patch_send(monkeypatch)
    await _command(application, "buscar").callback(
        _owner_update(), _context(application, args=["python"])
    )
    assert sent[0] == "Buscando…"
    if expected.endswith("_notice"):
        assert service.calls == ["search_query:python", expected]
    else:
        assert sent[1] == expected


async def test_buscar_without_query_runs_searches_paced(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)

    await _command(application, "buscar").callback(
        _owner_update(), _context(application)
    )

    assert sent[0] == "Buscando…"
    assert service.calls == ["run_searches"]
    assert service.kwargs == [{"paced": True, "manual": True}]


def test_buscar_handler_is_registered_non_blocking(tmp_path) -> None:
    application, _ = _app(tmp_path)

    assert _command(application, "buscar").block is False


class BusySearchService(StubService):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.runs = 0
        self._running = False

    @property
    def search_in_progress(self) -> bool:
        return self._running

    async def run_searches(self, **kwargs) -> None:
        self.calls.append("run_searches")
        self.kwargs.append(kwargs)
        if self._running:
            raise SearchBusy()
        self._running = True
        self.runs += 1
        self.started.set()
        try:
            await self.release.wait()
        finally:
            self._running = False


async def test_second_buscar_during_run_gets_busy_message(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path, BusySearchService())
    sent = _patch_send(monkeypatch)
    handler = _command(application, "buscar")

    first = asyncio.create_task(
        handler.callback(_owner_update(), _context(application))
    )
    await service.started.wait()

    await handler.callback(_owner_update(), _context(application))

    assert service.runs == 1
    assert sent == [
        "Buscando…",
        "Ya hay una búsqueda en curso; espera a que termine.",
    ]

    service.release.set()
    await first


async def test_buscar_with_query_busy_replies_without_buscando(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path, BusySearchService())
    service._running = True
    sent = _patch_send(monkeypatch)

    await _command(application, "buscar").callback(
        _owner_update(), _context(application, args=["python"])
    )

    assert service.calls == []
    assert sent == ["Ya hay una búsqueda en curso; espera a que termine."]


async def test_source_command_busy_replies_without_searching(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path, BusySearchService())
    service._running = True
    sent = _patch_send(monkeypatch)

    await _command(application, "hn").callback(_owner_update(), _context(application))

    assert service.calls == []
    assert sent == ["Ya hay una búsqueda en curso; espera a que termine."]


@pytest.mark.parametrize(
    "command",
    [
        "hn",
        "wwr",
        "himalayas",
        "jobicy",
        "pythonorg",
        "workingnomads",
        "freelancer",
        "contractsfinder",
    ],
)
def test_source_handlers_are_registered_non_blocking(tmp_path, command) -> None:
    application, _ = _app(tmp_path)

    assert _command(application, command).block is False


class SkippingSearchService(StubService):
    async def run_searches_if_idle(self, **kwargs) -> None:
        self.calls.append("run_searches_if_idle")
        return None

    async def run_searches(self, **kwargs) -> None:  # pragma: no cover
        raise AssertionError("run_searches no debía ejecutarse")


async def test_scheduled_search_skips_while_a_run_holds_the_guard(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path, SkippingSearchService())
    sent = _patch_send(monkeypatch)

    await _job(application, "run_search").callback(_context(application))

    assert "run_searches_if_idle" in service.calls
    assert "run_searches" not in service.calls
    assert sent == []


async def test_message_without_text_is_ignored(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    handler = _message(application)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER), effective_message=None
    )
    await handler.callback(update, _context(application))
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER),
        effective_message=SimpleNamespace(
            text=None, from_user=SimpleNamespace(id=OWNER)
        ),
    )
    await handler.callback(update, _context(application))
    assert service.calls == []
    assert sent == []


async def test_edit_flow_applies_text_and_clears_state(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    application.bot_data["editing"][OWNER] = 4
    sent = _patch_send(monkeypatch)
    await _message(application).callback(
        _text_update("nueva carta"), _context(application)
    )
    assert service.calls == ["apply_edit:4:nueva carta"]
    assert application.bot_data["editing"] == {}
    assert sent == []


async def test_non_upwork_link_is_refused(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    await _message(application).callback(
        _text_update("mira https://example.com/job"), _context(application)
    )
    assert service.calls == []
    assert sent == ["No abro enlaces externos. Pega el texto del job y lo evalúo."]


@pytest.mark.parametrize(
    ("error", "expected_check"),
    [
        (UpworkAuthError("auth"), "session_notice"),
        (LocalRateLimit(9, "reads"), "notify:límite local, reintenta en 9 s."),
        (
            UpworkRateLimit("slow", retry_after=45),
            "notify:Upwork pidió esperar 45s; no reintento ahora.",
        ),
        (
            UpworkRateLimit("slow"),
            "notify:Upwork pidió esperar 60s; no reintento ahora.",
        ),
        (OrgUidError("uid"), "organization_notice"),
        (ServiceError("sin carta"), "notify:No pude procesarlo: sin carta"),
        (UpworkError("up"), "notify:No pude procesarlo: up"),
    ],
)
async def test_message_handles_expected_errors(
    tmp_path, monkeypatch, error, expected_check
) -> None:
    application, service = _app(tmp_path)
    service.errors["converse"] = error
    sent = _patch_send(monkeypatch)
    await _message(application).callback(
        _text_update("consulta"), _context(application)
    )
    if expected_check.startswith("notify:"):
        assert sent == [expected_check.removeprefix("notify:")]
    else:
        assert service.calls == ["converse:9:consulta", expected_check]


async def test_message_unexpected_error_is_reported(
    tmp_path, monkeypatch, caplog
) -> None:
    application, service = _app(tmp_path)
    service.errors["converse"] = RuntimeError("raro")
    sent = _patch_send(monkeypatch)
    with caplog.at_level(logging.ERROR):
        await _message(application).callback(
            _text_update("consulta"), _context(application)
        )
    assert sent == ["Error inesperado en el mensaje: RuntimeError. Revisa los logs."]
    assert "RuntimeError" in caplog.text


async def test_callback_without_query_or_data_returns(tmp_path) -> None:
    application, service = _app(tmp_path)
    handler = _callback(application)
    await handler.callback(
        SimpleNamespace(effective_chat=SimpleNamespace(id=OWNER), callback_query=None),
        _context(application),
    )
    await handler.callback(_callback_update(None), _context(application))
    assert service.calls == []


@pytest.mark.parametrize(
    "data",
    ["confirm", "confirm:abc", "terms:3", "research:3", "unknown:3"],
)
async def test_callback_invalid_data_returns_without_action(tmp_path, data) -> None:
    application, service = _app(tmp_path)
    await _callback(application).callback(_callback_update(data), _context(application))
    assert service.calls == []


async def test_callback_edit_sets_state_and_asks_for_letter(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    await _callback(application).callback(
        _callback_update("edit:8"), _context(application)
    )
    assert application.bot_data["editing"] == {OWNER: 8}
    assert sent == ["Envía la nueva carta (o «monto N» para cambiar el monto)."]
    assert service.calls == []


async def test_callback_confirm_with_token_and_cancel(tmp_path) -> None:
    application, service = _app(tmp_path)
    handler = _callback(application)
    await handler.callback(_callback_update("confirm:8:tok"), _context(application))
    await handler.callback(_callback_update("cancel:8"), _context(application))
    assert service.calls == ["confirm:8:tok", "cancel:8"]


@pytest.mark.parametrize(
    ("error", "sender_message"),
    [
        (LocalRateLimit(11, "reads"), "límite local, reintenta en 11 s."),
        (LimitRefused("tope"), "No envío: tope"),
        (ServiceError("falla"), "No envío: falla"),
    ],
)
async def test_callback_reports_expected_errors(
    tmp_path, monkeypatch, error, sender_message
) -> None:
    application, service = _app(tmp_path)
    service.errors["confirm"] = error
    sent = _patch_send(monkeypatch)
    await _callback(application).callback(
        _callback_update("confirm:8"), _context(application)
    )
    assert sent == [sender_message]


async def test_callback_org_uid_error_requests_once(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    service.errors["confirm"] = OrgUidError("uid")
    sent = _patch_send(monkeypatch)
    await _callback(application).callback(
        _callback_update("confirm:8"), _context(application)
    )
    assert service.calls == ["confirm:8:None", "organization_notice"]
    assert sent == []


async def test_callback_unexpected_error_is_reported(
    tmp_path, monkeypatch, caplog
) -> None:
    application, service = _app(tmp_path)
    service.errors["confirm"] = RuntimeError("raro")
    sent = _patch_send(monkeypatch)
    with caplog.at_level(logging.ERROR):
        await _callback(application).callback(
            _callback_update("confirm:8"), _context(application)
        )
    assert sent == ["Error inesperado en el callback: RuntimeError. Revisa los logs."]
    assert "RuntimeError" in caplog.text


async def test_scheduled_search_handles_expected_errors(
    tmp_path, monkeypatch, caplog
) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)

    service.errors["run_searches"] = UpworkAuthError("auth")
    await _job(application, "run_search").callback(_context(application))
    assert "session_notice" in service.calls

    service.errors["run_searches"] = LocalRateLimit(0.1, "reads")
    await _job(application, "run_search").callback(_context(application))
    retry = [j for j in application.job_queue.jobs() if j.name == "search-retry"]
    assert len(retry) == 1

    service.errors["run_searches"] = UpworkRateLimit("slow")
    await _job(application, "run_search").callback(_context(application))
    retry = [j for j in application.job_queue.jobs() if j.name == "search-retry"]
    assert len(retry) == 1

    service.errors["run_searches"] = OrgUidError("uid")
    await _job(application, "run_search").callback(_context(application))
    assert "organization_notice" in service.calls

    service.errors["run_searches"] = UpworkError("up")
    await _job(application, "run_search").callback(_context(application))
    assert sent[-1] == "Búsqueda falló: up"

    service.errors["run_searches"] = RuntimeError("raro")
    with caplog.at_level(logging.ERROR):
        await _job(application, "run_search").callback(_context(application))
    assert sent[-1].startswith(
        "Error inesperado en la búsqueda programada: RuntimeError"
    )


def _interval_app(tmp_path):
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    settings.search_interval_minutes = 45
    settings.active_hours = ["00:00", "23:59"]
    service = StubService()
    return build_application(settings, service), service


@pytest.mark.usefixtures("at_noon")
async def test_long_retry_is_left_to_the_regular_tick(tmp_path, monkeypatch) -> None:
    application, service = _interval_app(tmp_path)
    _patch_send(monkeypatch)
    service.errors["run_searches"] = LocalRateLimit(40_000, "reads")

    await _job(application, "run_tick").callback(_context(application))

    assert [j for j in application.job_queue.jobs() if j.name == "search-retry"] == []


@pytest.mark.usefixtures("at_noon")
async def test_short_retry_replaces_the_pending_job(tmp_path, monkeypatch) -> None:
    application, service = _interval_app(tmp_path)
    _patch_send(monkeypatch)
    service.errors["run_searches"] = LocalRateLimit(30, "reads")

    await _job(application, "run_tick").callback(_context(application))
    retry = [j for j in application.job_queue.jobs() if j.name == "search-retry"]
    assert len(retry) == 1

    await _job(application, "run_tick").callback(_context(application))
    retry = [j for j in application.job_queue.jobs() if j.name == "search-retry"]
    assert len(retry) == 1


@pytest.mark.usefixtures("at_noon")
async def test_search_retry_resumes_the_interrupted_cycle(
    tmp_path, monkeypatch
) -> None:
    application, service = _interval_app(tmp_path)
    _patch_send(monkeypatch)
    service.errors["run_searches"] = LocalRateLimit(30, "search")

    await _job(application, "run_tick").callback(_context(application))
    retry = next(j for j in application.job_queue.jobs() if j.name == "search-retry")
    assert retry.data == {"resume_search": True}

    service.errors.pop("run_searches")
    context = _context(application)
    context.job = retry
    await retry.callback(context)

    assert service.kwargs[-1] == {
        "paced": True,
        "resume": True,
        "only": {"upwork"},
    }


async def test_scheduled_search_success_and_silent_report(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    await _job(application, "run_search").callback(_context(application))
    assert service.calls == [
        "sync_invitations",
        "redeliver_cards",
        "run_searches",
        "notify_waiting_jobs",
        "poll_client_replies",
    ]
    assert sent == []


async def test_maintenance_swallows_upwork_error_and_reports_unexpected(
    tmp_path, monkeypatch, caplog
) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    job = _job(application, "run_maintenance")

    await job.callback(_context(application))
    assert sent == []

    service.errors["maintenance"] = UpworkError("up")
    await job.callback(_context(application))
    assert sent == []

    service.errors["maintenance"] = RuntimeError("raro")
    with caplog.at_level(logging.ERROR):
        await job.callback(_context(application))
    assert sent == [
        "Error inesperado en el mantenimiento programado: RuntimeError. "
        "Revisa los logs."
    ]
    assert "RuntimeError" in caplog.text


async def test_startup_recovers_sending_and_reports_failure(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)

    await application.post_init(application)
    assert service.calls == ["recover_sending"]
    assert sent == []

    service.errors["recover_sending"] = RuntimeError("falla")
    await application.post_init(application)
    assert sent == ["No pude verificar envíos pendientes al arrancar."]


def test_run_builds_application_and_starts_polling(tmp_path, monkeypatch) -> None:
    from ronin import telegram_bot

    polling: list[bool] = []

    class FakeApplication:
        bot_data: dict = {}

        def run_polling(self) -> None:
            polling.append(True)

    monkeypatch.setattr(
        telegram_bot, "build_application", lambda settings, service: FakeApplication()
    )
    settings = make_settings(tmp_path)
    telegram_bot.run(settings, StubService())
    assert polling == [True]


def test_weekly_report_is_scheduled_on_monday(tmp_path) -> None:
    from ronin import telegram_bot

    # python-telegram-bot 20+ mapea 0 = domingo ... 6 = sábado, así que el lunes
    # es 1. Si se usara (0,) el reporte saldría los domingos.
    assert telegram_bot.WEEKLY_REPORT_DAYS == (1,)
    application, _ = _app(tmp_path)
    job = _job(application, "run_weekly_report")
    assert str(job.trigger.fields[4]) == "mon"


async def test_resultado_with_numeric_id_ignores_reply(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    _patch_send(monkeypatch)
    handler = _command(application, "resultado")
    message = SimpleNamespace(
        reply_to_message=SimpleNamespace(message_id=777),
        from_user=SimpleNamespace(id=OWNER),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER), effective_message=message
    )

    await handler.callback(update, _context(application, args=["42", "entrevista"]))

    assert service.calls == ["set_outcome_manual:42:entrevista"]


async def test_resultado_reply_uses_replied_lead_for_multiword(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    _patch_send(monkeypatch)
    handler = _command(application, "resultado")
    message = SimpleNamespace(
        reply_to_message=SimpleNamespace(message_id=777),
        from_user=SimpleNamespace(id=OWNER),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=OWNER), effective_message=message
    )

    await handler.callback(update, _context(application, args=["sin", "respuesta"]))

    assert service.calls == ["set_outcome_manual:5:sin respuesta"]


@pytest.mark.parametrize(
    ("language", "args", "sent", "expected"),
    [
        (
            "es",
            ["42", "enviado"],
            True,
            "«Job» queda como enviada, con la fecha del intento.",
        ),
        (
            "es",
            ["42", "not_sent"],
            False,
            "«Job» queda como no enviada. No reintento nada. Pista.",
        ),
        (
            "en",
            ["42", "sent"],
            True,
            "“Job” is now marked as sent, on the day of the attempt.",
        ),
        (
            "en",
            ["42", "no", "enviado"],
            False,
            "“Job” is now marked as not sent. I will not retry it. Pista.",
        ),
    ],
)
async def test_resultado_settles_an_unknown_send(
    tmp_path, monkeypatch, language, args, sent, expected
) -> None:
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    settings.ui_language = language
    service = StubService()
    application = build_application(settings, service)
    messages = _patch_send(monkeypatch)
    calls = []

    def settle_send(lead_id, *, sent):
        calls.append((lead_id, sent))
        return SimpleNamespace(shown_title="Job")

    service.settle_send = settle_send
    service.not_sent_hint = lambda lead: "Pista."
    handler = _command(application, "resultado")

    update = _owner_update(effective_message=SimpleNamespace(reply_to_message=None))
    await handler.callback(update, _context(application, args=args))

    assert calls == [(42, sent)]
    assert messages == [expected]
    assert service.calls == []


async def test_reporte_rejects_non_positive_days(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    handler = _command(application, "reporte")

    await handler.callback(_owner_update(), _context(application, args=["0"]))
    await handler.callback(_owner_update(), _context(application, args=["-3"]))

    assert sent == [
        "Los días deben ser mayores que cero.",
        "Los días deben ser mayores que cero.",
    ]
    assert service.calls == []


async def test_reporte_passes_days(tmp_path, monkeypatch) -> None:
    application, service = _app(tmp_path)
    sent = _patch_send(monkeypatch)
    handler = _command(application, "reporte")

    await handler.callback(_owner_update(), _context(application, args=["7"]))

    assert service.calls == ["report:7"]
    assert sent == ["reporte 7"]


async def test_scheduled_search_redelivers_cards_before_searching(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    _patch_send(monkeypatch)
    run_search = _job(application, "run_search")

    await run_search.callback(_context(application))

    assert service.calls.index("redeliver_cards") < service.calls.index("run_searches")


async def test_buscar_without_query_reports_a_budget_note(
    tmp_path, monkeypatch
) -> None:
    application, service = _app(tmp_path)
    service.last_search_note = "La cuota de búsquedas no permitió correr todo."
    sent = _patch_send(monkeypatch)

    await _command(application, "buscar").callback(
        _owner_update(), _context(application)
    )

    assert sent == ["Buscando…", "La cuota de búsquedas no permitió correr todo."]
