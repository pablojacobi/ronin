"""Extracción determinista del correo de postulación, sin LLM."""

from __future__ import annotations

import re

EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Los espacios de antes, solo desde el primero: si no, se releen desde cada uno.
_SPACES = r"(?:(?<!\s)\s+)?"
_BRACKET_AT = re.compile(_SPACES + r"[\[\(\{]\s*(?:at|@)\s*[\]\)\}]\s*", re.IGNORECASE)
_BRACKET_DOT = re.compile(
    _SPACES + r"[\[\(\{]\s*(?:dot|\.)\s*[\]\)\}]\s*", re.IGNORECASE
)
_PLAIN_EMAIL = re.compile(
    r"(?<![\w.+-])([\w.+-]+)\s+at\s+([\w-]+(?:\s+dot\s+[\w-]+)+)", re.IGNORECASE
)
_PLAIN_DOT = re.compile(r"\s+dot\s+", re.IGNORECASE)
TLDS = frozenset(
    {
        "com",
        "net",
        "org",
        "io",
        "dev",
        "co",
        "me",
        "app",
        "ai",
        "xyz",
        "info",
        "biz",
        "us",
        "cl",
        "es",
        "uk",
        "de",
        "fr",
        "br",
        "mx",
        "ar",
        "pe",
        "tv",
        "gg",
        "ly",
        "sh",
        "site",
        "online",
        "tech",
        "store",
        "shop",
        "club",
        "pro",
        "name",
        "test",
    }
)


def _plain_replacement(match: re.Match[str]) -> str:
    domain = _PLAIN_DOT.sub(".", match.group(2))
    if domain.rsplit(".", 1)[-1].lower() not in TLDS:
        return match.group(0)
    return f"{match.group(1)}@{domain}"


def _deobfuscate(text: str) -> str:
    text = _BRACKET_AT.sub("@", text)
    text = _BRACKET_DOT.sub(".", text)
    return _PLAIN_EMAIL.sub(_plain_replacement, text)


def find_application_email(text: str | None) -> str | None:
    """Devuelve el primer correo de la publicación, directo u ofuscado."""
    if not text:
        return None
    match = EMAIL_RE.search(text)
    if match:
        return match.group(0)
    match = EMAIL_RE.search(_deobfuscate(text))
    return match.group(0) if match else None


def hide_emails(text: str, mark: str) -> str:
    """Cambia por `mark` cada correo, directo u ofuscado.

    Es para los sitios donde se postula en su página: Ronin escribe al primer correo
    que encuentra en un aviso.
    """
    hidden = EMAIL_RE.sub(mark, text)
    if find_application_email(hidden) is None:
        return hidden
    return EMAIL_RE.sub(mark, _deobfuscate(hidden))


__all__ = ["find_application_email", "hide_emails"]
