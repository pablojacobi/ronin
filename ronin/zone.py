"""Zona horaria de la máquina, para cuando ronin.yaml no la fija."""

from __future__ import annotations

import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

LOCALTIME = Path("/etc/localtime")
TIMEZONE_FILE = Path("/etc/timezone")
FALLBACK_ZONE = "UTC"
UNDETECTED = "no se pudo detectar la de la máquina"
_ZONEINFO_RE = re.compile(r"/zoneinfo[^/]*/(.+)$")


def is_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (OSError, ValueError, LookupError):
        return False
    return bool(name)


def _from_localtime() -> str:
    match = _ZONEINFO_RE.search(os.path.realpath(LOCALTIME))
    return match[1] if match else ""


def _from_file() -> str:
    try:
        return TIMEZONE_FILE.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def local_zone() -> tuple[str, str]:
    """Nombre IANA de la zona y de dónde salió."""
    for name, origin in (
        (os.environ.get("TZ", "").strip().removeprefix(":"), "variable TZ"),
        (_from_localtime(), str(LOCALTIME)),
        (_from_file(), str(TIMEZONE_FILE)),
    ):
        if is_zone(name):
            return name, origin
    return FALLBACK_ZONE, UNDETECTED
