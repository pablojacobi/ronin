"""Fuentes externas de solo lectura: HN, WWR, Himalayas, Jobicy y python.org."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit
from xml.etree import ElementTree

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from .http import Http, HttpError

logger = logging.getLogger(__name__)

HN_SEARCH_URL = (
    "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring"
)
HN_ITEM_URL = "https://hn.algolia.com/api/v1/items/{id}"
HN_THREAD_TITLES = {
    "freelancer": "freelancer? seeking freelancer",
    "hiring": "who is hiring",
}
WWR_DEFAULT_FEEDS = [
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
]
HIMALAYAS_SEARCH_URL = (
    "https://himalayas.app/jobs/api/search"
    "?q={query}&employment_type=Contractor&sort=recent"
)
HIMALAYAS_DEFAULT_QUERIES = ["python", "fastapi", "django", "typescript", "llm"]
JOBICY_URL = "https://jobicy.com/api/jobs?count=100&type=contract"
WORKINGNOMADS_URL = "https://www.workingnomads.com/api/exposed_jobs/"
PYTHONORG_FEED_URL = "https://www.python.org/jobs/feed/rss/"
_PERIOD_LABELS = {"hourly": "hora", "monthly": "mes", "annual": "año", "yearly": "año"}

_REMOTE_RE = re.compile(r"\bremote\b|telecommut", re.IGNORECASE)
_CONTRACT_RE = re.compile(
    r"contract|freelanc|part[\s-]?time|hourly|per\s+hour"
    r"|\$\s?\d[\d.,]*\s*(?:[-–]\s*\d[\d.,]*\s*)?/\s*h",
    re.IGNORECASE,
)
_SEEKING_WORK_RE = re.compile(r"^\s*SEEKING\s+WORK\b", re.IGNORECASE)
_LOCATION_RE = re.compile(r"^\s*location\s*:", re.IGNORECASE | re.MULTILINE)
_WILLING_RE = re.compile(
    r"^\s*willing\s+to\s+relocate\s*:", re.IGNORECASE | re.MULTILINE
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
        elif contract_only and not _CONTRACT_RE.search(text):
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
    return bool(_CONTRACT_RE.search(haystack))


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


def _money(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pay(
    currency: Any, minimum: Any, maximum: Any, period: Any
) -> tuple[str | None, str | None, str | None]:
    """Traduce el pago publicado a (job_type, budget, nota para el texto)."""
    low = _money(minimum)
    high = _money(maximum)
    if low is None and high is None:
        return None, None, None
    cur = str(currency or "").strip().upper()
    label = _PERIOD_LABELS.get(str(period or "").strip().lower(), "")
    if low is not None and high is not None:
        amount = f"{low:g}-{high:g}"
    else:
        amount = f"{low if low is not None else high:g}"
    note = f"Pago publicado: {cur or '?'} {amount}"
    if label:
        note += f"/{label}"
    note += "."
    job_type = None
    budget = None
    if str(period or "").strip().lower() == "hourly" and cur == "USD":
        job_type = "hourly"
        budget = f"{amount} USD/hr"
    return job_type, budget, note


def _external_job(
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


def _epoch_time(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return None
    if stamp > 1e12:
        stamp /= 1000.0
    return datetime.fromtimestamp(stamp, UTC)


def parse_himalayas(payload: dict) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for raw in payload.get("jobs") or []:
        if not isinstance(raw, dict):
            continue
        pay = _pay(
            raw.get("currency"),
            raw.get("minSalary"),
            raw.get("maxSalary"),
            raw.get("salaryPeriod"),
        )
        job = _external_job(
            job_id=str(raw.get("guid") or ""),
            title=raw.get("title"),
            url=raw.get("applicationLink"),
            description=raw.get("description") or raw.get("excerpt"),
            created=_epoch_time(raw.get("pubDate")),
            pay=pay,
        )
        if job is not None:
            jobs.append(job)
    return jobs


async def fetch_himalayas(http: Http, config: dict) -> list[dict[str, Any]]:
    queries = config.get("queries") or HIMALAYAS_DEFAULT_QUERIES
    jobs: list[dict[str, Any]] = []
    seen: set[str] = set()
    failures: list[Exception] = []
    for query in queries:
        url = HIMALAYAS_SEARCH_URL.format(query=quote(str(query), safe=""))
        try:
            parsed = parse_himalayas(json.loads(await http.get_text(url)))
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


def _jobicy_is_contract(raw: dict) -> bool:
    values = list(raw.get("jobTypeSlugs") or []) + list(raw.get("jobType") or [])
    return any(
        "contract" in str(value).lower() or "freelanc" in str(value).lower()
        for value in values
    )


def _parse_iso_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_jobicy(payload: dict, *, contract_only: bool = True) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for raw in payload.get("jobs") or []:
        if not isinstance(raw, dict):
            continue
        if contract_only and not _jobicy_is_contract(raw):
            continue
        pay = _pay(
            raw.get("salaryCurrency"),
            raw.get("salaryMin"),
            raw.get("salaryMax"),
            raw.get("salaryPeriod"),
        )
        job = _external_job(
            job_id=str(raw.get("id") or raw.get("jobSlug") or ""),
            title=raw.get("jobTitle"),
            url=raw.get("url"),
            description=raw.get("jobDescription") or raw.get("jobExcerpt"),
            created=_parse_iso_time(raw.get("pubDate")),
            pay=pay,
        )
        if job is not None:
            jobs.append(job)
    return jobs


async def fetch_jobicy(http: Http, config: dict) -> list[dict[str, Any]]:
    url = str(config.get("url") or JOBICY_URL)
    contract_only = bool(config.get("contract_only", True))
    payload = json.loads(await http.get_text(url))
    return parse_jobicy(payload, contract_only=contract_only)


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
            parsed = _parse_iso_time(value)
            if parsed is not None:
                return parsed
        parsed = _epoch_time(value)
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
        job = _external_job(
            job_id=url,
            title=raw.get("title") or raw.get("job_title"),
            url=url,
            description=raw.get("description") or raw.get("job_description"),
            created=created,
        )
        if job is not None:
            jobs.append(job)
    return jobs


def _workingnomads_max_per_company(config: dict) -> int:
    raw = config.get("max_per_company", 2)
    if raw is None:
        return 2
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.warning("workingnomads max_per_company inválido (%r); se usa 2", raw)
        return 2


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


def _pythonorg_is_contract(text: str) -> bool:
    return bool(_CONTRACT_RE.search(text))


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


def _wwr_slug(feed: str) -> str:
    """Categoría del feed, sin host ni query, para no registrar la URL."""
    name = urlsplit(feed).path.rstrip("/").rsplit("/", 1)[-1]
    return name.removesuffix(".rss") or "?"


__all__ = [
    "HIMALAYAS_DEFAULT_QUERIES",
    "HIMALAYAS_SEARCH_URL",
    "HN_ITEM_URL",
    "HN_SEARCH_URL",
    "HN_THREAD_TITLES",
    "JOBICY_URL",
    "PYTHONORG_FEED_URL",
    "WORKINGNOMADS_URL",
    "WWR_DEFAULT_FEEDS",
    "fetch_himalayas",
    "fetch_hn",
    "fetch_jobicy",
    "fetch_pythonorg",
    "fetch_workingnomads",
    "fetch_wwr",
    "html_to_text",
    "parse_himalayas",
    "parse_hn_thread",
    "parse_jobicy",
    "parse_pythonorg_feed",
    "parse_workingnomads",
    "parse_wwr_feed",
    "prefilter_hn",
]
