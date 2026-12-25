"""Puntuación: cliente, competencia, bonos y decisión."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from ..config import Rubric
from ..jobs import proposal_lower_bound as _proposal_lower_bound
from .errors import RubricError
from .values import _number


def _criterion_entries(data: dict) -> dict[str, dict]:
    criteria = data.get("criteria")
    entries: dict[str, dict] = {}
    if isinstance(criteria, dict):
        for key, value in criteria.items():
            if isinstance(value, dict):
                entries[str(key)] = value
            elif isinstance(value, (int, float)):
                entries[str(key)] = {"points": value, "reason": ""}
    elif isinstance(criteria, list):
        for item in criteria:
            if isinstance(item, dict) and item.get("key"):
                entries[str(item["key"])] = item
    return entries


CODE_CRITERIA = frozenset({"rate", "client", "competition"})


def _scoring_section(rubric: Rubric, name: str) -> dict:
    section = (rubric.raw.get("scoring") or {}).get(name)
    return section if isinstance(section, dict) else {}


def _money(value: Any) -> float | None:
    """Lee un monto que llega como texto, como «$251,508.84»."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip().replace("$", "").replace(",", "")
        text = text.replace("USD", "").replace("usd", "").strip()
        try:
            number = float(text)
        except (TypeError, ValueError):
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _low_rate_cap(
    record: dict, section: dict, language: str
) -> tuple[int | None, str | None]:
    """Tope del cliente cuando su pago medio por hora es muy bajo."""
    block = section.get("low_rate")
    if not isinstance(block, dict):
        return None, None
    spend = _money(record.get("spend_total"))
    hours = _money(record.get("hours_total"))
    minimum_hours = _number(block.get("min_hours"))
    if minimum_hours is None:
        minimum_hours = 100
    if spend is None or hours is None or hours <= 0 or hours < minimum_hours:
        return None, None
    average = spend / hours
    caps = block.get("caps")
    if not isinstance(caps, list):
        return None, None
    applicable: list[float] = []
    for item in caps:
        if not isinstance(item, dict):
            continue
        below = _number(item.get("below"))
        cap = _number(item.get("cap"))
        if below is None or cap is None:
            continue
        if average < below:
            applicable.append(cap)
    if not applicable:
        return None, None
    reason = _tr(
        language,
        "paga ~{average:.1f} USD/h en promedio",
        "pays ~{average:.1f} USD/h on average",
        average=average,
    )
    return int(min(applicable)), reason


def _band_points(value: float, bands: Any) -> int:
    if not isinstance(bands, list):
        return 0
    for band in bands:
        if not isinstance(band, dict):
            continue
        maximum = band.get("max")
        if maximum is None:
            return int(band.get("points", 0))
        limit = _number(maximum)
        if limit is not None and value <= limit:
            return int(band.get("points", 0))
    return 0


def _tr(language: str, es: str, en: str, **values: object) -> str:
    text = en if language == "en" else es
    return text.format(**values) if values else text


def _rate_criterion(
    job: dict,
    estimated_hours: Any,
    rubric: Rubric,
    language: str = "es",
) -> tuple[int, str]:
    section = _scoring_section(rubric, "rate")
    neutral = int(section.get("neutral", 4))
    rate: float | None = None
    job_type = job.get("job_type")
    if job_type == "hourly":
        for field in ("hourly_max", "hourly_min"):
            rate = _number(job.get(field))
            if rate is not None and rate > 0:
                break
            rate = None
    elif job_type in (None, "fixed"):
        amount = _number(job.get("fixed_amount"))
        hours = _number(estimated_hours)
        if amount is not None and hours is not None and hours > 0:
            rate = amount / hours
    if rate is None:
        return neutral, _tr(language, "sin tarifa declarada", "no declared rate")
    bands = section.get("bands") or []
    for band in bands:
        if not isinstance(band, dict):
            continue
        minimum = _number(band.get("min"))
        if minimum is not None and rate >= minimum:
            return int(band.get("points", 0)), _tr(
                language,
                "tarifa efectiva {rate:g} USD/h",
                "effective rate {rate:g} USD/h",
                rate=round(rate, 1),
            )
    return 0, _tr(
        language,
        "tarifa efectiva {rate:g} USD/h",
        "effective rate {rate:g} USD/h",
        rate=round(rate, 1),
    )


def has_client_history(record: dict) -> bool:
    """Una cuenta de 0 no es historial: es un cliente nuevo."""
    counts = (
        _number(record.get(key))
        for key in ("feedback_count", "contracts_total", "jobs_with_hires")
    )
    return any(value is not None and value > 0 for value in counts)


def _client_criterion(
    job: dict,
    rubric: Rubric,
    client_signals: bool,
    language: str = "es",
    signals_site: str = "",
) -> tuple[int, str]:
    section = _scoring_section(rubric, "client")
    external = int(section.get("external", 12))
    if not client_signals:
        if signals_site:
            return external, _tr(
                language,
                "fuente externa, sin historial de {site}",
                "external source, no {site} history",
                site=signals_site,
            )
        return external, _tr(
            language,
            "fuente externa, sin historial del cliente",
            "external source, no client history",
        )
    record = job.get("client_record")
    if not isinstance(record, dict):
        record = {}
    feedback_count = _number(record.get("feedback_count"))
    contracts = _number(record.get("contracts_total"))
    hires = _number(record.get("jobs_with_hires"))
    if not has_client_history(record):
        return int(section.get("no_history", 6)), _tr(
            language,
            "cliente nuevo sin historial",
            "new client with no history",
        )

    signals = section.get("signals") or {}
    total = 0.0
    for spec in signals.values():
        if not isinstance(spec, dict):
            continue
        value = _number(record.get(spec.get("field")))
        if value is None:
            continue
        full = _number(spec.get("full"))
        weight = _number(spec.get("weight")) or 0
        if full is not None and full > 0:
            total += weight * max(0.0, min(1.0, value / full))

    feedback = _number(record.get("feedback_score"))
    feedback_cfg = section.get("feedback") or {}
    feedback_used = (
        feedback_count is not None
        and feedback_count >= 1
        and feedback is not None
        and feedback > 0
    )
    if feedback_used:
        low = _number(feedback_cfg.get("min_score"))
        high = _number(feedback_cfg.get("full_score"))
        full_count = _number(feedback_cfg.get("full_count"))
        weight = _number(feedback_cfg.get("weight")) or 0
        if low is None:
            low = 4.0
        if high is None:
            high = 4.8
        if high == low:
            quality = float(feedback >= high)
        else:
            quality = max(0.0, min(1.0, (feedback - low) / (high - low)))
        confidence = (
            min(feedback_count / full_count, 1.0)
            if full_count is not None and full_count > 0
            else 1.0
        )
        total += weight * quality * confidence

    points = int(round(total))
    low_cap, low_reason = _low_rate_cap(record, section, language)
    bad = section.get("bad") or {}
    min_count = _number(bad.get("min_count"))
    max_score = _number(bad.get("max_score"))
    cap = _number(bad.get("cap"))
    bad_cap: int | None = None
    bad_reason: str | None = None
    if (
        feedback_count is not None
        and feedback is not None
        and min_count is not None
        and max_score is not None
        and cap is not None
        and feedback_count >= min_count
        and 0 < feedback < max_score
    ):
        bad_cap = int(cap)
        bad_reason = _tr(
            language,
            "cliente con feedback bajo ({feedback:.1f})",
            "client with low feedback ({feedback:.1f})",
            feedback=feedback,
        )
    if bad_cap is not None and low_cap is not None:
        if bad_cap <= low_cap:
            return bad_cap, bad_reason or ""
        return min(points, low_cap), low_reason or ""
    if bad_cap is not None:
        return bad_cap, bad_reason or ""
    if low_cap is not None and low_cap < points:
        return low_cap, low_reason or ""

    parts: list[str] = []
    hire_rate = _number(record.get("hire_rate_percent"))
    if hire_rate is not None:
        parts.append(
            _tr(
                language,
                "contratación {rate:g}%",
                "hire rate {rate:g}%",
                rate=hire_rate,
            )
        )
    if feedback_used and feedback is not None and feedback_count is not None:
        parts.append(f"feedback {feedback:g} ({feedback_count:g})")
    if contracts is not None:
        parts.append(
            _tr(
                language,
                "{count:g} contratos",
                "{count:g} contracts",
                count=contracts,
            )
        )
    if hires is not None:
        parts.append(
            _tr(
                language,
                "{count:g} jobs con contratación",
                "{count:g} jobs with hires",
                count=hires,
            )
        )
    reason = (
        _tr(language, "cliente: ", "client: ") + ", ".join(parts)
        if parts
        else _tr(language, "historial del cliente", "client history")
    )
    return points, reason


def _age_hours(published: Any, now: datetime) -> float | None:
    if not isinstance(published, datetime):
        return None
    reference = published
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    return max(0.0, (now - reference).total_seconds() / 3600)


def _competition_criterion(
    job: dict,
    rubric: Rubric,
    client_signals: bool,
    now: datetime,
    language: str = "es",
    signals_site: str = "",
) -> tuple[int, str]:
    section = _scoring_section(rubric, "competition")
    parts: list[str] = []
    total = 0

    proposals_cfg = section.get("proposals") or {}
    count = None if client_signals else _number(job.get("bid_count"))
    if count is not None:
        total += _band_points(count, proposals_cfg.get("bands"))
        parts.append(
            _tr(
                language,
                "{count:g} propuestas",
                "{count:g} proposals",
                count=count,
            )
        )
    elif client_signals:
        lower = _proposal_lower_bound(job.get("proposals_tier"))
        if lower is None:
            total += int(proposals_cfg.get("missing", 0))
            parts.append(_tr(language, "propuestas sin dato", "proposals missing"))
        else:
            total += _band_points(float(lower), proposals_cfg.get("bands"))
            parts.append(
                _tr(
                    language,
                    "{count} propuestas",
                    "{count} proposals",
                    count=lower,
                )
            )
    else:
        total += int(proposals_cfg.get("missing", 0))
        parts.append(_tr(language, "propuestas sin dato", "proposals missing"))

    age_cfg = section.get("age") or {}
    age = _age_hours(job.get("published_at"), now)
    if age is None:
        total += int(age_cfg.get("missing", 0))
        parts.append(_tr(language, "fecha sin dato", "date missing"))
    else:
        total += _band_points(age, age_cfg.get("bands"))
        parts.append(
            _tr(
                language,
                "{age:.0f} h de antigüedad",
                "{age:.0f} h old",
                age=age,
            )
        )

    connects_cfg = section.get("connects") or {}
    connects = _number(job.get("connects_cost")) if client_signals else None
    if connects is None:
        total += int(connects_cfg.get("missing", 0))
        if client_signals or signals_site:
            parts.append(_tr(language, "Connects sin dato", "Connects missing"))
    else:
        total += _band_points(connects, connects_cfg.get("bands"))
        parts.append(f"{connects:g} Connects")

    return total, ", ".join(parts)


def parse_score(
    data: dict,
    rubric: Rubric,
    job: dict | None = None,
    *,
    client_signals: bool = True,
    signals_site: str = "",
    now: datetime | None = None,
    language: str = "es",
) -> dict[str, Any]:
    """Arma el puntaje final.

    `client_signals` dice si la fuente trae el historial del cliente y la
    competencia. `signals_site` es el portal en uso que sí los trae, para
    explicar lo que falta en las demás fuentes.
    """
    if not isinstance(data, dict):
        raise RubricError(
            "la puntuación no es un objeto JSON", "the score is not a JSON object"
        )
    job = job if isinstance(job, dict) else {}
    now = now or datetime.now(UTC)
    computed = {
        "rate": _rate_criterion(job, data.get("estimated_hours"), rubric, language),
        "client": _client_criterion(
            job, rubric, client_signals, language, signals_site
        ),
        "competition": _competition_criterion(
            job, rubric, client_signals, now, language, signals_site
        ),
    }
    entries = _criterion_entries(data)
    breakdown: dict[str, dict[str, Any]] = {}
    total = 0
    for key, maximum in rubric.criteria.items():
        if key in CODE_CRITERIA:
            points, reason = computed[key]
        else:
            entry = entries.get(key)
            if entry is None:
                raise RubricError(
                    f"falta el criterio {key}", f"criterion {key} is missing"
                )
            try:
                raw_points = float(entry.get("points", 0))
            except (TypeError, ValueError) as exc:
                raise RubricError(
                    f"puntos inválidos en {key}", f"invalid points in {key}"
                ) from exc
            points = int(round(min(max(raw_points, 0), maximum)))
            reason = str(entry.get("reason") or "").strip()
        points = int(round(min(max(points, 0), maximum)))
        breakdown[key] = {
            "points": points,
            "max": maximum,
            "reason": reason,
        }
        total += points

    bonus_entries: dict[str, dict] = {}
    bonus_raw = data.get("bonus")
    if isinstance(bonus_raw, dict):
        for key, value in bonus_raw.items():
            if isinstance(value, dict):
                bonus_entries[str(key)] = value
            elif isinstance(value, (int, float)) and value:
                bonus_entries[str(key)] = {"points": value, "reason": ""}
    elif isinstance(bonus_raw, list):
        for item in bonus_raw:
            if isinstance(item, dict) and item.get("key"):
                bonus_entries[str(item["key"])] = item
    bonus: dict[str, dict[str, Any]] = {}
    for key, maximum in rubric.bonus.items():
        entry = bonus_entries.get(key, {})
        try:
            raw_points = float(entry.get("points", 0))
        except (TypeError, ValueError) as exc:
            raise RubricError(
                f"bonus inválido en {key}", f"invalid bonus in {key}"
            ) from exc
        points = int(round(min(max(raw_points, 0), maximum)))
        bonus[key] = {
            "points": points,
            "max": maximum,
            "reason": str(entry.get("reason") or "").strip(),
        }
        total += points

    max_total = int((rubric.raw.get("scoring") or {}).get("max_total", 100))
    total = min(max(total, 0), max_total)
    decisions = rubric.decisions
    discard_reason = data.get("discard_reason")
    discard_reason = str(discard_reason).strip() if discard_reason else None
    if discard_reason:
        decision = "discard"
    elif total >= int(decisions.get("card_min", 60)):
        decision = "card"
    elif total >= int(decisions.get("digest_min", 50)):
        decision = "digest"
    else:
        decision = "stored"
    return {
        "score": total,
        "breakdown": breakdown,
        "bonus": bonus,
        "decision": decision,
        "discard_reason": discard_reason,
        "estimated_hours": data.get("estimated_hours"),
        "risks": str(data.get("risks") or "").strip(),
        "autonomy_notes": str(data.get("autonomy_notes") or "").strip(),
    }
