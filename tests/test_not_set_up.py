"""Antes de `ronin setup`: un solo mensaje, en los dos idiomas y sin tocar el disco."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from ronin import cli
from ronin.cli import main
from ronin.config import Settings
from ronin.preflight import is_set_up
from ronin.service import ServiceError
from ronin.telegram_bot import build_application

MESSAGE = (
    "Ronin todavía no está configurado: corre `uv run ronin setup` / "
    "Ronin is not set up yet: run `uv run ronin setup`"
)
COMMANDS = [
    ["check"],
    ["run"],
    ["status"],
    ["maintenance"],
    ["reporte"],
    ["notas"],
    ["borradores"],
    ["backup"],
]


@pytest.fixture
def empty(tmp_path, monkeypatch):
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    binary = tmp_path / "claude"
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(binary))
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.mark.parametrize("args", COMMANDS, ids=lambda args: args[0])
def test_it_only_says_to_run_setup(empty, capsys, args):
    assert main(args) == 1
    printed = capsys.readouterr()
    assert printed.err.strip() == MESSAGE
    assert printed.out == ""
    assert list(empty.iterdir()) == []


def test_the_json_keeps_its_shape(empty, capsys):
    assert main(["check", "--json"]) == 1
    printed = capsys.readouterr()
    report = json.loads(printed.out)
    assert printed.err == ""
    assert set(report) == {"ok", "checks"} and report["ok"] is False
    [check] = report["checks"]
    assert set(check) == {"name", "status", "message", "fix"}
    assert check["status"] == "error" and check["message"] == MESSAGE
    assert "uv run ronin setup" in check["fix"]
    assert list(empty.iterdir()) == []


def test_secrets_alone_are_not_an_install(empty, capsys):
    # Las dos cosas que se pueden hacer a mano antes del setup.
    assert main(["init-key"]) == 0
    (empty / "config" / "telegram.env").write_text("", encoding="utf-8")
    capsys.readouterr()
    assert main(["check"]) == 1
    assert capsys.readouterr().err.strip() == MESSAGE


def test_a_login_works_on_the_machine_with_the_browser(empty, monkeypatch):
    names = []
    monkeypatch.setattr(
        cli, "portal_login", lambda settings, name: names.append(name) or 0
    )
    assert main(["login", "upwork"]) == 0
    assert main(["upwork-login"]) == 0
    assert names == ["upwork", "upwork"]


@pytest.mark.parametrize(
    "path",
    [
        "config/ronin.yaml",
        "config/profile.md",
        "config/rubric.yaml",
        "config/searches.yaml",
        "data/ronin.sqlite3",
    ],
)
def test_an_install_without_some_file_keeps_its_messages(empty, capsys, path):
    file = empty / path
    file.parent.mkdir()
    file.write_text("", encoding="utf-8")
    assert main(["check"]) == 1
    printed = capsys.readouterr().err
    assert "todavía no está configurado" not in printed
    assert "falta el archivo de configuración" in printed


def test_portals_lists_them_before_the_setup(empty, capsys):
    # config/answers.example.yaml manda a este comando para elegirlos.
    assert main(["portals"]) == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    for name in ("himalayas:", "freelancer:", "upwork:"):
        assert name in printed.out
    assert list(empty.iterdir()) == []


def test_portals_before_the_setup_speaks_both_languages(empty, capsys):
    assert main(["portals"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:4] == [
        "hn: Hacker News · deshabilitado / disabled",
        "  capacidades / capabilities: search",
        "  falta / missing: nada / nothing",
        "  config: threads (hiring, freelancer), contract_only",
    ]
    assert "  falta / missing: sesión / session (uv run ronin login upwork)" in lines


@pytest.mark.parametrize(
    ("language", "first"),
    [("es", "hn: Hacker News · deshabilitado"), ("en", "hn: Hacker News · disabled")],
)
def test_portals_after_the_setup_speaks_one(empty, capsys, language, first):
    (empty / "config").mkdir()
    (empty / "config" / "ronin.yaml").write_text(f"ui_language: {language}\n")
    (empty / "config" / "searches.yaml").write_text("searches: []\n")
    assert main(["portals"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == first
    assert " / " not in out


@pytest.mark.parametrize("name", ["answers.example.yaml", "ronin.example.yaml"])
def test_what_the_examples_name_exists(name):
    text = (Path(__file__).parents[1] / "config" / name).read_text("utf-8")
    named = set(re.findall(r"uv run ronin ([a-z-]+)", text))
    assert named and named <= {"setup", "portals", "check"}


@pytest.fixture
def closed(empty):
    """Una instalación completa cuyas carpetas se pueden cerrar con permisos."""
    if os.geteuid() == 0:
        pytest.skip("root lee cualquier carpeta")
    for folder in ("config", "data"):
        (empty / folder).mkdir()
    for file in ("ronin.yaml", "profile.md", "rubric.yaml", "searches.yaml"):
        (empty / "config" / file).write_text("", encoding="utf-8")
    (empty / "config" / "smtp.env").write_text("", encoding="utf-8")
    (empty / "data" / "ronin.sqlite3").write_bytes(b"")

    def close(folder: str):
        (empty / folder).chmod(0)
        return empty / folder

    yield close
    for folder in ("config", "data"):
        (empty / folder).chmod(0o700)


@pytest.mark.parametrize("args", [["check"], ["status"], ["portals"]], ids=str)
def test_a_closed_config_folder_talks_about_permissions(closed, capsys, args):
    folder = closed("config")
    assert main(args) == 1
    printed = capsys.readouterr()
    assert f"no se puede leer {folder}" in printed.err
    assert "revisa permisos y dueño" in printed.err
    told = printed.err + printed.out
    # Los archivos están: decir que faltan manda a correr el setup.
    assert "todavía no está configurado" not in told and "falta" not in told
    assert "ronin setup" not in told and "marcadores" not in told
    assert "smtp.env" not in told and "email" not in told


def test_a_secret_linked_into_a_closed_folder_is_not_a_broken_link(
    closed, empty, capsys
):
    folder = closed("data")
    (empty / "config" / "smtp.env").unlink()
    for name in ("telegram.env", "smtp.env"):
        (empty / "config" / name).symlink_to(folder / name)
    assert main(["check"]) == 1
    told = capsys.readouterr().err
    for name in ("telegram.env", "smtp.env"):
        assert f"no se puede leer {empty / 'config' / name}" in told
    assert "enlace a un archivo que no existe" not in told


def test_a_closed_data_folder_is_not_a_new_install(closed, empty):
    for file in (empty / "config").iterdir():
        file.unlink()
    closed("data")
    assert is_set_up(empty / "config", empty / "data")


def test_a_file_where_the_folder_goes_is_a_new_install(empty):
    (empty / "config").write_text("", encoding="utf-8")
    assert not is_set_up(empty / "config", empty / "data")


@pytest.mark.parametrize("language", ["es", "en"])
def test_run_without_telegram_names_the_file(tmp_path, language):
    settings = Settings(tmp_path, tmp_path / "data", ui_language=language)
    with pytest.raises(ServiceError) as caught:
        build_application(settings, object())
    text = str(caught.value)
    assert "TELEGRAM_BOT_TOKEN" in text and "TELEGRAM_CHAT_ID" in text
    assert str(tmp_path / "telegram.env") in text
