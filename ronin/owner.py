"""Sección `owner:` de ronin.yaml: quién es el dueño y cómo trabaja."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .errors import ConfigError

POSTING_LANGUAGE = "posting"
MAX_TEXT = 200
MAX_WEEK_HOURS = 168
LANGUAGE_CODES = {
    "de": "alemán",
    "en": "inglés",
    "es": "español",
    "fr": "francés",
    "it": "italiano",
    "pt": "portugués",
}


@dataclass(slots=True, frozen=True)
class Owner:
    role: str | None = None
    core_stack: tuple[str, ...] = ()
    other_stack: tuple[str, ...] = ()
    letter_language: str = POSTING_LANGUAGE
    languages: tuple[str, ...] = ()
    max_hours_per_week: float | None = None


OWNER_KEYS = tuple(Owner.__dataclass_fields__)


def _text(value: object, label: str) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > MAX_TEXT:
        raise ConfigError(
            f"{label} debe ser un texto no vacío de hasta {MAX_TEXT} caracteres",
            f"{label} must be a non-empty text of up to {MAX_TEXT} characters",
        )
    return text


def _text_list(value: object, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError(
            f"{label} debe ser una lista de textos", f"{label} must be a list of texts"
        )
    return tuple(_text(item, f"{label}[{i}]") for i, item in enumerate(value))


def _language(text: str, label: str) -> str:
    """Acepta el nombre del idioma o un código de los conocidos."""
    if len(text) > 2:
        return text
    if text.lower() not in LANGUAGE_CODES:
        raise ConfigError(
            f"{label}: {text!r} no es un código conocido "
            f"({', '.join(LANGUAGE_CODES)}); escribe el nombre del idioma",
            f"{label}: {text!r} is not a known code "
            f"({', '.join(LANGUAGE_CODES)}); write "
            "the name of the language",
        )
    return LANGUAGE_CODES[text.lower()]


def load_owner(raw: dict) -> Owner | None:
    """None si la clave no existe; con `owner:` vacío rigen los valores neutros."""
    if "owner" not in raw:
        return None
    section = raw["owner"]
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ConfigError(
            "owner debe ser un objeto YAML", "owner must be a YAML object"
        )
    unknown = [str(key) for key in section if key not in OWNER_KEYS]
    if unknown:
        raise ConfigError(
            f"claves desconocidas en owner: {', '.join(unknown)}; "
            f"usa {', '.join(OWNER_KEYS)}",
            f"unknown keys in owner: {', '.join(unknown)}; use {', '.join(OWNER_KEYS)}",
        )

    role = section.get("role")
    letter = section.get("letter_language")
    if letter is None:
        letter = POSTING_LANGUAGE
    letter = _text(letter, "owner.letter_language")
    if letter.lower() == POSTING_LANGUAGE:
        letter = POSTING_LANGUAGE
    else:
        letter = _language(letter, "owner.letter_language")

    hours = section.get("max_hours_per_week")
    if hours is not None and (
        type(hours) not in (int, float)
        or not math.isfinite(hours)
        or not 0 < hours <= MAX_WEEK_HOURS
    ):
        raise ConfigError(
            "owner.max_hours_per_week debe ser un número mayor que 0 y hasta "
            f"{MAX_WEEK_HOURS}",
            "owner.max_hours_per_week must be a number greater than 0 and up to "
            f"{MAX_WEEK_HOURS}",
        )

    return Owner(
        role=None if role is None else _text(role, "owner.role"),
        core_stack=_text_list(section.get("core_stack"), "owner.core_stack"),
        other_stack=_text_list(section.get("other_stack"), "owner.other_stack"),
        letter_language=letter,
        languages=tuple(
            _language(item, f"owner.languages[{i}]")
            for i, item in enumerate(
                _text_list(section.get("languages"), "owner.languages")
            )
        ),
        max_hours_per_week=hours,
    )
