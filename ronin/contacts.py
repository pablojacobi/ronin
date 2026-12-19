"""Extracción determinista del correo de postulación, sin LLM."""

from __future__ import annotations

import re

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_BRACKET_AT = re.compile(r"\s*[\[\(\{]\s*(?:at|@)\s*[\]\)\}]\s*", re.IGNORECASE)
_BRACKET_DOT = re.compile(r"\s*[\[\(\{]\s*(?:dot|\.)\s*[\]\)\}]\s*", re.IGNORECASE)
_PLAIN_EMAIL = re.compile(
    r"([\w.+-]+)\s+at\s+([\w-]+(?:\s+dot\s+[\w-]+)+)", re.IGNORECASE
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


__all__ = ["find_application_email"]
