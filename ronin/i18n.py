"""Textos de interfaz: español por defecto, inglés con `ui_language: en`."""

from __future__ import annotations

from typing import Protocol

from .errors import english

DEFAULT_UI_LANGUAGE = "es"
UI_LANGUAGES = frozenset({"es", "en"})


class HasLanguage(Protocol):
    ui_language: str


class Language:
    """Lo único que `tr()` mira, para cuando no hay `Settings`."""

    def __init__(self, ui_language: str = DEFAULT_UI_LANGUAGE) -> None:
        self.ui_language = ui_language


def both(es: str, en: str) -> str:
    """Los dos idiomas, para cuando todavía no se sabe cuál usa el dueño."""
    return f"{es} / {en}"


def command(args: str) -> str:
    """Un comando de Ronin tal como se escribe en la terminal, para los mensajes.

    Es el único lugar que dice cómo se corre: tras `uv sync`, `ronin` a secas solo
    existe dentro del entorno del proyecto.
    """
    return f"uv run ronin {args}"


def tr(settings: HasLanguage, es: str, en: str, **values: object) -> str:
    text = en if settings.ui_language == "en" else es
    return text.format(**values) if values else text


def localized(settings: HasLanguage, value: object) -> str:
    """Un error o un `BilingualText` en el idioma del dueño."""
    return english(value) if settings.ui_language == "en" else str(value)


__all__ = [
    "DEFAULT_UI_LANGUAGE",
    "HasLanguage",
    "Language",
    "UI_LANGUAGES",
    "both",
    "command",
    "localized",
    "tr",
]
