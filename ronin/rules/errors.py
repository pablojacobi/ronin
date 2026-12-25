"""Errores de la rúbrica y del borrador."""

from __future__ import annotations

from ..errors import BilingualError
from .contact_text import contact_in_english


class RubricError(BilingualError, ValueError):
    pass


class DraftLengthError(RubricError):
    """Se puede solicitar una versión más corta sin cortar el texto."""


class DraftContactError(RubricError):
    """El borrador incluye contacto fuera del portal."""

    def __init__(
        self,
        message: str,
        en: str = "",
        *,
        kind: str | None = None,
        fragment: str | None = None,
    ) -> None:
        super().__init__(message, en or contact_in_english(message))
        self.kind = kind
        self.fragment = fragment


class DraftUnusableError(DraftContactError):
    """Tras quitar las frases con contacto no queda una carta utilizable."""
