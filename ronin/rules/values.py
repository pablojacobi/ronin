"""Lectura de valores sueltos de jobs y rúbrica."""

from __future__ import annotations

from typing import Any


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
