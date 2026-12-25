"""`ronin run` y `ronin demo` cuando Telegram falla: sin el token en ninguna parte."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
import yaml
from telegram.error import InvalidToken, NetworkError
from telegram.ext import Application
from telegram.request import HTTPXRequest

from ronin import cli, demo, telegram_bot
from ronin.cli import main
from ronin.config import Settings
from ronin.logging_setup import configure_logging, reset_logging
from ronin.redact import MASK
from ronin.service import ServiceError
from tests.conftest import make_settings

BOT_TOKEN = "123456789:" + "A" * 35
# Un token mal copiado también es un secreto, aunque no tenga la forma.
ODD_TOKEN = "123456789-mal-copiado"


@pytest.fixture
def home(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "ronin.yaml").write_text("mode: dry_run\n", encoding="utf-8")
    (config / "telegram.env").write_text(
        f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_CHAT_ID=4242\n", encoding="utf-8"
    )
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RONIN_CLAUDE_BINARY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "build_service", lambda settings: object())
    # run_polling cierra el loop del hilo: cada prueba trae el suyo.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield config
    asyncio.set_event_loop(None)
    loop.close()
    reset_logging()


def _bot(settings, service):
    return Application.builder().token(settings.telegram_bot_token).build()


def _everything(home, capsys) -> str:
    captured = capsys.readouterr()
    log = home.parent / "data" / "logs" / "ronin.log"
    return captured.out + captured.err + log.read_text(encoding="utf-8")


@pytest.mark.parametrize("language", ["es", "en"])
def test_a_revoked_token_ends_in_one_line(home, monkeypatch, capsys, language):
    async def unauthorized(self, *args, **kwargs):
        return 401, b'{"ok": false, "description": "Unauthorized"}'

    (home / "ronin.yaml").write_text(f"ui_language: {language}\n", encoding="utf-8")
    monkeypatch.setattr(HTTPXRequest, "do_request", unauthorized)
    monkeypatch.setattr(telegram_bot, "build_application", _bot)
    assert main(["run"]) == 1
    text = _everything(home, capsys)
    assert "TELEGRAM_BOT_TOKEN" in text
    assert len(text.splitlines()) == 1
    assert BOT_TOKEN not in text


def test_no_network_ends_in_one_line(home, monkeypatch, capsys):
    async def offline(self, *args, **kwargs):
        raise NetworkError(f"falló bot{BOT_TOKEN}")

    monkeypatch.setattr(HTTPXRequest, "do_request", offline)
    monkeypatch.setattr(telegram_bot, "build_application", _bot)
    assert main(["run"]) == 1
    text = _everything(home, capsys)
    assert "no se pudo conectar con Telegram (NetworkError)" in text
    assert len(text.splitlines()) == 1


class _Service:
    """Lo que build_application pide al servicio para arrancar."""

    notifier = None
    portals = SimpleNamespace(search_names=list)

    async def tell_switch_problems(self) -> None:
        return None

    async def recover_sending(self) -> None:
        return None


ME = b'{"ok": true, "result": {"id": 1, "is_bot": true, "first_name": "x"}}'
GOOD = {
    "getMe": ME,
    "getUpdates": b'{"ok": true, "result": []}',
    "sendMessage": b'{"ok": true, "result": {"message_id": 1, "date": 1, '
    b'"chat": {"id": 4242, "type": "private"}}}',
}
CONFLICT = (409, b'{"ok": false, "description": "Conflict: other getUpdates request"}')
SERVER = (500, b'{"ok": false, "description": "Internal Server Error"}')
HTML = (502, b"<html>Bad Gateway</html>")


def _telegram(monkeypatch, failing: str, answer: tuple[int, bytes], good: int = 0):
    """Telegram responde bien, salvo `failing`, que falla tras `good` respuestas."""
    calls: list[str] = []

    async def answers(self, url, *args, **kwargs):
        method = url.rsplit("/", 1)[1]
        calls.append(method)
        if method == failing and calls.count(method) > good:
            return answer
        return 200, GOOD.get(method, b'{"ok": true, "result": true}')

    monkeypatch.setattr(HTTPXRequest, "do_request", answers)
    monkeypatch.setattr(cli, "build_service", lambda settings: _Service())
    return calls


@pytest.mark.parametrize("failing", ["getMe", "deleteWebhook", "getUpdates"])
@pytest.mark.parametrize(
    ("answer", "language", "expected"),
    [
        (CONFLICT, "es", "otra copia de Ronin"),
        (CONFLICT, "en", "another copy of Ronin"),
        (SERVER, "es", "error de su servidor"),
        (HTML, "en", "server error"),
    ],
)
def test_a_telegram_error_at_startup_ends_in_one_line(
    home, monkeypatch, capsys, failing, answer, language, expected
):
    (home / "ronin.yaml").write_text(f"ui_language: {language}\n", encoding="utf-8")
    _telegram(monkeypatch, failing, answer)
    assert main(["run"]) == 1
    text = _everything(home, capsys)
    # El programador de tareas cuenta lo suyo; lo que importa es el error.
    lines = [line for line in text.splitlines() if " INFO apscheduler." not in line]
    assert len(lines) == 1
    assert expected in lines[0]
    assert BOT_TOKEN not in text


@pytest.mark.parametrize(
    ("answer", "expected"),
    [(CONFLICT, "error no manejado en el bot"), (SERVER, "corte de red en el polling")],
)
def test_an_error_while_polling_does_not_stop_the_bot(
    home, monkeypatch, capsys, answer, expected
):
    calls = _telegram(monkeypatch, "getUpdates", answer, good=1)
    build = telegram_bot.build_application

    def stops_later(settings, service):
        application = build(settings, service)

        async def stop(context) -> None:
            if calls.count("getUpdates") > 1:
                context.job.schedule_removal()
                application.stop_running()

        application.job_queue.run_repeating(stop, interval=0.05, first=0.05)
        return application

    monkeypatch.setattr(telegram_bot, "build_application", stops_later)
    assert main(["run"]) == 0
    assert expected in _everything(home, capsys)


def test_an_unexpected_error_is_logged_without_the_token(home, monkeypatch, capsys):
    def broken(settings, service):
        try:
            raise ValueError(f"causa https://api.telegram.org/bot{BOT_TOKEN}/getMe")
        except ValueError as exc:
            raise RuntimeError(f"token {BOT_TOKEN}") from exc

    monkeypatch.setattr(telegram_bot, "run", broken)
    assert main(["run"]) == 1
    text = _everything(home, capsys)
    assert "RuntimeError" in text and "ValueError" in text and MASK in text
    assert BOT_TOKEN not in text


def test_a_config_error_does_not_show_the_token(home, monkeypatch, capsys):
    (home / "ronin.yaml").write_text(
        yaml.safe_dump({"llm": {f"bot{BOT_TOKEN}": 1}}), encoding="utf-8"
    )
    assert main(["run"]) == 1
    captured = capsys.readouterr()
    assert MASK in captured.err
    assert BOT_TOKEN not in captured.out + captured.err


def test_logs_mask_the_known_values(tmp_path, capsys):
    configure_logging(tmp_path, "Etc/UTC", secrets={ODD_TOKEN})
    try:
        logging.getLogger("telegram.ext").error("rechazado %s", ODD_TOKEN)
    finally:
        reset_logging()
    text = capsys.readouterr().err + (tmp_path / "logs" / "ronin.log").read_text()
    assert text.count(MASK) == 2
    assert ODD_TOKEN not in text


def test_the_library_keeps_logging_once_it_runs(tmp_path, caplog):
    class Running:
        running = True
        bot_data: dict = {}

        def run_polling(self) -> None:
            logging.getLogger("telegram.ext").error("corte")

    telegram_bot.poll(Running(), make_settings(tmp_path))
    assert "corte" in caplog.text
    assert not logging.getLogger("telegram.ext").filters


def test_the_demo_does_not_show_the_token(tmp_path, monkeypatch):
    class Rejected:
        running = False
        bot_data: dict = {}

        def run_polling(self) -> None:
            raise InvalidToken(f"The token `{BOT_TOKEN}` was rejected")

    settings = Settings(config_dir=tmp_path, data_dir=tmp_path)
    monkeypatch.setattr(demo, "build_demo_settings", lambda config, data: settings)
    monkeypatch.setattr(demo, "create_demo_service", lambda settings: None)
    monkeypatch.setattr(demo, "build_demo_application", lambda *args: Rejected())
    try:
        with pytest.raises(SystemExit) as caught:
            demo.run_demo(tmp_path, tmp_path)
    finally:
        reset_logging()
    assert BOT_TOKEN not in str(caught.value)
    assert caught.value.__suppress_context__
    assert isinstance(caught.value.__context__, ServiceError)
