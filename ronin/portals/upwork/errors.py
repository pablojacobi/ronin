"""Errores de Upwork: la familia de excepciones y cómo se clasifica cada fallo."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from ...errors import BilingualError
from ..base import PortalAuthNeeded, PortalError, PortalRateLimited

TRANSIENT_CODES = frozenset(
    {
        "INTERNAL_ERROR",
        "INTERNAL_SERVER_ERROR",
        "SERVER_ERROR",
        "SERVICE_UNAVAILABLE",
        "BAD_GATEWAY",
        "GATEWAY_TIMEOUT",
        "TEMPORARY_ERROR",
        "TIMEOUT",
        "UNAVAILABLE",
    }
)


class UpworkError(PortalError):
    portal = "upwork"

    def __init__(
        self,
        message: str,
        en: str = "",
        *,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        BilingualError.__init__(self, message, en)
        self.code = code
        self.retry_after = retry_after


class UpworkPolicyError(UpworkError):
    pass


class UpworkAuthError(UpworkError, PortalAuthNeeded):
    pass


class UpworkRateLimit(UpworkError, PortalRateLimited):
    @property
    def wait_seconds(self) -> float:
        return float(self.retry_after or 60)


class OrgUidError(UpworkError, PortalAuthNeeded):
    """No se pudo elegir una única cuenta TALENT para org_uid."""


class ProposalRequirementError(UpworkError):
    """El job no se puede postular con carta (solo IA o milestones)."""


def is_job_closed_or_private(exc: UpworkError) -> bool:
    code = str(exc.code or "").strip().upper()
    text = f"{exc.code or ''} {exc}".lower().replace("_", " ")
    if "private or invite-only" in text:
        return True
    if "can't be opened right now" in text or "cannot be opened right now" in text:
        return True
    return code == "PERMISSION" and any(
        marker in text
        for marker in ("can't be opened", "cannot be opened", "invite-only", "private")
    )


def is_transient_upwork_error(exc: UpworkError) -> bool:
    if isinstance(
        exc, (UpworkAuthError, UpworkRateLimit, OrgUidError, UpworkPolicyError)
    ):
        return False
    if is_job_closed_or_private(exc):
        return False
    code = str(exc.code or "").strip().upper()
    text = f"{code} {exc}".lower().replace("_", " ")
    if "could not read this job's payment terms" in text:
        return True
    if code == "PERMISSION":
        return False
    if code in TRANSIENT_CODES or re.fullmatch(r"(?:HTTP[_-])?5\d\d", code):
        return True
    phrases = (
        "try again",
        "temporarily",
        "temporary",
        "internal server error",
        "bad gateway",
        "service unavailable",
        "gateway timeout",
        "timed out",
        "timeout",
        "connection reset",
        "connection aborted",
        "too many requests",
        "overloaded",
        "5xx",
    )
    if any(phrase in text for phrase in phrases):
        return True
    return bool(re.search(r"(?:http|status|error|code)[^\d]{0,6}5\d\d\b", text))


def _walk_error(payload: Any) -> tuple[str | None, str | None, float | None]:
    code: str | None = None
    message: str | None = None
    retry: float | None = None
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if code is None:
                code = item.get("error_code") or item.get("code")
            if message is None:
                for name in ("reason", "message", "error", "detail"):
                    raw = item.get(name)
                    if isinstance(raw, str) and raw.strip():
                        message = raw
                        break
            if retry is None:
                raw = item.get("retry_after_seconds") or item.get("retry_after")
                try:
                    retry = float(raw) if raw is not None else None
                except (TypeError, ValueError):
                    retry = None
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str) and message is None:
            message = item
    return (
        str(code) if code else None,
        str(message) if message else None,
        retry,
    )


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        found: list[BaseException] = []
        for sub in exc.exceptions:
            found.extend(_leaves(sub))
        return found
    return [exc]


def _meaningful_leaf(exc: BaseException) -> BaseException:
    """Primera hoja que _call puede clasificar. Un cancel del TaskGroup no cuenta."""
    if not isinstance(exc, BaseExceptionGroup):
        return exc
    leaves = [
        leaf for leaf in _leaves(exc) if not isinstance(leaf, asyncio.CancelledError)
    ]
    return leaves[0] if leaves else exc
