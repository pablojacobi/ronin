"""Tarifa determinista según el tamaño del trabajo."""

from __future__ import annotations

import math


def _num(value: object) -> float | None:
    try:
        return None if value is None else float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def amount_text(value: float) -> str:
    """El monto exacto, sin exponente ni redondeo: 1500, 45.5, 1234567.5."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e16:
        return str(int(value))
    return str(value)


def _fmt(value: float) -> str:
    return amount_text(value)


def _lane_amount(high: float | None, floor: float) -> int:
    """El máximo del cliente sin centavos, salvo que eso lo deje bajo el piso."""
    if high is None:
        return math.ceil(floor)
    amount = math.floor(high)
    return math.ceil(floor) if high >= floor > amount else amount


def _reason(language: str, es: str, en: str, **values: object) -> str:
    text = en if language == "en" else es
    return text.format(**values)


def not_below(amount: float, floor: float) -> float:
    """El monto, o el dólar entero que sigue si redondearlo lo deja bajo el piso."""
    if amount >= floor > round(amount):
        # Sin el ruido de los decimales: 10 h a 17.3 son 173, no 174.
        return math.ceil(round(floor, 6))
    return amount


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
            amount = _lane_amount(high, floor)
            reason = _reason(
                language,
                f"Carril reputación: ofrezco la tarifa máxima del cliente "
                f"({_fmt(amount)} USD/h).",
                f"Reputation lane: I bid the client's maximum rate "
                f"({_fmt(amount)} USD/h).",
            )
            return amount, reason, True
        fixed = _num(job.get("fixed_amount"))
        amount = math.floor(fixed) if fixed is not None else math.ceil(floor)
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
        base = not_below(floor, floor)

        def said(amount: float) -> str:
            """El monto en la razón: con centavos en el piso, el que se ofrece."""
            return _fmt(amount if floor.is_integer() else round(amount))

        if hours is not None:
            small = hours <= hours_max
        else:
            small = high is not None and high < floor
        if low is None and high is None:
            return (
                round(base),
                _reason(
                    language,
                    f"Sin tarifa del cliente: tarifa base {said(base)} USD/h.",
                    f"No client rate: base rate {said(base)} USD/h.",
                ),
                small,
            )
        if small:
            top = high if high is not None else low
            if top >= floor:
                amount = base
                reason = _reason(
                    language,
                    f"Trabajo pequeño: el cliente paga hasta {_fmt(top)} USD/h, "
                    f"usamos la tarifa base {said(base)} USD/h.",
                    f"Small job: the client pays up to {_fmt(top)} USD/h, so we "
                    f"use the base rate {said(base)} USD/h.",
                )
            else:
                amount = max(top, rate_min)
                if high is not None:
                    amount = min(amount, high)
                amount = not_below(amount, rate_min)
                reason = _reason(
                    language,
                    f"Trabajo pequeño: apuntamos a ganar reseñas, tarifa "
                    f"{said(amount)} USD/h dentro del rango del cliente.",
                    f"Small job: aiming for reviews, {said(amount)} USD/h within "
                    f"the client's range.",
                )
            return round(amount), reason, True
        amount = max(floor, low or 0)
        if high is not None and high >= floor:
            amount = not_below(min(amount, high), floor)
            reason = _reason(
                language,
                f"Tarifa {said(amount)} USD/h dentro del rango del cliente.",
                f"{said(amount)} USD/h within the client's range.",
            )
        elif high is not None:
            amount = base
            reason = _reason(
                language,
                f"El máximo del cliente ({_fmt(high)} USD/h) está bajo la base; "
                f"usamos {said(base)} USD/h.",
                f"The client's maximum ({_fmt(high)} USD/h) is below the base; "
                f"we use {said(base)} USD/h.",
            )
        else:
            amount = not_below(amount, floor)
            reason = _reason(
                language,
                f"Tarifa {said(amount)} USD/h (base o mínimo del cliente).",
                f"{said(amount)} USD/h (base or client minimum).",
            )
        return round(amount), reason, False

    fixed = _num(job.get("fixed_amount"))
    if fixed is None:
        amount = llm_amount if llm_amount is not None else not_below(floor, floor)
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
