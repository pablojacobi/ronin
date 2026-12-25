"""Upwork es opcional, y el problema de un portal no detiene a los demás."""

from __future__ import annotations

import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from ronin import telegram_bot
from ronin.cli import build_service, main, render_portals
from ronin.config import Settings, load_sources
from ronin.http import Http
from ronin.models import Lead
from ronin.portals.base import (
    Capability,
    Portal,
    PortalAuthNeeded,
    PortalError,
    PortalInfo,
    PortalRateLimited,
)
from ronin.portals.registry import load_registry
from ronin.portals.upwork import oauth
from ronin.portals.upwork.client import UpworkAuthError, UpworkClient
from ronin.portals.upwork.oauth import CredentialsError, McpToolError
from ronin.portals.upwork.ratelimit import LocalRateLimit
from ronin.service import RoninService, ServiceError
from ronin.service.outcomes import settled_send
from tests.conftest import (
    FakeEntryPoint,
    FakeLlm,
    FakeNotifier,
    build_env,
    draft_payload,
    filled_example_text,
    job_raw,
    save_session,
    score_payload,
    use_upwork,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "answers.example.yaml"
OWNER = 4242
BOT_TOKEN = "123456789:" + "A" * 35
LINK = "https://www.upwork.com/jobs/~01abc"


# --- el bot de punta a punta ------------------------------------------------


class Bot:
    """El bot armado de verdad, con Telegram reemplazado por una lista."""

    def __init__(self, service: RoninService, monkeypatch) -> None:
        self.notifier = FakeNotifier()

        async def send(_self, text, buttons=None, url_buttons=None):
            return await self.notifier.send(text, buttons, url_buttons)

        monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", send)
        monkeypatch.setattr(telegram_bot, "within_active_hours", lambda *_: True)
        self.app = telegram_bot.build_application(service.settings, service)

    def _context(self, args=None, data=None):
        return SimpleNamespace(
            application=self.app,
            bot_data=self.app.bot_data,
            job_queue=self.app.job_queue,
            job=SimpleNamespace(data=data),
            args=args or [],
        )

    async def _texts(self, awaitable) -> list[str]:
        before = len(self.notifier.messages)
        await awaitable
        return self.notifier.messages[before:]

    async def job(self, name: str, data=None) -> list[str]:
        callback = next(
            job.callback
            for job in self.app.job_queue.jobs()
            if job.callback.__name__ == name
        )
        return await self._texts(callback(self._context(data=data)))

    async def command(self, name: str, *args: str) -> list[str]:
        handler = next(
            handler
            for group in self.app.handlers.values()
            for handler in group
            if name in getattr(handler, "commands", ())
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=OWNER), effective_message=None
        )
        return await self._texts(handler.callback(update, self._context(list(args))))

    async def message(self, text: str) -> list[str]:
        handler = next(
            handler
            for group in self.app.handlers.values()
            for handler in group
            if type(handler).__name__ == "MessageHandler"
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=OWNER),
            effective_message=SimpleNamespace(
                text=text,
                from_user=SimpleNamespace(id=OWNER),
                reply_to_message=None,
            ),
        )
        return await self._texts(handler.callback(update, self._context()))


def _himalayas(requests: list[str]) -> Http:
    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.host)
        job = {
            "guid": "h-1",
            "title": "Backend contract",
            "applicationLink": "https://himalayas.app/companies/x/jobs/backend",
            "description": "Remote contract, Python and FastAPI.",
            "pubDate": int(datetime.now(UTC).timestamp()),
        }
        return httpx.Response(200, json={"jobs": [job]})

    return Http(transport=httpx.MockTransport(answer))


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    config = tmp_path / "config"
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\necho 1.0.0\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(binary))
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return config


@pytest.mark.parametrize("language", ["es", "en"])
async def test_an_install_without_it_never_hears_of_it(
    home, tmp_path, monkeypatch, capsys, caplog, language
) -> None:
    caplog.set_level("INFO")
    calls: list[tuple] = []

    async def no_call(self, *args, **kwargs):
        calls.append(args)
        raise AssertionError("llamada a Upwork")

    real_call = UpworkClient._call
    monkeypatch.setattr(UpworkClient, "_call", no_call)
    answers = yaml.safe_load(filled_example_text())
    answers["ui_language"] = language
    assert answers["portals"] == ["himalayas"]
    path = tmp_path / "answers.yaml"
    path.write_text(yaml.safe_dump(answers), encoding="utf-8")
    main(["setup", "--answers", str(path)])
    (home / "telegram.env").write_text(
        f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_CHAT_ID={OWNER}\n",
        encoding="utf-8",
    )
    (home / "llm.env").write_text("OPENAI_API_KEY=inventada\n", encoding="utf-8")

    assert main(["check"]) == 0
    assert main(["check", "--json"]) == 0
    printed = capsys.readouterr()
    assert "upwork" not in (printed.out + printed.err).lower()

    service = build_service(Settings.load(home))
    service.llm = FakeLlm()
    service.llm.score_data = score_payload(autonomy=28, fit=20)
    requests: list[str] = []
    service.http = _himalayas(requests)
    now = [datetime.now(UTC)]
    service.clock = lambda: now[0]
    bot = Bot(service, monkeypatch)

    texts = []
    for name in ("start", "help", "estado", "reporte", "himalayas"):
        texts += await bot.command(name)
    for _ in range(2):
        texts += await bot.job("run_tick")
        now[0] += timedelta(hours=1)
    texts += await bot.job("run_maintenance")
    texts += await bot.job("run_weekly_report")
    texts += await bot.command("buscar")
    refused = await bot.command("buscar", "python", "api")
    texts += refused + await bot.command("estado")

    assert set(requests) == {"himalayas.app"}
    lead = service.db.find_lead("himalayas", "h-1")
    assert lead is not None and lead.status == "carded"
    assert "/himalayas" in refused[-1]
    assert [text for text in texts if "upwork" in text.lower()] == []
    assert [text for text in texts if "Connects" in text] == []

    assert calls == []
    assert "upwork" not in caplog.text.lower()

    # Un enlace pegado es la única vía que lo nombra, y dice qué hacer. Sin sesión
    # guardada, el cliente de verdad se detiene antes de abrir una conexión.
    def no_network(*args):
        raise AssertionError("conexión a Upwork")

    monkeypatch.setattr(UpworkClient, "_call", real_call)
    monkeypatch.setattr(oauth, "_http_client", no_network)
    answer = (await bot.message(LINK))[-1]
    assert "`uv run ronin login upwork`" in answer
    assert ("Pega el texto" if language == "es" else "Paste the job text") in answer


class Acme(Portal):
    info = PortalInfo(
        name="acme", label="Acme", capabilities=frozenset({Capability.SEARCH})
    )
    error: Exception | None = None

    async def fetch(self):
        if self.error is not None:
            raise self.error
        return [
            {
                "id": "a-1",
                "title": "API contract",
                "url": "https://acme.example/jobs/a-1",
                "description": "Remote contract, Python and FastAPI.",
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]


def _three_portals(tmp_path, install_portals):
    """Upwork, Himalayas y un portal instalado aparte, los tres en uso."""
    install_portals(FakeEntryPoint("acme", Acme))
    env = build_env(tmp_path)
    path = env.settings.config_dir / "searches.yaml"
    sources = {
        "himalayas": {"enabled": True, "queries": ["python"]},
        "acme": {"enabled": True},
    }
    path.write_text(
        yaml.safe_dump(
            {"searches": [{"name": "s", "query": "python"}], "sources": sources}
        ),
        encoding="utf-8",
    )
    env.settings.telegram_bot_token = "123456:test-token"
    env.settings.telegram_chat_id = OWNER
    env.settings.search_interval_minutes = 45
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    old = env.service
    env.service = RoninService(
        **{
            name: getattr(old, name)
            for name in (
                *("settings", "db", "rubric", "upwork"),
                *("llm", "notifier", "crypto"),
            )
        },
        portals=load_registry(load_sources(path)),
    )
    env.service.http = _himalayas([])
    now = [datetime.now(UTC)]
    env.service.clock = lambda: now[0]
    return env, now


def _fail(env, error: Exception | None) -> None:
    for key in (
        ("find_jobs", "search"),
        ("find_jobs", "get"),
        ("list_freelancer_proposals", "invitations"),
        ("list_freelancer_proposals", "list"),
        ("list_freelancer_proposals", "get_room"),
    ):
        env.mcp.responses[key] = error if error is not None else {"jobs": []}


async def test_an_expired_session_does_not_stop_the_other_portals(
    tmp_path, install_portals, monkeypatch
) -> None:
    env, now = _three_portals(tmp_path, install_portals)
    save_session(env)
    _fail(env, CredentialsError("sin sesión"))
    bot = Bot(env.service, monkeypatch)

    texts = await bot.job("run_tick")
    now[0] += timedelta(hours=1)
    texts += await bot.job("run_tick")
    texts += await bot.job("run_maintenance")

    assert sum("La sesión de Upwork venció" in text for text in texts) == 1
    assert not any("Error" in text for text in texts)
    for source, job_id in (("himalayas", "h-1"), ("acme", "a-1")):
        lead = env.db.find_lead(source, job_id)
        assert lead is not None and lead.status == "carded"

    # Con la sesión de vuelta, la próxima caída se avisa otra vez.
    _fail(env, None)
    now[0] += timedelta(hours=1)
    assert await bot.job("run_tick") == []
    _fail(env, CredentialsError("sin sesión"))
    now[0] += timedelta(hours=1)
    again = await bot.job("run_tick")
    assert sum("La sesión de Upwork venció" in text for text in again) == 1


async def test_another_portal_session_is_told_once_and_upwork_goes_on(
    tmp_path, install_portals, monkeypatch
) -> None:
    env, now = _three_portals(tmp_path, install_portals)
    monkeypatch.setattr(Acme, "error", PortalAuthNeeded("vencida"))
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw(id="u-1")]}
    env.mcp.responses[("find_jobs", "get")] = {"job": job_raw(id="u-1")}
    bot = Bot(env.service, monkeypatch)

    texts = await bot.job("run_tick")
    now[0] += timedelta(hours=1)
    texts += await bot.job("run_tick")

    assert sum("Acme" in text and "sesión" in text for text in texts) == 1
    assert env.db.find_lead("upwork", "u-1") is not None
    assert env.db.find_lead("himalayas", "h-1") is not None


# --- límites ----------------------------------------------------------------


def _limit_notices(env) -> list[str]:
    return [text for text in env.notifier.messages if "límite de consultas" in text]


def _detail_limit(retry_after: float) -> McpToolError:
    code = "RATE_LIMIT_EXCEEDED"
    return McpToolError(
        {"error": {"code": code, "message": code, "retry_after": retry_after}}
    )


async def _limited_run(env, now, *, resume: bool = False) -> None:
    now[0] += timedelta(hours=1)
    with pytest.raises(PortalRateLimited):
        await env.service.run_searches_if_idle(paced=True, resume=resume)


async def test_a_lasting_limit_on_the_detail_is_told_once(
    tmp_path, install_portals
) -> None:
    env, now = _three_portals(tmp_path, install_portals)
    search = env.mcp.responses
    search[("find_jobs", "search")] = {"jobs": [job_raw(id="u-1")]}
    search[("find_jobs", "get")] = _detail_limit(30)

    await _limited_run(env, now)
    await _limited_run(env, now)
    assert _limit_notices(env) == []
    await _limited_run(env, now)
    await _limited_run(env, now)
    assert len(_limit_notices(env)) == 1
    assert "Upwork" in _limit_notices(env)[0]
    assert env.db.find_lead("acme", "a-1") is not None

    # Una búsqueda completa cierra el episodio; una espera larga abre otro.
    search[("find_jobs", "get")] = {"job": job_raw(id="u-1")}
    now[0] += timedelta(hours=1)
    await env.service.run_searches_if_idle(paced=True)
    search[("find_jobs", "search")] = {"jobs": [job_raw(id="u-2")]}
    search[("find_jobs", "get")] = _detail_limit(3600)
    await _limited_run(env, now)
    assert len(_limit_notices(env)) == 2


async def test_a_broken_streak_does_not_hide_the_limit(env) -> None:
    use_upwork(env)
    env.db.set_kv("limit_streak", "x")
    portal = env.service._portal("upwork")

    await env.service._note_search_limit(portal, LocalRateLimit(5, "reads"))

    assert env.db.get_kv("limit_streak") == "1"


async def test_the_other_portals_do_not_run_again_on_the_retry(
    tmp_path, install_portals, monkeypatch
) -> None:
    env, now = _three_portals(tmp_path, install_portals)
    _fail(env, _detail_limit(30))
    fetched: list[str] = []
    fetch = Acme.fetch

    async def counted(self):
        fetched.append("acme")
        return await fetch(self)

    monkeypatch.setattr(Acme, "fetch", counted)

    await _limited_run(env, now)
    assert fetched == ["acme"]
    await _limited_run(env, now, resume=True)
    assert fetched == ["acme"]


async def test_a_notice_that_cannot_be_sent_does_not_stop_the_search(
    tmp_path, install_portals, monkeypatch
) -> None:
    env, now = _three_portals(tmp_path, install_portals)
    _fail(env, _detail_limit(3600))
    monkeypatch.setattr(Acme, "error", PortalAuthNeeded("vencida"))
    env.llm.score_data = score_payload(autonomy=0, fit=0)

    async def down(*args, **kwargs):
        raise RuntimeError("telegram caído")

    monkeypatch.setattr(env.notifier, "send", down)

    await _limited_run(env, now)

    assert env.db.find_lead("himalayas", "h-1") is not None


# --- avisos al dueño ---------------------------------------------------------


async def test_a_session_notice_needs_the_portal_in_use(env) -> None:
    error = UpworkAuthError("sin sesión")
    assert await env.service.notify_portal_problem(error) is True
    assert env.notifier.messages == []
    assert env.db.get_kv("auth_notified") is None

    # A lo que el dueño acaba de pedir se le contesta siempre.
    await env.service.notify_portal_problem(error, always=True)
    await env.service.notify_portal_problem(error, always=True)
    assert len(env.notifier.messages) == 2


async def test_sent_proposals_are_followed_without_searches(env) -> None:
    lead = Lead(id=None, source="upwork", job_id="9", title="Sent")
    env.db.add_lead(lead)
    lead.status = "sent"
    lead.sent_at = datetime.now(UTC) - timedelta(days=2)
    lead.meta = {"proposal_id": "p-9", "room_id": "room-1"}
    env.db.update_lead(lead)

    await env.service.maintenance()
    await env.service.poll_client_replies()
    actions = {args.get("action") for _, args in env.mcp.calls}
    assert {"list", "get_room"} <= actions

    _fail(env, CredentialsError("sin sesión"))
    await env.service.maintenance()
    assert sum("sesión de Upwork" in text for text in env.notifier.messages) == 1


@pytest.mark.parametrize(
    ("language", "log", "never", "expired"),
    [
        (
            "es",
            "resultados de upwork no disponibles: UpworkAuthError",
            "No hay una sesión de Upwork",
            "venció",
        ),
        (
            "en",
            "results from upwork are not available: UpworkAuthError",
            "There is no usable Upwork session",
            "expired",
        ),
    ],
)
@pytest.mark.parametrize("saved", [False, True])
async def test_maintenance_tells_a_missing_session_from_an_expired_one(
    env, caplog, language, log, never, expired, saved
) -> None:
    use_upwork(env)
    env.settings.ui_language = language
    if saved:
        save_session(env)
    _fail(env, CredentialsError("sin sesión"))

    await env.service.maintenance()

    assert log in caplog.messages
    [text] = [text for text in env.notifier.messages if "Upwork" in text]
    assert (never in text) is not saved
    assert (expired in text) is saved
    assert "uv run ronin login upwork" in text


@pytest.mark.parametrize(
    ("saved", "es", "en"),
    [
        (
            False,
            "no hay una sesión de Upwork que se pueda usar",
            "there is no usable Upwork session",
        ),
        (True, "credenciales de Upwork vencidas", "expired Upwork credentials"),
    ],
)
async def test_the_session_error_says_which_one_it_is(env, saved, es, en) -> None:
    if saved:
        save_session(env)
    _fail(env, CredentialsError("sin sesión"))
    with pytest.raises(UpworkAuthError) as raised:
        await env.upwork.get_job("job-1")
    assert (str(raised.value), raised.value.en) == (es, en)
    assert raised.value.code == "AUTH"


async def test_only_one_problem_is_raised_and_the_limit_wins(env, caplog) -> None:
    use_upwork(env)
    limit = LocalRateLimit(5, "reads")
    problems = {"upwork": UpworkAuthError("sin sesión"), "otro": limit}

    with pytest.raises(LocalRateLimit):
        await env.service._raise_portal_problems(problems)

    assert len(env.notifier.messages) == 1
    assert "portal upwork falló: UpworkAuthError" in caplog.text


async def test_a_failed_notice_does_not_replace_the_problem(env, monkeypatch) -> None:
    use_upwork(env)

    async def down(*args, **kwargs):
        raise RuntimeError("telegram caído")

    monkeypatch.setattr(env.notifier, "send", down)

    with pytest.raises(UpworkAuthError):
        await env.service._raise_portal_problems({"upwork": UpworkAuthError("x")})


# --- respuestas y resultados -------------------------------------------------


class Rooms(Portal):
    """Dos portales iguales: uno bloqueado y otro que responde."""

    polled: list[str]
    error: Exception | None = None

    async def replies(self, lead):
        type(self).polled.append(lead.job_id)
        if self.error is not None:
            raise self.error
        return []

    async def outcomes(self):
        if self.error is not None:
            raise self.error
        yield []


def _rooms(name: str) -> type[Rooms]:
    capabilities = frozenset({Capability.REPLIES, Capability.OUTCOMES})
    info = PortalInfo(name=name, label=name.title(), capabilities=capabilities)
    return type(name.title(), (Rooms,), {"info": info, "polled": []})


def _sent_rooms(env, *names: str) -> None:
    for index, name in enumerate(names):
        lead = Lead(id=None, source=name, job_id=f"{name}-{index}", title="Sent")
        env.db.add_lead(lead)
        lead.status = "sent"
        lead.sent_at = datetime.now(UTC) - timedelta(days=1)
        lead.meta = {"room_id": f"room-{index}"}
        env.db.update_lead(lead)


@pytest.mark.parametrize(
    "error",
    [
        PortalAuthNeeded("vencida"),
        PortalRateLimited("x", wait_seconds=5),
        ValueError("x"),
    ],
)
async def test_a_blocked_portal_does_not_stop_the_other_replies(env, error) -> None:
    blocked, healthy = _rooms("blocked"), _rooms("healthy")
    blocked.error = error
    env.service.portals = type(env.service.portals)([blocked, healthy])
    _sent_rooms(env, "blocked", "blocked", "healthy")

    with pytest.raises(type(error)):
        await env.service.poll_client_replies()

    assert len(blocked.polled) == 1
    assert len(healthy.polled) == 1
    assert env.db.get_kv("client_replies_last_poll") is not None


async def test_outcomes_of_one_portal_do_not_stop_the_other(env) -> None:
    blocked, healthy = _rooms("blocked"), _rooms("healthy")
    blocked.error = RuntimeError("x")
    env.service.portals = type(env.service.portals)([blocked, healthy])
    _sent_rooms(env, "blocked", "healthy")

    assert await env.service.sync_outcomes() is False


# --- lo que el dueño pide ----------------------------------------------------


async def test_search_by_text_without_any_portal(env) -> None:
    with pytest.raises(ServiceError, match=r"enabled: true` en searches\.yaml$"):
        await env.service.search_query("python")


async def test_a_link_with_a_saved_session_keeps_the_session_error(
    env, monkeypatch
) -> None:
    env.mcp.responses[("find_jobs", "get")] = CredentialsError("sin sesión")
    monkeypatch.setattr(env.service, "_has_session", lambda portal: True)

    with pytest.raises(UpworkAuthError):
        await env.service.ingest_link(LINK)


async def test_a_link_error_names_its_portal(env) -> None:
    env.mcp.responses[("find_jobs", "get")] = _detail_limit(30)

    with pytest.raises(PortalError) as caught:
        await env.service.ingest_link(LINK)

    assert caught.value.portal == "upwork"


def test_a_portal_without_login_never_lacks_a_session(env) -> None:
    portal = SimpleNamespace(info=Acme.info)
    assert env.service._has_session(portal) is True


def test_help_names_only_the_portals_in_use(env) -> None:
    assert env.service.link_labels() == []
    text = telegram_bot.start_text(env.settings, env.service.portals, [])
    assert "Pega el texto de un job." in text
    assert "Upwork" not in text
    use_upwork(env)
    assert env.service.link_labels() == ["Upwork"]
    text = telegram_bot.start_text(env.settings, env.service.portals, ["Upwork"])
    assert "Mándame un enlace de Upwork o pega el texto de un job." in text
    env.service.sources = {"hn": {"enabled": True}, "wwr": {"enabled": False}}
    assert env.service.search_commands() == ["hn"]


_COMMAND = re.compile(r"(?<![\w<])/[a-z]+")


@pytest.mark.parametrize("demo", [False, True])
def test_help_lists_the_same_commands_in_both_languages(env, demo) -> None:
    env.settings.demo = demo
    texts = []
    for language in ("es", "en"):
        env.settings.ui_language = language
        texts.append(telegram_bot.start_text(env.settings, searches=["hn", "acme"]))
    spanish, english = map(_COMMAND.findall, texts)
    own = ["/demo"] if demo else ["/hn", "/acme"]
    assert spanish == english
    assert spanish == [
        "/buscar",
        *own,
        "/estado",
        "/pausa",
        "/reanudar",
        "/nota",
        "/resultado",
        "/reporte",
    ]


@pytest.mark.parametrize(
    ("language", "values"), [("es", "enviado|no_enviado"), ("en", "sent|not_sent")]
)
async def test_help_and_usage_say_how_to_settle_a_send(
    env, monkeypatch, language, values
) -> None:
    env.settings.telegram_bot_token = BOT_TOKEN
    env.settings.telegram_chat_id = OWNER
    env.settings.ui_language = language
    bot = Bot(env.service, monkeypatch)
    for shown in (await bot.command("start"), await bot.command("resultado")):
        assert "/resultado <lead_id>" in shown[0]
        assert values in shown[0]
    assert [settled_send(value) for value in values.split("|")] == [True, False]


async def test_help_in_the_chat_names_the_portals_in_use(env, monkeypatch) -> None:
    sent: list[str] = []

    async def send(self, text, buttons=None, url_buttons=None):
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", send)
    env.settings.telegram_bot_token = "123:abc"
    env.settings.telegram_chat_id = 123
    env.settings.ui_language = "en"
    env.service.sources = {"himalayas": {"enabled": True}}
    application = telegram_bot.build_application(
        env.settings, env.service, scheduling=False
    )
    handler = next(
        item
        for item in application.handlers[0]
        if "help" in getattr(item, "commands", ())
    )
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123))
    await handler.callback(update, SimpleNamespace(args=[]))
    assert "/buscar [text], /himalayas, /estado" in sent[0]
    assert "/demo" not in sent[0]


# --- invitaciones ------------------------------------------------------------


def _invited(env, detail) -> None:
    use_upwork(env)
    env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": [
            {"id": f"inv-{job}", "jobPosting": {"id": job, "title": f"Job {job}"}}
            for job in ("1", "2", "3")
        ],
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
    }
    env.mcp.responses[("find_jobs", "get")] = detail


def _actions(env) -> list[str]:
    return [args.get("action") for _, args in env.mcp.calls]


async def test_the_local_limit_on_an_invitation_stops_the_sync(
    env, monkeypatch
) -> None:
    _invited(env, {"job": job_raw(id="1")})
    asked: list[str] = []

    async def limited(self, job_id):
        asked.append(job_id)
        raise LocalRateLimit(5, "reads")

    monkeypatch.setattr(env.service.portals.get("upwork"), "get_job", limited)

    with pytest.raises(LocalRateLimit):
        await env.service.sync_invitations()

    assert asked == ["1"]


async def test_an_expired_session_on_an_invitation_is_told_once(env) -> None:
    _invited(env, CredentialsError("sin sesión"))
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw(id="u-1")]}

    # El aviso lo da la búsqueda de la misma vuelta: si también lo diera la
    # invitación, saldría dos veces, porque la llamada que sí responde lo repone.
    assert await env.service.sync_invitations() == []
    with pytest.raises(PortalAuthNeeded):
        await env.service.run_searches()

    told = [text for text in env.notifier.messages if "sesión de Upwork" in text]
    assert len(told) == 1


async def test_an_unreadable_invitation_does_not_stop_the_others(env) -> None:
    def detail(args):
        job_id = str(args["params"]["id"])
        if job_id == "1":
            raise McpToolError({"error": {"code": "NOT_FOUND", "message": "no"}})
        return {"job": job_raw(id=job_id)}

    _invited(env, detail)

    leads = await env.service.sync_invitations()

    assert [lead.job_id for lead in leads] == ["2", "3"]


@pytest.mark.parametrize(
    ("sources", "expected", "absent"),
    [
        (["himalayas", "jobicy"], ["/himalayas, /jobicy", "himalayas.queries"], "y.q"),
        (["jobicy"], ["/jobicy", "searches by text; use"], "queries"),
        ([], ["sources.<portal>.enabled: true", "searches.yaml"], "commands"),
    ],
)
async def test_free_text_names_what_to_use_instead(
    env, sources, expected, absent
) -> None:
    env.settings.ui_language = "en"
    env.service.sources = {name: {"enabled": True} for name in sources}
    with pytest.raises(ServiceError) as caught:
        await env.service.search_query("tipografia")
    text = str(caught.value)
    assert [item for item in expected if item not in text] == []
    assert absent not in text


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize(
    ("name", "where"),
    [("freelancer", "`sources.freelancer.queries`"), ("jobicy", "`sources.jobicy`")],
)
async def test_words_for_a_portal_that_ignores_them(
    env, monkeypatch, language, name, where
) -> None:
    env.settings.telegram_bot_token = BOT_TOKEN
    env.settings.telegram_chat_id = OWNER
    env.settings.ui_language = language
    env.service.sources = {name: {"enabled": True}}
    ran: list[str] = []

    async def run_source_now(source: str) -> list:
        ran.append(source)
        return []

    monkeypatch.setattr(env.service, "run_source_now", run_source_now)
    bot = Bot(env.service, monkeypatch)
    notice, searching = (await bot.command(name, "tipografia"))[:2]
    assert notice.startswith(f"/{name} ")
    assert where in notice and "searches.yaml" in notice
    assert name.upper() in searching
    # Sin palabras no hay nada que aclarar.
    assert (await bot.command(name))[0] == searching
    assert ran == [name, name]


@pytest.mark.parametrize("words", [(), ("tipografia",)])
@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("es", "No pude buscar: la fuente hn no está configurada"),
        ("en", "Could not search: source hn is not configured"),
    ],
)
async def test_a_portal_without_configuration_only_says_so(
    env, monkeypatch, language, expected, words
) -> None:
    env.settings.telegram_bot_token = BOT_TOKEN
    env.settings.telegram_chat_id = OWNER
    env.settings.ui_language = language
    env.service.sources = {}
    bot = Bot(env.service, monkeypatch)
    assert await bot.command("hn", *words) == [expected]


@pytest.mark.parametrize("language", ["es", "en"])
async def test_saved_searches_without_text_search_point_to_searches(
    env, language
) -> None:
    class Saved(Acme):
        info = PortalInfo(
            name="acme",
            label="Acme",
            capabilities=frozenset({Capability.SEARCH, Capability.SAVED_SEARCHES}),
        )

        async def search_run(self, state):
            raise AssertionError("no se busca")

    env.settings.ui_language = language
    env.service.portals = type(env.service.portals)([Saved])
    env.service.sources = {"acme": {"enabled": True}}
    env.service.searches = [{"name": "a", "query": "a", "portal": "acme"}]
    text = env.service.fixed_search_text("acme")
    assert "`searches` " in text and "searches.yaml" in text
    with pytest.raises(ServiceError) as caught:
        await env.service.search_query("tipografia")
    assert str(caught.value).endswith("searches.yaml: `searches`")
    assert "sources." not in text + str(caught.value)


def test_a_portal_with_text_search_points_to_buscar(env) -> None:
    class Both(Acme):
        info = PortalInfo(
            name="acme",
            label="Acme",
            capabilities=frozenset({Capability.SEARCH, Capability.QUERY}),
        )

    env.service.portals = type(env.service.portals)([Both])
    assert "/buscar <texto>" in env.service.fixed_search_text("acme")


# --- apagado con `enabled: false` ---------------------------------------------


def _switch(env, enabled: str) -> None:
    """`sources.upwork` como lo escribiría el dueño, con sus búsquedas puestas."""
    path = env.settings.config_dir / "searches.yaml"
    path.write_text(
        "searches: [{name: s, query: python}]\nsources:\n  upwork: " + enabled + "\n",
        encoding="utf-8",
    )
    use_upwork(env)
    env.service.sources = load_sources(path)


@pytest.mark.parametrize("value", ["false", '"false"', '"No"', "x-privado"])
async def test_an_explicit_false_switches_upwork_off(env, value) -> None:
    _switch(env, f"{{enabled: {value}}}")
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)

    assert await env.service.run_searches() == []
    assert await env.service.sync_invitations() == []
    with pytest.raises(ServiceError, match="busca por texto"):
        await env.service.search_query("python")
    assert env.mcp.calls == []
    assert env.service.link_labels() == []
    # Solo se nombra para decir que su `enabled` no se entiende.
    named = "upwork" in env.service.status_text().lower()
    assert named is (value == "x-privado")
    assert "upwork: Upwork · deshabilitado" in render_portals(env.settings)

    # Un enlace que el dueño pega se lee, pero no se prepara ni se envía solo.
    env.mcp.responses[("find_jobs", "get")] = {"job": job_raw(id="01abc")}
    lead = await env.service.ingest_link(LINK)
    assert lead is not None and lead.status == "carded"
    assert _actions(env) == ["get"]


@pytest.mark.parametrize(
    "enabled", ["{}", "", "{enabled: }", "{enabled: true}", '{enabled: "yes"}']
)
async def test_without_an_explicit_false_the_searches_decide(env, enabled) -> None:
    _switch(env, enabled)
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw(id="u-1")]}
    env.mcp.responses[("find_jobs", "get")] = {"job": job_raw(id="u-1")}

    await env.service.run_searches()

    assert {"search", "get"} < set(_actions(env))
    assert "upwork: Upwork · habilitado" in render_portals(env.settings)


async def test_what_was_sent_is_followed_with_the_portal_off(env) -> None:
    _switch(env, "{enabled: false}")
    lead = Lead(id=None, source="upwork", job_id="9", title="Sent")
    env.db.add_lead(lead)
    lead.status = "sent"
    lead.sent_at = datetime.now(UTC) - timedelta(days=2)
    lead.meta = {"proposal_id": "p-9", "room_id": "room-1"}
    env.db.update_lead(lead)

    await env.service.maintenance()
    await env.service.poll_client_replies()

    assert {"list", "get_room"} <= set(_actions(env))


@pytest.mark.parametrize(("enabled", "named"), [("false", False), ("true", True)])
def test_check_leaves_out_a_portal_switched_off(home, capsys, enabled, named) -> None:
    home.mkdir()
    shutil.copy(EXAMPLE.with_name("rubric.yaml"), home)
    (home / "searches.yaml").write_text(
        "searches: [{name: s, query: python}]\n"
        f"sources: {{upwork: {{enabled: {enabled}}}}}\n",
        encoding="utf-8",
    )
    main(["check"])
    assert ("upwork" in capsys.readouterr().out.lower()) is named


# --- dominios que nombra una carta -------------------------------------------


@pytest.mark.parametrize(
    ("source", "allowed"),
    [
        ("upwork", True),
        ("freelancer", False),
        ("hn", True),
        ("pasted", True),
        ("", True),
    ],
)
def test_a_letter_names_the_hosts_of_the_portal_it_goes_through(
    env, source, allowed
) -> None:
    assert env.service._site(source).owns("www.upwork.com") is allowed


async def test_a_bid_with_a_link_to_another_portal_is_written_again(env) -> None:
    env.llm.draft_responses = [
        draft_payload(
            cover_letter="Mi trabajo está en https://www.upwork.com/freelancers/~a"
        ),
        draft_payload(cover_letter="Hola, puedo entregar esto con Python."),
    ]
    lead = await env.service.ingest_job(
        job_raw(id="fl-1"), source="freelancer", apply_filters=False
    )
    assert len(env.llm.draft_reasons) == 2
    assert "upwork.com" in env.llm.draft_reasons[1]["retry"]
    assert "upwork.com" not in lead.cover_letter


async def test_a_problem_of_a_portal_not_loaded_sends_nothing(env) -> None:
    exc = PortalAuthNeeded("vencida")
    exc.portal = "desconocido"

    assert await env.service.notify_portal_problem(exc, always=True) is False
    assert env.notifier.messages == []
