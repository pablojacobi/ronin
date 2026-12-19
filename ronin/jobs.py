"""Mapeo explícito de las respuestas reales de Upwork a un job interno."""

from __future__ import annotations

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
        return float(value)
    except (TypeError, ValueError):
        return None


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
    values: list[float] = []
    for match in _NUMBER_RE.findall(text):
        try:
            values.append(float(match.replace(",", "")))
        except ValueError:
            continue
    return values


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
