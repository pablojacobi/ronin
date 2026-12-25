"""Modelos y estado de los leads."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .errors import BilingualError

STATUSES = (
    "new",
    "scored",
    "carded",
    "preview_ready",
    "sending",
    "sent",
    "send_unknown",
    "failed",
    "error",
    "digest",
    "discarded",
)

TRANSITIONS: dict[str, frozenset[str]] = {
    "new": frozenset({"scored", "discarded", "error", "digest"}),
    "scored": frozenset({"carded", "digest", "discarded", "error"}),
    "carded": frozenset({"preview_ready", "discarded", "error"}),
    "preview_ready": frozenset({"sending", "failed", "carded", "discarded"}),
    "sending": frozenset({"sent", "send_unknown", "failed"}),
    "send_unknown": frozenset({"sent", "failed"}),
    "failed": frozenset({"carded", "discarded"}),
    "error": frozenset({"scored", "carded", "discarded"}),
    "digest": frozenset({"carded", "discarded"}),
    "discarded": frozenset(),
    "sent": frozenset(),
}

DECISIONS = {"card", "digest", "stored", "discard", "reputation"}

OUTCOMES = (
    "none",
    "viewed",
    "replied",
    "interview",
    "offer",
    "hired",
    "declined",
    "no_response",
)

OUTCOME_RANK = {
    "none": 0,
    "no_response": 1,
    "viewed": 2,
    "declined": 3,
    "replied": 4,
    "interview": 5,
    "offer": 6,
    "hired": 7,
}

# Valor guardado en la base cuando el estado lo dio la API del portal.
PORTAL_OUTCOME_SOURCE = "upwork_api"
OUTCOME_SOURCES = (PORTAL_OUTCOME_SOURCE, "owner", "email", "auto")

REPLIED_OUTCOMES = frozenset({"replied", "interview", "offer", "hired"})
INTERVIEW_OUTCOMES = frozenset({"interview", "offer", "hired"})
HIRED_OUTCOMES = frozenset({"hired"})


def outcome_rank(value: str | None) -> int:
    return OUTCOME_RANK.get(value or "none", 0)


class StateError(BilingualError):
    pass


def check_transition(current: str, new: str) -> None:
    if current not in TRANSITIONS:
        raise StateError(f"estado desconocido: {current}", f"unknown state: {current}")
    if new not in TRANSITIONS[current]:
        raise StateError(
            f"transición inválida: {current} -> {new}",
            f"invalid transition: {current} -> {new}",
        )


@dataclass(slots=True)
class Lead:
    id: int | None
    source: str
    job_id: str
    status: str = "new"
    title: str = ""
    url: str | None = None
    score: int | None = None
    decision: str | None = None
    discard_reason: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    cover_letter: str | None = None
    charged_amount: float | None = None
    payment_mode: str | None = None
    milestones: list[dict[str, Any]] = field(default_factory=list)
    screening_answers: list[dict[str, str]] = field(default_factory=list)
    idempotency_key: str | None = None
    preview_id: str | None = None
    preview: dict[str, Any] = field(default_factory=dict)
    last_error: str | None = None
    connects_cost: int | None = None
    contact_email: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    sent_at: datetime | None = None
    outcome: str = "none"
    outcome_at: datetime | None = None
    outcome_source: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.job_id)

    @property
    def shown_title(self) -> str:
        """El título, o el id si la limpieza de 24 h ya lo borró."""
        return self.title or f"lead {self.id}"


def utcnow() -> datetime:
    from datetime import UTC

    return datetime.now(UTC)
