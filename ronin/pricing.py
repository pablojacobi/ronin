"""Tarifa determinista según el tamaño del trabajo."""

from __future__ import annotations

import math


def _num(value: object) -> float | None:
    try:
        return None if value is None else float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _fmt(value: float) -> str:
    return f"{value:g}"


def _reason(language: str, es: str, en: str, **values: object) -> str:
    text = en if language == "en" else es
    return text.format(**values)


def decide_amount(
    job: dict,
    estimated_hours: float | None,
    pricing: dict,
    *,
    rate_min: float,
    llm_amount: float | None = None,
    language: str = "es",
    lane: bool = False,
) -> tuple[int, str, bool]:
    """Devuelve (monto en USD enteros, razón en español, es_trabajo_pequeño)."""
    floor = float(pricing["floor_hourly"])
    hours_max = float(pricing["small_job_hours_max"])
    fixed_max = float(pricing["small_fixed_budget_max"])

    if lane:
        if job.get("job_type") == "hourly":
            high = _num(job.get("hourly_max"))
            amount = math.floor(high) if high is not None else math.floor(floor)
            reason = _reason(
                language,
                f"Carril reputación: ofrezco la tarifa máxima del cliente "
                f"({_fmt(amount)} USD/h).",
                f"Reputation lane: I bid the client's maximum rate "
                f"({_fmt(amount)} USD/h).",
            )
            return amount, reason, True
        fixed = _num(job.get("fixed_amount"))
        amount = math.floor(fixed) if fixed is not None else math.floor(floor)
        reason = _reason(
            language,
            f"Carril reputación: ofrezco el presupuesto del cliente "
            f"({_fmt(amount)} USD).",
            f"Reputation lane: I bid the client's budget ({_fmt(amount)} USD).",
        )
        return amount, reason, True

    if job.get("job_type") == "hourly":
        low = _num(job.get("hourly_min"))
        high = _num(job.get("hourly_max"))
        hours = _num(estimated_hours)
        if hours is not None:
            small = hours <= hours_max
        else:
            small = high is not None and high < floor
        if low is None and high is None:
            return (
                round(floor),
                _reason(
                    language,
                    f"Sin tarifa del cliente: tarifa base {_fmt(floor)} USD/h.",
                    f"No client rate: base rate {_fmt(floor)} USD/h.",
                ),
                small,
            )
        if small:
            top = high if high is not None else low
            if top >= floor:
                amount = floor
                reason = _reason(
                    language,
                    f"Trabajo pequeño: el cliente paga hasta {_fmt(top)} USD/h, "
                    f"usamos la tarifa base {_fmt(floor)} USD/h.",
                    f"Small job: the client pays up to {_fmt(top)} USD/h, so we "
                    f"use the base rate {_fmt(floor)} USD/h.",
                )
            else:
                amount = max(top, rate_min)
                if high is not None:
                    amount = min(amount, high)
                reason = _reason(
                    language,
                    f"Trabajo pequeño: apuntamos a ganar reseñas, tarifa "
                    f"{_fmt(amount)} USD/h dentro del rango del cliente.",
                    f"Small job: aiming for reviews, {_fmt(amount)} USD/h within "
                    f"the client's range.",
                )
            return round(amount), reason, True
        amount = max(floor, low or 0)
        if high is not None and high >= floor:
            amount = min(amount, high)
            reason = _reason(
                language,
                f"Tarifa {_fmt(amount)} USD/h dentro del rango del cliente.",
                f"{_fmt(amount)} USD/h within the client's range.",
            )
        elif high is not None:
            amount = floor
            reason = _reason(
                language,
                f"El máximo del cliente ({_fmt(high)} USD/h) está bajo la base; "
                f"usamos {_fmt(floor)} USD/h.",
                f"The client's maximum ({_fmt(high)} USD/h) is below the base; "
                f"we use {_fmt(floor)} USD/h.",
            )
        else:
            reason = _reason(
                language,
                f"Tarifa {_fmt(amount)} USD/h (base o mínimo del cliente).",
                f"{_fmt(amount)} USD/h (base or client minimum).",
            )
        return round(amount), reason, False

    fixed = _num(job.get("fixed_amount"))
    if fixed is None:
        amount = llm_amount if llm_amount is not None else floor
        return (
            round(amount),
            _reason(
                language,
                "Sin presupuesto del cliente: monto propuesto por el borrador.",
                "No client budget: amount proposed by the draft.",
            ),
            False,
        )
    small = fixed <= fixed_max
    reason = _reason(
        language,
        (
            f"Trabajo pequeño: precio fijo igual al presupuesto ({_fmt(fixed)} USD)."
            if small
            else f"Precio fijo igual al presupuesto del cliente ({_fmt(fixed)} USD)."
        ),
        (
            f"Small job: fixed price equal to the budget ({_fmt(fixed)} USD)."
            if small
            else f"Fixed price equal to the client's budget ({_fmt(fixed)} USD)."
        ),
    )
    return round(fixed), reason, small
