"""Perfil del dueño, portafolio y enlaces permitidos."""

from __future__ import annotations

import re
from pathlib import Path

from ..errors import ConfigError
from ..reading import read_text
from .files import _load_yaml

CONTACT_CHANNEL_DOMAINS = frozenset(
    {
        "linkedin.com",
        "wa.me",
        "whatsapp.com",
        "t.me",
        "telegram.me",
        "telegram.org",
        "calendly.com",
        "cal.com",
        "zoom.us",
        "meet.google.com",
        "teams.microsoft.com",
        "skype.com",
        "discord.gg",
        "discord.com",
        "facebook.com",
        "m.me",
        "instagram.com",
        "x.com",
        "twitter.com",
    }
)


def _link_host(value: str) -> str:
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", value.strip(), flags=re.I)
    host = re.sub(r"^www\.", "", host, flags=re.I)
    host = re.split(r"[/?#]", host, maxsplit=1)[0]
    host = host.rsplit("@", 1)[-1]
    host = host.split(":", 1)[0]
    return host.strip(".").lower()


def contact_channel(value: str) -> str | None:
    host = _link_host(value)
    if not host:
        return None
    labels = host.rsplit(".", 3)
    for count in (2, 3):
        domain = ".".join(labels[-count:])
        if domain in CONTACT_CHANNEL_DOMAINS:
            return domain
    return None


def _parse_allowed_links(
    block: dict, label: str, *, reject_contact_channels: bool = True
) -> list[str]:
    raw_links = block.get("allowed_links") or []
    if not isinstance(raw_links, list) or not all(
        isinstance(link, str) and link.strip() for link in raw_links
    ):
        raise ConfigError(
            f"{label}.allowed_links debe ser una lista de URLs",
            f"{label}.allowed_links must be a list of URLs",
        )
    links = [link.strip() for link in raw_links]
    for link in links:
        if not link.lower().startswith(("http://", "https://")):
            raise ConfigError(
                f"{label}.allowed_links: {link!r} debe empezar con http:// o https://",
                f"{label}.allowed_links: {link!r} must start with http:// or https://",
            )
        if reject_contact_channels and contact_channel(link):
            raise ConfigError(
                f"{label}.allowed_links: {link!r} es un canal de contacto "
                "y no se permite",
                f"{label}.allowed_links: {link!r} is a contact channel and is "
                "not allowed",
            )
    return links


def load_portfolio(path: Path) -> dict[str, str]:
    """Only the owner can register project IDs, never a job or draft."""
    projects = _load_yaml(path)
    if len(projects) > 8:
        raise ConfigError(
            "portfolio.yaml admite hasta ocho proyectos",
            "portfolio.yaml accepts up to eight projects",
        )
    for uid, label in projects.items():
        if not isinstance(uid, str) or not re.fullmatch(r"[0-9]{1,24}", uid):
            raise ConfigError(
                "portfolio.yaml requiere IDs numéricos entre comillas",
                "portfolio.yaml needs numeric IDs in quotes",
            )
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 42:
            raise ConfigError(
                "portfolio.yaml requiere títulos de 1 a 42 caracteres",
                "portfolio.yaml needs titles of 1 to 42 characters",
            )
    return projects


def load_profile(path: Path, *, required: bool = False) -> str:
    """Con `required`, un perfil vacío también es un error."""
    try:
        text = read_text(path).strip()
    except FileNotFoundError as exc:
        raise ConfigError(
            f"falta {path}; copia config/profile.example.md y completalo",
            f"{path} is missing; copy config/profile.example.md and fill it in",
        ) from exc
    if required and not text:
        raise ConfigError(
            f"{path} está vacío; describe hechos reales del dueño",
            f"{path} is empty; describe real facts about the owner",
        )
    return text
