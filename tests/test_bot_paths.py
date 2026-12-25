"""Bot de Telegram: errores, teclados, comandos y trabajos programados."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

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
from ronin.service import AlreadySent, SearchBusy, ServiceError
from ronin.telegram_bot import (
    TELEGRAM_MESSAGE_LIMIT,
    TelegramNotifier,
    build_application,
    within_active_hours,
)
from tests.conftest import (
    FakeNotifier,
    build_env,
    make_sent,
    make_settings,
    owner_notice,
)

OWNER = 123


class Stub:
    """Superficie de servicio que usa el bot; cada método anota la llamada."""

    search_in_progress = False
    search_worth_telling = True
    last_search_note = None

    def __init__(self, **errors: Exception) -> None:
        self.errors = errors
        self.calls: list[tuple] = []
        self.notifier = None
        self.portals = builtin_registry()

    def __getattr__(self, name: str):
        async def method(*args, **kwargs):
            self.calls.append((name, *args))
            if name in self.errors:
                raise self.errors[name]
            return None

        return method

    def check_source(self, name: str) -> None:
        self.calls.append(("check_source", name))

    async def notify_portal_problem(self, exc, *, always: bool = False) -> None:
        self.calls.append((owner_notice(exc),))

    def search_retry_wait(self) -> float | None:
        return None

    def portal_error_text(self, exc: Exception) -> str:
        return str(exc)

    def link_labels(self) -> list[str]:
        return ["Upwork"]

    def report(self, *, days: int = 28) -> str:
        if "report" in self.errors:
            raise self.errors["report"]
        return f"reporte {days}"

    def lead_for_reply(self, message_id):
        return None

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


def _app(tmp_path, service, **overrides):
    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "123456:test-token"
    settings.telegram_chat_id = OWNER
    for name, value in overrides.items():
        setattr(settings, name, value)
    application = build_application(settings, service)
    sent = FakeNotifier()
    application.bot_data["notifier"].send = sent.send
    return application, sent


def _command(application, name: str):
    return next(
        handler.callback
        for group in application.handlers.values()
        for handler in group
        if name in getattr(handler, "commands", ())
    )


def _callback(application):
    return next(
        handler.callback
        for group in application.handlers.values()
        for handler in group
        if type(handler).__name__ == "CallbackQueryHandler"
    )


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


def _update(chat_id: int = OWNER, **extra):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id), **extra)


class Query:
    def __init__(self, data: str, *, failures=()) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=OWNER)
        self.message = SimpleNamespace(reply_markup="original")
        self.answers: list[str | None] = []
        self.markups: list = []
        self.failures = list(failures)

    async def answer(self, text=None) -> None:
        self.answers.append(text)

    async def edit_message_reply_markup(self, reply_markup=None) -> None:
        self.markups.append(reply_markup)
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure


async def _press(application, query) -> None:
    await _callback(application)(_update(callback_query=query), _context(application))


async def test_working_keyboard_is_shown_and_then_restored(tmp_path) -> None:
    service = Stub()
    application, _ = _app(tmp_path, service)
    query = Query("prepare:4")

    await _press(application, query)

    assert service.calls == [("start_prepare", 4, OWNER)]
    working, restored = query.markups
    assert working.inline_keyboard[0][0].callback_data == "noop"
    assert restored == "original"


@pytest.mark.parametrize("failure", [BadRequest("old"), RuntimeError("raro")])
async def test_action_runs_when_the_keyboard_cannot_change(tmp_path, failure) -> None:
    service = Stub()
    application, sent = _app(tmp_path, service)
    query = Query("prepare:4", failures=[failure])

    await _press(application, query)

    assert service.names() == ["start_prepare"]
    assert len(query.markups) == 1  # no intenta restaurar lo que no cambió
    assert sent.messages == []


async def test_action_runs_without_an_editable_keyboard(tmp_path) -> None:
    service = Stub()
    application, sent = _app(tmp_path, service)
    query = Query("prepare:4")
    query.edit_message_reply_markup = None

    await _press(application, query)

    assert service.names() == ["start_prepare"]
    assert sent.messages == []


@pytest.mark.parametrize(
    ("data", "call"),
    [
        ("portfolio:4", ("choose_portfolio", 4, None)),
        ("portfolio:4:web", ("choose_portfolio", 4, "web")),
        ("followup:4", ("confirm_followup", 4, OWNER)),
        ("followup_cancel:4", ("cancel_followup", 4)),
    ],
)
async def test_callback_reaches_the_service(tmp_path, data, call) -> None:
    service = Stub()
    application, _ = _app(tmp_path, service)

    await _press(application, Query(data))

    assert service.calls == [call]


async def test_cancelled_followup_loses_its_keyboard(tmp_path) -> None:
    application, _ = _app(tmp_path, Stub())
    query = Query("followup_cancel:4")

    await _press(application, query)

    assert query.markups == [None]


async def test_already_sent_clears_the_keyboard_silently(tmp_path) -> None:
    service = Stub(confirm_followup=AlreadySent("Ya se envió."))
    application, sent = _app(tmp_path, service)
    query = Query("followup:4")

    await _press(application, query)

    assert sent.messages == []
    assert query.markups[-1] is None


async def test_long_text_drops_blank_chunks(tmp_path) -> None:
    texts: list[str] = []

    async def send_message(**kwargs):
        texts.append(kwargs["text"])
        return SimpleNamespace(message_id=len(texts))

    notifier = TelegramNotifier(
        SimpleNamespace(bot=SimpleNamespace(send_message=send_message)), OWNER
    )
    blank = " " * TELEGRAM_MESSAGE_LIMIT

    assert await notifier.send(blank + "fin") == 1
    assert await notifier.send("a" * TELEGRAM_MESSAGE_LIMIT + "   ") == 2
    assert await notifier.send(blank + " ") is None
    assert texts == ["fin", "a" * TELEGRAM_MESSAGE_LIMIT]


async def test_notifier_puts_url_buttons_after_action_rows() -> None:
    calls: list[dict] = []

    async def send_message(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(message_id=1)

    notifier = TelegramNotifier(
        SimpleNamespace(bot=SimpleNamespace(send_message=send_message)), OWNER
    )

    await notifier.send(
        "tarjeta", [[("Ver", "view:1")]], [("Abrir", "https://example.com/job")]
    )

    rows = calls[0]["reply_markup"].inline_keyboard
    assert rows[0][0].callback_data == "view:1"
    assert rows[1][0].url == "https://example.com/job"


@pytest.mark.parametrize(
    "hours", [None, [], ["07:00"], ["siete", "23:00"], ["07:00", "25:00"]]
)
def test_unusable_active_hours_do_not_block(tmp_path, hours) -> None:
    settings = make_settings(tmp_path)
    settings.active_hours = hours
    assert within_active_hours(settings, datetime(2026, 1, 1, 3, 0))


async def test_tick_outside_active_hours_does_nothing(tmp_path) -> None:
    service = Stub()
    # Franja de un minuto, doce horas lejos de la hora actual.
    zone = ZoneInfo(make_settings(tmp_path).timezone)
    closed = (datetime.now(zone) + timedelta(hours=12)).strftime("%H:%M")
    application, _ = _app(
        tmp_path, service, search_interval_minutes=45, active_hours=[closed, closed]
    )

    [tick] = application.job_queue.get_jobs_by_name("search-tick")
    await tick.callback(_context(application))

    assert service.calls == []


@pytest.mark.parametrize("command", ["buscar", "hn"])
async def test_search_already_running_elsewhere(tmp_path, command) -> None:
    service = Stub(run_searches=SearchBusy("x"), run_source_now=SearchBusy("x"))
    application, sent = _app(tmp_path, service)

    await _command(application, command)(_update(), _context(application))

    assert "Ya hay una búsqueda en curso" in sent.messages[-1]


@pytest.mark.parametrize(
    ("command", "args"),
    [("resultado", ["1", "hired"]), ("reporte", [])],
)
async def test_commands_ignore_other_chats(tmp_path, command, args) -> None:
    service = Stub()
    application, sent = _app(tmp_path, service)

    await _command(application, command)(
        _update(OWNER + 1), _context(application, args)
    )

    assert sent.messages == []
    assert service.calls == []


async def test_outcome_without_reply_shows_usage(tmp_path) -> None:
    application, sent = _app(tmp_path, Stub())

    await _command(application, "resultado")(
        _update(effective_message=SimpleNamespace(reply_to_message=None)),
        _context(application, ["hired"]),
    )

    assert sent.messages[0].startswith("Uso: /resultado")


async def test_outcome_command_stores_and_rejects(tmp_path) -> None:
    env = build_env(tmp_path / "env")
    make_sent(env.db, "job-1")
    lead = env.db.find_lead("upwork", "job-1")
    application, sent = _app(tmp_path, env.service)
    command = _command(application, "resultado")
    update = _update(effective_message=SimpleNamespace(reply_to_message=None))

    await command(update, _context(application, [str(lead.id), "hired"]))
    assert env.db.get_lead(lead.id).outcome == "hired"
    assert "hired" in sent.messages[-1]

    await command(update, _context(application, [str(lead.id), "viewed"]))
    assert sent.messages[-1].startswith("No guardé el resultado:")
    assert env.db.get_lead(lead.id).outcome == "hired"


async def test_report_command_rejects_non_numeric_days(tmp_path) -> None:
    application, sent = _app(tmp_path, Stub())

    await _command(application, "reporte")(_update(), _context(application, ["semana"]))

    assert sent.messages == ["Uso: /reporte [días]."]


@pytest.mark.parametrize(
    ("method", "error", "notified", "message"),
    [
        ("sync_invitations", UpworkAuthError("x"), "session_notice", None),
        ("sync_invitations", LocalRateLimit(5, "reads"), None, None),
        ("sync_invitations", UpworkRateLimit("x"), None, None),
        ("sync_invitations", OrgUidError("x"), "organization_notice", None),
        ("sync_invitations", UpworkError("x"), None, None),
        ("sync_invitations", ValueError("x"), None, "sincronización de invitaciones"),
        ("poll_client_replies", UpworkAuthError("x"), "session_notice", None),
        ("poll_client_replies", LocalRateLimit(5, "reads"), None, None),
        ("poll_client_replies", UpworkRateLimit("x"), None, None),
        ("poll_client_replies", OrgUidError("x"), "organization_notice", None),
        ("poll_client_replies", UpworkError("x"), None, None),
        ("poll_client_replies", ValueError("x"), None, "respuestas de clientes"),
    ],
)
async def test_one_failing_step_does_not_stop_the_tick(
    tmp_path, method, error, notified, message
) -> None:
    service = Stub(**{method: error})
    application, sent = _app(tmp_path, service, schedule=["10:00"])

    await _job(application, "run_search").callback(_context(application))

    names = service.names()
    assert "run_searches_if_idle" in names
    assert "poll_client_replies" in names
    if notified:
        assert notified in names
    else:
        assert not [name for name in names if name.endswith("_notice")]
    if message:
        assert len(sent.messages) == 1
        assert message in sent.messages[0]
        assert "ValueError" in sent.messages[0]
    else:
        assert sent.messages == []


async def test_weekly_report_failure_is_reported(tmp_path) -> None:
    application, sent = _app(tmp_path, Stub(report=ValueError("x")))

    await _job(application, "run_weekly_report").callback(_context(application))

    assert sent.messages == [
        "Error inesperado en el reporte semanal: ValueError. Revisa los logs."
    ]


async def test_english_message_error_names_the_place(tmp_path) -> None:
    service = Stub(ingest_pasted=ValueError("x"))
    application, sent = _app(tmp_path, service, ui_language="en")
    handler = next(
        handler.callback
        for group in application.handlers.values()
        for handler in group
        if type(handler).__name__ == "MessageHandler"
    )
    message = SimpleNamespace(
        text="x" * 500,
        from_user=SimpleNamespace(id=OWNER),
        reply_to_message=None,
    )

    await handler(_update(effective_message=message), _context(application))

    assert sent.messages[-1] == (
        "Unexpected error in the message: ValueError. Check the logs."
    )


async def test_startup_reports_unverified_sends(tmp_path) -> None:
    application, sent = _app(tmp_path, Stub(recover_sending=ServiceError("x")))

    await application.post_init(application)

    assert sent.messages == ["No pude verificar envíos pendientes al arrancar."]
