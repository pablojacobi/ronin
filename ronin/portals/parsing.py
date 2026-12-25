"""Ayudas de lectura que usan dos o más portales."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import httpx

from ..http import HttpError
from ..pricing import amount_text
from .base import PortalContext, PortalRateLimited, known_wait

_PERIOD_LABELS = {
    "hourly": ("hora", "hour"),
    "monthly": ("mes", "month"),
    "annual": ("año", "year"),
    "yearly": ("año", "year"),
}
CONTRACT_RE = re.compile(
    r"contract|freelanc|part[\s-]?time|hourly|per\s+hour"
    r"|\$\s?\d[\d.,]*\s*(?:[-–]\s*\d[\d.,]*\s*)?/\s*h",
    re.IGNORECASE,
)


class _TextExtractor(HTMLParser):
    _BREAKS = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    lines = [line.strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _money(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def pay_terms(
    currency: Any, minimum: Any, maximum: Any, period: Any, language: str = "es"
) -> tuple[str | None, str | None, str | None]:
    """Traduce el pago publicado a (job_type, budget, nota para el texto)."""
    low = _money(minimum)
    high = _money(maximum)
    if low is None and high is None:
        return None, None, None
    cur = str(currency or "").strip().upper()
    en = language == "en"
    labels = _PERIOD_LABELS.get(str(period or "").strip().lower())
    if low is not None and high is not None:
        amount = f"{amount_text(low)}-{amount_text(high)}"
    else:
        amount = amount_text(low if low is not None else high)
    note = f"{'Posted pay' if en else 'Pago publicado'}: {cur or '?'} {amount}"
    if labels:
        note += f"/{labels[en]}"
    note += "."
    job_type = None
    budget = None
    if str(period or "").strip().lower() == "hourly" and cur == "USD":
        job_type = "hourly"
        budget = f"{amount} USD/hr"
    return job_type, budget, note


def external_job(
    *,
    job_id: str,
    title: Any,
    url: Any,
    description: Any,
    created: datetime | None,
    pay: tuple[str | None, str | None, str | None] = (None, None, None),
) -> dict[str, Any] | None:
    if not job_id or not url:
        return None
    job_type, budget, note = pay
    text = html_to_text(description)
    if note:
        text = f"{text}\n\n{note}".strip()
    job: dict[str, Any] = {
        "id": job_id,
        "title": str(title or "").strip()[:120],
        "url": str(url),
        "description": text,
        "created_at": created.isoformat() if created else None,
    }
    if job_type:
        job["job_type"] = job_type
        job["budget"] = budget
    return job


def epoch_time(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return None
    if stamp > 1e12:
        stamp /= 1000.0
    return datetime.fromtimestamp(stamp, UTC)


def parse_iso_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


BLOCKED_UNTIL_KEY = "blocked_until"
MAX_BLOCK_SECONDS = 86400.0


def _rate_limited(label: str, wait: float) -> PortalRateLimited:
    return PortalRateLimited(
        f"{label} pide esperar antes de otra consulta",
        f"{label} asks to wait before another request",
        wait_seconds=wait,
    )


async def get_politely(
    ctx: PortalContext,
    url: str,
    label: str,
    *,
    limit_statuses: tuple[int, ...] = (429,),
    default_wait: float = 900.0,
) -> str:
    """Descarga `url` y, si el sitio pide esperar, no vuelve a llamarlo hasta entonces.

    La espera es la de `Retry-After` en segundos o `default_wait`, con tope de un día.
    Se guarda en `ctx.store`: también la respetan el comando manual y un reinicio.
    """
    until = parse_iso_time(ctx.store.get(BLOCKED_UNTIL_KEY))
    left = (until - ctx.clock()).total_seconds() if until else 0.0
    if left > 0:
        blocked = _rate_limited(label, left)
        blocked.local = True
        raise blocked
    try:
        return await ctx.http.get_text(url)
    except HttpError as exc:
        cause = exc.__cause__
        if (
            not isinstance(cause, httpx.HTTPStatusError)
            or cause.response.status_code not in limit_statuses
        ):
            raise
        asked = known_wait(cause.response.headers.get("Retry-After"))
        wait = min(default_wait if asked is None else asked, MAX_BLOCK_SECONDS)
        ctx.store.set(
            BLOCKED_UNTIL_KEY, (ctx.clock() + timedelta(seconds=wait)).isoformat()
        )
        raise _rate_limited(label, wait) from exc
