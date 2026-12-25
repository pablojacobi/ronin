"""Hacker News: hilos mensuales «Who is hiring» y «Freelancer?»."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from ..http import Http
from .base import Capability, Portal, PortalInfo
from .parsing import CONTRACT_RE, html_to_text

HN_SEARCH_URL = (
    "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring"
)
HN_ITEM_URL = "https://hn.algolia.com/api/v1/items/{id}"
HN_THREAD_TITLES = {
    "freelancer": "freelancer? seeking freelancer",
    "hiring": "who is hiring",
}
_SEEKING_WORK_RE = re.compile(r"^\s*SEEKING\s+WORK\b", re.IGNORECASE)
_LOCATION_RE = re.compile(r"^\s*location\s*:", re.IGNORECASE | re.MULTILINE)
_WILLING_RE = re.compile(
    r"^\s*willing\s+to\s+relocate\s*:", re.IGNORECASE | re.MULTILINE
)


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _hn_title(text: str) -> str:
    first = _first_line(text)
    parts = [part.strip() for part in first.split("|") if part.strip()]
    if parts and parts[0].upper().startswith("SEEKING FREELANCER"):
        parts = parts[1:]
    title = parts[0] if parts else first
    return (title or first)[:120]


def parse_hn_thread(payload: dict, kind: str) -> list[dict[str, Any]]:
    """Convierte los comentarios de nivel superior de un hilo en jobs."""
    jobs: list[dict[str, Any]] = []
    for comment in payload.get("children") or []:
        if not isinstance(comment, dict):
            continue
        text = html_to_text(comment.get("text"))
        if not text:
            continue
        job_id = str(comment.get("id") or "")
        if not job_id:
            continue
        jobs.append(
            {
                "id": job_id,
                "kind": kind,
                "title": _hn_title(text),
                "url": f"https://news.ycombinator.com/item?id={job_id}",
                "description": text,
                "created_at": comment.get("created_at"),
            }
        )
    return jobs


def _hn_is_self_post(text: str) -> bool:
    """True si es un freelancer ofreciéndose, no un cliente."""
    if _SEEKING_WORK_RE.match(text):
        return True
    return bool(_LOCATION_RE.search(text) and _WILLING_RE.search(text))


def prefilter_hn(
    jobs: list[dict[str, Any]], *, contract_only: bool = True
) -> tuple[list[dict[str, Any]], int]:
    """Filtro determinista previo al puntaje: devuelve (conservados, descartados)."""
    kept: list[dict[str, Any]] = []
    dropped = 0
    for job in jobs:
        text = job.get("description") or ""
        kind = str(job.get("kind") or "hiring")
        if _hn_is_self_post(text):
            dropped += 1
            continue
        if kind == "freelancer":
            if not text.upper().startswith("SEEKING FREELANCER"):
                dropped += 1
                continue
        elif contract_only and not CONTRACT_RE.search(text):
            dropped += 1
            continue
        kept.append(job)
    return kept, dropped


def _parse_hn_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _find_thread(http: Http, kind: str) -> str | None:
    payload = json.loads(await http.get_text(HN_SEARCH_URL))
    needle = HN_THREAD_TITLES.get(kind)
    if not needle:
        return None
    best: tuple[datetime, str] | None = None
    for hit in payload.get("hits") or []:
        title = str(hit.get("title") or "")
        if needle not in title.lower():
            continue
        created = _parse_hn_time(hit.get("created_at")) or datetime.min.replace(
            tzinfo=UTC
        )
        thread_id = str(hit.get("objectID") or hit.get("id") or "")
        if thread_id and (best is None or created > best[0]):
            best = (created, thread_id)
    return best[1] if best else None


async def fetch_hn(http: Http, config: dict) -> list[dict[str, Any]]:
    kinds = config.get("threads") or ["hiring"]
    jobs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for kind in kinds:
        thread_id = await _find_thread(http, str(kind))
        if not thread_id:
            continue
        payload = json.loads(await http.get_text(HN_ITEM_URL.format(id=thread_id)))
        for job in parse_hn_thread(payload, str(kind)):
            if job["id"] in seen:
                continue
            seen.add(job["id"])
            jobs.append(job)
    return jobs


class HackerNews(Portal):
    info = PortalInfo(
        name="hn",
        label="Hacker News",
        homepage="https://news.ycombinator.com",
        hosts=("news.ycombinator.com",),
        capabilities=frozenset({Capability.SEARCH}),
        config_help="threads (hiring, freelancer), contract_only",
        config_keys={"threads": "texts", "contract_only": "bool"},
    )

    async def fetch(self) -> list[dict[str, Any]]:
        return await fetch_hn(self.ctx.http, self.ctx.config)

    def prefilter(self, jobs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        contract_only = bool(self.ctx.config.get("contract_only", True))
        return prefilter_hn(jobs, contract_only=contract_only)
