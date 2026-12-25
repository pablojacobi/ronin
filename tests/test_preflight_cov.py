from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from ronin import preflight
from ronin.preflight import (
    _check_binary,
    _check_config_files,
    _check_profile,
    _is_readable,
)


def test_is_readable_false_for_directory(tmp_path) -> None:
    assert _is_readable(tmp_path) is False
    assert _is_readable(tmp_path / "missing") is False
    file = tmp_path / "file.txt"
    file.write_text("ok", encoding="utf-8")
    assert _is_readable(file) is True


def test_check_config_files_reports_unreadable(tmp_path, monkeypatch) -> None:
    (tmp_path / "ronin.yaml").write_text("mode: dry_run\n", encoding="utf-8")
    real = preflight._is_readable
    monkeypatch.setattr(
        preflight,
        "_is_readable",
        lambda path: False if path.name == "ronin.yaml" else real(path),
    )
    problems = _check_config_files(tmp_path)
    assert any("no se puede leer" in problem for problem in problems)


def test_check_profile_skips_unreadable_and_flags_empty(tmp_path, monkeypatch) -> None:
    profile = tmp_path / "profile.md"
    profile.write_text("HECHO real", encoding="utf-8")
    monkeypatch.setattr(preflight, "_is_readable", lambda path: False)
    assert _check_profile(profile) == []
    monkeypatch.setattr(preflight, "_is_readable", lambda path: True)
    profile.write_text("   \n", encoding="utf-8")
    problems = _check_profile(profile)
    assert problems and "vacío" in problems[0]


def test_check_binary_rejects_empty_and_handles_errors(monkeypatch) -> None:
    assert _check_binary("")
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired("claude", 10)
        ),
    )
    problems = _check_binary("claude")
    assert problems and "no respondió" in problems[0]
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("denied")),
    )
    problems = _check_binary("claude")
    assert problems and "no se pudo ejecutar" in problems[0]


def test_check_binary_reports_missing_and_bad_exit(monkeypatch) -> None:
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(FileNotFoundError()),
    )
    problems = _check_binary("claude")
    assert problems and "no se encontró" in problems[0]
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 2, "", "err"),
    )
    problems = _check_binary("claude")
    assert problems and "código 2" in problems[0]


def test_run_check_with_invalid_config_reports_problem(
    tmp_path, monkeypatch, capsys
) -> None:
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    monkeypatch.setattr(preflight, "_check_binary", lambda binary: [])
    (config / "ronin.yaml").write_text("mode: invalid\n", encoding="utf-8")
    assert preflight.run_check() == 1
    captured = capsys.readouterr()
    assert "configuración inválida" in captured.err
    assert "modo desconocido" not in captured.out


def test_run_check_without_settings_uses_env_binary(
    tmp_path, monkeypatch, capsys
) -> None:
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    seen: list[str] = []
    monkeypatch.setattr(
        preflight, "_check_binary", lambda binary: seen.append(binary) or []
    )
    (config / "profile.md").write_text("Perfil real", encoding="utf-8")
    for name in (
        "telegram.env",
        "claude.env",
        "data.key",
        "rubric.yaml",
        "searches.yaml",
    ):
        (config / name).write_text("x", encoding="utf-8")
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", "/custom/claude")
    (config / "ronin.yaml").write_text("mode: [\n", encoding="utf-8")
    assert preflight.run_check() == 1
    assert seen == ["/custom/claude"]
    captured = capsys.readouterr()
    assert "modo desconocido" not in captured.out


def test_run_check_success_prints_step_lines(tmp_path, monkeypatch, capsys) -> None:
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    monkeypatch.setattr(preflight, "_check_binary", lambda binary: [])
    (config / "ronin.yaml").write_text("mode: live\n", encoding="utf-8")
    (config / "profile.md").write_text("Perfil real", encoding="utf-8")
    for name, text in (
        ("telegram.env", "TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=1\n"),
        ("claude.env", "x"),
        ("data.key", "A" * 43 + "="),
    ):
        (config / name).write_text(text, encoding="utf-8")
    for name in ("rubric.yaml", "searches.yaml"):
        shutil.copyfile(
            Path(__file__).resolve().parents[1] / "config" / name, config / name
        )
    assert preflight.run_check() == 0
    out = capsys.readouterr().out
    assert "score:" in out
    assert "check OK" in out
