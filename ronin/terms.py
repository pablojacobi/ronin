"""Términos de pago: modos y milestones de un job de precio fijo."""

from __future__ import annotations

from datetime import datetime
from typing import Any

PAYMENT_MODES = frozenset({"by_milestone", "by_project"})
MAX_MILESTONES = 5


class TermsError(ValueError):
    pass


def _amount(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TermsError(f"{where} debe ser un número")
    amount = round(float(value), 2)
    if amount <= 0:
        raise TermsError(f"{where} debe ser positivo")
    return amount


def validate_milestones(milestones: Any, charged_amount: float | None) -> list[dict]:
    if not isinstance(milestones, list):
        raise TermsError("milestones debe ser una lista")
    if not 1 <= len(milestones) <= MAX_MILESTONES:
        raise TermsError(f"milestones debe tener entre 1 y {MAX_MILESTONES} tramos")
    if charged_amount is None:
        raise TermsError("falta charged_amount para validar los milestones")
    total = round(float(charged_amount), 2)
    cleaned: list[dict] = []
    for index, item in enumerate(milestones, start=1):
        if not isinstance(item, dict):
            raise TermsError(f"milestone {index} debe ser un objeto")
        description = str(item.get("description") or "").strip()
        if not description:
            raise TermsError(f"milestone {index} sin descripción")
        amount = _amount(item.get("amount"), f"milestone {index} amount")
        cleaned_item: dict[str, Any] = {
            "description": description,
            "amount": amount,
        }
        due_date = item.get("due_date")
        if due_date not in (None, ""):
            text = str(due_date).strip()
            try:
                datetime.strptime(text, "%Y-%m-%d")
            except ValueError as exc:
                raise TermsError(
                    f"milestone {index} due_date debe ser YYYY-MM-DD"
                ) from exc
            cleaned_item["due_date"] = text
        cleaned.append(cleaned_item)
    if round(sum(item["amount"] for item in cleaned), 2) != total:
        raise TermsError("los milestones deben sumar exactamente charged_amount")
    return cleaned


def propose_milestones(amount: float | None) -> list[dict]:
    """Primer tramo pequeño que prueba el trabajo, luego el resto."""
    if amount is None or amount <= 0:
        return []
    total = round(float(amount), 2)
    if total <= 1:
        return [{"description": "Full delivery", "amount": total}]
    first = round(total * 0.3, 2)
    if first <= 0:
        first = round(min(1.0, total / 2), 2)
    if first >= total:
        return [{"description": "Full delivery", "amount": total}]
    rest = round(total - first, 2)
    if rest <= 0:
        return [{"description": "Full delivery", "amount": total}]
    return [
        {"description": "Verifiable first milestone", "amount": first},
        {"description": "Final delivery", "amount": rest},
    ]


def rescale_milestones(
    milestones: list[dict] | None, amount: float | None
) -> list[dict]:
    """Reparte el nuevo monto en proporción; el último absorbe el redondeo."""
    if not milestones:
        return propose_milestones(amount)
    if amount is None or amount <= 0:
        return []
    target = round(float(amount), 2)
    total = round(
        sum(float(item.get("amount") or 0) for item in milestones),
        2,
    )
    if total <= 0:
        return propose_milestones(target)
    scaled: list[dict] = []
    remaining = target
    for index, item in enumerate(milestones):
        description = str(item.get("description") or "").strip()
        if not description:
            return propose_milestones(target)
        if index == len(milestones) - 1:
            value = round(remaining, 2)
        else:
            value = round(float(item.get("amount") or 0) / total * target, 2)
            remaining = round(remaining - value, 2)
        entry: dict[str, Any] = {"description": description, "amount": value}
        if item.get("due_date"):
            entry["due_date"] = item["due_date"]
        scaled.append(entry)
    if any(item["amount"] <= 0 for item in scaled):
        return propose_milestones(target)
    return validate_milestones(scaled, target)


__all__ = [
    "MAX_MILESTONES",
    "PAYMENT_MODES",
    "TermsError",
    "propose_milestones",
    "rescale_milestones",
    "validate_milestones",
]
