"""Términos de pago: modos y milestones de un job de precio fijo."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .errors import BilingualError

PAYMENT_MODES = frozenset({"by_milestone", "by_project"})
MAX_MILESTONES = 5


class TermsError(BilingualError, ValueError):
    pass


def _amount(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TermsError(f"{where} debe ser un número", f"{where} must be a number")
    amount = round(float(value), 2)
    if amount <= 0:
        raise TermsError(f"{where} debe ser positivo", f"{where} must be positive")
    return amount


def validate_milestones(milestones: Any, charged_amount: float | None) -> list[dict]:
    if not isinstance(milestones, list):
        raise TermsError("milestones debe ser una lista", "milestones must be a list")
    if not 1 <= len(milestones) <= MAX_MILESTONES:
        raise TermsError(
            f"milestones debe tener entre 1 y {MAX_MILESTONES} tramos",
            f"milestones must have between 1 and {MAX_MILESTONES} parts",
        )
    if charged_amount is None:
        raise TermsError(
            "falta charged_amount para validar los milestones",
            "charged_amount is missing to validate the milestones",
        )
    total = round(float(charged_amount), 2)
    cleaned: list[dict] = []
    for index, item in enumerate(milestones, start=1):
        if not isinstance(item, dict):
            raise TermsError(
                f"milestone {index} debe ser un objeto",
                f"milestone {index} must be an object",
            )
        description = str(item.get("description") or "").strip()
        if not description:
            raise TermsError(
                f"milestone {index} sin descripción",
                f"milestone {index} has no description",
            )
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
                    f"milestone {index} due_date debe ser YYYY-MM-DD",
                    f"milestone {index} due_date must be YYYY-MM-DD",
                ) from exc
            cleaned_item["due_date"] = text
        cleaned.append(cleaned_item)
    if round(sum(item["amount"] for item in cleaned), 2) != total:
        raise TermsError(
            "los milestones deben sumar exactamente charged_amount",
            "the milestones must add up exactly to charged_amount",
        )
    return cleaned


_FULL = ("Full delivery", "Entrega completa")
_FIRST = ("Verifiable first milestone", "Primer tramo verificable")
_FINAL = ("Final delivery", "Entrega final")


def _name(names: tuple[str, str], number: str, spanish: bool | None) -> str:
    return number if spanish is None else names[spanish]


def propose_milestones(
    amount: float | None, *, spanish: bool | None = False
) -> list[dict]:
    """Primer tramo pequeño que prueba el trabajo, luego el resto.

    Con `spanish=None` la carta va en otro idioma: los tramos solo llevan su número.
    """
    if amount is None or amount <= 0:
        return []
    total = round(float(amount), 2)
    if total <= 1:
        return [{"description": _name(_FULL, "1/1", spanish), "amount": total}]
    first = round(total * 0.3, 2)
    if first >= total:
        return [{"description": _name(_FULL, "1/1", spanish), "amount": total}]
    rest = round(total - first, 2)
    return [
        {"description": _name(_FIRST, "1/2", spanish), "amount": first},
        {"description": _name(_FINAL, "2/2", spanish), "amount": rest},
    ]


def rescale_milestones(
    milestones: list[dict] | None,
    amount: float | None,
    *,
    spanish: bool | None = False,
) -> list[dict]:
    """Reparte el nuevo monto en proporción; el último absorbe el redondeo."""
    if not milestones:
        return propose_milestones(amount, spanish=spanish)
    if amount is None or amount <= 0:
        return []
    target = round(float(amount), 2)
    total = round(
        sum(float(item.get("amount") or 0) for item in milestones),
        2,
    )
    if total <= 0:
        return propose_milestones(target, spanish=spanish)
    scaled: list[dict] = []
    remaining = target
    for index, item in enumerate(milestones):
        description = str(item.get("description") or "").strip()
        if not description:
            return propose_milestones(target, spanish=spanish)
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
        return propose_milestones(target, spanish=spanish)
    return validate_milestones(scaled, target)


__all__ = [
    "MAX_MILESTONES",
    "PAYMENT_MODES",
    "TermsError",
    "propose_milestones",
    "rescale_milestones",
    "validate_milestones",
]
