"""Elegibilidad para el carril reputación."""

from __future__ import annotations

from ..jobs import proposal_lower_bound as _proposal_lower_bound
from .values import _number

REPUTATION_LANE = "reputation"


def reputation_eligibility(
    job: dict,
    scored: dict,
    *,
    client_signals: bool,
    payment_verified: bool,
    reputation: dict,
) -> tuple[bool, list[str]]:
    """Devuelve si el lead califica para el carril reputación y qué le falta."""
    unmet: list[str] = []
    if not client_signals:
        unmet.append("no_client_signals")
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
