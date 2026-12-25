"""Filtros duros y tarifa mínima de precio fijo."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ..config import Rubric
from ..jobs import is_job_filled
from ..jobs import proposal_lower_bound as _proposal_lower_bound
from ..pricing import amount_text

FIXED_BUDGET_MIN = 50
"""El de `filters.fixed_budget_min` si la rúbrica no lo trae."""


def hard_filter_hits(
    job: dict,
    rubric: Rubric,
    now: datetime | None = None,
    *,
    max_age_hours: float | None = None,
    site: str = "",
) -> list[tuple[str, str]]:
    """Devuelve pares (regla, motivo) de los filtros duros que aplican."""
    rules = rubric.filters
    now = now or datetime.now(UTC)
    hits: list[tuple[str, str]] = []
    if job.get("applied") is True:
        hits.append(("ya postulado", "ya existe una propuesta para este job"))
    if job.get("can_apply") is False:
        hits.append(
            (
                "no se puede postular",
                f"{site or 'el portal'} no permite postular a este job",
            )
        )
    if is_job_filled(job.get("total_hired"), job.get("persons_to_hire")):
        hits.append(("cliente ya contrató", "el cliente ya contrató para este job"))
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
                    f"tarifa < {amount_text(minimum)} USD/h",
                    f"tarifa máxima {amount_text(top)} < {amount_text(minimum)} USD/h",
                )
            )
    else:
        amount = job.get("fixed_amount")
        minimum = float(rules.get("fixed_budget_min", FIXED_BUDGET_MIN))
        if amount is not None and amount < minimum:
            hits.append(
                (
                    f"presupuesto < {amount_text(minimum)} USD",
                    f"presupuesto {amount_text(amount)} < {amount_text(minimum)} USD",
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
        return f"tarifa estimada USD {effective:g}/h < {amount_text(minimum)}/h"
    return None
