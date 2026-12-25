"""Textos y errores en los dos idiomas de la interfaz, sin saber cuál usa el dueño."""

from __future__ import annotations


class BilingualText(str):
    """Texto en español que lleva su versión en inglés."""

    en: str

    def __new__(cls, es: str, en: str = "") -> BilingualText:
        self = super().__new__(cls, es)
        self.en = en or str(es)
        return self


class BilingualError(RuntimeError):
    """Un error que puede llegar al dueño, con su texto en español y en inglés.

    `str(exc)` es siempre el español, que es lo que va al log. Lo que lee el dueño
    pasa por `i18n.localized()`. Sin `en`, los dos idiomas usan el mismo texto.
    """

    def __init__(self, es: object = "", en: str = "") -> None:
        super().__init__(es)
        # Sin convertirlo aquí: lo que ponga un portal puede fallar al leerse.
        self.en = en or (es if isinstance(es, str) else "")


class ConfigError(BilingualError):
    pass


def english(value: object) -> str:
    """El texto en inglés de un error o de un texto, o el único que tenga."""
    return getattr(value, "en", "") or str(value)
