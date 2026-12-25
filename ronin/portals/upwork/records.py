"""Lectura paginada de invitaciones y propuestas de Upwork."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from typing import Any

from ...models import outcome_rank
from ..base import PortalAuthNeeded
from .client import LocalRateLimit, UpworkClient, UpworkError

logger = logging.getLogger("ronin.service")

INVITATIONS_PAGE_LIMIT = 10
INVITATIONS_MAX_PAGES = 5

PROPOSAL_PAGE_LIMIT = 10
PROPOSAL_PAGE_CAP = 5

OUTCOMES_BY_STATUS = {
    "Accepted": None,
    "Activated": None,
    "Pending": None,
    "Offered": "offer",
    "Hired": "hired",
    "Declined": "declined",
    "Withdrawn": "declined",
    "Archived": "no_response",
}
"""Estados de propuesta que se consultan, y el resultado que significa cada uno."""

_OUTCOMES = {status.casefold(): value for status, value in OUTCOMES_BY_STATUS.items()}
_UNKNOWN_STATUS = object()


def job_id_of(item: dict) -> str | None:
    """Id del aviso de una propuesta o de una invitación."""
    for key in ("job_id", "jobId", "job_reference"):
        value = item.get(key)
        if value:
            return str(value)
    for key in (
        "jobPosting",
        "job",
        "job_posting",
        "marketplaceJobPosting",
        "marketplace_job_posting",
    ):
        nested = item.get(key)
        if isinstance(nested, dict):
            value = nested.get("id") or nested.get("job_id")
            if value:
                return str(value)
    return None


def bare_job_id(job_id: str) -> str:
    """El id sin el prefijo `~0N`, que Upwork no usa en todas partes."""
    return re.sub(r"^~0\d(?=.)", "", job_id)


def other_job_ids(job_id: str) -> list[str]:
    """Los demás ids que `bare_job_id` da por el mismo aviso."""
    bare = bare_job_id(job_id)
    forms = (bare, *(f"~0{digit}{bare}" for digit in range(10)))
    return [form for form in forms if form != job_id and bare_job_id(form) == bare]


def is_for_job(item: dict, job_id: str) -> bool:
    """Si una propuesta o una invitación es de ese aviso."""
    return bare_job_id(job_id_of(item) or "") == bare_job_id(job_id)


async def invitation_pages(
    client: UpworkClient, job_posting_id: str | None = None, *, paced: bool = False
) -> AsyncIterator[dict]:
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(INVITATIONS_MAX_PAGES):
        page = await client.invitations_page(
            job_posting_id,
            cursor=cursor,
            limit=INVITATIONS_PAGE_LIMIT,
            paced=paced,
        )
        yield page
        next_cursor = page.get("cursor")
        if not page.get("has_next"):
            break
        if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def invited_job(item: dict) -> dict[str, Any]:
    """Aviso de una invitación. Sin `id` si la invitación no lo trae."""
    posting = item.get("jobPosting")
    job = dict(posting) if isinstance(posting, dict) else {}
    job["id"] = job_id_of(item)
    uid = item.get("id") or item.get("invitation_uid")
    job["invitation_id"] = str(uid) if uid else None
    return job


def _status(item: dict) -> str:
    raw = item.get("status")
    if isinstance(raw, dict):
        raw = raw.get("status")
    return str(raw).strip() if raw else ""


def _status_label(item: dict) -> str:
    raw = item.get("status")
    if isinstance(raw, dict):
        raw = raw.get("status_label") or raw.get("statusLabel")
    return str(raw).strip() if raw else ""


def _outcome(item: dict, default: str | None) -> str | None:
    outcome = default
    status = _status(item)
    if status:
        mapped = _OUTCOMES.get(status.casefold(), _UNKNOWN_STATUS)
        if mapped is _UNKNOWN_STATUS:
            logger.info(
                "estado de propuesta Upwork desconocido: %s (%s)",
                status,
                _status_label(item),
            )
        else:
            outcome = mapped
    if item.get("viewedByClient") is True and (
        outcome is None or outcome_rank(outcome) < outcome_rank("viewed")
    ):
        outcome = "viewed"
    return outcome


async def outcome_pages(client: UpworkClient) -> AsyncIterator[list[dict[str, Any]]]:
    """Estado de las propuestas. Si falla un estado, sigue con el próximo.

    Si lo que falta es la sesión, lo dice al terminar, para que se avise al dueño.
    """
    auth: PortalAuthNeeded | None = None
    for requested, default in OUTCOMES_BY_STATUS.items():
        cursor = None
        seen_cursors: set[str] = set()
        for _ in range(PROPOSAL_PAGE_CAP):
            try:
                proposals, cursor = await client.proposals_page(
                    requested,
                    limit=PROPOSAL_PAGE_LIMIT,
                    cursor=cursor,
                    sort_field="MODIFIEDDATETIME",
                    sort_order="DESC",
                )
            except (UpworkError, LocalRateLimit) as exc:
                if isinstance(exc, PortalAuthNeeded):
                    auth = exc
                break
            page = []
            for item in proposals:
                viewed = item.get("viewedByClient")
                proposal_id = item.get("id") or item.get("proposal_id")
                page.append(
                    {
                        "job_id": job_id_of(item),
                        "proposal_id": str(proposal_id) if proposal_id else None,
                        "outcome": _outcome(item, default),
                        "viewed": viewed if isinstance(viewed, bool) else None,
                    }
                )
            yield page
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
    if auth is not None:
        raise auth
