"""Un portal instalado aparte funciona de punta a punta sin tocar el núcleo."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import fields, replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pytest
import yaml
from telegram.ext import CommandHandler

from ronin import cli, emailer
from ronin.config import ConfigError, Settings, load_sources
from ronin.http import TIMEOUT_SECONDS, Http
from ronin.models import Lead
from ronin.portals.base import (
    Capability,
    Portal,
    PortalAuthNeeded,
    PortalError,
    PortalInfo,
    PortalJobClosed,
    PortalPolicyRefused,
    PortalRateLimited,
    PortalRejected,
    PortalResultUnknown,
    SubmitInfo,
)
from ronin.portals.freelancer.client import DEFAULT_QUERIES
from ronin.portals.himalayas import HIMALAYAS_DEFAULT_QUERIES
from ronin.portals.registry import (
    CORE_COMMANDS,
    PortalRegistry,
    builtin_registry,
    config_problems,
    load_registry,
)
from ronin.portals.testing import contract_problems
from ronin.preflight import _check_portals
from ronin.service import LimitRefused, RoninService, ServiceError
from ronin.service.common import _JOB_CLOSED, _sha
from ronin.service.searches import PORTAL_FETCH_TIMEOUT_SECONDS
from ronin.setup.secrets import secret_files
from ronin.telegram_bot import build_application, start_text
from tests.conftest import (
    FakeEntryPoint,
    build_env,
    job_raw,
    make_settings,
    score_payload,
)
from tests.test_service import proposal_preview

SECRET = "secreto-de-acme"


class AcmePortal(Portal):
    info = PortalInfo(
        name="acme",
        label="Acme Jobs",
        capabilities=frozenset({Capability.SEARCH}),
        attribution="Fuente: Acme (acme.example)",
        config_help="topic",
        secrets=("ACME_TOKEN",),
    )

    @classmethod
    def validate_config(cls, raw):
        return [] if raw.get("topic") else ["falta topic"]

    async def fetch(self):
        token = self.ctx.secrets["ACME_TOKEN"]
        topic = self.ctx.config["topic"]
        text = await self.ctx.http.get_text(
            f"https://acme.example/jobs?topic={topic}&token={token}"
        )
        self.ctx.store.set("last_run", self.ctx.clock().isoformat())
        return json.loads(text)


def _sources(env, sources: dict) -> None:
    path = env.settings.config_dir / "searches.yaml"
    path.write_text(
        yaml.safe_dump({"searches": [], "sources": sources}, sort_keys=False)
    )


def _portal_problems(env, settings=None) -> list[str]:
    registry = load_registry(load_sources(env.settings.config_dir / "searches.yaml"))
    return _check_portals(env.settings.config_dir, registry, [], settings)[0]


def _service(env, **overrides) -> RoninService:
    current = env.service
    values = {
        name: getattr(current, name)
        for name in ("settings", "db", "rubric", "upwork", "llm", "notifier", "crypto")
    }
    return RoninService(**{**values, **overrides})


def _acme_http(
    requests: list[str], description: str = "Remote contract, Python and FastAPI."
) -> Http:
    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        job = {
            "id": "a-1",
            "title": "Backend job",
            "url": "https://acme.example/jobs/a-1",
            "description": description,
            "created_at": datetime.now(UTC).isoformat(),
        }
        return httpx.Response(200, json=[job])

    return Http(transport=httpx.MockTransport(answer))


def _acme_env(tmp_path, install_portals, *, mode: str = "dry_run"):
    install_portals(FakeEntryPoint("acme", AcmePortal))
    env = build_env(tmp_path, mode=mode)
    _sources(env, {"acme": {"enabled": True, "topic": "python"}})
    (env.settings.config_dir / "acme.env").write_text(f"ACME_TOKEN={SECRET}\n")
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    return env


def test_example_portal_follows_the_contract() -> None:
    assert contract_problems(AcmePortal) == []


def test_contract_problems_come_in_both_languages() -> None:
    class Broken(AcmePortal):
        info = replace(AcmePortal.info, label=" ")

        def validate_config(self, config) -> list[str]:
            return []

    assert contract_problems(Broken)[0] == "info.label está vacío"
    assert contract_problems(Broken, language="en") == [
        "info.label is empty",
        "validate_config() must be a classmethod or static",
    ]


async def test_from_fetch_to_card_and_manual_apply(tmp_path, install_portals) -> None:
    env = _acme_env(tmp_path, install_portals, mode="live")
    requests: list[str] = []
    service = _service(env, http=_acme_http(requests))

    leads, stats = await service.run_enabled_sources()

    assert requests == [f"https://acme.example/jobs?topic=python&token={SECRET}"]
    assert [item.label for item in stats] == ["Acme Jobs"]
    assert stats[0].errors == 0
    assert stats[0].carded == 1
    assert [(lead.source, lead.job_id) for lead in leads] == [("acme", "a-1")]
    card = next(text for text in env.notifier.messages if "Backend job" in text)
    assert "Origen: acme" in card
    assert "Fuente: Acme (acme.example)" in card
    assert "Postula aquí: https://acme.example/jobs/a-1" in card
    assert env.db.get_kv("portal:acme:last_run")

    prepared = await service.prepare(leads[0].id, None)
    assert prepared.preview["manual"] is True
    assert env.mcp.calls == []

    _, again = await service.run_enabled_sources()
    assert again[0].seen == 1


async def test_command_and_help_come_from_the_registry(
    tmp_path, install_portals, monkeypatch
) -> None:
    env = _acme_env(tmp_path, install_portals)
    env.settings.telegram_bot_token = "123:abc"
    env.settings.telegram_chat_id = 123
    service = _service(env, http=_acme_http([]))
    application = build_application(env.settings, service, scheduling=False)
    commands = [
        command
        for handler in application.handlers[0]
        if isinstance(handler, CommandHandler)
        for command in handler.commands
    ]
    assert len(commands) == len(set(commands))
    # Un comando nuevo del bot debe quedar reservado en el registro.
    portals = set(service.portals.search_names())
    assert set(commands) - portals == CORE_COMMANDS - {"demo"}
    assert "acme" in portals
    assert "/contractsfinder, /acme, /estado" in start_text(
        env.settings, service.portals
    )

    called: list[str] = []

    async def run_source_now(name: str):
        called.append(name)
        return []

    monkeypatch.setattr(service, "run_source_now", run_source_now)
    monkeypatch.setattr(service, "notifier", env.notifier)

    async def send(self, text, buttons=None, url_buttons=None):
        env.notifier.messages.append(text)

    monkeypatch.setattr("ronin.telegram_bot.TelegramNotifier.send", send)
    handler = next(
        item
        for item in application.handlers[0]
        if isinstance(item, CommandHandler) and "acme" in item.commands
    )
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123))
    context = SimpleNamespace(
        application=application, bot_data=application.bot_data, args=[]
    )
    await handler.callback(update, context)
    assert called == ["acme"]
    assert "Buscando en ACME…" in env.notifier.messages


def test_help_text_of_an_existing_install(tmp_path) -> None:
    settings = make_settings(tmp_path)
    assert start_text(settings, builtin_registry()).startswith(
        "Ronin listo. /buscar [texto], /hn, /wwr, /himalayas, /jobicy, /pythonorg, "
        "/workingnomads, /freelancer, /contractsfinder, /estado, "
        "/pausa, /reanudar, "
    )
    settings.ui_language = "en"
    assert start_text(settings).startswith(
        "Ronin ready. /buscar [text], /hn, /wwr, /himalayas, /jobicy, /pythonorg, "
        "/workingnomads, /freelancer, /contractsfinder, /estado, "
        "/pausa, /reanudar, "
    )


def test_portal_secret_is_never_an_llm_key(tmp_path, install_portals) -> None:
    env = _acme_env(tmp_path, install_portals)
    config_dir = env.settings.config_dir
    (config_dir / "ronin.yaml").write_text(
        "llm:\n  provider: api\n  model: m\n  providers:\n    api: {type: openai, "
        "base_url: 'https://llm.example/v1', api_key_env: ACME_TOKEN}\n"
    )
    settings = Settings.load(config_dir)
    with pytest.raises(ConfigError, match="no puede ser ACME_TOKEN"):
        _service(env, settings=settings)
    problems = _portal_problems(env, settings)
    assert len(problems) == 1 and "no puede ser ACME_TOKEN" in problems[0]


async def test_broken_portal_does_not_stop_the_rest(tmp_path, install_portals) -> None:
    env = _acme_env(tmp_path, install_portals)
    install_portals(
        FakeEntryPoint("broken", ImportError(SECRET)),
        FakeEntryPoint("acme", AcmePortal),
    )
    _sources(
        env,
        {
            "broken": {"enabled": True},
            "nadie": {"enabled": True},
            "acme": {"enabled": True, "topic": "python"},
        },
    )
    service = _service(env, http=_acme_http([]))
    _, stats = await service.run_enabled_sources()
    assert [(item.label, item.errors, item.carded) for item in stats] == [
        ("broken", 1, 0),
        ("nadie", 1, 0),
        ("Acme Jobs", 0, 1),
    ]
    status = service.status_text()
    assert "Portal broken no cargado: no se pudo importar (ImportError)" in status
    assert "nadie" not in status
    assert SECRET not in status
    problems = _portal_problems(env)
    assert problems[0] == "portal broken no cargado: no se pudo importar (ImportError)"
    assert [item.split(";")[0] for item in problems[1:]] == [
        "no hay un portal llamado nadie"
    ]
    env.settings.ui_language = "en"
    assert (
        "Portal broken not loaded: could not be imported (ImportError)"
        in service.status_text()
    )


@pytest.mark.parametrize("result", [None, ["texto"], RuntimeError(SECRET)])
async def test_bad_fetch_result_counts_as_an_error(
    tmp_path, install_portals, caplog, result
) -> None:
    class Bad(AcmePortal):
        async def fetch(self):
            if isinstance(result, Exception):
                raise result
            return result

    env = _acme_env(tmp_path, install_portals)
    install_portals(FakeEntryPoint("acme", Bad))
    leads, stats = await _service(env).run_enabled_sources()
    assert leads == []
    assert (stats[0].found, stats[0].errors) == (0, 1)
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "result", [None, [], (None, 0), (["texto"], 0), ([], None), RuntimeError(SECRET)]
)
async def test_bad_prefilter_result_counts_as_an_error(
    tmp_path, install_portals, caplog, result
) -> None:
    class Bad(AcmePortal):
        info = replace(AcmePortal.info, name="bad", label="Bad")

        async def fetch(self):
            return []

        def prefilter(self, jobs):
            if isinstance(result, Exception):
                raise result
            return result

    env = _acme_env(tmp_path, install_portals)
    install_portals(FakeEntryPoint("bad", Bad), FakeEntryPoint("acme", AcmePortal))
    _sources(
        env, {"bad": {"enabled": True}, "acme": {"enabled": True, "topic": "python"}}
    )
    _, stats = await _service(env, http=_acme_http([])).run_enabled_sources()
    assert [(item.label, item.errors, item.carded) for item in stats] == [
        ("Bad", 1, 0),
        ("Acme Jobs", 0, 1),
    ]
    assert SECRET not in caplog.text


@pytest.mark.parametrize("slow", ["fetch", "prefilter"])
async def test_portal_over_the_time_limit_counts_as_an_error(
    tmp_path, install_portals, monkeypatch, portal_limit, slow
) -> None:
    late = 0.0
    loop = asyncio.get_running_loop()
    real = loop.time
    monkeypatch.setattr(loop, "time", lambda: real() + late)

    class Slow(AcmePortal):
        info = replace(AcmePortal.info, name="slow", label="Slow")

        async def fetch(self):
            if slow == "fetch":
                await portal_limit.hang()
            return []

        def prefilter(self, jobs):
            # Pasa el tiempo en el reloj, sin esperar de verdad.
            nonlocal late
            late = PORTAL_FETCH_TIMEOUT_SECONDS + 1
            return jobs, 0

    env = _acme_env(tmp_path, install_portals)
    install_portals(FakeEntryPoint("slow", Slow), FakeEntryPoint("acme", AcmePortal))
    _sources(
        env, {"slow": {"enabled": True}, "acme": {"enabled": True, "topic": "python"}}
    )
    service = _service(env, http=_acme_http([]))
    _, stats = await service.run_enabled_sources()
    assert portal_limit.given[0] == PORTAL_FETCH_TIMEOUT_SECONDS
    assert [(item.label, item.errors, item.carded) for item in stats] == [
        ("Slow", 1, 0),
        ("Acme Jobs", 0, 1),
    ]


@pytest.mark.parametrize("answer", ["error", "result", "prefilter"])
async def test_portal_cannot_swallow_a_cancelled_search(
    tmp_path, install_portals, answer
) -> None:
    waiting = asyncio.Event()
    fetched = []

    class Deaf(AcmePortal):
        info = replace(AcmePortal.info, name="deaf", label="Deaf")

        async def fetch(self):
            waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if answer == "error":
                    raise RuntimeError("cortado") from None
            return []

        def prefilter(self, jobs):
            if answer == "prefilter":
                raise RuntimeError("cortado")
            return jobs, 0

    class Next(AcmePortal):
        async def fetch(self):
            fetched.append(self.info.name)
            return []

    env = _acme_env(tmp_path, install_portals)
    install_portals(FakeEntryPoint("deaf", Deaf), FakeEntryPoint("acme", Next))
    _sources(
        env, {"deaf": {"enabled": True}, "acme": {"enabled": True, "topic": "python"}}
    )
    service = _service(env, http=_acme_http([]))
    task = asyncio.create_task(service.run_enabled_sources())
    async with asyncio.timeout(60):
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert fetched == []


def test_time_limit_is_well_above_the_slowest_builtin_portal() -> None:
    # Conexión y TLS, el reintento de ambas, el envío y la respuesta.
    per_request = 6 * TIMEOUT_SECONDS
    slowest = per_request * max(len(DEFAULT_QUERIES), len(HIMALAYAS_DEFAULT_QUERIES))
    assert 3 * slowest <= PORTAL_FETCH_TIMEOUT_SECONDS


async def test_bad_info_leaves_the_portal_out_and_cards_still_arrive(
    tmp_path, install_portals
) -> None:
    class NoCapabilities(AcmePortal):
        info = replace(AcmePortal.info, name="vacio", capabilities=None)

    class BadAttribution(AcmePortal):
        info = replace(AcmePortal.info, name="raro", attribution=5)

    env = _acme_env(tmp_path, install_portals)
    env.settings.telegram_bot_token = "123:abc"
    env.settings.telegram_chat_id = 123
    install_portals(
        FakeEntryPoint("vacio", NoCapabilities),
        FakeEntryPoint("raro", BadAttribution),
        FakeEntryPoint("acme", AcmePortal),
    )
    on = {"enabled": True, "topic": "python"}
    _sources(env, {"vacio": on, "raro": on, "acme": on})
    service = _service(env, http=_acme_http([]))
    assert set(service.portals.failures) == {"vacio", "raro"}
    _, stats = await service.run_enabled_sources()
    assert [(item.errors, item.carded) for item in stats] == [(1, 0), (1, 0), (0, 1)]
    old = Lead(id=None, source="raro", job_id="r-1", title="Aviso anterior")
    assert "Origen: raro" in service.render_card(old)
    build_application(env.settings, service, scheduling=False)


class _Moody(PortalInfo):
    """Un `info` que calcula un dato al leerlo, y desde cierto momento falla."""

    broken: ClassVar[BaseException | None] = None

    def __getattribute__(self, name):
        if name in {"capabilities", "label"} and _Moody.broken is not None:
            raise _Moody.broken
        return super().__getattribute__(name)


@pytest.mark.parametrize("error", [RuntimeError(SECRET), SystemExit(SECRET)])
@pytest.mark.parametrize("where", ["dato", "info", "metaclase"])
@pytest.mark.parametrize("when", ["al cargar", "después"])
async def test_info_that_fails_when_read_is_a_failure_of_that_portal(
    tmp_path, install_portals, monkeypatch, caplog, error, where, when
) -> None:
    good = {
        field.name: getattr(AcmePortal.info, field.name) for field in fields(PortalInfo)
    }
    broken = when == "al cargar"

    def read(_owner):
        if broken:
            raise error
        return PortalInfo(**good | {"name": "moody", "label": "Moody"})

    class Computed:
        def __get__(self, _instance, owner):
            return read(owner)

    if where == "dato":
        monkeypatch.setattr(_Moody, "broken", error if broken else None)
        info = _Moody(**good | {"name": "moody", "label": "Moody"})
        moody = type("Moody", (AcmePortal,), {"info": info})
    elif where == "info":
        moody = type("Moody", (AcmePortal,), {"info": Computed()})
    else:
        meta = type("Meta", (type(AcmePortal),), {"info": property(read)})
        moody = meta("Moody", (AcmePortal,), {})

    env = _acme_env(tmp_path, install_portals)
    env.settings.telegram_bot_token = "123:abc"
    env.settings.telegram_chat_id = 123
    install_portals(FakeEntryPoint("moody", moody), FakeEntryPoint("acme", AcmePortal))
    on = {"enabled": True, "topic": "python"}
    _sources(env, {"moody": on, "acme": on})
    service = _service(env, http=_acme_http([]))

    broken = True
    if where == "dato":
        monkeypatch.setattr(_Moody, "broken", error)
    _, stats = await service.run_enabled_sources()
    service.status_text()
    service.link_labels()
    start_text(env.settings, service.portals)
    # Al final: cambia el avisador falso por el de Telegram.
    build_application(env.settings, service, scheduling=False)
    loaded = when == "después" and where != "metaclase"
    assert set(service.portals.failures) == (set() if loaded else {"moody"})
    assert "acme" in service.search_commands()
    assert ("moody" in service.search_commands()) is loaded
    assert stats[-1].errors == 0 and stats[-1].carded == 1
    assert SECRET not in caplog.text


async def test_portal_cannot_change_the_service_config(
    tmp_path, install_portals
) -> None:
    class Meddler(AcmePortal):
        async def fetch(self):
            self.ctx.config["enabled"] = False
            self.ctx.config["tags"].append("otro")
            return []

    env = _acme_env(tmp_path, install_portals)
    install_portals(FakeEntryPoint("acme", Meddler))
    config = {"enabled": True, "topic": "python", "tags": ["uno"]}
    _sources(env, {"acme": config})
    service = _service(env)
    _, stats = await service.run_enabled_sources()
    assert stats[0].errors == 0
    assert service.sources == {"acme": config}


@pytest.mark.parametrize("contact", ["jobs@acme.test", None])
async def test_portal_without_submit_never_reaches_upwork(
    tmp_path, install_portals, monkeypatch, contact
) -> None:
    env = _acme_env(tmp_path, install_portals, mode="live")
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=30, fit=25, recurring=5)
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview()
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    env.settings.smtp_env_path.write_text(
        "SMTP_HOST=smtp.example.com\nSMTP_FROM=owner@example.com\n"
    )
    mails: list[str] = []

    def send_email(smtp, *, recipient, subject, body, factory):
        mails.append(recipient)
        return emailer.EmailResult(emailer.SENT)

    monkeypatch.setattr(emailer, "send_email", send_email)
    description = "Remote contract, Python and FastAPI."
    if contact:
        description += f" Apply at {contact}"
    service = _service(env, http=_acme_http([], description))

    leads, stats = await service.run_enabled_sources()

    assert stats[0].errors == 0
    assert leads[0].score >= 75  # Alcanza para el envío automático.
    assert env.mcp.calls == []
    if contact:
        assert mails == [contact]
        assert leads[0].status == "sent"
        return
    assert mails == []
    assert leads[0].status == "carded"
    apply_here = "Postula aquí: https://acme.example/jobs/a-1"
    assert any(apply_here in text for text in env.notifier.messages)
    prepared = await service.prepare(leads[0].id, None)
    assert prepared.preview["manual"] is True
    await service.confirm(leads[0].id, None)
    assert env.mcp.calls == []


@pytest.mark.parametrize("status", ["carded", "preview_ready"])
async def test_only_upwork_leads_reach_the_upwork_code(
    tmp_path, monkeypatch, status
) -> None:
    """El último control no depende de lo que diga el registro."""
    env = build_env(tmp_path, mode="live")
    monkeypatch.setattr(env.service.portals, "applies_outside", lambda source: False)
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview()
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    lead = Lead(id=None, source="acme", job_id="a-1", title="Aviso", status=status)
    lead.cover_letter = "Hola"
    if status == "preview_ready":
        lead.preview_id = "pv-1"
        lead.preview = {"preview_id": "pv-1"}
    env.db.add_lead(lead)
    env.db.update_lead(lead)
    if status == "carded":
        prepared = await env.service.prepare(lead.id, None)
        assert prepared.preview["manual"] is True
    else:
        confirmed = await env.service.confirm(lead.id, None)
        assert confirmed.status == "preview_ready"
    assert env.mcp.calls == []


async def test_ingest_needs_the_source(env) -> None:
    with pytest.raises(TypeError, match="source"):
        await env.service.ingest_job(job_raw())


def test_check_reports_config_problems(tmp_path, install_portals) -> None:
    class Raises(AcmePortal):
        info = PortalInfo(name="raises", label="Raises")

        @classmethod
        def validate_config(cls, raw):
            raise KeyError(SECRET)

    env = _acme_env(tmp_path, install_portals)
    install_portals(
        FakeEntryPoint("acme", AcmePortal), FakeEntryPoint("raises", Raises)
    )
    _sources(env, {"acme": {"enabled": True}, "raises": {"enabled": True}})
    assert _portal_problems(env) == [
        "portal acme: falta topic",
        "portal raises: validate_config() falló (KeyError)",
    ]


def test_portals_command_lists_everything_without_network(
    tmp_path, install_portals, monkeypatch, capsys
) -> None:
    env = _acme_env(tmp_path, install_portals)
    off = FakeEntryPoint("apagado", AcmePortal)
    install_portals(
        FakeEntryPoint("acme", AcmePortal),
        FakeEntryPoint("roto", ImportError(SECRET)),
        off,
    )
    (env.settings.config_dir / "acme.env").unlink()
    _sources(
        env,
        {
            "hn": {"enabled": True},
            "acme": {"enabled": True},
            "roto": {"enabled": True},
            "nadie": {"enabled": False},
        },
    )
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(env.settings.config_dir))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))

    assert cli.main(["portals"]) == 0

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[:4] == [
        "hn: Hacker News · habilitado",
        "  capacidades: search",
        "  falta: nada",
        "  config: threads (hiring, freelancer), contract_only",
    ]
    assert "wwr: We Work Remotely · deshabilitado" in lines
    assert "  falta: FREELANCER_TOKEN (freelancer.env)" in lines
    at = lines.index("acme: Acme Jobs · habilitado")
    assert lines[at + 2] == "  falta: ACME_TOKEN (acme.env), falta topic"
    assert "roto: no cargado: no se pudo importar (ImportError)" in lines
    assert any(line.startswith("apagado: deshabilitado · instalado") for line in lines)
    assert "nadie: deshabilitado · no hay un portal con ese nombre" in lines
    assert off.loads == 0
    assert SECRET not in out
    settings = Settings.load(env.settings.config_dir)
    settings.ui_language = "en"
    assert "missing: nothing" in cli.render_portals(settings)


@pytest.mark.parametrize("enabled", ["false", "No", "x-privado", 0, "0", 2])
async def test_a_portal_switched_off_with_a_text_does_nothing(
    tmp_path, install_portals, enabled
) -> None:
    point = FakeEntryPoint("acme", AcmePortal)
    install_portals(point)
    env = build_env(tmp_path)
    _sources(env, {name: {"enabled": enabled} for name in ("acme", "hn", "freelancer")})
    requests: list[str] = []

    assert await _service(env, http=_acme_http(requests)).run_enabled_sources() == (
        [],
        [],
    )

    assert point.loads == 0 and requests == []
    assert "habilitado" not in re.findall(r"\w+", cli.render_portals(env.settings))
    names = [item.name for item in secret_files(env.settings.config_dir)]
    assert "freelancer.env" not in names


# ----------------------------------------------------------------------
# Envío
# ----------------------------------------------------------------------
class AcmeSender(AcmePortal):
    """Acme con SUBMIT. `answer` es lo que devuelve o lanza `confirm()`."""

    info = PortalInfo(
        name="acme",
        label="Acme Jobs",
        capabilities=frozenset({Capability.SEARCH, Capability.SUBMIT}),
        config_help="topic, send_enabled, send_per_day, send_per_month",
        secrets=("ACME_TOKEN",),
    )
    answer: Any = {"id": "r-1"}
    prepare_answer: Any = None
    sent: list[tuple[str, dict]]

    async def prepare(self, lead, draft):
        if isinstance(self.prepare_answer, BaseException):
            raise self.prepare_answer
        if self.prepare_answer is not None:
            return self.prepare_answer
        lead.title = "cambiado por el portal"
        return {"amount": lead.charged_amount, "url": lead.url, "text": draft}

    @classmethod
    def preview_lines(cls, preview, language):
        return ["Acme line" if language == "en" else "Línea de Acme"]

    async def confirm(self, lead, preview):
        self.sent.append((lead.job_id, dict(preview)))
        lead.status = "carded"
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def _sender_env(
    tmp_path, install_portals, *, mode="live", config=None, auto=False, **attrs
):
    env = _acme_env(tmp_path, install_portals, mode=mode)
    sender = type("Sender", (AcmeSender,), {"sent": [], **attrs})
    install_portals(FakeEntryPoint("acme", sender))
    section = {"enabled": True, "topic": "python", "send_enabled": True}
    _sources(env, {"acme": {**section, **(config or {})}})
    env.settings.auto_send = auto
    env.llm.score_data = score_payload(autonomy=30, fit=25, recurring=5)
    return env, _service(env, http=_acme_http([])), sender


async def _found(service) -> Lead:
    leads, stats = await service.run_enabled_sources()
    assert stats[0].errors == 0
    return leads[0]


async def _previewed(service) -> Lead:
    lead = await service.prepare((await _found(service)).id, 1)
    assert lead.status == "preview_ready"
    return lead


async def test_send_by_button_and_double_press(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    found = await _found(service)
    assert found.status == "carded"
    assert "Proyecto: https://acme.example/jobs/a-1" in env.notifier.messages[-1]

    lead = await service.prepare(found.id, 1)
    assert lead.title == "Backend job"
    assert lead.preview["acme"] is True
    assert lead.preview["dry_run"] is False
    shown = env.notifier.messages[-1].splitlines()
    assert shown[0] == "Propuesta para Acme Jobs: Backend job"
    assert "Línea de Acme" in shown
    assert "https://acme.example/jobs/a-1" in shown
    assert shown[-1]
    assert sender.sent == []

    first, second = await asyncio.gather(
        service.confirm(lead.id, 1), service.confirm(lead.id, 1)
    )
    again = await service.confirm(lead.id, 1)

    assert first.status == second.status == again.status == "sent"
    assert len(sender.sent) == 1
    assert sender.sent[0][1]["text"] == lead.cover_letter
    stored = env.db.get_lead(lead.id)
    assert stored.meta["receipt"] == {"id": "r-1"}
    assert stored.idempotency_key == _sha("acme:a-1")
    assert "Propuesta enviada a Acme Jobs (id r-1)." in env.notifier.messages
    assert env.notifier.messages[-1] == "Ya se envió."
    assert env.mcp.calls == []


async def test_automatic_send(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals, auto=True)
    lead = await _found(service)
    assert lead.status == "sent"
    assert len(sender.sent) == 1
    assert "Enviada sola" in env.notifier.messages[-1]
    assert "Propuesta enviada a Acme Jobs." in env.notifier.messages[-1]
    assert env.mcp.calls == []


async def test_automatic_send_reports_what_was_sent(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(
        tmp_path,
        install_portals,
        auto=True,
        prepare_answer={"amount": 321, "period_days": 9},
        draft_meta=classmethod(lambda cls, job, hours: {"period_days": 4}),
    )
    assert (await _found(service)).status == "sent"
    assert sender.sent[0][1]["amount"] == 321
    assert "\nMonto: 321 USD\nPlazo: 9 días\n" in env.notifier.messages[-1]


@pytest.mark.parametrize("auto", [False, True])
async def test_send_disabled_gives_the_link(tmp_path, install_portals, auto) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=auto, config={"send_enabled": "true"}
    )
    lead = await _found(service)
    assert lead.status == "carded"
    prepared = await service.prepare(lead.id, 1)
    assert prepared.status == "carded"
    assert env.notifier.messages[-1].startswith(
        "Las propuestas automáticas de Acme Jobs están apagadas. "
        "Puedes postular a mano aquí: https://acme.example/jobs/a-1"
    )
    assert sender.sent == []
    assert env.mcp.calls == []


async def _fetch_without_token(self):
    return json.loads(await self.ctx.http.get_text("https://acme.example/jobs"))


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize("secrets", [("ACME_TOKEN",), ()])
async def test_send_disabled_says_how_to_turn_it_on(
    tmp_path, install_portals, language, secrets
) -> None:
    env, service, _ = _sender_env(
        tmp_path,
        install_portals,
        config={"send_enabled": False},
        info=replace(AcmeSender.info, secrets=secrets),
        fetch=_fetch_without_token,
    )
    env.settings.ui_language = language
    lead = await _found(service)
    await service.prepare(lead.id, 1)
    text = env.notifier.messages[-1]
    assert "`sources.acme.send_enabled: true`" in text
    assert "searches.yaml" in text
    # Solo los nombres: en Docker la ruta es la de adentro del contenedor.
    assert str(env.settings.config_dir) not in text
    assert ("ACME_TOKEN en acme.env" in text) == (bool(secrets) and language == "es")
    assert ("acme.env" in text) == bool(secrets)
    # La carta sigue al final, para copiarla.
    assert text.endswith(f"\n\n{lead.cover_letter}")


async def test_send_turned_off_after_the_preview(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    service.sources["acme"]["send_enabled"] = False
    assert (await service.confirm(lead.id, 1)).status == "preview_ready"
    assert "están apagadas. Postula a mano aquí:" in env.notifier.messages[-1]
    assert "`sources.acme.send_enabled: true`" in env.notifier.messages[-1]
    assert sender.sent == []


async def test_dry_run_sends_nothing_and_needs_no_secret(
    tmp_path, install_portals
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals, mode="dry_run")
    found = await _found(service)
    (env.settings.config_dir / "acme.env").unlink()
    lead = await service.prepare(found.id, 1)
    assert lead.preview["dry_run"] is True
    assert "DRY RUN: no enviado" in env.notifier.messages[-1]
    assert (await service.confirm(lead.id, 1)).status == "preview_ready"
    assert env.notifier.messages[-1] == "DRY RUN: no enviado"
    assert sender.sent == []


async def test_missing_secret_stops_before_claiming(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    (env.settings.config_dir / "acme.env").unlink()
    with pytest.raises(ServiceError, match="Falta ACME_TOKEN en acme.env;"):
        await service.confirm(lead.id, 1)
    assert env.db.get_lead(lead.id).status == "preview_ready"
    assert sender.sent == []


async def test_pause_and_caps_stop_before_claiming(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    env.db.set_kv("paused", "1")
    with pytest.raises(LimitRefused, match="pausa"):
        await service.confirm(lead.id, 1)
    env.db.set_kv("paused", "0")
    service.sources["acme"]["send_per_day"] = 0
    with pytest.raises(LimitRefused, match="límite diario de propuestas de Acme"):
        await service.confirm(lead.id, 1)
    service.sources["acme"].update(send_per_day=5, send_per_month=0)
    with pytest.raises(LimitRefused, match="cuota mensual de propuestas de Acme"):
        await service.confirm(lead.id, 1)
    assert env.db.get_lead(lead.id).status == "preview_ready"
    assert sender.sent == []


async def test_automatic_send_over_the_cap_leaves_the_card(
    tmp_path, install_portals
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=True, config={"send_per_day": 0}
    )
    assert (await _found(service)).status == "carded"
    assert any("límite diario de propuestas" in t for t in env.notifier.messages)
    assert sender.sent == []


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize(
    ("error", "status", "last_error", "notice"),
    [
        (
            PortalRejected("cupo lleno"),
            "failed",
            "error al enviar propuesta: cupo lleno",
            "Acme Jobs rechazó la propuesta: cupo lleno. No reintento.",
        ),
        (
            PortalRejected("sin perfil", notice="No leí tu perfil."),
            "failed",
            "error al enviar propuesta: sin perfil",
            "No leí tu perfil.",
        ),
        (
            PortalPolicyRefused("prohibido"),
            "failed",
            "error al enviar propuesta: prohibido",
            "Acme Jobs rechazó la propuesta: prohibido. No reintento.",
        ),
        (
            PortalAuthNeeded("Sesión vencida"),
            "failed",
            "error al enviar propuesta: Sesión vencida",
            "Sesión vencida; revisa ACME_TOKEN. No se envió nada.",
        ),
        (
            PortalRateLimited("espera", wait_seconds=30),
            "failed",
            "error al enviar propuesta: espera",
            "límite de Acme Jobs, reintenta en 30 s; no se envió.",
        ),
        (
            PortalJobClosed("cerrado"),
            "failed",
            "error al enviar propuesta: cerrado",
            _JOB_CLOSED,
        ),
        (
            PortalResultUnknown("sin respuesta"),
            "send_unknown",
            "error al enviar propuesta: sin respuesta",
            "No sé si Acme Jobs alcanzó a crear la propuesta. No reintento.",
        ),
        (
            PortalError("raro"),
            "send_unknown",
            "error al enviar propuesta: raro",
            "No sé si Acme Jobs alcanzó a crear la propuesta. No reintento.",
        ),
        (
            RuntimeError(SECRET),
            "send_unknown",
            "error al enviar propuesta: RuntimeError",
            "No sé si Acme Jobs alcanzó a crear la propuesta. No reintento.",
        ),
    ],
)
async def test_result_of_each_error(
    tmp_path, install_portals, caplog, auto, error, status, last_error, notice
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=auto, answer=error
    )
    lead = await _found(service)
    if not auto:
        lead = await service.prepare(lead.id, 1)
        lead = await service.confirm(lead.id, 1)
    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.last_error) == (status, last_error)
    assert any(notice in text for text in env.notifier.messages)

    await service.confirm(lead.id, 1)
    assert len(sender.sent) == 1
    assert env.db.get_lead(lead.id).status == status
    assert SECRET not in caplog.text + "".join(env.notifier.messages)


async def test_receipt_that_is_not_a_dict_still_counts_as_sent(
    tmp_path, install_portals
) -> None:
    env, service, _ = _sender_env(tmp_path, install_portals, answer="listo")
    lead = await _previewed(service)
    assert (await service.confirm(lead.id, 1)).status == "sent"
    assert env.notifier.messages[-1].endswith("(id ?).")


@pytest.mark.parametrize("status", ["sent", "send_unknown"])
async def test_lost_claim_says_what_the_first_check_says(
    tmp_path, install_portals, monkeypatch, status
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)

    def lost(lead_id, key, now):
        current = env.db.get_lead(lead_id)
        current.status = status
        env.db.update_lead(current)
        return False

    monkeypatch.setattr(env.db, "claim_for_sending", lost)
    current = await service.confirm(lead.id, 1)

    assert (current.status, sender.sent) == (status, [])
    assert env.notifier.messages[-1] == service._already_sent_text(current)


async def test_cancellation_of_the_portal_itself_is_in_doubt(
    tmp_path, install_portals
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, answer=asyncio.CancelledError()
    )
    lead = await _previewed(service)
    assert (await service.confirm(lead.id, 1)).status == "send_unknown"
    hint = f"`/resultado {lead.id} no_enviado`."
    assert "No reintento. " in env.notifier.messages[-1]
    assert env.notifier.messages[-1].endswith(hint)
    await service.confirm(lead.id, 1)
    assert env.notifier.messages[-1].endswith(hint)
    assert len(sender.sent) == 1


async def test_cancelled_send_is_never_retried(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals, confirm=_hang)
    lead = await _previewed(service)
    task = asyncio.create_task(service.confirm(lead.id, 1))
    async with asyncio.timeout(60):
        while not sender.sent:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stored = env.db.get_lead(lead.id)
    assert stored.status == "sending"
    await service.confirm(lead.id, 1)
    assert len(sender.sent) == 1

    # Al arrancar de nuevo se avisa, como cualquier envío a medias.
    await service.recover_sending()
    assert env.db.get_lead(lead.id).status == "send_unknown"
    assert env.notifier.messages[-1] == (
        f"Había un envío a medias para «{lead.title}» y no sé si salió. No reintento. "
        f"Míralo en Acme Jobs y dímelo: `/resultado {lead.id} enviado` o "
        f"`/resultado {lead.id} no_enviado`."
    )
    await service.confirm(lead.id, 1)
    assert len(sender.sent) == 1


async def test_error_text_hides_only_secrets_and_contact_data(
    tmp_path, install_portals, caplog
) -> None:
    posting = "You must sign the NDA for this project before you apply"

    class Leaky(AcmeSender):
        info = replace(AcmeSender.info, hosts=("acme.test",))
        sent: ClassVar[list] = []
        leak = ""

        async def confirm(self, lead, preview):
            raise PortalRejected(self.leak)

    env, service, _ = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    service.portals = PortalRegistry([Leaky])
    service._decrypted_job_text = lambda _lead: posting
    for leak, shown in (
        (
            "You must sign the NDA for this project",
            "You must sign the NDA for this project",
        ),
        (f"token {SECRET} inválido", "token [oculto] inválido"),
        (
            "escribe a ana@cliente.test o al +56 9 1234 5678, o a www.cliente.com/hola",
            "escribe a [oculto] o al [oculto], o a [oculto]",
        ),
        ("mira https://acme.test/ayuda", "mira https://acme.test/ayuda"),
        # Ocultar el correo borra la palabra que delata al teléfono.
        ("whatsapp@cliente.test 12 500 000 gracias", "[oculto] [oculto] gracias"),
        ("ana@cliente.test pide 12 500 000 filas", "[oculto] pide 12 500 000 filas"),
    ):
        Leaky.leak = leak
        stored = env.db.get_lead(lead.id)
        stored.status = "carded"
        env.db.set_status(stored, "preview_ready")
        result = await service.confirm(lead.id, 1)
        assert result.last_error == f"error al enviar propuesta: {shown}"
        assert env.notifier.messages[-1] == (
            f"Acme Jobs rechazó la propuesta: {shown}. No reintento."
        )
        assert leak not in caplog.text


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (PortalAuthNeeded("Sesión vencida"), "falló al preparar la propuesta: Sesión"),
        (PortalRateLimited("x", wait_seconds=9), "reintenta en 9 s; no se envió"),
        (RuntimeError(SECRET), r"\(?RuntimeError\)?. No se envió nada"),
        (["lista"], "TypeError"),
        ({"amount": 1, "dato": {"x": {1}}}, None),
    ],
)
async def test_prepare_errors_keep_the_card(
    tmp_path, install_portals, answer, text
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals, prepare_answer=answer)
    found = await _found(service)
    if text is None:
        assert (await service.prepare(found.id, 1)).status == "preview_ready"
        return
    with pytest.raises(ServiceError, match=text) as caught:
        await service.prepare(found.id, 1)
    assert SECRET not in str(caught.value)
    stored = env.db.get_lead(found.id)
    assert stored.status == "carded"
    assert not stored.preview
    assert sender.sent == []


async def test_closed_job_while_preparing(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, prepare_answer=PortalJobClosed("ya no está")
    )
    found = await _found(service)
    assert (await service.prepare(found.id, 1)).status == "discarded"
    assert sender.sent == []


async def test_portal_that_cannot_start_or_read_its_preview(
    tmp_path, install_portals
) -> None:
    class NoKey(AcmeSender):
        def key_parts(self, lead, preview):
            raise KeyError(SECRET)

    class NoStart(AcmeSender):
        def __init__(self, ctx):
            raise RuntimeError(SECRET)

    env, service, _ = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    for portal, text in ((NoKey, "KeyError"), (NoStart, "RuntimeError")):
        service.portals = PortalRegistry([portal])
        with pytest.raises(ServiceError, match=text) as caught:
            await service.confirm(lead.id, 1)
        assert SECRET not in str(caught.value)
        assert env.db.get_lead(lead.id).status == "preview_ready"


async def test_texts_in_english(tmp_path, install_portals) -> None:
    env, service, _ = _sender_env(tmp_path, install_portals)
    env.settings.ui_language = "en"
    lead = await _previewed(service)
    assert "Proposal for Acme Jobs: Backend job" in env.notifier.messages[-1]
    assert "Acme line" in env.notifier.messages[-1]
    await service.confirm(lead.id, 1)
    assert env.notifier.messages[-1] == "Proposal sent to Acme Jobs (id r-1)."


# ----------------------------------------------------------------------
# Nada de otro portal llega al envío de Upwork
# ----------------------------------------------------------------------
@pytest.mark.parametrize("loaded", [True, False])
@pytest.mark.parametrize("email", [None, "jobs@acme.example"])
async def test_only_upwork_leads_reach_upwork(
    tmp_path, install_portals, loaded, email
) -> None:
    env = _acme_env(tmp_path, install_portals, mode="live")
    env.settings.auto_send = True
    env.settings.prepare_priority = True
    env.llm.score_data = score_payload(autonomy=30, fit=25, recurring=5)
    service = _service(env, http=_acme_http([]))
    service.portals = PortalRegistry([AcmePortal] if loaded else [])
    raw = json.loads(await _acme_http([]).get_text("https://acme.example/jobs"))[0]
    if email:
        raw["description"] += f" Apply by email: {email}"
    lead = await service.ingest_job(raw, source="acme")
    assert lead.contact_email == email
    # El envío automático ya pasó por aquí.
    tried = "No hay correo configurado" if email else "sola: la publicación no trae"
    assert any(tried in text for text in env.notifier.messages)
    assert env.mcp.calls == []
    prepared = await service.prepare(lead.id, 1)
    assert prepared.preview.get("email" if email else "manual") is True
    await service.confirm(lead.id, 1)
    assert env.db.get_lead(lead.id).status != "sent"
    assert env.mcp.calls == []


async def test_preview_is_not_used_for_another_way_of_sending(
    tmp_path, install_portals
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    with_submit = service.portals
    stored = env.db.get_lead(lead.id)
    stored.contact_email = "jobs@acme.example"
    env.db.update_lead(stored)
    service.portals = PortalRegistry([AcmePortal])
    with pytest.raises(ServiceError, match="otra forma de envío"):
        await service.confirm(lead.id, 1)

    stored.preview = {"email": True, "to": stored.contact_email}
    env.db.update_lead(stored)
    service.portals = with_submit
    with pytest.raises(ServiceError, match="otra forma de envío"):
        await service.confirm(lead.id, 1)
    assert sender.sent == []
    assert env.mcp.calls == []


async def test_portal_methods_cannot_change_what_is_sent(
    tmp_path, install_portals
) -> None:
    def preview_lines(cls, preview, language):
        preview["amount"] = 9999
        preview["terms"]["days"] = 1
        return []

    def key_parts(self, lead, preview):
        preview["amount"] = 8888
        preview["terms"]["days"] = 2
        return ()

    env, service, sender = _sender_env(
        tmp_path,
        install_portals,
        prepare_answer={"amount": 120, "terms": {"days": 7}},
        preview_lines=classmethod(preview_lines),
        key_parts=key_parts,
    )
    lead = await _previewed(service)
    assert "Monto: 120 USD" in env.notifier.messages[-1]
    stored = env.db.get_lead(lead.id).preview
    assert (stored["amount"], stored["terms"]) == (120, {"days": 7})

    assert (await service.confirm(lead.id, 1)).status == "sent"
    assert sender.sent == [("a-1", stored)]


BAD_AMOUNTS = [
    Decimal("120"),
    "120",
    float("nan"),
    float("inf"),
    -5,
    0,
    True,
    None,
    10**400,
]


@pytest.mark.parametrize("amount", BAD_AMOUNTS, ids=lambda value: repr(value)[:15])
async def test_amount_that_is_not_a_positive_number_is_refused(
    tmp_path, install_portals, amount
) -> None:
    env, service, _ = _sender_env(
        tmp_path, install_portals, prepare_answer={"amount": amount}
    )
    found = await _found(service)
    with pytest.raises(ServiceError, match="monto inválido. No se envió nada"):
        await service.prepare(found.id, 1)
    assert env.db.get_lead(found.id).status == "carded"


@pytest.mark.parametrize("amount", ["120", float("nan"), -5, True, None], ids=repr)
async def test_stored_amount_is_checked_again_before_claiming(
    tmp_path, install_portals, amount
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    lead.preview["amount"] = amount
    env.db.update_lead(lead)
    with pytest.raises(ServiceError, match="monto .* no se envió nada"):
        await service.confirm(lead.id, 1)
    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.idempotency_key) == ("preview_ready", None)
    assert sender.sent == []


async def test_amount_and_draft_meta_get_their_own_copy(
    tmp_path, install_portals
) -> None:
    def amount(cls, job, hours, pricing, **kwargs):
        pricing.clear()
        job["title"] = "cambiado"
        return 100, "razón", False

    seen = []

    def draft_meta(cls, job, hours):
        seen.append(job["title"])
        job["job_type"] = "hourly"
        return {}

    env, service, _ = _sender_env(
        tmp_path,
        install_portals,
        amount=classmethod(amount),
        draft_meta=classmethod(draft_meta),
    )
    pricing = dict(service.rubric.pricing)
    await _found(service)
    assert service.rubric.pricing == pricing != {}
    assert seen == ["Backend job"]


@pytest.mark.parametrize(
    "extra",
    [{"contact_removed": []}, {"breakdown": {}}, {"job": {"x": "dato-interno"}}],
)
async def test_draft_meta_cannot_replace_core_keys(
    tmp_path, install_portals, caplog, extra
) -> None:
    def draft_meta(cls, job, hours):
        return {"period_days": 9, "acme_ref": "a", **extra}

    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=True, draft_meta=classmethod(draft_meta)
    )
    lead = await _found(service)
    assert lead.status == "carded"
    assert sender.sent == []
    assert (lead.meta["period_days"], lead.meta["acme_ref"]) == (9, "a")
    key, value = next(iter(extra.items()))
    assert lead.meta.get(key) != value
    assert key in caplog.text
    assert "dato-interno" not in caplog.text
    assert any("Acme Jobs dio datos" in text for text in env.notifier.messages)

    with pytest.raises(ServiceError, match="revisa la tarjeta"):
        await service.prepare(lead.id, None, automatic=True)
    await service.prepare(lead.id, 1)
    held = await service.confirm(lead.id, None, automatic=True)
    assert held.status == "preview_ready"
    assert "revisa la vista previa" in env.notifier.messages[-1]
    assert (await service.confirm(lead.id, 1)).status == "sent"


LIMITED = replace(
    AcmeSender.info, submit=SubmitInfo(prepare_seconds=700, confirm_seconds=900)
)


async def _hang(self, lead, preview):
    self.sent.append(lead.job_id)
    await asyncio.Event().wait()


async def test_prepare_over_its_limit_is_a_normal_failure(
    tmp_path, install_portals, portal_limit
) -> None:
    async def hang(self, lead, preview):
        self.sent.append(lead.job_id)
        await portal_limit.hang()

    env, service, sender = _sender_env(
        tmp_path, install_portals, info=LIMITED, prepare=hang
    )
    found = await _found(service)
    with pytest.raises(ServiceError, match="TimeoutError. No se envió nada"):
        await asyncio.wait_for(service.prepare(found.id, 1), 60)
    assert portal_limit.hung == 700
    assert env.db.get_lead(found.id).status == "carded"
    assert not service._prepare_lock.locked()


async def test_confirm_over_its_limit_is_never_retried(
    tmp_path, install_portals, portal_limit
) -> None:
    async def confirm(self, lead, preview):
        try:
            self.sent.append(lead.job_id)
            await portal_limit.hang()
        except asyncio.CancelledError:
            # Cortado a la mitad, el portal no puede asegurar que no salió.
            raise PortalRejected("cortado") from None

    env, service, sender = _sender_env(
        tmp_path, install_portals, info=LIMITED, confirm=confirm
    )
    lead = await _previewed(service)
    result = await asyncio.wait_for(service.confirm(lead.id, 1), 60)
    assert portal_limit.hung == 900
    assert result.status == "send_unknown"
    assert "No reintento" in env.notifier.messages[-1]
    await service.confirm(lead.id, 1)
    assert sender.sent == ["a-1"]


def test_default_time_limits() -> None:
    assert (SubmitInfo().prepare_seconds, SubmitInfo().confirm_seconds) == (60, 120)


async def test_secrets_never_reach_the_preview_or_the_receipt(
    tmp_path, install_portals
) -> None:
    def preview_lines(cls, preview, language):
        return [f"usa {SECRET}"]

    env, service, _ = _sender_env(
        tmp_path,
        install_portals,
        prepare_answer={"description": f"Hola {SECRET}.", "deep": [{SECRET: SECRET}]},
        preview_lines=classmethod(preview_lines),
        answer={"id": f"r-{SECRET}", "headers": {"auth": [f"Bearer {SECRET}"]}},
    )
    lead = await _previewed(service)
    assert "Hola [oculto]." in env.notifier.messages[-1]
    assert "usa [oculto]" in env.notifier.messages[-1]
    assert (await service.confirm(lead.id, 1)).status == "sent"
    stored = env.db.get_lead(lead.id)
    assert stored.meta["receipt"] == {
        "id": "r-[oculto]",
        "headers": {"auth": ["Bearer [oculto]"]},
    }
    assert SECRET not in repr(stored) + "".join(env.notifier.messages)


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError(SECRET)


LOOP: dict[str, Any] = {}
LOOP["self"] = LOOP


@pytest.mark.parametrize(
    "answer", [{"id": Unprintable()}, LOOP, {"id": "\ud800"}, {"id": 10**5000}]
)
async def test_receipt_that_cannot_be_stored_still_counts_as_sent(
    tmp_path, install_portals, answer
) -> None:
    env, service, _ = _sender_env(tmp_path, install_portals, answer=answer)
    lead = await _previewed(service)
    assert (await service.confirm(lead.id, 1)).status == "sent"
    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.meta["receipt"]) == ("sent", {})
    assert env.notifier.messages[-1] == "Propuesta enviada a Acme Jobs (id ?)."


def _exits(*args, **kwargs):
    raise SystemExit(f"salir con {SECRET}")


async def _exits_async(*args, **kwargs):
    raise SystemExit(f"salir con {SECRET}")


@pytest.mark.parametrize(
    ("method", "value"),
    [
        ("__init__", _exits),
        ("fetch", _exits_async),
        ("prefilter", _exits),
        ("amount", classmethod(_exits)),
        ("draft_meta", classmethod(_exits)),
    ],
)
async def test_exit_while_searching_is_a_failure_of_that_portal(
    tmp_path, install_portals, caplog, method, value
) -> None:
    env, service, _ = _sender_env(tmp_path, install_portals, **{method: value})
    _, stats = await service.run_enabled_sources()
    assert [item.label for item in stats] == ["Acme Jobs"]
    if method in {"__init__", "fetch", "prefilter"}:
        assert stats[0].errors == 1
    assert SECRET not in caplog.text + "".join(env.notifier.messages)


@pytest.mark.parametrize(
    ("method", "value"),
    [
        ("prepare", _exits_async),
        ("preview_lines", classmethod(_exits)),
    ],
)
async def test_exit_while_preparing_is_a_failure(
    tmp_path, install_portals, method, value
) -> None:
    env, service, _ = _sender_env(tmp_path, install_portals, **{method: value})
    found = await _found(service)
    with pytest.raises(ServiceError, match="PortalExit. No se envió nada"):
        await service.prepare(found.id, 1)
    assert env.db.get_lead(found.id).status == "carded"


async def test_exit_while_sending(tmp_path, install_portals) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals, key_parts=_exits)
    lead = await _previewed(service)
    with pytest.raises(ServiceError, match="PortalExit.*no se envió nada"):
        await service.confirm(lead.id, 1)
    assert env.db.get_lead(lead.id).status == "preview_ready"

    del sender.key_parts
    sender.confirm = _exits_async
    assert (await service.confirm(lead.id, 1)).status == "send_unknown"
    stored = env.db.get_lead(lead.id)
    assert SECRET not in stored.last_error + "".join(env.notifier.messages)


@pytest.mark.parametrize("stop", [KeyboardInterrupt, asyncio.CancelledError])
async def test_interrupt_and_cancel_still_get_through(
    tmp_path, install_portals, stop
) -> None:
    _, service, _ = _sender_env(tmp_path, install_portals, prepare_answer=stop())
    found = await _found(service)
    with pytest.raises(stop):
        await service.prepare(found.id, 1)


def test_exit_in_validate_config_is_a_config_problem() -> None:
    portal = type("Exits", (AcmePortal,), {"validate_config": classmethod(_exits)})
    assert config_problems(portal, {}) == ["validate_config() falló (SystemExit)"]


def _refuses(exc: BaseException, seen: list | None = None):
    async def before_confirm(self, lead, preview):
        if seen is not None:
            seen.append(dict(preview))
        raise exc

    return before_confirm


async def test_known_error_before_the_claim_fails_without_using_a_cap(
    tmp_path, install_portals
) -> None:
    env, service, sender = _sender_env(
        tmp_path,
        install_portals,
        config={"send_per_day": 1},
        before_confirm=_refuses(PortalRejected("sin cuenta")),
    )
    lead = await _previewed(service)
    assert (await service.confirm(lead.id, 1)).status == "failed"
    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.idempotency_key) == ("failed", None)
    assert "Acme Jobs rechazó la propuesta: sin cuenta" in env.notifier.messages[-1]
    assert sender.sent == []
    service._check_portal_caps(sender.info)


@pytest.mark.parametrize(
    ("exc", "shown"),
    [
        (httpx.ReadTimeout(SECRET), "ReadTimeout"),
        (PortalResultUnknown("sin respuesta"), "sin respuesta"),
        (PortalError("otra cosa"), "otra cosa"),
        (SystemExit(SECRET), "PortalExit"),
    ],
)
async def test_other_error_before_the_claim_keeps_the_preview(
    tmp_path, install_portals, exc, shown
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, before_confirm=_refuses(exc)
    )
    lead = await _previewed(service)
    with pytest.raises(ServiceError, match=f"{shown}. No se envió nada"):
        await service.confirm(lead.id, 1)
    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.idempotency_key) == ("preview_ready", None)

    del sender.before_confirm
    assert (await service.confirm(lead.id, 1)).status == "sent"


async def test_time_limit_before_the_claim(
    tmp_path, install_portals, portal_limit
) -> None:
    async def hang(self, lead, preview):
        self.sent.append(lead.job_id)
        await portal_limit.hang()

    env, service, sender = _sender_env(
        tmp_path, install_portals, info=LIMITED, before_confirm=hang
    )
    lead = await _previewed(service)
    with pytest.raises(ServiceError, match="TimeoutError. No se envió nada"):
        await asyncio.wait_for(service.confirm(lead.id, 1), 60)
    assert portal_limit.hung == 700
    assert env.db.get_lead(lead.id).status == "preview_ready"


@pytest.mark.parametrize("auto", [False, True])
async def test_cancel_before_the_claim_tells_nothing_was_sent(
    tmp_path, install_portals, auto
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=auto, before_confirm=_hang
    )
    if auto:
        task = asyncio.create_task(_found(service))
    else:
        lead = await _previewed(service)
        task = asyncio.create_task(service.confirm(lead.id, 1))
    async with asyncio.timeout(60):
        while not sender.sent:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (stored,) = env.db.list_leads(status="preview_ready")
    assert stored.idempotency_key is None
    assert any("No se envió nada" in text for text in env.notifier.messages)


@pytest.mark.parametrize("answer", [PortalRejected("cortado"), {"id": "r-1"}])
@pytest.mark.parametrize("step", ["prepare", "before_confirm", "confirm"])
async def test_portal_cannot_swallow_a_cancellation(
    tmp_path, install_portals, step, answer
) -> None:
    async def swallow(self, lead, preview):
        try:
            await _hang(self, lead, preview)
        except asyncio.CancelledError:
            if isinstance(answer, Exception):
                raise answer from None
            return answer

    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    if step == "prepare":
        env.db.connection.execute("UPDATE leads SET status='carded'")
    setattr(sender, step, swallow)
    call = service.prepare if step == "prepare" else service.confirm
    task = asyncio.create_task(call(lead.id, 1))
    async with asyncio.timeout(60):
        while not sender.sent:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sender.sent == ["a-1"]
    stored = env.db.get_lead(lead.id)
    expected = {
        "prepare": ("carded", None),
        "before_confirm": ("preview_ready", None),
        "confirm": ("sending", None),
    }
    assert (stored.status, stored.last_error) == expected[step]


async def test_automatic_send_stopped_before_the_claim_shows_the_preview(
    tmp_path, install_portals
) -> None:
    env, service, _ = _sender_env(
        tmp_path,
        install_portals,
        auto=True,
        before_confirm=_refuses(PortalError("otra cosa")),
    )
    lead = await _found(service)
    assert lead.status == "preview_ready"
    text, buttons = env.notifier.messages[-2], env.notifier.buttons[-2]
    assert "Propuesta para Acme Jobs" in text
    assert buttons[0][0] == ("Confirmar", f"confirm:{lead.id}")
    assert "sola: Acme Jobs falló antes de enviar" in env.notifier.messages[-1]


@pytest.mark.parametrize("change", ["edit", "prepare_again", "pause", "discard"])
async def test_changes_during_the_check_stop_the_send(
    tmp_path, install_portals, change
) -> None:
    async def before_confirm(self, lead, preview):
        if change == "pause":
            env.db.set_kv("paused", "1")
            return
        if change == "discard":
            await service.discard(lead.id)
            return
        await service.apply_edit(lead.id, "Una carta nueva, escrita por el dueño.")
        if change == "prepare_again":
            await service.prepare(lead.id, 1)

    env, service, sender = _sender_env(
        tmp_path, install_portals, before_confirm=before_confirm
    )
    lead = await _previewed(service)
    with pytest.raises((ServiceError, LimitRefused)):
        await service.confirm(lead.id, 1)
    stored = env.db.get_lead(lead.id)
    assert sender.sent == []
    assert stored.idempotency_key is None
    if change in {"edit", "prepare_again"}:
        assert "carta nueva" in stored.cover_letter
    expected = {"edit": "carded", "discard": "discarded"}.get(change, "preview_ready")
    assert stored.status == expected


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize(
    ("change", "text"), [("switch", "están apagadas"), ("mode", "DRY RUN: no enviado")]
)
async def test_send_turned_off_during_the_check(
    tmp_path, install_portals, change, text, auto
) -> None:
    async def before_confirm(self, lead, preview):
        if change == "switch":
            service.sources["acme"]["send_enabled"] = False
        else:
            env.settings.mode = "dry_run"

    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=auto, before_confirm=before_confirm
    )
    if auto:
        lead = await _found(service)
        assert text in env.notifier.messages[-1]
        assert env.notifier.buttons[-2][0][0] == ("Confirmar", f"confirm:{lead.id}")
    else:
        lead = await _previewed(service)
        with pytest.raises(ServiceError, match=text):
            await service.confirm(lead.id, 1)
    assert sender.sent == []
    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.idempotency_key) == ("preview_ready", None)


@pytest.mark.parametrize(
    ("status", "text"),
    [
        ("sending", "Ya se envió."),
        ("sent", "Ya se envió."),
        (
            "send_unknown",
            "No sé si ese envío salió. No reintento. Míralo en Acme Jobs y dímelo: "
            "`/resultado 1 enviado` o `/resultado 1 no_enviado`.",
        ),
    ],
)
@pytest.mark.parametrize("failure", ["rejected", "other", "cancelled"])
async def test_failed_check_does_not_deny_the_other_send(
    tmp_path, install_portals, failure, status, text
) -> None:
    """Dos confirmaciones a la vez: una falla al consultar y la otra envía."""
    checking, release, sending = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def before_confirm(self, lead, preview):
        if checking.is_set():
            return
        checking.set()
        await release.wait()
        raise PortalRejected("x") if failure == "rejected" else PortalError("x")

    async def confirm(self, lead, preview):
        self.sent.append(lead.job_id)
        sending.set()
        if status == "sending":
            await asyncio.Event().wait()
        if status == "send_unknown":
            raise PortalResultUnknown("sin respuesta")
        return {"id": "r-1"}

    env, service, sender = _sender_env(
        tmp_path, install_portals, before_confirm=before_confirm, confirm=confirm
    )
    lead = await _previewed(service)
    async with asyncio.timeout(60):
        first = asyncio.create_task(service.confirm(lead.id, 1))
        await checking.wait()
        second = asyncio.create_task(service.confirm(lead.id, 1))
        await sending.wait()
        if status != "sending":
            await second
        if failure == "cancelled":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            release.set()
            assert (await first).status == status
    assert env.notifier.messages[-1] == text
    assert not any("No se envió nada" in item for item in env.notifier.messages)
    assert env.db.get_lead(lead.id).status == status
    assert sender.sent == ["a-1"]
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)


async def test_known_error_does_not_undo_an_edit(tmp_path, install_portals) -> None:
    async def before_confirm(self, lead, preview):
        await service.apply_edit(lead.id, "Una carta nueva, escrita por el dueño.")
        raise PortalRejected("sin cuenta")

    env, service, _ = _sender_env(
        tmp_path, install_portals, before_confirm=before_confirm
    )
    lead = await _previewed(service)
    with pytest.raises(ServiceError, match="sin cuenta. No se envió nada"):
        await service.confirm(lead.id, 1)
    stored = env.db.get_lead(lead.id)
    assert stored.status == "carded"
    assert "carta nueva" in stored.cover_letter


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("change", ["letter", "amount", "discard"])
async def test_changes_while_preparing_are_kept(
    tmp_path, install_portals, change, closed
) -> None:
    async def prepare(self, lead, draft):
        if change == "letter":
            await service.apply_edit(lead.id, "Una carta nueva, escrita por el dueño.")
        elif change == "amount":
            await service.apply_edit(lead.id, "monto 777")
        else:
            await service.discard(lead.id)
        if closed:
            raise PortalJobClosed("ya no está")
        return {"text": draft}

    env, service, sender = _sender_env(tmp_path, install_portals, prepare=prepare)
    found = await _found(service)
    if closed:
        assert (await service.prepare(found.id, 1)).status == "discarded"
    else:
        with pytest.raises(ServiceError, match="cambió mientras lo preparaba"):
            await service.prepare(found.id, 1)
    stored = env.db.get_lead(found.id)
    gone = closed or change == "discard"
    assert stored.status == ("discarded" if gone else "carded")
    assert not stored.preview
    if change == "letter":
        assert "carta nueva" in stored.cover_letter
    if change == "amount":
        assert stored.charged_amount == 777
    # El descarte es del dueño: el portal no le cambia el motivo.
    assert (stored.discard_reason is None) == (change == "discard" or not closed)
    assert sender.sent == []


async def test_other_data_saved_while_preparing_is_kept(
    tmp_path, install_portals
) -> None:
    async def prepare(self, lead, draft):
        current = env.db.get_lead(lead.id)
        current.meta["nota"] = "de otra tarea"
        env.db.update_lead(current)
        return {"text": draft}

    env, service, _ = _sender_env(tmp_path, install_portals, prepare=prepare)
    lead = await _previewed(service)
    assert env.db.get_lead(lead.id).meta["nota"] == "de otra tarea"


async def test_automatic_send_does_not_show_a_replaced_preview(
    tmp_path, install_portals
) -> None:
    async def before_confirm(self, lead, preview):
        await service.apply_edit(lead.id, "monto 777")
        current = env.db.get_lead(lead.id)
        current.preview = {"acme": True, "amount": 777}
        env.db.set_status(current, "preview_ready")

    env, service, _ = _sender_env(
        tmp_path, install_portals, auto=True, before_confirm=before_confirm
    )
    await _found(service)
    assert not any("Propuesta para Acme" in text for text in env.notifier.messages)


class _Unprintable(PortalRejected):
    def __str__(self):
        raise RuntimeError("sin texto")


class _ExitsOnText(PortalError):
    def __str__(self):
        raise SystemExit(SECRET)


class _BareLimit(PortalRateLimited):
    def __init__(self):
        RuntimeError.__init__(self, "espera")


class _BareRejection(PortalRejected):
    def __init__(self):
        RuntimeError.__init__(self, "no")


@pytest.mark.parametrize(
    ("exc", "status", "shown"),
    [
        (_Unprintable("x"), "failed", "rechazó la propuesta: _Unprintable. No re"),
        (_ExitsOnText("x"), "send_unknown", "No sé si Acme Jobs alcanzó"),
        (PortalRejected("no \ud800"), "failed", "rechazó la propuesta: no ?. No re"),
        (PortalRejected("no", notice=5), "failed", "rechazó la propuesta: no. No re"),
        (PortalRejected("no", notice=["x"]), "failed", "rechazó la propuesta: no. No"),
        (_BareRejection(), "failed", "rechazó la propuesta: no. No reintento."),
        (PortalRateLimited("x", wait_seconds=30), "failed", "reintenta en 30 s; no"),
        (PortalRateLimited("x", wait_seconds="ya"), "failed", "Jobs; no se envió."),
        (PortalRateLimited("x", wait_seconds=None), "failed", "Jobs; no se envió."),
        (PortalRateLimited("x", wait_seconds=float("nan")), "failed", "Jobs; no se en"),
        (_BareLimit(), "failed", "límite de Acme Jobs; no se envió."),
    ],
)
async def test_no_error_value_breaks_the_bookkeeping(
    tmp_path, install_portals, exc, status, shown
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals, answer=exc)
    lead = await _previewed(service)
    assert (await service.confirm(lead.id, 1)).status == status
    assert env.db.get_lead(lead.id).status == status
    assert shown in env.notifier.messages[-1]

    # Los mismos errores al preparar son un fallo normal.
    env.db.connection.execute("UPDATE leads SET status='carded'")
    sender.prepare = _refuses(exc)
    with pytest.raises(ServiceError):
        await service.prepare(lead.id, 1)


@pytest.mark.parametrize("step", ["prepare", "before_confirm", "confirm"])
@pytest.mark.parametrize(
    "text",
    [
        " ".join(f"https://cdn{i}.x.example/a" for i in range(300)),
        "".join(f'<a href="https://cdn{i}.x.example/a">b</a>' for i in range(500)),
    ],
)
async def test_long_error_text_does_not_stop_the_bot(
    tmp_path, install_portals, step, text
) -> None:
    exc = PortalRejected(text) if step == "confirm" else PortalError(text)
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    if step == "prepare":
        env.db.connection.execute("UPDATE leads SET status='carded'")
    setattr(sender, step, _refuses(exc))
    started = time.thread_time()
    if step == "confirm":
        shown = (await service.confirm(lead.id, 1)).last_error
    else:
        call = service.prepare if step == "prepare" else service.confirm
        with pytest.raises(ServiceError) as caught:
            await call(lead.id, 1)
        shown = str(caught.value)
    assert time.thread_time() - started < 1
    assert "[oculto]" in shown
    assert "…" in shown
    assert "x.example" not in shown
    assert len(shown) < 1000


@pytest.mark.parametrize(
    "data",
    [
        SECRET,
        "ana.perez@cliente.test",
        "+56 9 1234 5678",
        "(02) 2345 6789",
        "https://www.cliente.com/hola",
        "wa.me/56912345678",
        "@cliente_oculto",
    ],
)
def test_cut_error_text_never_shows_part_of_a_hidden_value(data) -> None:
    portal = SimpleNamespace(
        ctx=SimpleNamespace(secrets={"ACME_TOKEN": SECRET}), info=AcmeSender.info
    )
    for start in range(460, 510):
        filler = ("palabra " * 80)[: start - 1] + " "
        for tail in ("", " y más texto" * 50):
            shown = RoninService._portal_error_text(portal, filler + data + tail)
            rest = shown.removeprefix(filler.rstrip()[:440])
            rest = rest.replace("[oculto]", "").replace("palabra", "")
            assert not re.search(r"\d|secreto|ana|http|www|wa\.|@", rest), shown


async def test_final_state_is_stored_before_reading_the_error(
    tmp_path, install_portals
) -> None:
    env, service, _ = _sender_env(
        tmp_path, install_portals, answer=PortalRejected("sin cuenta")
    )
    lead = await _previewed(service)
    seen = []

    def error_text(portal, error):
        stored = env.db.get_lead(lead.id)
        seen.append((stored.status, stored.last_error))
        return RoninService._portal_error_text(portal, error)

    service._portal_error_text = error_text
    await service.confirm(lead.id, 1)
    assert seen == [("failed", "error al enviar propuesta: PortalRejected")]
    stored = env.db.get_lead(lead.id)
    assert stored.last_error == "error al enviar propuesta: sin cuenta"


def _gives(value: Any):
    def method(cls, *args, **kwargs):
        if isinstance(value, BaseException):
            raise value
        return value

    return classmethod(method)


@pytest.mark.parametrize(
    ("method", "value"),
    [
        ("amount", ValueError(SECRET)),
        ("amount", SystemExit(SECRET)),
        ("amount", None),
        ("amount", (None, "razón", False)),
        ("amount", ("500", "razón", False)),
        ("amount", (True, "razón", False)),
        ("amount", (float("nan"), "razón", False)),
        ("amount", (10**400, "razón", False)),
        ("amount", (10**20, "razón", False)),
        ("amount", (-5, "razón", False)),
        ("amount", (500, {"x"}, False)),
        ("amount", (500, "\ud800", False)),
        ("draft_meta", ValueError(SECRET)),
        ("draft_meta", SystemExit(SECRET)),
        ("draft_meta", None),
        ("draft_meta", ["x"]),
        ("draft_meta", {"x": {1, 2}}),
        ("draft_meta", {"x": "\ud800"}),
        ("draft_meta", {("a", "b"): 1}),
    ],
)
async def test_unusable_draft_data_shows_the_card_and_holds_it(
    tmp_path, install_portals, caplog, method, value
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=True, **{method: _gives(value)}
    )
    lead = await _found(service)
    assert env.db.get_lead(lead.id).status == "carded"
    assert (lead.charged_amount is None) == (method == "amount")
    assert "Acme Jobs dio datos que no pude usar" in env.notifier.messages[-1]
    assert SECRET not in caplog.text + "".join(env.notifier.messages)
    assert sender.sent == []

    # El dueño pone el monto y la envía con el botón.
    await service.apply_edit(lead.id, "monto 450")
    await service.prepare(lead.id, 1)
    assert (await service.confirm(lead.id, 1)).status == "sent"
    assert sender.sent[0][1]["amount"] == 450


@pytest.mark.parametrize("key", ["send_per_day", "send_per_month"])
@pytest.mark.parametrize("cap", ["", None, "dos", [2], float("nan"), float("inf")])
async def test_bad_cap_refuses_with_a_clear_message(
    tmp_path, install_portals, key, cap
) -> None:
    env, service, sender = _sender_env(tmp_path, install_portals)
    lead = await _previewed(service)
    service.sources["acme"][key] = cap
    with pytest.raises(LimitRefused, match=f"{key} de acme .*número entero"):
        await service.confirm(lead.id, 1)
    assert env.db.get_lead(lead.id).status == "preview_ready"
    assert sender.sent == []

    service.sources["acme"][key] = "2"
    assert (await service.confirm(lead.id, 1)).status == "sent"


@pytest.mark.parametrize("auto", [False, True])
async def test_owner_sees_the_exact_amount_that_is_sent(
    tmp_path, install_portals, auto
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, auto=auto, prepare_answer={"amount": 1234567.5}
    )
    lead = await _found(service)
    if not auto:
        lead = await service.prepare(lead.id, 1)
        assert "Monto: 1234567.5 USD" in env.notifier.messages[-1]
        lead = await service.confirm(lead.id, 1)
    assert lead.status == "sent"
    assert sender.sent[0][1]["amount"] == 1234567.5
    shown = "\n".join(env.notifier.messages)
    assert "Monto: 1234567.5 USD" in shown
    assert "e+06" not in shown


@pytest.mark.parametrize(
    ("typed", "shown"),
    [("1234567.5", "1234567.50"), ("45.125", "45.125"), ("1500", "1500")],
)
async def test_edited_amount_is_shown_exactly(
    tmp_path, install_portals, typed, shown
) -> None:
    env, service, _ = _sender_env(tmp_path, install_portals)
    lead = await service.apply_edit((await _found(service)).id, f"monto {typed}")
    assert f"Monto actualizado a {shown}." in env.notifier.messages[-1]
    card = service.render_card(lead)
    assert f"Monto propuesto: {float(shown):.15g} USD" in card


async def test_a_portal_error_is_never_taken_for_a_failed_email(
    tmp_path, install_portals
) -> None:
    env, service, sender = _sender_env(
        tmp_path, install_portals, answer=PortalAuthNeeded("email: sin verificar")
    )
    lead = await _previewed(service)
    lead.contact_email = "jobs@acme.example"
    env.db.update_lead(lead)
    assert (await service.confirm(lead.id, 1)).status == "failed"
    assert "email: sin verificar; revisa" in env.notifier.messages[-1]

    reader = PortalInfo(
        name="acme", label="Acme Jobs", capabilities=frozenset({Capability.SEARCH})
    )
    sender.info = reader
    assert service.portals.submitter("acme") is None
    assert service.portals.get("acme") is not None
    with pytest.raises(ServiceError, match="estado failed"):
        await service.prepare(lead.id, 1)
    assert env.db.get_lead(lead.id).status == "failed"
