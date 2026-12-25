"""Bolsa de trabajo de python.org: feed RSS."""

from __future__ import annotations

import re
from typing import Any

from defusedxml.ElementTree import fromstring

from ..http import Http
from .base import Capability, Portal, PortalInfo
from .parsing import CONTRACT_RE, html_to_text

PYTHONORG_FEED_URL = "https://www.python.org/jobs/feed/rss/"
_REMOTE_RE = re.compile(r"\bremote\b|telecommut", re.IGNORECASE)


def _pythonorg_is_contract(text: str) -> bool:
    return bool(CONTRACT_RE.search(text))


def parse_pythonorg_feed(
    xml_text: str, *, contract_only: bool = True
) -> list[dict[str, Any]]:
    """Lee el RSS de python.org. Sin fecha por ítem: se deduplica por enlace."""
    root = fromstring(xml_text)
    jobs: list[dict[str, Any]] = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        job_id = guid or link
        if not job_id:
            continue
        title = (item.findtext("title") or "").strip()
        description = html_to_text(item.findtext("description"))
        haystack = f"{title}\n{description}"
        if not _REMOTE_RE.search(haystack):
            continue
        if contract_only and not _pythonorg_is_contract(haystack):
            continue
        jobs.append(
            {
                "id": job_id,
                "title": title[:120],
                "url": link or guid,
                "description": description,
                "created_at": None,
            }
        )
    return jobs


async def fetch_pythonorg(http: Http, config: dict) -> list[dict[str, Any]]:
    url = str(config.get("url") or PYTHONORG_FEED_URL)
    contract_only = bool(config.get("contract_only", True))
    return parse_pythonorg_feed(await http.get_text(url), contract_only=contract_only)


class PythonOrg(Portal):
    info = PortalInfo(
        name="pythonorg",
        label="python.org Jobs",
        homepage="https://www.python.org/jobs/",
        hosts=("python.org",),
        capabilities=frozenset({Capability.SEARCH}),
        config_help="url, contract_only",
        config_keys={"url": "text", "contract_only": "bool"},
    )

    async def fetch(self) -> list[dict[str, Any]]:
        return await fetch_pythonorg(self.ctx.http, self.ctx.config)
