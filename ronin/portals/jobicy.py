"""Jobicy: API pública."""

from __future__ import annotations

import json
from typing import Any

from ..errors import BilingualText
from ..http import Http
from .base import Capability, Portal, PortalInfo
from .parsing import external_job, parse_iso_time, pay_terms

JOBICY_URL = "https://jobicy.com/api/jobs?count=100&type=contract"


def _jobicy_is_contract(raw: dict) -> bool:
    values = list(raw.get("jobTypeSlugs") or []) + list(raw.get("jobType") or [])
    return any(
        "contract" in str(value).lower() or "freelanc" in str(value).lower()
        for value in values
    )


def parse_jobicy(
    payload: dict, *, contract_only: bool = True, language: str = "es"
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for raw in payload.get("jobs") or []:
        if not isinstance(raw, dict):
            continue
        if contract_only and not _jobicy_is_contract(raw):
            continue
        pay = pay_terms(
            raw.get("salaryCurrency"),
            raw.get("salaryMin"),
            raw.get("salaryMax"),
            raw.get("salaryPeriod"),
            language,
        )
        job = external_job(
            job_id=str(raw.get("id") or raw.get("jobSlug") or ""),
            title=raw.get("jobTitle"),
            url=raw.get("url"),
            description=raw.get("jobDescription") or raw.get("jobExcerpt"),
            created=parse_iso_time(raw.get("pubDate")),
            pay=pay,
        )
        if job is not None:
            jobs.append(job)
    return jobs


async def fetch_jobicy(
    http: Http, config: dict, language: str = "es"
) -> list[dict[str, Any]]:
    url = str(config.get("url") or JOBICY_URL)
    contract_only = bool(config.get("contract_only", True))
    payload = json.loads(await http.get_text(url))
    return parse_jobicy(payload, contract_only=contract_only, language=language)


class Jobicy(Portal):
    info = PortalInfo(
        name="jobicy",
        label="Jobicy",
        homepage="https://jobicy.com",
        hosts=("jobicy.com",),
        attribution=BilingualText(
            "Fuente: Jobicy (jobicy.com)",
            "Source: Jobicy (jobicy.com)",
        ),
        capabilities=frozenset({Capability.SEARCH}),
        config_help="url, contract_only",
        config_keys={"url": "text", "contract_only": "bool"},
        card_only=True,
    )

    async def fetch(self) -> list[dict[str, Any]]:
        return await fetch_jobicy(self.ctx.http, self.ctx.config, self.ctx.language)
