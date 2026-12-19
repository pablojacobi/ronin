"""Preflight de `ronin check`: sin red, sin Upwork, Telegram ni modelo."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from .config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_DATA_DIR,
    STEP_NAMES,
    ConfigError,
    Rubric,
    Settings,
    load_portfolio,
    load_searches,
)
from .logging_setup import configure_logging
from .upwork.oauth import token_status_line

CONFIG_FILES = (
    "telegram.env",
    "claude.env",
    "data.key",
    "ronin.yaml",
    "profile.md",
    "rubric.yaml",
    "searches.yaml",
)
PROFILE_PLACEHOLDERS = ("NOMBRE", "CIUDAD", "NIVEL", "HECHO 1", "HECHO 2")
BINARY_TIMEOUT_SECONDS = 10


def _resolve_paths() -> tuple[Path, Path]:
    config_dir = Path(
        os.environ.get("RONIN_CONFIG_DIR") or DEFAULT_CONFIG_DIR
    ).expanduser()
    data_dir = Path(os.environ.get("RONIN_DATA_DIR") or DEFAULT_DATA_DIR).expanduser()
    return config_dir, data_dir


def _is_readable(path: Path) -> bool:
    try:
        with path.open("rb"):
            return True
    except OSError:
        return False


def _check_config_files(config_dir: Path) -> list[str]:
    problems: list[str] = []
    for name in CONFIG_FILES:
        path = config_dir / name
        if not path.exists():
            if name == "data.key":
                problems.append(
                    f"falta {path}; corre `python -m ronin init-key` una vez"
                )
            else:
                problems.append(f"falta el archivo de configuración {path}")
        elif not _is_readable(path):
            problems.append(f"no se puede leer {path} (revisa permisos y dueño)")
    return problems


def _check_data_dir(data_dir: Path) -> list[str]:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=data_dir, prefix=".ronin-check-")
        os.close(fd)
        os.unlink(name)
    except OSError as exc:
        return [f"el directorio de datos {data_dir} no es escribible: {exc}"]
    return []


def _check_smtp(config_dir: Path) -> list[str]:
    path = config_dir / "smtp.env"
    if not path.exists():
        return []
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        return [f"{path} debe tener modo 600 (tiene {mode:o})"]
    return []


def _check_profile(profile_path: Path) -> list[str]:
    if not profile_path.exists() or not _is_readable(profile_path):
        return []
    text = profile_path.read_text(encoding="utf-8")
    if not text.strip():
        return [f"{profile_path} está vacío; describe hechos reales del dueño"]
    found = [item for item in PROFILE_PLACEHOLDERS if item in text]
    if found:
        return [
            f"{profile_path} todavía tiene marcadores de ejemplo: {', '.join(found)}"
        ]
    return []


def _check_binary(binary: str) -> list[str]:
    if not binary:
        return ["no hay binario del LLM configurado (revisa CLAUDE_BINARY)"]
    try:
        result = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=BINARY_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return [f"no se encontró el binario del LLM {binary}; revisa CLAUDE_BINARY"]
    except subprocess.TimeoutExpired:
        return [
            f"el binario del LLM {binary} no respondió a --version "
            f"en {BINARY_TIMEOUT_SECONDS} s"
        ]
    except OSError as exc:
        return [f"no se pudo ejecutar el binario del LLM {binary}: {exc}"]
    if result.returncode != 0:
        return [
            f"el binario del LLM {binary} falló --version "
            f"con código {result.returncode}"
        ]
    return []


def run_check() -> int:
    config_dir, data_dir = _resolve_paths()
    try:
        configure_logging(data_dir)
    except OSError:
        pass
    problems = _check_config_files(config_dir)
    problems.extend(_check_data_dir(data_dir))
    problems.extend(_check_profile(config_dir / "profile.md"))
    problems.extend(_check_smtp(config_dir))
    email_status = (
        "configurado" if (config_dir / "smtp.env").exists() else "no configurado"
    )

    try:
        rubric = Rubric.load(config_dir / "rubric.yaml")
        if not rubric.criteria:
            problems.append("falta scoring.criteria en rubric.yaml")
        load_searches(config_dir / "searches.yaml")
        load_portfolio(config_dir / "portfolio.yaml")
    except ConfigError as exc:
        problems.append(f"configuración inválida: {exc}")

    settings: Settings | None = None
    step_lines: list[str] = []
    try:
        settings = Settings.load(config_dir)
    except ConfigError as exc:
        problems.append(f"configuración inválida: {exc}")

    if settings is not None:
        problems.extend(_check_binary(settings.claude_binary))
        mode = settings.mode
        step_lines = [
            f"{name}: {settings.steps[name].model} "
            f"(effort {settings.steps[name].effort})"
            for name in STEP_NAMES
        ]
    else:
        binary = os.environ.get("RONIN_CLAUDE_BINARY") or "claude"
        problems.extend(_check_binary(binary))
        mode = "desconocido"

    print(f"email: {email_status}")
    print(token_status_line(data_dir / "upwork-oauth.json"))
    for line in step_lines:
        print(line)
    if problems:
        for line in problems:
            print(line, file=sys.stderr)
        return 1

    print(f"check OK: config {config_dir}, datos {data_dir}, modo {mode}")
    return 0


__all__ = ["run_check"]
