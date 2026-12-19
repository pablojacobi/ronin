"""Filtros duros, normalización de jobs y validación de la rúbrica."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from .config import Rubric
from .jobs import normalize_job
from .jobs import proposal_lower_bound as _proposal_lower_bound
from .terms import TermsError, validate_milestones

__all__ = [
    "DraftContactError",
    "DraftLengthError",
    "RubricError",
    "find_contact",
    "fixed_rate_reason",
    "hard_filter_hits",
    "hard_filters",
    "normalize_job",
    "parse_score",
    "reputation_eligibility",
    "validate_draft",
    "validate_email_draft",
]


class RubricError(ValueError):
    pass


class DraftLengthError(RubricError):
    """Se puede solicitar una versión más corta sin cortar el texto."""


class DraftContactError(RubricError):
    """El borrador incluye contacto fuera de Upwork."""

    def __init__(
        self,
        message: str,
        *,
        kind: str | None = None,
        fragment: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.fragment = fragment


def hard_filter_hits(
    job: dict,
    rubric: Rubric,
    now: datetime | None = None,
    *,
    max_age_hours: float | None = None,
) -> list[tuple[str, str]]:
    """Devuelve pares (regla, motivo) de los filtros duros que aplican."""
    rules = rubric.filters
    now = now or datetime.now(UTC)
    hits: list[tuple[str, str]] = []
    if job.get("applied") is True:
        hits.append(("ya postulado", "ya existe una propuesta para este job"))
    if job.get("can_apply") is False:
        hits.append(("no se puede postular", "Upwork no permite postular a este job"))
    connects_max = int(rules.get("connects_max", 20))
    connects = job.get("connects_cost")
    if connects is not None and connects > connects_max:
        hits.append(
            (
                f"Connects > {connects_max}",
                f"cuesta {connects} Connects > {connects_max}",
            )
        )
    hours = (
        float(max_age_hours)
        if max_age_hours is not None
        else float(rules.get("posted_within_hours", 48))
    )
    published = job.get("published_at")
    if published is not None:
        age_hours = (now - published).total_seconds() / 3600
        if age_hours > hours:
            hits.append(
                (
                    f"publicado > {hours:g} h",
                    f"publicado hace {age_hours:.0f} h > {hours:g} h",
                )
            )
        elif age_hours < -1:
            hits.append(("fecha futura", "fecha de publicación en el futuro"))
    proposals_max = int(rules.get("proposals_max", 30))
    tier = job.get("proposals_tier")
    lower = _proposal_lower_bound(tier)
    if lower is not None and lower >= proposals_max:
        hits.append(
            (
                f"propuestas >= {proposals_max}",
                f"nivel de propuestas «{tier}» >= {proposals_max}",
            )
        )
    if job.get("job_type") == "hourly":
        top = job.get("hourly_max")
        minimum = float(rules.get("hourly_rate_min", 25))
        if top is not None and top < minimum:
            hits.append(
                (
                    f"tarifa < {minimum:g} USD/h",
                    f"tarifa máxima {top:g} < {minimum:g} USD/h",
                )
            )
    else:
        amount = job.get("fixed_amount")
        minimum = float(rules.get("fixed_budget_min", 50))
        if amount is not None and amount < minimum:
            hits.append(
                (
                    f"presupuesto < {minimum:g} USD",
                    f"presupuesto {amount:g} < {minimum:g} USD",
                )
            )
    return hits


def hard_filters(
    job: dict,
    rubric: Rubric,
    now: datetime | None = None,
    *,
    max_age_hours: float | None = None,
) -> list[str]:
    return [
        reason
        for _, reason in hard_filter_hits(
            job, rubric, now=now, max_age_hours=max_age_hours
        )
    ]


def fixed_rate_reason(job: dict, estimated_hours: Any, rubric: Rubric) -> str | None:
    """Descarta un precio fijo cuya tarifa efectiva estimada no llega al mínimo."""
    if job.get("job_type") != "fixed":
        return None
    amount = job.get("fixed_amount")
    if amount is None or isinstance(amount, bool):
        return None
    if estimated_hours is None or isinstance(estimated_hours, bool):
        return None
    try:
        hours = float(estimated_hours)
        budget = float(amount)
    except (TypeError, ValueError):
        return None
    if hours <= 0:
        return None
    minimum = float(rubric.filters.get("fixed_rate_min", 25))
    effective = budget / hours
    if effective < minimum:
        return f"tarifa estimada USD {effective:g}/h < {minimum:g}/h"
    return None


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


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scoring_section(rubric: Rubric, name: str) -> dict:
    section = (rubric.raw.get("scoring") or {}).get(name)
    return section if isinstance(section, dict) else {}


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


def _client_criterion(
    job: dict,
    rubric: Rubric,
    source: str | None,
    language: str = "es",
) -> tuple[int, str]:
    section = _scoring_section(rubric, "client")
    external = int(section.get("external", 12))
    if source and source != "upwork":
        return external, _tr(
            language,
            "fuente externa, sin historial de Upwork",
            "external source, no Upwork history",
        )
    record = job.get("client_record")
    if not isinstance(record, dict):
        record = {}
    feedback_count = _number(record.get("feedback_count"))
    contracts = _number(record.get("contracts_total"))
    hires = _number(record.get("jobs_with_hires"))
    has_history = any(
        value is not None and value > 0 for value in (feedback_count, contracts, hires)
    )
    if not has_history:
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
        quality = max(0.0, min(1.0, (feedback - low) / (high - low)))
        confidence = (
            min(feedback_count / full_count, 1.0)
            if full_count is not None and full_count > 0
            else 1.0
        )
        total += weight * quality * confidence

    points = int(round(total))
    bad = section.get("bad") or {}
    min_count = _number(bad.get("min_count"))
    max_score = _number(bad.get("max_score"))
    cap = _number(bad.get("cap"))
    if (
        feedback_count is not None
        and feedback is not None
        and min_count is not None
        and max_score is not None
        and cap is not None
        and feedback_count >= min_count
        and 0 < feedback < max_score
    ):
        return int(cap), _tr(
            language,
            "cliente con feedback bajo ({feedback:.1f})",
            "client with low feedback ({feedback:.1f})",
            feedback=feedback,
        )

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
    source: str | None,
    now: datetime,
    language: str = "es",
) -> tuple[int, str]:
    section = _scoring_section(rubric, "competition")
    upwork = not source or source == "upwork"
    freelancer = source == "freelancer"
    parts: list[str] = []
    total = 0

    proposals_cfg = section.get("proposals") or {}
    if freelancer:
        count = _number(job.get("bid_count"))
        if count is None:
            total += int(proposals_cfg.get("missing", 0))
            parts.append(_tr(language, "propuestas sin dato", "proposals missing"))
        else:
            total += _band_points(count, proposals_cfg.get("bands"))
            parts.append(
                _tr(
                    language,
                    "{count:g} propuestas",
                    "{count:g} proposals",
                    count=count,
                )
            )
    elif upwork:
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
    connects = _number(job.get("connects_cost")) if upwork else None
    if connects is None:
        total += int(connects_cfg.get("missing", 0))
        parts.append(_tr(language, "Connects sin dato", "Connects missing"))
    else:
        total += _band_points(connects, connects_cfg.get("bands"))
        parts.append(f"{connects:g} Connects")

    return total, ", ".join(parts)


REPUTATION_LANE = "reputation"


def reputation_eligibility(
    job: dict,
    scored: dict,
    *,
    source: str | None,
    payment_verified: bool,
    reputation: dict,
) -> tuple[bool, list[str]]:
    """Devuelve si el lead califica para el carril reputación y qué le falta."""
    unmet: list[str] = []
    if source != "upwork":
        unmet.append("not_upwork")
    if scored.get("discard_reason"):
        unmet.append("discard_reason")
    if scored.get("decision") not in {"stored", "digest"}:
        unmet.append("decision")

    hours = _number(scored.get("estimated_hours"))
    hours_max = _number(reputation.get("hours_max"))
    if hours is None or (hours_max is not None and hours > hours_max):
        unmet.append("estimated_hours")

    job_type = job.get("job_type")
    if job_type == "hourly":
        if _number(job.get("hourly_max")) is None:
            unmet.append("hourly_max")
    elif job_type in (None, "fixed"):
        budget = _number(job.get("fixed_amount"))
        budget_min = _number(reputation.get("budget_min"))
        budget_max = _number(reputation.get("budget_max"))
        if (
            budget is None
            or (budget_min is not None and budget < budget_min)
            or (budget_max is not None and budget > budget_max)
        ):
            unmet.append("budget")
    else:
        unmet.append("budget")

    breakdown = scored.get("breakdown") or {}
    for key, config_key in (("autonomy", "autonomy_min"), ("fit", "fit_min")):
        item = breakdown.get(key)
        points = _number(item.get("points")) if isinstance(item, dict) else None
        minimum = _number(reputation.get(config_key))
        if points is None or (minimum is not None and points < minimum):
            unmet.append(key)

    lower = _proposal_lower_bound(job.get("proposals_tier"))
    proposals_max = _number(reputation.get("proposals_max"))
    if lower is not None and proposals_max is not None and lower > proposals_max:
        unmet.append("proposals")

    if payment_verified is not True:
        unmet.append("payment_verified")

    record = job.get("client_record")
    if not isinstance(record, dict):
        record = {}
    hires = _number(record.get("jobs_with_hires"))
    if hires is None:
        hires = _number(record.get("contracts_total"))
    client_min = _number(reputation.get("client_min_hires"))
    if hires is None or (client_min is not None and hires < client_min):
        unmet.append("client_hires")

    return not unmet, unmet


def parse_score(
    data: dict,
    rubric: Rubric,
    job: dict | None = None,
    *,
    source: str | None = None,
    now: datetime | None = None,
    language: str = "es",
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RubricError("la puntuación no es un objeto JSON")
    job = job if isinstance(job, dict) else {}
    now = now or datetime.now(UTC)
    computed = {
        "rate": _rate_criterion(job, data.get("estimated_hours"), rubric, language),
        "client": _client_criterion(job, rubric, source, language),
        "competition": _competition_criterion(job, rubric, source, now, language),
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
                raise RubricError(f"falta el criterio {key}")
            try:
                raw_points = float(entry.get("points", 0))
            except (TypeError, ValueError) as exc:
                raise RubricError(f"puntos inválidos en {key}") from exc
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
            raise RubricError(f"bonus inválido en {key}") from exc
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


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(
    r"""
    (?<![A-Za-z0-9_])
    (?:
        \+\d{1,3}(?:[\s.-]*\(?\d{1,4}\)?){1,5}
      | \(\d{2,4}\)[\s.-]*\d{2,4}[\s.-]*\d{2,4}
      | \d{2,4}(?:[\s.-]+\d{2,4}){2,4}
      | \d{9,15}
    )
    (?![A-Za-z0-9_])
    """,
    re.VERBOSE,
)
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>()]+", re.IGNORECASE)
DOMAIN_RE = re.compile(
    r"(?<![\w@.])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,})(?:/[^\s<>()]*)?",
    re.IGNORECASE,
)
MAILTO_RE = re.compile(r"mailto:[^\s<>()]+", re.IGNORECASE)
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)(?:\s+[^)]*)?\)")
HANDLE_RE = re.compile(r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{1,}")

ALLOWED_DOMAINS = frozenset({"node.js", "next.js", "vue.js", "asp.net", "socket.io"})
ALLOWED_TLDS = frozenset(
    {
        "py",
        "js",
        "ts",
        "tsx",
        "jsx",
        "json",
        "yaml",
        "yml",
        "md",
        "txt",
        "sh",
        "sql",
        "html",
        "css",
        "go",
        "rs",
        "rb",
        "java",
        "c",
        "cpp",
        "h",
        "php",
        "cs",
        "swift",
        "kt",
        "xml",
        "toml",
        "ini",
        "env",
        "lock",
    }
)
CONTACT_TLDS = frozenset(
    {
        "com",
        "net",
        "org",
        "io",
        "dev",
        "me",
        "co",
        "app",
        "ai",
        "xyz",
        "info",
        "biz",
        "us",
        "cl",
        "es",
        "uk",
        "de",
        "fr",
        "br",
        "mx",
        "ar",
        "pe",
        "tv",
        "gg",
        "ly",
        "sh",
        "site",
        "online",
        "tech",
        "store",
        "shop",
        "club",
        "pro",
        "name",
    }
)


def _offending_url(text: str) -> str | None:
    for match in URL_RE.findall(text):
        host = re.sub(r"^https?://", "", match, flags=re.IGNORECASE)
        host = re.sub(r"^www\.", "", host, flags=re.IGNORECASE)
        host = host.split("/")[0].lower()
        if not (host == "upwork.com" or host.endswith(".upwork.com")):
            return match
    return None


def _offending_domain(text: str) -> str | None:
    for match in DOMAIN_RE.finditer(text):
        domain = match.group(1).lower()
        if domain in ALLOWED_DOMAINS:
            continue
        if domain == "upwork.com" or domain.endswith(".upwork.com"):
            continue
        tld = domain.rsplit(".", 1)[-1]
        if tld in ALLOWED_TLDS:
            continue
        if tld in CONTACT_TLDS:
            return match.group(0)
    return None


_LINK_PUNCT = ".,;:!?)]}>\"'"
_CONNECTOR_RE = re.compile(r"(?i)(?:^|(?<=[\s(\[]))(?:at|here|en|aquí)\s*:?\s*$")


def _normalize_link(value: str) -> str:
    link = value.strip().lower()
    link = re.sub(r"^https?://", "", link)
    link = re.sub(r"^www\.", "", link)
    link = link.rstrip(_LINK_PUNCT)
    return link.rstrip("/")


def _link_allowed(value: str, allowed_links: list[str]) -> bool:
    candidate = _normalize_link(value)
    if not candidate:
        return False
    for entry in allowed_links:
        base = _normalize_link(entry)
        if not base:
            continue
        if candidate == base:
            return True
        if candidate.startswith(base) and candidate[len(base) :].startswith("/"):
            return True
    return False


def _is_owner_email(value: str, owner_email: str | None) -> bool:
    if not owner_email:
        return False
    return value.strip().rstrip(_LINK_PUNCT).lower() == owner_email.strip().lower()


def _keep_tail(token: str) -> str:
    core = token.rstrip(_LINK_PUNCT)
    return token[len(core) :]


def _drop_connector(chunks: list[str]) -> None:
    for index in range(len(chunks) - 1, -1, -1):
        chunk = chunks[index]
        if not chunk:
            continue
        stripped = _CONNECTOR_RE.sub("", chunk)
        if stripped != chunk:
            chunks[index] = stripped
        return


def _rewrite(text: str, pattern: re.Pattern[str], action: Any) -> tuple[str, bool]:
    chunks: list[str] = []
    last = 0
    removed = False
    for match in pattern.finditer(text):
        chunks.append(text[last : match.start()])
        replacement = action(match)
        if replacement is None:
            chunks.append(match.group(0))
        else:
            removed = True
            _drop_connector(chunks)
            chunks.append(replacement)
        last = match.end()
    chunks.append(text[last:])
    return "".join(chunks), removed


def _tidy_text(text: str) -> str:
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([.,;:!?)])", r"\1", text)
    return text.strip()


def _domain_is_code(domain: str) -> bool:
    if domain in ALLOWED_DOMAINS:
        return True
    return domain.rsplit(".", 1)[-1] in ALLOWED_TLDS


def strip_unlisted_links(
    text: str, allowed_links: list[str], owner_email: str | None = None
) -> tuple[str, bool]:
    """Quita los enlaces que no están en la lista permitida y avisa si quitó algo."""
    allowed = list(allowed_links)
    removed = False

    def markdown_action(match: re.Match[str]) -> str | None:
        return None if _link_allowed(match.group(2), allowed) else match.group(1)

    text, changed = _rewrite(text, MARKDOWN_LINK_RE, markdown_action)
    removed = removed or changed

    def mailto_action(match: re.Match[str]) -> str | None:
        address = match.group(0)[len("mailto:") :]
        return None if _is_owner_email(address, owner_email) else ""

    text, changed = _rewrite(text, MAILTO_RE, mailto_action)
    removed = removed or changed

    def url_action(match: re.Match[str]) -> str | None:
        token = match.group(0)
        return None if _link_allowed(token, allowed) else _keep_tail(token)

    text, changed = _rewrite(text, URL_RE, url_action)
    removed = removed or changed

    def bare_action(match: re.Match[str]) -> str | None:
        token = match.group(0)
        if _domain_is_code(match.group(1).lower()):
            return None
        return None if _link_allowed(token, allowed) else _keep_tail(token)

    text, changed = _rewrite(text, DOMAIN_RE, bare_action)
    removed = removed or changed
    return _tidy_text(text), removed


def _mask_allowed_links(
    text: str, allowed_links: list[str], owner_email: str | None = None
) -> str:
    """Reemplaza enlaces permitidos para que el chequeo de contacto los ignore."""
    allowed = list(allowed_links)

    def markdown_action(match: re.Match[str]) -> str | None:
        return "LINK" if _link_allowed(match.group(2), allowed) else None

    masked, _ = _rewrite(text, MARKDOWN_LINK_RE, markdown_action)

    def mailto_action(match: re.Match[str]) -> str | None:
        address = match.group(0)[len("mailto:") :]
        return "LINK" if _is_owner_email(address, owner_email) else None

    masked, _ = _rewrite(masked, MAILTO_RE, mailto_action)

    def url_action(match: re.Match[str]) -> str | None:
        return "LINK" if _link_allowed(match.group(0), allowed) else None

    masked, _ = _rewrite(masked, URL_RE, url_action)

    def bare_action(match: re.Match[str]) -> str | None:
        if _domain_is_code(match.group(1).lower()):
            return None
        return "LINK" if _link_allowed(match.group(0), allowed) else None

    masked, _ = _rewrite(masked, DOMAIN_RE, bare_action)
    return masked


def _short_fragment(text: str, limit: int = 40) -> str:
    clean = " ".join(str(text).split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _looks_like_year(value: str) -> bool:
    return len(value) == 4 and 1900 <= int(value) <= 2099


def _looks_like_date(parts: list[str]) -> bool:
    if len(parts) == 2 and all(_looks_like_year(part) for part in parts):
        return True
    if len(parts) < 3:
        return False
    if (
        _looks_like_year(parts[0])
        and 1 <= int(parts[1]) <= 12
        and 1 <= int(parts[2]) <= 31
    ):
        return True
    if _looks_like_year(parts[-1]) or len(parts[-1]) <= 2:
        first, second = int(parts[0]), int(parts[1])
        if (1 <= first <= 31 and 1 <= second <= 12) or (
            1 <= first <= 12 and 1 <= second <= 31
        ):
            return True
    return False


def _is_phone_match(text: str, match: re.Match[str]) -> bool:
    fragment = match.group(0)
    digits = re.sub(r"\D", "", fragment)
    if not 7 <= len(digits) <= 15:
        return False
    start, end = match.span()
    if start > 1 and text[start - 1] in "./-" and text[start - 2].isdigit():
        return False
    if (
        end < len(text)
        and text[end] in "./-"
        and end + 1 < len(text)
        and text[end + 1].isdigit()
    ):
        return False
    before = text[:start].rstrip()
    after = text[end:]
    if before and before[-1] in "$€£¥":
        return False
    money = r"(?:\b(?:usd|eur|clp|ars|mxn|pen|cop)|dólares|dolares|\$|€|£)"
    if re.search(rf"(?i){money}\s*$", before):
        return False
    after_stripped = after.lstrip()
    if after_stripped.startswith("%"):
        return False
    if after_stripped.startswith(":") and after_stripped[1:2].isdigit():
        return False
    if re.match(
        r"(?i)^(?:k|m|mil|millones|usd|eur|clp|ars|mxn|pen|cop|dólares|dolares)\b",
        after_stripped,
    ):
        return False
    raw = fragment.strip()
    parts = re.findall(r"\d+", raw)
    if _looks_like_date(parts):
        return False
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
        return False
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", raw):
        return False
    if "." in raw and len(parts) >= 3 and all(len(part) <= 2 for part in parts):
        return False
    return not (raw.isdigit() and re.fullmatch(r"[1-9]0{5,}", raw))


def _find_phone(text: str) -> str | None:
    for match in PHONE_RE.finditer(text):
        if _is_phone_match(text, match):
            return match.group(0)
    return None


def _find_contact(text: str) -> tuple[str, str, str] | None:
    match = EMAIL_RE.search(text)
    if match:
        return "email", "un correo electrónico", match.group(0)
    phone = _find_phone(text)
    if phone:
        return "phone", "un teléfono", phone
    bad_url = _offending_url(text)
    if bad_url:
        return "url", "un enlace fuera de Upwork", bad_url
    bad_domain = _offending_domain(text)
    if bad_domain:
        return "domain", "un dominio fuera de Upwork", bad_domain
    handle = HANDLE_RE.search(text)
    if handle:
        return "handle", "un handle de contacto", handle.group(0)
    return None


def find_contact(text: str) -> str | None:
    """Devuelve qué contacto externo contiene el texto, o None."""
    hit = _find_contact(text)
    if hit is None:
        return None
    _kind, label, fragment = hit
    return f'{label}: "{_short_fragment(fragment)}"'


def _check_contact(text: str, where: str) -> None:
    hit = _find_contact(text)
    if hit is None:
        return
    kind, label, fragment = hit
    short = _short_fragment(fragment)
    raise DraftContactError(
        f'{where} contiene {label}: "{short}"',
        kind=kind,
        fragment=fragment,
    )


ESTIMATED_DURATIONS = frozenset(
    {"less_than_1_month", "1_to_3_months", "3_to_6_months", "more_than_6_months"}
)


def validate_draft(
    data: dict,
    ai_line: str,
    *,
    job_type: str | None = None,
    max_body: int = 1800,
    max_words: int | None = None,
    max_total: int = 5000,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RubricError("el borrador no es un objeto JSON")
    cover = data.get("cover_letter")
    if not isinstance(cover, str) or not cover.strip():
        raise RubricError("falta cover_letter")
    cover = cover.strip()
    if len(cover) > max_body:
        raise RubricError(f"cover_letter de {len(cover)} caracteres supera {max_body}")
    if max_words is not None and len(cover.split()) > max_words:
        raise DraftLengthError(f"cover_letter supera {max_words} palabras")
    _check_contact(cover, "el borrador")

    answers: list[dict[str, str]] = []
    raw_answers = data.get("answers") or []
    if not isinstance(raw_answers, list):
        raise RubricError("answers debe ser una lista")
    for item in raw_answers:
        if not isinstance(item, dict):
            raise RubricError("cada respuesta debe ser un objeto")
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if not question or not answer:
            raise RubricError("respuesta sin pregunta o sin texto")
        _check_contact(answer, "una respuesta")
        answers.append({"question": question, "answer": answer})

    try:
        amount = float(data.get("proposed_charged_amount"))
    except (TypeError, ValueError) as exc:
        raise RubricError("proposed_charged_amount inválido") from exc
    if amount <= 0:
        raise RubricError("proposed_charged_amount debe ser positivo")

    duration = data.get("estimated_duration")
    if duration in ("", None):
        duration = None
    if duration is not None and duration not in ESTIMATED_DURATIONS:
        raise RubricError("estimated_duration inválido")
    if job_type == "fixed" and duration is None:
        raise RubricError("estimated_duration es obligatorio para precio fijo")

    milestones: list[dict] = []
    raw_milestones = data.get("milestones")
    if isinstance(raw_milestones, list) and raw_milestones:
        try:
            milestones = validate_milestones(raw_milestones, amount)
        except TermsError:
            milestones = []

    if cover.endswith(ai_line.strip()):
        cover = cover[: -len(ai_line.strip())].rstrip()
    full = f"{cover}\n\n{ai_line.strip()}"
    if len(full) >= max_total:
        raise RubricError(f"la carta final supera {max_total} caracteres")
    if full.count(ai_line.strip()) != 1:
        raise RubricError("la línea de IA debe aparecer exactamente una vez")
    return {
        "cover_letter": full,
        "answers": answers,
        "charged_amount": amount,
        "amount_reason": str(data.get("amount_reason") or "").strip(),
        "estimated_duration": duration,
        "milestones": milestones,
    }


def validate_email_draft(
    data: dict,
    ai_line: str,
    *,
    allowed_links: list[str] | None = None,
    owner_email: str | None = None,
    max_body: int = 1500,
    max_total: int = 5000,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RubricError("el borrador no es un objeto JSON")
    links = list(allowed_links or [])
    subject, subject_changed = strip_unlisted_links(
        str(data.get("subject") or "").strip(), links, owner_email
    )
    body, body_changed = strip_unlisted_links(
        str(data.get("body") or "").strip(), links, owner_email
    )
    if not subject:
        raise RubricError("falta subject")
    if not body:
        raise RubricError("falta body")
    if len(body) > max_body:
        raise RubricError(f"body de {len(body)} caracteres supera {max_body}")
    _check_contact(_mask_allowed_links(subject, links, owner_email), "el asunto")
    _check_contact(_mask_allowed_links(body, links, owner_email), "el cuerpo")

    marker = ai_line.strip()
    if body.endswith(marker):
        body = body[: -len(marker)].rstrip()
    full = f"{body}\n\n{marker}"
    if len(full) >= max_total:
        raise RubricError(f"el correo final supera {max_total} caracteres")
    if full.count(marker) != 1:
        raise RubricError("la línea de IA debe aparecer exactamente una vez")
    return {
        "subject": subject,
        "body": full,
        "removed_links": subject_changed or body_changed,
    }
