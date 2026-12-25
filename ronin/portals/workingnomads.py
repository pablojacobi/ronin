"""Working Nomads: API pública."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..errors import BilingualText
from ..http import Http
from .base import Capability, Portal, PortalInfo
from .parsing import epoch_time, external_job, html_to_text, parse_iso_time

logger = logging.getLogger(__name__)

WORKINGNOMADS_URL = "https://www.workingnomads.com/api/exposed_jobs/"
_WORKINGNOMADS_TERMS = ("contract", "contractor", "freelance", "part-time", "part time")


def _workingnomads_category(raw: dict) -> str:
    return str(raw.get("category_name") or raw.get("category") or "").strip()


def _workingnomads_terms(raw: dict) -> str:
    fields = [
        raw.get("job_type"),
        raw.get("type"),
        raw.get("contract_type"),
        raw.get("tags"),
        raw.get("title"),
        raw.get("job_title"),
        html_to_text(raw.get("description") or raw.get("job_description")),
    ]
    return " ".join(str(value) for value in fields if value).lower()


def _workingnomads_is_contract(raw: dict) -> bool:
    haystack = _workingnomads_terms(raw)
    return any(term in haystack for term in _WORKINGNOMADS_TERMS)


def _workingnomads_company(raw: dict) -> str:
    return str(raw.get("company_name") or raw.get("company") or "").strip().lower()


def _workingnomads_max_per_company(config: dict) -> int:
    raw = config.get("max_per_company", 2)
    if raw is None:
        return 2
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.warning("workingnomads max_per_company inválido (%r); se usa 2", raw)
        return 2


def _stable_url(value: Any) -> str:
    """URL sin query ni barra final, para usarla como id estable."""
    text = str(value or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def _published_time(*values: Any) -> datetime | None:
    for value in values:
        if isinstance(value, str):
            parsed = parse_iso_time(value)
            if parsed is not None:
                return parsed
        parsed = epoch_time(value)
        if parsed is not None:
            return parsed
    return None


def parse_workingnomads(
    payload: Any,
    *,
    categories: list[str] | None = None,
    contract_only: bool = True,
    max_per_company: int = 2,
    max_age_hours: float | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Lee /api/exposed_jobs/. La API no publica un id: se usa la URL como id
    estable. Los nombres de campo son defensivos."""
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = payload.get("jobs") or []
    else:
        rows = []
    wanted = {
        str(item).strip().lower() for item in categories or [] if str(item).strip()
    }
    current = now or datetime.now(UTC)
    oldest = (
        current - timedelta(hours=max_age_hours) if max_age_hours is not None else None
    )
    candidates: list[tuple[datetime | None, str, dict[str, Any]]] = []
    seen: set[str] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        if wanted and _workingnomads_category(raw).lower() not in wanted:
            continue
        if contract_only and not _workingnomads_is_contract(raw):
            continue
        url = _stable_url(raw.get("url") or raw.get("apply_url") or raw.get("link"))
        if not url or url in seen:
            continue
        seen.add(url)
        created = _published_time(
            raw.get("pub_date"),
            raw.get("published_at"),
            raw.get("date"),
        )
        if oldest is not None and created is not None and created < oldest:
            continue
        candidates.append((created, _workingnomads_company(raw), raw))
    candidates.sort(
        key=lambda item: item[0] or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    jobs: list[dict[str, Any]] = []
    per_company: dict[str, int] = {}
    for created, company, raw in candidates:
        if max_per_company > 0 and company:
            kept = per_company.get(company, 0)
            if kept >= max_per_company:
                continue
            per_company[company] = kept + 1
        url = _stable_url(raw.get("url") or raw.get("apply_url") or raw.get("link"))
        job = external_job(
            job_id=url,
            title=raw.get("title") or raw.get("job_title"),
            url=url,
            description=raw.get("description") or raw.get("job_description"),
            created=created,
        )
        if job is not None:
            jobs.append(job)
    return jobs


async def fetch_workingnomads(http: Http, config: dict) -> list[dict[str, Any]]:
    url = str(config.get("url") or WORKINGNOMADS_URL)
    categories = config.get("categories") or []
    contract_only = bool(config.get("contract_only", True))
    max_per_company = _workingnomads_max_per_company(config)
    max_age_hours = config.get("max_age_hours")
    if max_age_hours is not None:
        try:
            max_age_hours = float(max_age_hours)
        except (TypeError, ValueError):
            logger.warning(
                "workingnomads max_age_hours inválido (%r); sin filtro de edad",
                max_age_hours,
            )
            max_age_hours = None
    payload = json.loads(await http.get_text(url))
    return parse_workingnomads(
        payload,
        categories=categories,
        contract_only=contract_only,
        max_per_company=max_per_company,
        max_age_hours=max_age_hours,
    )


class WorkingNomads(Portal):
    info = PortalInfo(
        name="workingnomads",
        label="Working Nomads",
        homepage="https://www.workingnomads.com",
        hosts=("workingnomads.com",),
        attribution=BilingualText(
            "Fuente: Working Nomads (workingnomads.com)",
            "Source: Working Nomads (workingnomads.com)",
        ),
        capabilities=frozenset({Capability.SEARCH}),
        config_help="url, categories, contract_only, max_per_company",
        config_keys={
            "url": "text",
            "categories": "texts",
            "contract_only": "bool",
            "max_per_company": "number",
        },
        card_only=True,
    )

    async def fetch(self) -> list[dict[str, Any]]:
        return await fetch_workingnomads(self.ctx.http, self.ctx.config)
