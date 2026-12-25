"""We Work Remotely: feeds RSS por categoría."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from ..http import Http, HttpError
from .base import Capability, Portal, PortalInfo
from .parsing import CONTRACT_RE, html_to_text

logger = logging.getLogger(__name__)

WWR_DEFAULT_FEEDS = [
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
]
WWR_ALL_FEED = "https://weworkremotely.com/remote-jobs.rss"
"""Todas las categorías: lo que escribe `ronin setup`, para cualquier oficio."""


def _wwr_type(item: ElementTree.Element) -> str:
    for tag in ("type", "category"):
        value = item.findtext(tag)
        if value:
            return value.strip()
    return ""


def _wwr_is_contract(item: ElementTree.Element) -> bool:
    kind = _wwr_type(item)
    if kind:
        low = kind.lower()
        return "contract" in low or "freelance" in low
    haystack = " ".join(
        filter(None, [item.findtext("title"), item.findtext("description")])
    )
    return bool(CONTRACT_RE.search(haystack))


def _parse_rss_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_wwr_feed(xml_text: str, *, contract_only: bool) -> list[dict[str, Any]]:
    root = fromstring(xml_text)
    jobs: list[dict[str, Any]] = []
    for item in root.iter("item"):
        if contract_only and not _wwr_is_contract(item):
            continue
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        job_id = guid or link
        if not job_id:
            continue
        title = (item.findtext("title") or "").strip()
        description = html_to_text(item.findtext("description"))
        published = _parse_rss_time(item.findtext("pubDate"))
        jobs.append(
            {
                "id": job_id,
                "title": title[:120],
                "url": link or guid,
                "description": description,
                "created_at": published.isoformat() if published else None,
            }
        )
    return jobs


def _wwr_slug(feed: str) -> str:
    """Categoría del feed, sin host ni query, para no registrar la URL."""
    name = urlsplit(feed).path.rstrip("/").rsplit("/", 1)[-1]
    return name.removesuffix(".rss") or "?"


async def fetch_wwr(http: Http, config: dict) -> list[dict[str, Any]]:
    feeds = config.get("feeds") or WWR_DEFAULT_FEEDS
    contract_only = bool(config.get("contract_only", True))
    jobs: list[dict[str, Any]] = []
    seen: set[str] = set()
    failures: list[Exception] = []
    for feed in feeds:
        try:
            parsed = parse_wwr_feed(
                await http.get_text(str(feed)), contract_only=contract_only
            )
        except (HttpError, ElementTree.ParseError, DefusedXmlException) as exc:
            logger.warning(
                "feed WWR %s falló: %s", _wwr_slug(str(feed)), type(exc).__name__
            )
            failures.append(exc)
            continue
        for job in parsed:
            if job["id"] in seen:
                continue
            seen.add(job["id"])
            jobs.append(job)
    if failures and len(failures) == len(feeds):
        raise failures[-1]
    return jobs


class WeWorkRemotely(Portal):
    info = PortalInfo(
        name="wwr",
        label="We Work Remotely",
        homepage="https://weworkremotely.com",
        hosts=("weworkremotely.com",),
        capabilities=frozenset({Capability.SEARCH}),
        config_help="feeds, contract_only",
        config_keys={"feeds": "texts", "contract_only": "bool"},
    )

    async def fetch(self) -> list[dict[str, Any]]:
        return await fetch_wwr(self.ctx.http, self.ctx.config)
