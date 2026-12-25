"""Secretos: nunca pasan por el archivo de respuestas ni se muestran."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from ..config import Settings, _read_env_file, llm_api_key, load_sources
from ..portals.registry import load_registry, switched_on
from ..preflight import providers_in_use
from ..redact import looks_like_secret
from .questions import CLAUDE, PRESETS

TELEGRAM_ENV = "telegram.env"
TOKEN = "TELEGRAM_BOT_TOKEN"
CHAT_ID = "TELEGRAM_CHAT_ID"
LLM_ENV = "llm.env"
# Los que se completan si existen pero les faltan valores: sin ellos nada arranca.
COMPLETED = (TELEGRAM_ENV, LLM_ENV)
_KEY_RE = re.compile(
    r"token|secret|passw|credential|oauth|api_?key|chat_?id", re.IGNORECASE
)


@dataclass(slots=True, frozen=True)
class SecretFile:
    name: str
    variables: tuple[str, ...]
    es: str
    en: str
    optional: bool = False
    pages: tuple[str, ...] = ()
    """Dónde se crea cada clave."""


def secret_paths(value: object, path: str = "") -> Iterator[str]:
    """Rutas del YAML de respuestas con pinta de secreto, sin su valor."""
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            if looks_like_secret(name):
                yield path or "."
                continue
            label = f"{path}.{name}" if path else name
            if name.lower() != "api_key_env" and _KEY_RE.search(name):
                yield label
            else:
                yield from secret_paths(item, label)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from secret_paths(item, f"{path}[{index}]")
    elif isinstance(value, str) and looks_like_secret(value):
        yield path


def secret_files(config_dir: Path) -> list[SecretFile]:
    """Los archivos de secretos que usa la configuración escrita."""
    settings = Settings.load(config_dir)
    files = [
        SecretFile(
            TELEGRAM_ENV,
            (TOKEN, CHAT_ID),
            "bot de Telegram: el token lo da @BotFather",
            "Telegram bot: @BotFather gives you the token",
        )
    ]
    for provider in providers_in_use(settings):
        if provider.type == "claude_cli":
            files.append(
                SecretFile(
                    "claude.env",
                    ("CLAUDE_CODE_OAUTH_TOKEN",),
                    "sesión del CLI de Claude: el token lo da `claude setup-token`",
                    "Claude CLI session: `claude setup-token` gives you the token",
                    pages=(PRESETS[CLAUDE].keys,),
                )
            )
        elif provider.api_key_env and not llm_api_key(config_dir, provider.api_key_env):
            files.append(
                SecretFile(
                    LLM_ENV,
                    (provider.api_key_env,),
                    f"clave de la API del proveedor {provider.name}",
                    f"API key of provider {provider.name}",
                    pages=tuple(
                        preset.keys
                        for preset in PRESETS.values()
                        if preset.base_url and preset.base_url == provider.base_url
                    ),
                )
            )
    sources = load_sources(config_dir / "searches.yaml")
    for portal in load_registry(sources):
        info = portal.info
        if info.secrets and switched_on(sources, info.name):
            files.append(
                SecretFile(
                    f"{info.name}.env",
                    info.secrets,
                    f"portal {info.label}",
                    f"{info.label} portal",
                    optional=True,
                )
            )
    merged: dict[str, SecretFile] = {}
    for item in files:
        if (same := merged.get(item.name)) is not None:
            names = dict.fromkeys(same.variables + item.variables)
            pages = dict.fromkeys(same.pages + item.pages)
            item = replace(same, variables=tuple(names), pages=tuple(pages))
        merged[item.name] = item
    return list(merged.values())


def pending_file(config_dir: Path, item: SecretFile) -> SecretFile | None:
    """Lo que falta de ese archivo: todo si no existe, o las variables sin valor."""
    path = config_dir / item.name
    if not os.path.lexists(path):
        return item
    if item.name not in COMPLETED:
        return None
    values = _read_env_file(path)
    missing = tuple(
        name
        for name in item.variables
        if not values.get(name) and not os.environ.get(name)
    )
    return replace(item, variables=missing) if missing else None


def env_text(values: dict[str, str]) -> str:
    return "".join(f"{key}={value}\n" for key, value in values.items())
