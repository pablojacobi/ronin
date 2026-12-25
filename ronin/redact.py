"""Reconocer y tapar secretos en textos que ve el dueño."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .config import _env_values
from .i18n import HasLanguage, localized
from .reading import ReadError, reading

MASK = "[secreto]"
MIN_SECRET_LENGTH = 8
# Formas conocidas: token de bot de Telegram y prefijos de claves de API. El token
# puede venir pegado a otro texto, como en https://api.telegram.org/bot<token>/getMe.
_KEY_PREFIX = r"(?:sk|pk|rk|hf|gsk|gh[opsur]|github_pat|xox[a-z])[-_]"
_SECRET_RE = re.compile(
    r"\d{6,}(?::|%3[Aa])[A-Za-z0-9_-]{30,}"
    rf"|(?<![A-Za-z0-9]){_KEY_PREFIX}[A-Za-z0-9_-]{{16,}}"
    # Pegada a otro texto solo cuenta con un tramo largo («task-management» no lo es) y
    # si no sigue a una minúscula, como en «network-»; «bot» y «%3a» sí van pegados.
    rf"|(?:(?<![a-z])|(?<=bot)|(?<=%[0-9A-Fa-f]{{2}}))"
    rf"{_KEY_PREFIX}[A-Za-z0-9_-]{{0,40}}?[A-Za-z0-9]{{20,}}[A-Za-z0-9_-]*"
    r"|(?:AIza|AKIA)[A-Za-z0-9_-]{12,}"
)
_ENV_SECRETS = ("TELEGRAM_BOT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def looks_like_secret(text: str) -> bool:
    return bool(_SECRET_RE.search(text))


def _read_secrets(config_dir: Path) -> tuple[set[str], list[ReadError]]:
    """Los secretos que se pudieron leer y lo que no se pudo."""
    values = {os.environ.get(name, "") for name in _ENV_SECRETS}
    problems: list[ReadError] = []
    names: list[str] = []
    try:
        # `glob()` calla si no puede leer la carpeta.
        with reading(config_dir):
            names = sorted(os.listdir(config_dir))
    except FileNotFoundError:
        pass
    except ReadError as exc:
        problems.append(exc)
    for path in (config_dir / name for name in names if name.endswith(".env")):
        try:
            with reading(path):
                # Con otra codificación igual sirven los valores que se entienden.
                text = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        except ReadError as exc:
            if not isinstance(exc.__cause__, IsADirectoryError):
                problems.append(exc)
            continue
        values.update(_env_values(text).values())
    return {value for value in values if len(value) >= MIN_SECRET_LENGTH}, problems


def known_secrets(config_dir: Path) -> set[str]:
    """Valores de los `.env` de la configuración y de las variables del núcleo.

    Falla si alguno no se puede leer: sin sus valores, el log no podría taparlos.
    """
    secrets, problems = _read_secrets(config_dir)
    if problems:
        raise problems[0]
    return secrets


def readable_secrets(
    config_dir: Path, told: str = ""
) -> tuple[set[str], list[ReadError]]:
    """Para un comando que ya termina: lo leído y los problemas que `told` no nombra."""
    secrets, problems = _read_secrets(config_dir)
    return secrets, [
        item
        for item in problems
        if str(item.path) not in told and str(item) not in told
    ]


def explain(settings: HasLanguage, exc: Exception, config_dir: Path) -> str:
    """El error con que termina un comando, sin secretos, y qué `.env` no se leyó."""
    text = localized(settings, exc)
    secrets, problems = readable_secrets(config_dir, f"{exc}\n{text}")
    lines = [text, *(localized(settings, item) for item in problems)]
    return redact("\n".join(lines), secrets)


def redact(text: str, secrets: set[str] | frozenset[str] = frozenset()) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, MASK)
    return _SECRET_RE.sub(MASK, text)
