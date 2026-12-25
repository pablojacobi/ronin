"""Pruebas de despliegue: rutas de datos, compose, Dockerfile y preflight."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ronin.config import Settings
from ronin.preflight import run_check

REPO = Path(__file__).resolve().parents[1]


def _fake_binary(tmp_path: Path, body: str = "#!/bin/sh\necho claude 1.2.3\n") -> Path:
    binary = tmp_path / "claude"
    binary.write_text(body, encoding="utf-8")
    binary.chmod(0o755)
    return binary


def _valid_config(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    data.mkdir()
    shutil.copy(REPO / "config" / "rubric.yaml", config / "rubric.yaml")
    # Con búsquedas de Upwork: sin ellas `check` no mira su sesión.
    shutil.copy(
        REPO / "examples" / "searches" / "software.yaml", config / "searches.yaml"
    )
    (config / "telegram.env").write_text(
        "TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=1\n", encoding="utf-8"
    )
    (config / "claude.env").write_text("CLAUDE_CODE_OAUTH_TOKEN=x\n", encoding="utf-8")
    (config / "ronin.yaml").write_text("mode: dry_run\n", encoding="utf-8")
    (config / "profile.md").write_text(
        "Desarrollador senior Python, hechos verificados.", encoding="utf-8"
    )
    fd = os.open(config / "data.key", os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, b"A" * 43 + b"=\n")
    os.close(fd)
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(binary))
    return config, data


def test_oauth_credentials_live_in_data_dir(tmp_path, monkeypatch):
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    data.mkdir()
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))

    settings = Settings.load()

    assert settings.oauth_path == data / "upwork-oauth.json"
    assert settings.oauth_path.parent == settings.data_dir


def _compose() -> dict:
    import yaml

    return yaml.safe_load((REPO / "compose.yaml").read_text(encoding="utf-8"))


def test_compose_runs_as_host_user_with_writable_home():
    service = _compose()["services"]["ronin"]

    assert service["user"] == "${RONIN_UID:-1000}:${RONIN_GID:-1000}"
    assert service["environment"]["HOME"] == "/home/ronin"
    tmpfs = service["tmpfs"]
    assert any("/home/ronin" in item and "mode=1777" in item for item in tmpfs)


def test_compose_mounts_config_read_only():
    volumes = _compose()["services"]["ronin"]["volumes"]
    assert any(volume.endswith(":/config:ro") for volume in volumes)


def test_image_is_usable_by_any_uid():
    import re

    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert not re.search(r"^\s*USER\s", dockerfile, re.MULTILINE)
    assert "chmod -R a+rX /app" in dockerfile
    assert "HOME=/home/ronin" in dockerfile


def test_env_example_documents_required_values():
    env_example = (REPO / ".env.example").read_text(encoding="utf-8")
    for key in ("CLAUDE_BINARY=", "RONIN_UID=", "RONIN_GID="):
        assert key in env_example


def test_dotenv_is_gitignored():
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in {line.strip() for line in gitignore}


def test_compose_starts_without_claude_binary():
    volumes = _compose()["services"]["ronin"]["volumes"]
    mounts = [volume for volume in volumes if volume.endswith(":/claude/claude:ro")]
    assert len(mounts) == 1
    assert mounts[0] == "${CLAUDE_BINARY:-/dev/null}:/claude/claude:ro"


def test_container_claude_binary_comes_from_environment():
    environment = _compose()["services"]["ronin"]["environment"]
    assert environment["RONIN_CLAUDE_BINARY"] == "/claude/claude"


def test_claude_binary_environment_wins_over_yaml(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "ronin.yaml").write_text(
        "claude_binary: /from/ronin.yaml\n", encoding="utf-8"
    )
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", "/from/environment")

    settings = Settings.load()

    assert settings.claude_binary == "/from/environment"


def test_check_passes_on_valid_config(tmp_path, monkeypatch, capsys):
    _valid_config(tmp_path, monkeypatch)

    assert run_check() == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "modo dry_run" in captured.out


def test_check_prints_model_and_effort_per_step(tmp_path, monkeypatch, capsys):
    _valid_config(tmp_path, monkeypatch)

    assert run_check() == 0
    lines = capsys.readouterr().out.splitlines()
    assert "score: claude-sonnet-5-5 (effort medium)" in lines
    assert "draft: claude-opus-5-5 (effort high)" in lines
    assert "answer: claude-opus-5-5 (effort high)" in lines
    assert "research: claude-sonnet-5-5 (effort medium)" in lines


def test_check_reports_email_not_configured(tmp_path, monkeypatch, capsys):
    _valid_config(tmp_path, monkeypatch)

    assert run_check() == 0
    assert "email: no configurado" in capsys.readouterr().out


def test_check_reports_email_configured(tmp_path, monkeypatch, capsys):
    config, _ = _valid_config(tmp_path, monkeypatch)
    smtp = config / "smtp.env"
    smtp.write_text("SMTP_HOST=x\nSMTP_FROM=y\n", encoding="utf-8")
    smtp.chmod(0o600)

    assert run_check() == 0
    assert "email: configurado" in capsys.readouterr().out


def test_check_fails_when_smtp_env_is_not_600(tmp_path, monkeypatch, capsys):
    config, _ = _valid_config(tmp_path, monkeypatch)
    smtp = config / "smtp.env"
    smtp.write_text("SMTP_HOST=x\nSMTP_FROM=y\n", encoding="utf-8")
    smtp.chmod(0o644)

    assert run_check() == 1
    assert "modo 600" in capsys.readouterr().err


def test_check_reports_missing_data_key(tmp_path, monkeypatch, capsys):
    config, _ = _valid_config(tmp_path, monkeypatch)
    (config / "data.key").unlink()

    assert run_check() == 1
    assert "data.key" in capsys.readouterr().err


def test_check_reports_unwritable_data_dir(tmp_path, monkeypatch, capsys):
    _valid_config(tmp_path, monkeypatch)
    data_file = tmp_path / "data-blocked"
    data_file.write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("RONIN_DATA_DIR", str(data_file))

    assert run_check() == 1
    assert "no es escribible" in capsys.readouterr().err


def test_check_reports_invalid_ronin_yaml(tmp_path, monkeypatch, capsys):
    config, _ = _valid_config(tmp_path, monkeypatch)
    (config / "ronin.yaml").write_text("mode: [sin cerrar\n", encoding="utf-8")

    assert run_check() == 1
    assert "configuración inválida" in capsys.readouterr().err


def test_check_reports_profile_placeholders(tmp_path, monkeypatch, capsys):
    config, _ = _valid_config(tmp_path, monkeypatch)
    (config / "profile.md").write_text(
        "- Nombre: NOMBRE\n- Años de experiencia: N\n", encoding="utf-8"
    )

    assert run_check() == 1
    assert "marcadores" in capsys.readouterr().err


def test_check_reports_missing_binary(tmp_path, monkeypatch, capsys):
    _valid_config(tmp_path, monkeypatch)
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(tmp_path / "no-such-claude"))

    assert run_check() == 1
    assert "no se encontró el binario" in capsys.readouterr().err


def test_check_reports_failing_binary(tmp_path, monkeypatch, capsys):
    _valid_config(tmp_path, monkeypatch)
    monkeypatch.setenv(
        "RONIN_CLAUDE_BINARY", str(_fake_binary(tmp_path, "#!/bin/sh\nexit 3\n"))
    )

    assert run_check() == 1
    assert "falló --version" in capsys.readouterr().err


def test_check_reports_missing_config_file(tmp_path, monkeypatch, capsys):
    config, _ = _valid_config(tmp_path, monkeypatch)
    (config / "telegram.env").unlink()

    assert run_check() == 1
    assert "falta el archivo de configuración" in capsys.readouterr().err
