"""Averiguar el chat id del dueño con un mensaje suyo al bot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

API_URL = "https://api.telegram.org"
TIMEOUT_SECONDS = 20.0
MAX_NAME = 80


class TelegramError(RuntimeError):
    """Sin la URL ni el texto original: los dos pueden traer el token."""

    def __init__(self, es: str, en: str, *, bad_token: bool = False) -> None:
        super().__init__(es)
        self.es = es
        self.en = en
        self.bad_token = bad_token


@dataclass(slots=True, frozen=True)
class Sender:
    chat_id: int
    name: str


def _name(user: dict) -> str:
    """El nombre lo elige quien escribe: solo pasan caracteres imprimibles."""
    parts = [str(user.get(key) or "") for key in ("first_name", "last_name")]
    if user.get("username"):
        parts.append(f"(@{user['username']})")
    text = "".join(c if c.isprintable() else " " for c in " ".join(parts))
    return " ".join(text.split())[:MAX_NAME] or "?"


def _result(response: httpx.Response, kind: type) -> Any:
    if response.status_code in {401, 404}:
        raise TelegramError(
            "Telegram no reconoce ese token",
            "Telegram does not recognize that token",
            bad_token=True,
        )
    if response.status_code == 409:
        raise TelegramError(
            "el bot ya está en uso por otro proceso o tiene un webhook: detenlo, o "
            "escribe tu chat id a mano",
            "the bot is already in use by another process or has a webhook: stop it, "
            "or type your chat id",
        )
    try:
        payload = response.json()
    except ValueError:
        payload = None
    result = payload.get("result") if isinstance(payload, dict) else None
    if response.status_code != 200 or not isinstance(result, kind):
        raise TelegramError(
            f"respuesta inesperada de Telegram (HTTP {response.status_code})",
            f"unexpected answer from Telegram (HTTP {response.status_code})",
        )
    return result


def _call(
    token: str, method: str, kind: type, transport: httpx.BaseTransport | None
) -> Any:
    try:
        with httpx.Client(transport=transport, timeout=TIMEOUT_SECONDS) as client:
            response = client.get(f"{API_URL}/bot{token}/{method}")
    except httpx.HTTPError as exc:
        name = type(exc).__name__
        raise TelegramError(
            f"no se pudo consultar Telegram ({name})",
            f"Telegram could not be reached ({name})",
        ) from None
    return _result(response, kind)


def verify_token(token: str, *, transport: httpx.BaseTransport | None = None) -> None:
    """Pregunta a Telegram por el bot; TelegramError si no lo confirma."""
    _call(token, "getMe", dict, transport)


def fetch_senders(
    token: str, *, transport: httpx.BaseTransport | None = None
) -> list[Sender]:
    """Quién le escribió al bot en privado, del más reciente al más antiguo.

    No confirma las actualizaciones: el bot las verá al arrancar.
    """
    senders: dict[int, Sender] = {}
    for update in reversed(_call(token, "getUpdates", list, transport)):
        message = update.get("message") if isinstance(update, dict) else None
        if not isinstance(message, dict):
            continue
        chat, user = message.get("chat") or {}, message.get("from") or {}
        if chat.get("type") == "private" and isinstance(chat.get("id"), int):
            senders.setdefault(chat["id"], Sender(chat["id"], _name(user)))
    return list(senders.values())
