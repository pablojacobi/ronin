"""Himalayas: búsqueda por API pública."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import quote

from ..errors import BilingualText
from ..http import Http, HttpError
from .base import Capability, Portal, PortalInfo
from .parsing import epoch_time, external_job, pay_terms

logger = logging.getLogger(__name__)

HIMALAYAS_SEARCH_URL = (
    "https://himalayas.app/jobs/api/search"
    "?q={query}&employment_type=Contractor&sort=recent"
)
HIMALAYAS_DEFAULT_QUERIES = ["python", "fastapi", "django", "typescript", "llm"]


def parse_himalayas(payload: dict, language: str = "es") -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for raw in payload.get("jobs") or []:
        if not isinstance(raw, dict):
            continue
        pay = pay_terms(
            raw.get("currency"),
            raw.get("minSalary"),
            raw.get("maxSalary"),
            raw.get("salaryPeriod"),
            language,
        )
        job = external_job(
            job_id=str(raw.get("guid") or ""),
            title=raw.get("title"),
            url=raw.get("applicationLink"),
            description=raw.get("description") or raw.get("excerpt"),
            created=epoch_time(raw.get("pubDate")),
            pay=pay,
        )
        if job is not None:
            jobs.append(job)
    return jobs


async def fetch_himalayas(
    http: Http, config: dict, language: str = "es"
) -> list[dict[str, Any]]:
    queries = config.get("queries") or HIMALAYAS_DEFAULT_QUERIES
    jobs: list[dict[str, Any]] = []
    seen: set[str] = set()
    failures: list[Exception] = []
    for query in queries:
        url = HIMALAYAS_SEARCH_URL.format(query=quote(str(query), safe=""))
        try:
            parsed = parse_himalayas(json.loads(await http.get_text(url)), language)
        except (HttpError, ValueError) as exc:
            logger.warning("búsqueda Himalayas falló: %s", type(exc).__name__)
            failures.append(exc)
            continue
        for job in parsed:
            if job["id"] in seen:
                continue
            seen.add(job["id"])
            jobs.append(job)
    if failures and len(failures) == len(queries):
        raise failures[-1]
    return jobs


class Himalayas(Portal):
    info = PortalInfo(
        name="himalayas",
        label="Himalayas",
        homepage="https://himalayas.app",
        hosts=("himalayas.app",),
        attribution=BilingualText(
            "Fuente: Himalayas (himalayas.app)",
            "Source: Himalayas (himalayas.app)",
        ),
        capabilities=frozenset({Capability.SEARCH}),
        config_help="queries",
        config_keys={"queries": "texts"},
        card_only=True,
    )

    async def fetch(self) -> list[dict[str, Any]]:
        return await fetch_himalayas(self.ctx.http, self.ctx.config, self.ctx.language)
