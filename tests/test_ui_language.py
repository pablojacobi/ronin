"""Lo que lee el dueño sale en su idioma, y el español no cambia."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ronin.cli import main
from ronin.config import ConfigError, Settings, saved_language


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """Instalación en inglés con la configuración que ponga cada test."""
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    (config / "ronin.yaml").write_text("ui_language: en\n", encoding="utf-8")
    return config


@pytest.mark.parametrize(
    ("text", "language"),
    [
        ("ui_language: en\nmode: mal\n", "en"),
        ("ui_language: es\n", "es"),
        ("ui_language: [en]\n", "es"),
        ("ui_language: fr\n", "es"),
        ("ui_language: [\n", "es"),
        ("- 1\n", "es"),
    ],
)
def test_the_language_is_known_with_a_broken_config(home, text, language):
    (home / "ronin.yaml").write_text(text, encoding="utf-8")
    assert saved_language(home) == language


def test_yaml_errors_say_where_in_both_languages(home):
    path = home / "ronin.yaml"
    path.write_text("mode: [\n", encoding="utf-8")
    with pytest.raises(ConfigError) as found:
        Settings.load(home)
    assert str(found.value) == f"YAML inválido en {path}: línea 2, columna 1"
    assert found.value.en == f"invalid YAML in {path}: line 2, column 1"


def test_check_explains_a_broken_config_in_english(home, capsys, monkeypatch):
    monkeypatch.setattr("ronin.preflight._check_binary", lambda binary: [])
    (home / "ronin.yaml").write_text("ui_language: en\nmode: mal\n", encoding="utf-8")
    assert main(["check", "--json"]) == 1
    checks = json.loads(capsys.readouterr().out)["checks"]
    message = next(item["message"] for item in checks if item["name"] == "ronin_yaml")
    assert message == "invalid configuration: mode must be dry_run or live"


def test_commands_answer_in_english(home, capsys):
    (home / "ronin.yaml").write_text("ui_language: en\nmode: mal\n", encoding="utf-8")
    assert main(["status"]) == 1
    assert capsys.readouterr().err == "mode must be dry_run or live\n"
    (home / "ronin.yaml").write_text("ui_language: en\n", encoding="utf-8")
    assert main(["borradores"]) == 1
    assert capsys.readouterr().err.startswith("data.key is missing; run ")
    assert main(["init-key"]) == 0
    assert capsys.readouterr().out.startswith("data.key created at ")
    assert main(["init-key"]) == 1
    assert "already exists; it will not be overwritten" in capsys.readouterr().err
    assert main(["borradores"]) == 0
    assert capsys.readouterr().out == "There are no rejected drafts.\n"
    assert main(["reporte", "--days", "0"]) == 1
    assert "greater than zero" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("language", "text"),
    [("en", "run the Telegram bot"), ("es", "ejecutar el bot de Telegram")],
)
def test_help_follows_the_language(home, capsys, language, text):
    (home / "ronin.yaml").write_text(f"ui_language: {language}\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["--help"])
    assert text in capsys.readouterr().out


@pytest.mark.parametrize("content", [None, "ui_language: [en\n", "ui_language: fr\n"])
def test_help_without_a_known_language_shows_both(home, capsys, content):
    path = home / "ronin.yaml"
    path.unlink()
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit) as done:
        main(["--help"])
    assert done.value.code == 0
    shown = " ".join(capsys.readouterr().out.split())
    assert "ejecutar el bot de Telegram / run the Telegram bot" in shown


def test_help_of_a_config_without_ui_language_stays_in_spanish(home, capsys):
    (home / "ronin.yaml").write_text("mode: dry_run\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["--help"])
    shown = capsys.readouterr().out
    assert "ejecutar el bot de Telegram" in shown
    assert "run the Telegram bot" not in shown
