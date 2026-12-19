"""Textos de interfaz: español por defecto, inglés para el modo demo."""

from __future__ import annotations

from .config import Settings

DEFAULT_UI_LANGUAGE = "es"
UI_LANGUAGES = frozenset({"es", "en"})


def tr(settings: Settings, es: str, en: str, **values: object) -> str:
    text = en if settings.ui_language == "en" else es
    return text.format(**values) if values else text


__all__ = ["DEFAULT_UI_LANGUAGE", "UI_LANGUAGES", "tr"]
