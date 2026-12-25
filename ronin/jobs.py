"""Mapeo explícito de las respuestas reales de Upwork a un job interno."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

INTERNAL_KEYS = (
    "job_id",
    "title",
    "url",
    "job_type",
    "fixed_amount",
    "hourly_min",
    "hourly_max",
    "published_at",
    "proposals_tier",
    "total_hired",
    "persons_to_hire",
    "connects_cost",
    "applied",
    "can_apply",
    "screening_questions",
    "client_record",
    "client_country",
    "description",
    "skills",
    "currency",
    "budget_min",
    "budget_max",
    "bid_count",
    "bid_period",
)


def _deep(data: Any, *path: str) -> Any:
    current = data
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _as_int(value: Any) -> int | None:
    number = _as_float(value)
    return int(number) if number is not None else None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "yes", "1"}:
            return True
        if low in {"false", "no", "0"}:
            return False
    return None


_JOB_TYPES = {"fixed": "fixed", "hourly": "hourly", "fixed_price": "fixed"}


def _job_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return _JOB_TYPES.get(value.strip().lower())


def _parse_date(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 1e12:
            stamp /= 1000.0
        return datetime.fromtimestamp(stamp, UTC)
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> list[float]:
    return [float(match.replace(",", "")) for match in _NUMBER_RE.findall(text)]


def parse_budget(
    text: Any, job_type: str | None
) -> tuple[float | None, float | None, float | None]:
    """Devuelve (monto_fijo, tarifa_horaria_min, tarifa_horaria_max)."""
    if not isinstance(text, str):
        fixed = _as_float(text)
        return (fixed, None, None) if job_type != "hourly" else (None, None, fixed)
    low = text.lower()
    numbers = _numbers(text)
    if not numbers:
        return None, None, None
    hourly = job_type == "hourly" or "/hr" in low or "hourly" in low
    if not hourly:
        return max(numbers), None, None
    if len(numbers) >= 2:
        return None, numbers[0], numbers[-1]
    only = numbers[0]
    if "up to" in low:
        return None, None, only
    if re.search(r"\d\s*\+\s*/?\s*hr", low):
        return None, only, None
    return None, only, only


def _screening_questions(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    questions: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            questions.append(item.strip())
        elif isinstance(item, dict):
            question = item.get("question") or item.get("text")
            if question:
                questions.append(str(question).strip())
    return questions


def _job_activity(row: dict) -> dict:
    activity = row.get("job_activity")
    return activity if isinstance(activity, dict) else {}


def _total_hired(activity: dict) -> int | None:
    for key in ("total_hired", "totalHired"):
        if key in activity:
            return _as_int(activity[key])
    return None


def _openings(value: Any) -> int | None:
    """Un número de vacantes no positivo no dice nada; se trata como ausente."""
    number = _as_int(value)
    return number if number is not None and number > 0 else None


def is_job_filled(total_hired: Any, persons_to_hire: Any) -> bool:
    """Un anuncio está lleno cuando conocemos sus vacantes y ya se cubrieron."""
    hired = _as_int(total_hired)
    if hired is None:
        return False
    openings = _openings(persons_to_hire)
    return openings is not None and hired >= openings


def has_unknown_openings(total_hired: Any, persons_to_hire: Any) -> bool:
    """Ya contrató a alguien, pero el número de vacantes no está disponible."""
    hired = _as_int(total_hired)
    if hired is None or hired < 1:
        return False
    return _openings(persons_to_hire) is None


def _client_record(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _country(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        name = value.get("name") or value.get("country")
        return str(name) if name else None
    return None


def parse_search(row: dict) -> dict:
    """Mapea un job de find_jobs action=search."""
    job_type = _job_type(row.get("job_type"))
    fixed, hourly_min, hourly_max = parse_budget(row.get("budget"), job_type)
    client = row.get("client")
    country = _country(client.get("country") if isinstance(client, dict) else None)
    published = _parse_date(
        row.get("published_date") or row.get("created_date") or row.get("created_at")
    )
    skills = row.get("skills")
    activity = _job_activity(row)
    return {
        "job_id": str(row.get("id") or row.get("job_id") or ""),
        "title": str(row.get("title") or ""),
        "url": row.get("url"),
        "job_type": job_type,
        "fixed_amount": fixed,
        "hourly_min": hourly_min,
        "hourly_max": hourly_max,
        "published_at": published,
        "proposals_tier": row.get("proposals_tier"),
        "total_hired": _total_hired(activity),
        "persons_to_hire": _openings(row.get("freelancers_to_hire")),
        "connects_cost": _as_int(row.get("connects_cost") or row.get("connect_price")),
        "applied": _as_bool(row.get("applied")),
        "can_apply": _as_bool(row.get("can_apply")),
        "screening_questions": _screening_questions(row.get("screening_questions")),
        "client_record": _client_record(row.get("client_record")),
        "client_country": country,
        "description": str(
            row.get("description")
            or row.get("description_snippet")
            or row.get("job_description")
            or ""
        ),
        "skills": skills if isinstance(skills, list) else [],
        "currency": row.get("currency"),
        "budget_min": _as_float(row.get("budget_min")),
        "budget_max": _as_float(row.get("budget_max")),
        "bid_count": _as_int(row.get("bid_count")),
        "bid_period": _as_int(row.get("bid_period")),
    }


def _hourly_from_terms(terms: dict) -> tuple[float | None, float | None]:
    blocks = [
        terms.get("hourlyContractTerms"),
        terms.get("hourlyTerms"),
        terms.get("hourly"),
    ]
    for block in blocks:
        if not isinstance(block, dict):
            continue
        low = None
        high = None
        for key in ("min", "minRate", "rateMin", "hourlyRateMin", "rawMin"):
            low = _as_float(block.get(key))
            if low is not None:
                break
        for key in ("max", "maxRate", "rateMax", "hourlyRateMax", "rawMax"):
            high = _as_float(block.get(key))
            if high is not None:
                break
        for key in ("amount", "rate", "hourlyRate"):
            amount = block.get(key)
            if isinstance(amount, dict):
                value = _as_float(amount.get("rawValue"))
                if value is not None:
                    low = low if low is not None else value
                    high = high if high is not None else value
        if low is not None or high is not None:
            return low, high
    return None, None


def parse_get(detail: dict) -> dict:
    """Mapea un job de find_jobs action=get; omite lo ausente o nulo."""
    if not isinstance(detail, dict):
        return {}
    posting = _deep(detail, "data", "marketplaceJobPosting")
    if not isinstance(posting, dict):
        posting = {}
    content = posting.get("content") if isinstance(posting.get("content"), dict) else {}
    terms = (
        posting.get("contractTerms")
        if isinstance(posting.get("contractTerms"), dict)
        else {}
    )

    mapped: dict[str, Any] = {}
    job_id = posting.get("id") or detail.get("id")
    if job_id is not None:
        mapped["job_id"] = str(job_id)
    url = posting.get("url") or detail.get("url")
    if url is not None:
        mapped["url"] = url
    title = content.get("title")
    if title is not None:
        mapped["title"] = str(title)
    description = content.get("description")
    if description is not None:
        mapped["description"] = str(description)

    contract = str(terms.get("contractType") or "").upper()
    job_type = (
        "fixed" if contract == "FIXED" else "hourly" if contract == "HOURLY" else None
    )
    if job_type is not None:
        mapped["job_type"] = job_type
    if job_type == "fixed":
        raw_value = _deep(terms, "fixedPriceContractTerms", "amount", "rawValue")
        amount = _as_float(raw_value)
        if amount is not None:
            mapped["fixed_amount"] = amount
    elif job_type == "hourly":
        low, high = _hourly_from_terms(terms)
        if low is None:
            low = _as_float(detail.get("hourly_rate_min"))
        if high is None:
            high = _as_float(detail.get("hourly_rate_max"))
        if low is not None:
            mapped["hourly_min"] = low
        if high is not None:
            mapped["hourly_max"] = high

    country = _country(_deep(posting, "clientCompanyPublic", "country"))
    if country is None:
        country = _country(_deep(detail, "client", "country"))
    if country is not None:
        mapped["client_country"] = country

    for key, target in (
        ("connects_cost", "connects_cost"),
        ("proposals_tier", "proposals_tier"),
    ):
        if detail.get(key) is not None:
            mapped[target] = (
                _as_int(detail[key]) if target == "connects_cost" else detail[key]
            )
    activity = _deep(posting, "activityStat", "jobActivity")
    if isinstance(activity, dict):
        hired = _total_hired(activity)
        if hired is not None:
            mapped["total_hired"] = hired
    persons = _openings(terms.get("personsToHire"))
    if persons is not None:
        mapped["persons_to_hire"] = persons
    for key in ("applied", "can_apply"):
        value = _as_bool(detail.get(key))
        if value is not None:
            mapped[key] = value
    if isinstance(detail.get("client_record"), dict):
        mapped["client_record"] = detail["client_record"]
    if detail.get("screening_questions") is not None:
        mapped["screening_questions"] = _screening_questions(
            detail["screening_questions"]
        )
    return mapped


def merge_job(search: dict, detail: dict) -> dict:
    """Combina search y get; get gana solo donde el campo está presente."""
    job = {key: None for key in INTERNAL_KEYS}
    job["screening_questions"] = []
    job["client_record"] = {}
    job["skills"] = []
    job["description"] = ""
    job.update({key: value for key, value in search.items() if value is not None})
    job.update(detail)
    return job


def normalize_job(raw: dict) -> dict:
    """Mapea una respuesta combinada search+get (o un job pegado) al job interno."""
    return merge_job(parse_search(raw), parse_get(raw))


def has_job_payload(raw: Any) -> bool:
    """Indica si el payload trae un posting de get o un job plano de search."""
    if not isinstance(raw, dict):
        return False
    posting = _deep(raw, "data", "marketplaceJobPosting")
    if isinstance(posting, dict):
        return True
    return bool(raw.get("id") or raw.get("job_id"))


def proposal_lower_bound(tier: Any) -> int | None:
    """Cota inferior de propuestas de un tier como «Less than 5» o «20 to 50»."""
    if isinstance(tier, int):
        return tier
    if not isinstance(tier, str):
        return None
    low = tier.strip().lower()
    if "less than" in low or "fewer than" in low or "under" in low:
        return 0
    if low.endswith("+") or "+" in low:
        numbers = _numbers(low)
        return int(numbers[0]) if numbers else None
    numbers = _numbers(low)
    if not numbers:
        return None
    return int(min(numbers))


_COUNT = r"(\d{1,3}(?:,\d{3})+|\d+)"
_COUNT_UNIT = r"(?:\s+(?:proposals?|bids?|applicants?))?"
_COUNT_EXACT = re.compile(rf"{_COUNT}(?:\.0)?{_COUNT_UNIT}")
_COUNT_BELOW = re.compile(rf"(?:less than|fewer than|under)\s+{_COUNT}{_COUNT_UNIT}")
_COUNT_FROM = re.compile(
    rf"(?:{_COUNT}\s*\+|(?:at least|more than|over)\s+{_COUNT}){_COUNT_UNIT}"
)
_COUNT_BETWEEN = re.compile(rf"{_COUNT}\s*(?:to|-|–)\s*{_COUNT}{_COUNT_UNIT}")


def stated_range(value: Any) -> tuple[int, int | None] | None:
    """Entre qué números está una cuenta tal como la da el portal.

    Más estricta que `proposal_lower_bound`: lo que no se entiende entero (-1,
    «1.5k», «under review», True) es None, nunca una cuenta baja. El segundo
    número es None si no hay tope («20+»).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    text = str(value).strip().lower()

    def number(digits: str) -> int:
        return int(digits.replace(",", ""))

    if len(text) > 40:
        return None
    if match := _COUNT_EXACT.fullmatch(text):
        return number(match[1]), number(match[1])
    if match := _COUNT_FROM.fullmatch(text):
        return number(match[1] or match[2]), None
    if match := _COUNT_BELOW.fullmatch(text):
        top = number(match[1])
        return (0, top - 1) if top > 0 else None
    if match := _COUNT_BETWEEN.fullmatch(text):
        low, high = number(match[1]), number(match[2])
        return (low, high) if low <= high else None
    return None


def is_stated(value: Any) -> bool:
    """False si el portal no dijo nada; True aunque lo que dijo no se entienda."""
    return value is not None and not (isinstance(value, str) and not value.strip())


def stated_counts(raw: dict) -> dict[str, Any]:
    """Las cuentas del anuncio antes de `normalize_job`, que pierde las raras."""

    def plain(value: Any) -> Any:
        return value if isinstance(value, (bool, int)) else str(value)[:60]

    counts: dict[str, Any] = {}
    if is_stated(raw.get("bid_count")):
        counts["bid_count"] = plain(raw["bid_count"])
    posting = _deep(raw, "data", "marketplaceJobPosting")
    hired = [
        activity[key]
        for activity in (
            _job_activity(raw),
            _deep(posting, "activityStat", "jobActivity"),
        )
        if isinstance(activity, dict)
        for key in ("total_hired", "totalHired")
        if is_stated(activity.get(key))
    ]
    if hired:
        counts["total_hired"] = [plain(value) for value in hired]
    return counts
