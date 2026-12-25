"""`/pausa` vale al instante, aunque un envío esté en curso."""

from __future__ import annotations

import asyncio
import smtplib
import threading
from datetime import UTC, datetime

import pytest
from telegram import Update, User
from telegram.ext import ExtBot

from ronin.db import Database
from ronin.portals.base import PortalRejected
from ronin.telegram_bot import build_application
from tests.conftest import build_env, job_raw, score_payload
from tests.test_portals_third_party import _sender_env
from tests.test_service import _arm_send
from tests.test_service_followup_paths import Smtp, _offered, _sent_lead, _with_smtp

OWNER = 123
LIMIT = 20  # Solo para que un fallo no deje colgada la prueba.
IN_PROGRESS = "Lo que ya se estaba enviando no lo puedo detener"


class Chat:
    """Lo que recibe el dueño, con espera por un texto."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self._news = asyncio.Event()

    async def send(self, text: str, buttons=None, url_buttons=None) -> int:
        self.messages.append(text)
        self._news.set()
        return len(self.messages)

    async def until(self, text: str) -> str:
        async with asyncio.timeout(LIMIT):
            while True:
                self._news.clear()
                for message in self.messages:
                    if text in message:
                        return message
                await self._news.wait()


class Gate:
    """Detiene el primer envío hasta que la prueba lo suelta."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.opened = asyncio.Event()
        self.thread_opened = threading.Event()
        self.sends = 0
        self.first_error: Exception | None = None

    def _fail_first(self) -> None:
        if self.sends == 1 and self.first_error is not None:
            raise self.first_error

    async def wait(self) -> None:
        self.sends += 1
        self.started.set()
        await self.opened.wait()
        self._fail_first()

    def wait_in_thread(self) -> None:
        self.sends += 1
        self.loop.call_soon_threadsafe(self.started.set)
        assert self.thread_opened.wait(LIMIT)
        self._fail_first()

    def open(self) -> None:
        self.opened.set()
        self.thread_opened.set()

    async def reached(self) -> None:
        async with asyncio.timeout(LIMIT):
            await self.started.wait()


class Bot:
    """El bot de verdad, con su cola de actualizaciones y sin red."""

    def __init__(self, settings, service) -> None:
        settings.telegram_bot_token = "123456:test-token"
        settings.telegram_chat_id = OWNER
        self.app = build_application(settings, service, scheduling=False)
        self.app.bot._bot_user = User(1, "Ronin", True, username="ronin_bot")
        self.chat = Chat()
        self.app.bot_data["notifier"].send = self.chat.send
        self.count = 0

    async def _put(self, **content) -> None:
        self.count += 1
        data = {"update_id": self.count, **content}
        await self.app.update_queue.put(Update.de_json(data, self.app.bot))

    def _message(self, text: str) -> dict:
        return {
            "message_id": self.count + 1,
            "date": int(datetime.now(UTC).timestamp()),
            "chat": {"id": OWNER, "type": "private"},
            "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
            "text": text,
        }

    async def command(self, name: str) -> None:
        message = self._message(f"/{name}")
        length = len(name.split()[0]) + 1
        message["entities"] = [{"type": "bot_command", "offset": 0, "length": length}]
        await self._put(message=message)

    async def tap(self, data: str) -> None:
        message = self._message("tarjeta")
        query = {"id": "1", "chat_instance": "1", "data": data}
        query |= {"from": message["from"], "message": message}
        await self._put(callback_query=query)


@pytest.fixture
async def start(monkeypatch):
    async def nothing(self, *args, **kwargs):
        return True

    for name in ("initialize", "shutdown", "_do_post"):
        monkeypatch.setattr(ExtBot, name, nothing)
    running: list[tuple[Bot, Gate]] = []

    async def begin(settings, service, gate: Gate) -> Bot:
        bot = Bot(settings, service)
        await bot.app.initialize()
        await bot.app.start()
        running.append((bot, gate))
        return bot

    yield begin
    for bot, gate in running:
        gate.open()
        await bot.app.stop()
        await bot.app.shutdown()


def _world(tmp_path, install_portals, source: str, *, auto: bool = False):
    """Un servicio en `live` cuyo envío por `source` se queda en la puerta."""
    gate = Gate()
    if source == "acme":

        async def confirm(self, lead, preview):
            await gate.wait()
            return {"id": "r-1"}

        env, service, _ = _sender_env(
            tmp_path, install_portals, auto=auto, confirm=confirm
        )
        return env, service, gate
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = auto
    env.llm.score_data = score_payload(autonomy=30, fit=25, recurring=5)
    if source == "upwork":
        _arm_send(env)
        answer = env.mcp.call_json

        async def call_json(tool: str, arguments: dict) -> dict:
            if tool.endswith("confirm_preview"):
                await gate.wait()
            return await answer(tool, arguments)

        env.mcp.call_json = call_json
    else:
        _with_smtp(env)

        class SlowSmtp(Smtp):
            def send_message(self, message) -> None:
                gate.wait_in_thread()

        env.service.smtp_factory = SlowSmtp
    return env, env.service, gate


async def _ingest(service, source: str, number: int):
    text = f"Remote contract. Apply at jobs{number}@acme.test"
    extra = {"description": text} if source == "hn" else {}
    raw = job_raw(id=f"100{number}", title=f"Trabajo {number}", **extra)
    return await service.ingest_job(raw, source=source, apply_filters=False)


async def _taps(env, service, source: str, count: int = 2) -> list[tuple[int, str]]:
    """Envíos listos para confirmar: el lead y el dato de su botón."""
    if source == "followup":
        leads = [
            _sent_lead(env, follow_up=_offered(), job_id=f"c-{number}")
            for number in range(1, count + 1)
        ]
        return [(lead.id, f"followup:{lead.id}") for lead in leads]
    taps = []
    for number in range(1, count + 1):
        lead = await _ingest(service, source, number)
        assert lead.status == "carded"
        lead = await service.prepare(
            lead.id, OWNER, payment_mode="by_project" if source == "upwork" else None
        )
        assert lead.status == "preview_ready"
        taps.append((lead.id, f"confirm:{lead.id}"))
    return taps


def _state(env, lead_id: int, source: str) -> str:
    lead = env.db.get_lead(lead_id)
    return lead.meta["follow_up"]["state"] if source == "followup" else lead.status


@pytest.mark.parametrize("source", ["acme", "upwork", "hn", "followup"])
async def test_pause_answers_during_a_send_and_stops_the_next_one(
    tmp_path, install_portals, start, source
) -> None:
    env, service, gate = _world(tmp_path, install_portals, source)
    (first, tap), (second, next_tap) = await _taps(env, service, source)
    ready = _state(env, second, source)
    bot = await start(env.settings, service, gate)
    await bot.tap(tap)
    await gate.reached()
    await bot.tap(next_tap)

    await bot.command("pausa")
    answer = await bot.chat.until("Envío pausado.")
    await bot.command("estado")
    await bot.command("help")
    status = await bot.chat.until("Pausado:")
    await bot.chat.until("Ronin listo.")

    assert IN_PROGRESS in answer
    assert "Pausado: sí" in status
    assert _state(env, first, source) == "sending"
    # El segundo toque sigue en la fila: nada más que los comandos se adelanta.
    assert not any("No envío" in text for text in bot.chat.messages)

    gate.open()
    assert "el envío está en pausa" in await bot.chat.until("No envío:")
    assert _state(env, first, source) == "sent"
    assert _state(env, second, source) == ready
    assert gate.sends == 1


@pytest.mark.parametrize("source", ["acme", "upwork", "hn"])
async def test_pause_during_an_automatic_send_stops_the_next_one(
    tmp_path, install_portals, start, source
) -> None:
    env, service, gate = _world(tmp_path, install_portals, source, auto=True)
    bot = await start(env.settings, service, gate)

    async def search():
        return [await _ingest(service, source, number) for number in (1, 2)]

    task = asyncio.create_task(search())
    await gate.reached()
    await bot.command("pausa")
    assert IN_PROGRESS in await bot.chat.until("Envío pausado.")
    assert not task.done()

    gate.open()
    first, second = await task
    assert first.status == "sent"
    assert second.status in {"carded", "preview_ready"}
    assert gate.sends == 1
    assert any("en pausa" in text for text in bot.chat.messages)


@pytest.mark.parametrize("source", ["acme", "upwork"])
async def test_pause_while_an_automatic_send_is_prepared(
    tmp_path, install_portals, start, source, monkeypatch
) -> None:
    """La pausa llega después de la primera revisión y antes de la reserva."""
    env, service, gate = _world(tmp_path, install_portals, source, auto=True)
    preparing = Gate()
    bot = await start(env.settings, service, gate)
    if source == "acme":
        portal = service.portals.submitter("acme")
        original = portal.prepare

        async def prepare(self, *args, **kwargs):
            await preparing.wait()
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(portal, "prepare", prepare)
    else:
        create = env.upwork.create_proposal_preview

        async def create_proposal_preview(*args, **kwargs):
            await preparing.wait()
            return await create(*args, **kwargs)

        monkeypatch.setattr(
            env.upwork, "create_proposal_preview", create_proposal_preview
        )

    task = asyncio.create_task(_ingest(service, source, 1))
    await preparing.reached()
    await bot.command("pausa")
    assert await bot.chat.until("Envío pausado.") == "Envío pausado."
    preparing.open()

    assert (await task).status == "preview_ready"
    assert gate.sends == 0


@pytest.mark.parametrize(
    "commands", [["pausa", "reanudar", "pausa"], ["reanudar", "pausa", "reanudar"]]
)
async def test_quick_commands_end_in_the_last_one(
    tmp_path, install_portals, start, commands
) -> None:
    env, service, gate = _world(tmp_path, install_portals, "acme")
    bot = await start(env.settings, service, gate)
    handled = asyncio.Event()
    calls: list[bool] = []
    set_paused = service.set_paused
    send = bot.chat.send

    def recorded(paused: bool) -> None:
        set_paused(paused)
        calls.append(paused)
        if len(calls) == 3:
            handled.set()

    async def slow_send(text, buttons=None, url_buttons=None):
        if not bot.chat.messages:
            await gate.opened.wait()
        return await send(text)

    service.set_paused = recorded
    bot.app.bot_data["notifier"].send = slow_send
    for name in commands:
        await bot.command(name)

    # Los tres valen aunque Telegram no haya aceptado ni la primera respuesta.
    async with asyncio.timeout(LIMIT):
        await handled.wait()
    assert calls == [name == "pausa" for name in commands]
    assert bot.chat.messages == []
    assert env.db.get_kv("paused") == ("1" if commands[-1] == "pausa" else "0")

    gate.open()
    async with asyncio.timeout(LIMIT):
        await bot.app.update_queue.join()
    texts = {"pausa": "Envío pausado.", "reanudar": "Envío reanudado."}
    assert bot.chat.messages == [texts[name] for name in commands]


async def test_pause_survives_a_restart(tmp_path, install_portals, start) -> None:
    env, service, gate = _world(tmp_path, install_portals, "acme")
    bot = await start(env.settings, service, gate)
    await bot.command("pausa")
    await bot.chat.until("Envío pausado.")

    assert Database(env.settings.db_path).get_kv("paused") == "1"


@pytest.mark.parametrize("ending", ["failed", "sent", "send_unknown"])
@pytest.mark.parametrize("source", ["acme", "hn"])
async def test_resuming_during_a_send_gives_no_extra_proposal(
    tmp_path, install_portals, start, source, ending
) -> None:
    env, service, gate = _world(tmp_path, install_portals, source)
    service.rubric.raw.setdefault("limits", {})["stop_loss_proposals"] = 1
    rejected = (
        smtplib.SMTPRecipientsRefused({"jobs1@acme.test": (550, b"no")})
        if source == "hn"
        else PortalRejected("no")
    )
    gate.first_error = {
        "failed": rejected,
        "sent": None,
        "send_unknown": TimeoutError(),
    }[ending]
    (first, tap), *others = await _taps(env, service, source, count=5)
    bot = await start(env.settings, service, gate)

    async def after(step) -> list[str]:
        if source == "acme":
            # En un portal, el stop-loss frena con la pausa que pone el mantenimiento.
            await service.maintenance()
        await step
        async with asyncio.timeout(LIMIT):
            await bot.app.update_queue.join()
        return [_state(env, lead_id, source) for lead_id, _ in others]

    await bot.tap(tap)
    await gate.reached()
    await bot.command("reanudar")
    await bot.chat.until("Envío reanudado.")
    assert _state(env, first, source) == "sending"

    gate.open()
    async with asyncio.timeout(LIMIT):
        await bot.app.update_queue.join()
    assert _state(env, first, source) == ending
    for _, data in others[:2]:
        states = await after(bot.tap(data))
    # Con un límite de 1, solo sale otra si la que estaba en curso no salió.
    expected = "sent" if ending == "failed" else "preview_ready"
    assert states == [expected] + ["preview_ready"] * 3

    if ending == "send_unknown":
        await after(bot.command(f"resultado {first} no_enviado"))
        assert _state(env, first, source) == "failed"
        for _, data in others[2:]:
            states = await after(bot.tap(data))
        # No salió nada: por correo sale una, y no dos. El portal ya está en pausa.
        expected = "preview_ready" if source == "acme" else "sent"
        assert states == ["preview_ready"] * 2 + [expected, "preview_ready"]
