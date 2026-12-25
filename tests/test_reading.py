"""Lo que está pero no se puede leer: un mensaje con el archivo, sin traceback."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ronin import cli, setup, telegram_bot
from ronin.cli import main
from ronin.config import ConfigError, Settings, read_yaml
from ronin.crypto import Crypto
from ronin.demo import prepare_demo_dirs, run_demo
from ronin.portals.base import PortalError
from ronin.reading import ReadError, is_there, require_open
from ronin.redact import explain, known_secrets, readable_secrets

ROOT = Path(__file__).parents[1]
needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root lee todo")
SECRET = "valor-inventado-1234"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Una instalación que se puede leer entera, y una carpeta para cerrar."""
    config, data = tmp_path / "config", tmp_path / "data"
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(tmp_path / "claude"))
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    config.mkdir()
    data.mkdir()
    (tmp_path / "vault").mkdir()
    (config / "ronin.yaml").write_text("ui_language: es\n", encoding="utf-8")
    (config / "profile.md").write_text("Traduce manuales.", encoding="utf-8")
    (config / "searches.yaml").write_text("searches: []\n", encoding="utf-8")
    rubric = (ROOT / "config" / "rubric.yaml").read_text(encoding="utf-8")
    (config / "rubric.yaml").write_text(rubric, encoding="utf-8")
    (config / "telegram.env").write_text(
        f"TELEGRAM_BOT_TOKEN={SECRET}\nTELEGRAM_CHAT_ID=42\n", encoding="utf-8"
    )
    Crypto.create_key(config / "data.key")
    yield tmp_path
    for folder in ("config", "data", "vault"):
        if not (tmp_path / folder).is_symlink():
            (tmp_path / folder).chmod(0o700)


def _hide(home: Path, name: str) -> Path:
    """Mueve el archivo a una carpeta cerrada y deja un enlace en su lugar."""
    path = home / name
    target = home / "vault" / path.name
    path.rename(target)
    path.symlink_to(target)
    (home / "vault").chmod(0)
    return path


def _english(home: Path) -> None:
    (home / "config" / "ronin.yaml").write_text("ui_language: en\n", encoding="utf-8")


def test_an_install_that_can_be_read_works(home, capsys):
    assert main(["status"]) == 0
    assert capsys.readouterr().err == ""


@needs_permissions
def test_a_hidden_profile_is_not_checked_for_placeholders(home, capsys):
    path = _hide(home, "config/profile.md")
    assert main(["check"]) == 1
    printed = capsys.readouterr()
    assert f"no se puede leer {path}" in printed.err
    assert "marcadores" not in printed.out + printed.err
    assert main(["status"]) == 1
    assert f"no se puede leer {path}" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["profile.md", "telegram.env", "data.key"])
def test_a_link_to_itself_is_the_problem(home, capsys, name):
    path = home / "config" / name
    path.unlink()
    path.symlink_to(path)
    assert main(["check"]) == 1
    told = capsys.readouterr().err
    assert f"{path} es un enlace que se apunta a sí mismo" in told
    assert f"qué hacer: borra {path}" in told
    assert f"{path} con modo" not in told
    assert main(["status"]) == 1
    assert f"{path} es un enlace que se apunta a sí mismo" in capsys.readouterr().err
    assert setup.run_setup() == 1
    assert f"{path} es un enlace que se apunta a sí mismo" in capsys.readouterr().err


def test_a_folder_linked_to_itself_is_named_in_english(tmp_path):
    folder = tmp_path / "config"
    folder.symlink_to(folder)
    with pytest.raises(ReadError) as caught:
        read_yaml(folder / "ronin.yaml")
    assert caught.value.en.startswith(f"{folder} is a link that points to itself")
    with pytest.raises(ReadError):
        require_open(folder)


@needs_permissions
@pytest.mark.parametrize("args", [["check"], ["status"], ["run"]], ids=str)
@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize("how", ["hidden", "mode"])
@pytest.mark.parametrize("name", ["telegram.env", "data.key"])
def test_a_closed_file_is_named(home, capsys, monkeypatch, args, language, how, name):
    monkeypatch.setattr(telegram_bot, "run", lambda *args: pytest.fail("arrancó"))
    if language == "en":
        _english(home)
    path = home / "config" / name
    if how == "hidden":
        _hide(home, f"config/{name}")
    else:
        path.chmod(0)
    assert main(args) == 1
    told = capsys.readouterr().err
    start = "cannot read" if language == "en" else "no se puede leer"
    assert f"{start} {path}" in told
    # La clave está: crear otra dejaría sin leer lo que ya se cifró.
    assert "init-key" not in told and "Traceback" not in told
    if args != ["check"]:
        assert told.count(str(path)) == 1


@needs_permissions
@pytest.mark.parametrize("args", [["check"], ["status"], ["run"], ["portals"]], ids=str)
def test_a_config_folder_linked_into_a_closed_one(home, capsys, args):
    folder = _hide(home, "config")
    assert main(args) == 1
    told = capsys.readouterr().err
    assert f"no se puede leer {folder}" in told
    assert "falta" not in told and "Traceback" not in told


@needs_permissions
@pytest.mark.parametrize("how", ["hidden", "mode"])
@pytest.mark.parametrize(
    "args",
    [["check"], ["status"], ["run"], ["notas"], ["portals"], ["login", "upwork"]],
    ids=lambda args: args[0],
)
def test_a_closed_data_folder_is_named(home, capsys, monkeypatch, args, how):
    monkeypatch.setattr(telegram_bot, "run", lambda *args: pytest.fail("arrancó"))
    monkeypatch.setattr(cli, "portal_login", lambda *args: pytest.fail("entró"))
    folder = home / "data"
    if how == "hidden":
        _hide(home, "data")
    else:
        folder.chmod(0)
    assert main(args) == 1
    told = capsys.readouterr().err
    assert f"no se puede leer {folder} (revisa permisos y dueño)" in told
    assert "sin refresh token" not in told


@needs_permissions
def test_the_key_can_be_created_with_the_data_folder_closed(home):
    (home / "config" / "data.key").unlink()
    (home / "data").chmod(0)
    assert main(["init-key"]) == 0


@needs_permissions
def test_init_key_does_not_replace_a_hidden_key(home, capsys):
    path = _hide(home, "config/data.key")
    assert main(["init-key"]) == 1
    assert f"{path} ya existe" in capsys.readouterr().err


# --- secretos --------------------------------------------------------------


@needs_permissions
def test_secrets_that_cannot_be_read_stop_the_run(home, capsys, monkeypatch):
    # Ningún otro control lee este archivo: sin avisar, el log no taparía su valor.
    path = home / "config" / "otro.env"
    path.write_text(f"CLAVE={SECRET}\n", encoding="utf-8")
    path.chmod(0)
    monkeypatch.setattr(telegram_bot, "run", lambda *args: pytest.fail("arrancó"))
    with pytest.raises(ReadError, match="otro.env"):
        known_secrets(home / "config")
    assert main(["run"]) == 1
    assert f"no se puede leer {path}" in capsys.readouterr().err
    assert not (home / "data" / "logs").exists()
    assert main(["check", "--json"]) == 1
    checks = json.loads(capsys.readouterr().out)["checks"]
    (found,) = [item for item in checks if item["name"] == "secrets"]
    assert str(path) in found["message"] and "600" in found["fix"]


@needs_permissions
def test_a_folder_that_cannot_be_listed_is_not_an_empty_one(home):
    (home / "config").chmod(0o300)
    with pytest.raises(ReadError, match="config"):
        known_secrets(home / "config")


@needs_permissions
def test_another_error_is_told_with_the_file_that_was_not_read(home):
    config = home / "config"
    (config / "otro.env").write_text("A=b\n", encoding="utf-8")
    (config / "otro.env").chmod(0)
    settings = Settings(config, home / "data", ui_language="en")
    error = PortalError(f"falló con {SECRET}", f"failed with {SECRET}")
    first, second = explain(settings, error, config).splitlines()
    assert first == "failed with [secreto]"
    assert second.startswith(f"cannot read {config / 'otro.env'}")


def test_what_holds_no_secret_does_not_stop_anything(home):
    config = home / "config"
    (config / "carpeta.env").mkdir()
    (config / "roto.env").symlink_to(home / "no-existe")
    assert known_secrets(config) == {SECRET}
    assert readable_secrets(home / "no-existe") == (set(), [])


def test_an_env_file_in_another_encoding_is_named(home, capsys):
    path = home / "config" / "telegram.env"
    path.write_bytes(b"TELEGRAM_BOT_TOKEN=\xff\xfe\n")
    assert main(["status"]) == 1
    assert f"{path} no está en UTF-8" in capsys.readouterr().err


def test_a_file_instead_of_the_folder_is_not_about_permissions(tmp_path):
    (tmp_path / "data").write_text("", encoding="utf-8")
    require_open(tmp_path / "data")
    assert not is_there(tmp_path / "data" / "x")


# --- demo ------------------------------------------------------------------


@needs_permissions
@pytest.mark.parametrize("how", ["hidden", "mode"])
@pytest.mark.parametrize(
    "name",
    ["demo", "demo-data", "demo/telegram_token", "demo/ronin.yaml", "demo/profile.md"],
)
def test_the_demo_names_what_it_cannot_read(home, monkeypatch, name, how):
    monkeypatch.setattr(telegram_bot, "poll", lambda *args: pytest.fail("arrancó"))
    demo, data = home / "demo", home / "demo-data"
    prepare_demo_dirs(demo, data)
    (demo / "telegram_token").write_text("123:inventado", encoding="utf-8")
    text = "ui_language: es\ntelegram_chat_id: 424242\n"
    (demo / "ronin.yaml").write_text(text, encoding="utf-8")
    path = home / name
    if how == "hidden":
        _hide(home, name)
    else:
        path.chmod(0)
    try:
        with pytest.raises(SystemExit) as stopped:
            run_demo(demo, data)
    finally:
        if how == "mode":
            path.chmod(0o700)
    # Un texto en SystemExit es código de salida 1.
    assert str(stopped.value.code).startswith(f"no se puede leer {path} (")
    assert "\n" not in stopped.value.code


def test_read_errors_are_config_errors():
    assert issubclass(ReadError, ConfigError)
