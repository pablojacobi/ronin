"""Interfaz mínima de notificación (Telegram en producción, fake en tests)."""

from __future__ import annotations

from typing import Protocol


class Notifier(Protocol):
    async def send(
        self,
        text: str,
        buttons: list[list[tuple[str, str]]] | None = None,
        url_buttons: list[tuple[str, str]] | None = None,
    ) -> int | None: ...
