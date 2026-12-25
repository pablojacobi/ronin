"""CLI: reporte, demo y check con rúbrica sin criterios."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import yaml
from telegram.ext import Application

from ronin.cli import main
from ronin.config import Settings
from ronin.db import Database
from ronin.demo import prepare_demo_dirs
from ronin.logging_setup import reset_logging
from ronin.preflight import run_check
from tests.conftest import make_sent, make_settings


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(settings.config_dir))
    monkeypatch.setenv("RONIN_DATA_DIR", str(settings.data_dir))
    yield settings
    reset_logging()


@pytest.mark.parametrize("days", ["0", "-3"])
def test_reporte_rejects_non_positive_window(cli_env, capsys, days) -> None:
    assert main(["reporte", "--days", days]) == 1
    captured = capsys.readouterr()
    assert "mayor que cero" in captured.err
    assert captured.out == ""


def test_reporte_prints_sent_proposals_of_the_window(cli_env, capsys) -> None:
    db = Database(Settings.load().db_path)
    make_sent(db, "job-1", sent_at=datetime.now(UTC))
    db.close()

    assert main(["reporte", "--days", "7"]) == 0
    output = capsys.readouterr().out
    assert "7" in output
    assert "upwork" in output.lower()


def test_demo_command_starts_the_demo_bot_in_the_given_dirs(
    tmp_path, monkeypatch
) -> None:
    config_dir = tmp_path / "demo-config"
    data_dir = tmp_path / "demo-data"
    prepare_demo_dirs(config_dir, data_dir)
    (config_dir / "telegram_token").write_text("123:demo-token", encoding="utf-8")
    (config_dir / "ronin.yaml").write_text(
        "mode: live\ntelegram_chat_id: 42\n", encoding="utf-8"
    )
    polled: list[Application] = []
    monkeypatch.setattr(Application, "run_polling", lambda self: polled.append(self))

    try:
        code = main(
            ["demo", "--config-dir", str(config_dir), "--data-dir", str(data_dir)]
        )
    finally:
        reset_logging()

    assert code == 0
    assert len(polled) == 1
    service = polled[0].bot_data["service"]
    assert service.settings.data_dir == data_dir
    assert service.settings.demo is True
    assert (data_dir / "logs" / "ronin.log").exists()
    commands = {
        command
        for group in polled[0].handlers.values()
        for handler in group
        for command in getattr(handler, "commands", ())
    }
    assert "demo" in commands


def test_check_reports_rubric_without_criteria(cli_env, capsys, monkeypatch) -> None:
    monkeypatch.setattr("ronin.preflight._check_binary", lambda binary: [])
    path = cli_env.config_dir / "rubric.yaml"
    rubric = yaml.safe_load(path.read_text(encoding="utf-8"))
    del rubric["scoring"]
    path.write_text(yaml.safe_dump(rubric), encoding="utf-8")

    assert run_check() == 1
    assert "falta scoring.criteria" in capsys.readouterr().err
