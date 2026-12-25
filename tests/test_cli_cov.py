"""Cobertura de ronin.cli y ronin.__main__: despacho de comandos y entrada."""

from __future__ import annotations

import argparse
import json
import runpy
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

import ronin.cli as cli
from ronin.cli import NullNotifier, main
from ronin.config import Settings
from ronin.crypto import Crypto
from ronin.db import Database
from ronin.models import Lead
from ronin.portals.base import Capability, Portal, PortalError, PortalInfo
from tests.conftest import FakeEntryPoint

REPO = Path(__file__).resolve().parents[1]


def _config(tmp_path, monkeypatch) -> Path:
    config = tmp_path / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "searches.yaml").write_text("searches: []\n", encoding="utf-8")
    shutil.copy(REPO / "config" / "rubric.yaml", config / "rubric.yaml")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    return config


async def test_null_notifier_prints_text_and_returns_none(capsys) -> None:
    assert await NullNotifier().send("hola") is None
    assert capsys.readouterr().out == "hola\n"


def test_check_dispatches_without_loading_settings(monkeypatch) -> None:
    seen: list[str] = []

    def fake_check() -> int:
        seen.append("check")
        return 3

    monkeypatch.setattr(cli, "run_check", fake_check)
    monkeypatch.setattr(
        cli.Settings,
        "load",
        classmethod(lambda cls: (_ for _ in ()).throw(AssertionError("no settings"))),
    )

    assert main(["check"]) == 3
    assert seen == ["check"]


def test_upwork_login_calls_login_with_oauth_path(tmp_path, monkeypatch) -> None:
    _config(tmp_path, monkeypatch)
    seen: list[Path] = []

    async def fake_login(path: Path, language: object = None) -> None:
        seen.append(path)

    monkeypatch.setattr("ronin.portals.upwork.portal.login", fake_login)

    assert main(["upwork-login"]) == 0
    assert seen == [Settings.load().oauth_path]


def test_login_takes_any_portal_with_a_login(tmp_path, monkeypatch, capsys) -> None:
    config = _config(tmp_path, monkeypatch)
    seen: list[Path] = []

    async def fake_login(path: Path, language: object = None) -> None:
        seen.append(path)

    monkeypatch.setattr("ronin.portals.upwork.portal.login", fake_login)
    assert main(["login", "upwork"]) == 0
    assert seen == [Settings.load().oauth_path]

    assert main(["login", "hn"]) == 1
    assert "hn no es un portal con inicio de sesión" in capsys.readouterr().err

    # Un searches.yaml roto no impide renovar la sesión de un portal incluido.
    (config / "searches.yaml").write_text("searches: 5\n", encoding="utf-8")
    assert main(["login", "upwork"]) == 0
    assert len(seen) == 2


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("es", "acme está instalado pero no habilitado; pon primero"),
        ("en", "acme is installed but not enabled; first set"),
    ],
)
def test_login_of_an_installed_portal_says_to_enable_it(
    tmp_path, monkeypatch, capsys, install_portals, language, text
) -> None:
    config = _config(tmp_path, monkeypatch)
    (config / "ronin.yaml").write_text(f"ui_language: {language}\n", encoding="utf-8")
    point = FakeEntryPoint("acme", RuntimeError("roto"))
    install_portals(point)

    assert main(["login", "acme"]) == 1
    error = capsys.readouterr().err
    assert text in error
    assert "sources.acme.enabled: true" in error
    assert point.loads == 0

    # Habilitado pero roto no es lo mismo: no se le pide habilitarlo.
    (config / "searches.yaml").write_text(
        "searches: []\nsources: {acme: {enabled: true}}\n", encoding="utf-8"
    )
    assert main(["login", "acme"]) == 1
    assert text not in capsys.readouterr().err


def test_a_failed_login_says_why(tmp_path, monkeypatch, capsys) -> None:
    _config(tmp_path, monkeypatch)

    async def fake_login(path: Path, language: object = None) -> None:
        raise PortalError("login cancelado")

    monkeypatch.setattr("ronin.portals.upwork.portal.login", fake_login)
    assert main(["login", "upwork"]) == 1
    assert "login cancelado" in capsys.readouterr().err


class _Login(Portal):
    info = PortalInfo(
        name="acme", label="Acme", capabilities=frozenset({Capability.LOGIN})
    )

    async def login(self) -> None:
        self.ctx.store.set("avisado", "0")
        assert self.ctx.store.get("avisado") == "0"
        self.ctx.session_path.write_text("{}", encoding="utf-8")


def test_portals_asks_for_the_session_until_the_login(
    tmp_path, monkeypatch, capsys, install_portals
) -> None:
    config = _config(tmp_path, monkeypatch)
    install_portals(FakeEntryPoint("acme", _Login))
    (config / "searches.yaml").write_text(
        "searches: []\nsources: {acme: {enabled: true}}\n", encoding="utf-8"
    )

    def missing() -> str:
        assert main(["portals"]) == 0
        lines = capsys.readouterr().out.splitlines()
        return lines[lines.index("acme: Acme · habilitado") + 2]

    assert missing() == "  falta: sesión (uv run ronin login acme)"
    assert main(["login", "acme"]) == 0
    assert missing() == "  falta: nada"


def test_a_bad_portal_block_only_warns_at_run_time(
    tmp_path, monkeypatch, caplog
) -> None:
    config = _config(tmp_path, monkeypatch)
    (config / "searches.yaml").write_text(
        "searches: []\n"
        "sources:\n"
        "  nope: {enabled: true}\n"
        "  jobicy: 1\n"
        "  freelancer: {enabled: true, min_hourly_usd: x-privado}\n",
        encoding="utf-8",
    )
    assert main(["init-key"]) == 0
    service = cli.build_service(Settings.load(), NullNotifier())
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("no hay un portal llamado nope" in item for item in warned)
    assert any("sources.jobicy debe ser un objeto" in item for item in warned)
    assert any("min_hourly_usd debe ser un número" in item for item in warned)
    assert "x-privado" not in caplog.text
    assert service.searches == []


def test_borradores_without_rows_reports_empty(tmp_path, monkeypatch, capsys) -> None:
    _config(tmp_path, monkeypatch)
    assert main(["init-key"]) == 0
    capsys.readouterr()

    assert main(["borradores"]) == 0

    out = capsys.readouterr().out
    assert "No hay borradores rechazados." in out


def test_borradores_omits_missing_fragment_reason_and_reports_decrypt_error(
    tmp_path, monkeypatch, capsys
) -> None:
    _config(tmp_path, monkeypatch)
    assert main(["init-key"]) == 0
    capsys.readouterr()
    settings = Settings.load()
    db = Database(settings.db_path)
    lead = Lead(id=None, source="upwork", job_id="123")
    db.add_lead(lead)
    db.store_rejected_draft(
        lead.id,
        1,
        "phone",
        None,
        None,
        b"blob-que-no-se-puede-descifrar",
        datetime.now(UTC),
    )
    db.close()

    assert main(["borradores"]) == 0

    out = capsys.readouterr().out
    assert "tipo: phone" in out
    assert "fragmento:" not in out
    assert "razón:" not in out
    assert "(no se pudo descifrar:" in out


def test_status_prints_service_status(tmp_path, monkeypatch, capsys) -> None:
    _config(tmp_path, monkeypatch)
    built: list[Settings] = []

    class FakeService:
        def status_text(self) -> str:
            return "Modo: dry_run\nEnviadas hoy: 2"

    def fake_build(settings: Settings):
        built.append(settings)
        return FakeService()

    monkeypatch.setattr(cli, "build_service", fake_build)

    assert main(["status"]) == 0

    assert len(built) == 1
    assert built[0].data_dir == tmp_path / "data"
    out = capsys.readouterr().out
    assert "Modo: dry_run" in out
    assert "Enviadas hoy: 2" in out


def test_maintenance_runs_service_maintenance(tmp_path, monkeypatch) -> None:
    _config(tmp_path, monkeypatch)
    ran: list[str] = []

    class FakeService:
        async def maintenance(self) -> None:
            ran.append("maintenance")

    monkeypatch.setattr(cli, "build_service", lambda _settings: FakeService())

    assert main(["maintenance"]) == 0
    assert ran == ["maintenance"]


def test_run_configures_logging_builds_service_and_starts_bot(
    tmp_path, monkeypatch
) -> None:
    _config(tmp_path, monkeypatch)
    events: list[tuple[object, ...]] = []
    service = object()

    import ronin.logging_setup as logging_setup
    import ronin.telegram_bot as telegram_bot

    def fake_logging(data_dir: Path, timezone: str, **kwargs: object) -> None:
        events.append(("logging", data_dir, timezone))

    def fake_build(settings: Settings):
        events.append(("service", settings))
        return service

    def fake_run(settings: Settings, svc: object) -> None:
        events.append(("run", settings, svc))

    monkeypatch.setattr(logging_setup, "configure_logging", fake_logging)
    monkeypatch.setattr(cli, "build_service", fake_build)
    monkeypatch.setattr(telegram_bot, "run", fake_run)

    assert main(["run"]) == 0

    settings = Settings.load()
    assert events[0] == ("logging", settings.data_dir, settings.timezone)
    assert events[1][0] == "service"
    built_settings = events[1][1]
    assert built_settings.data_dir == settings.data_dir
    assert events[2] == ("run", built_settings, service)


def test_dispatch_unknown_command_returns_2(tmp_path, monkeypatch) -> None:
    _config(tmp_path, monkeypatch)
    settings = Settings.load()

    assert cli._dispatch(argparse.Namespace(command="desconocido"), settings) == 2


@pytest.mark.filterwarnings("ignore:.*found in sys.modules:RuntimeWarning")
def test_cli_module_entrypoint_exits_with_main_result(monkeypatch) -> None:
    import ronin.preflight as preflight

    monkeypatch.setattr(preflight, "run_check", lambda: 0)
    monkeypatch.setattr(sys, "argv", ["ronin", "check"])

    with pytest.raises(SystemExit) as raised:
        runpy.run_module("ronin.cli", run_name="__main__")

    assert raised.value.code == 0


def test_dunder_main_runs_cli_main_and_exits(monkeypatch) -> None:
    called: list[bool] = []

    def fake_main() -> int:
        called.append(True)
        return 7

    monkeypatch.setattr(cli, "main", fake_main)

    with pytest.raises(SystemExit) as raised:
        runpy.run_module("ronin.__main__", run_name="__main__")

    assert called == [True]
    assert raised.value.code == 7


def test_borradores_prints_optional_fragment_and_reason(tmp_path, monkeypatch, capsys):
    _config(tmp_path, monkeypatch)
    assert main(["init-key"]) == 0
    capsys.readouterr()
    settings = Settings.load()
    db = Database(settings.db_path)
    lead = Lead(id=None, source="upwork", job_id="456")
    db.add_lead(lead)
    crypto = Crypto(settings.data_key_path)
    db.store_rejected_draft(
        lead.id,
        1,
        "email",
        "contenía un correo",
        "persona@example.com",
        crypto.encrypt(json.dumps({"cover_letter": "Hola"})),
        datetime.now(UTC),
    )
    db.close()

    assert main(["borradores"]) == 0

    out = capsys.readouterr().out
    assert "fragmento: persona@example.com" in out
    assert "razón: contenía un correo" in out
    assert "Hola" in out
