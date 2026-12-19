"""Cliente MCP de Upwork con lista blanca, límites y auditoría."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from ..db import Database
from ..terms import PAYMENT_MODES, TermsError, validate_milestones
from .oauth import (
    CredentialsError,
    McpToolError,
    McpTransport,
    OAuthFlowError,
    ensure_fresh_token,
    is_auth_refusal,
    stored_access_token,
)
from .ratelimit import LocalRateLimit, RateLimiter

logger = logging.getLogger(__name__)

TOOL_PREFIX = "upwork__"

ALLOWED_ACTIONS: dict[str, frozenset[str | None]] = {
    "list_accounts": frozenset({None}),
    "find_jobs": frozenset({"search", "get", "smart_search"}),
    "list_freelancer_proposals": frozenset({"list", "invitations", "get", "get_room"}),
    "get_freelancer_dashboard": frozenset({"check"}),
    "get_preview": frozenset({"get"}),
    "manage_proposals": frozenset({"create"}),
    "confirm_preview": frozenset({"confirm"}),
}

FORBIDDEN_KEYS = frozenset(
    {
        "boost_connects",
        "boost",
        "attachments",
        "certificate_ids",
        "portfolio_project_ids",
        "work_history_ids",
        "scheduled_rate_increase",
        "team_org_id",
        "freelancer_id",
    }
)

CREATE_KEYS = frozenset(
    {
        "portfolio_project_ids",
        "job_reference",
        "cover_letter",
        "charged_amount",
        "answers",
        "estimated_duration",
        "application_method",
        "payment_mode",
        "milestones",
    }
)

ESTIMATED_DURATIONS = frozenset(
    {"less_than_1_month", "1_to_3_months", "3_to_6_months", "more_than_6_months"}
)

RATE_LIMIT_CODES = frozenset({"SENSITIVE_RATE_LIMIT_EXCEEDED", "RATE_LIMIT_EXCEEDED"})

# Lecturas. Crear y confirmar no se reintentan: la respuesta puede perderse
# después de que Upwork ya gastó los Connects.
READ_TOOLS = frozenset(
    {
        "list_accounts",
        "find_jobs",
        "list_freelancer_proposals",
        "get_freelancer_dashboard",
        "get_preview",
    }
)
NETWORK_BACKOFF_SECONDS = (2.0, 4.0, 8.0)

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


class UpworkError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class UpworkPolicyError(UpworkError):
    pass


class UpworkAuthError(UpworkError):
    pass


class UpworkRateLimit(UpworkError):
    pass


class OrgUidError(UpworkError):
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


def _is_true(data: dict, *keys: str) -> bool:
    return any(data.get(key) is True for key in keys)


def _methods(data: dict) -> set[str]:
    raw = data.get("application_methods")
    if not isinstance(raw, list):
        return set()
    return {str(item).lower() for item in raw}


def _requirement_reason(preview: dict) -> str | None:
    if _is_true(
        preview, "ai_interview_only", "requires_ai_interview", "only_ai_interview"
    ):
        return "el job solo admite entrevista con IA"
    if _methods(preview) == {"ai_interview"}:
        return "el job solo admite entrevista con IA"
    if str(
        preview.get("application_method") or ""
    ).lower() == "ai_interview" and "cover_letter" not in _methods(preview):
        return "el job solo admite entrevista con IA"
    if _is_true(preview, "milestones_required", "requires_milestones"):
        return "el job exige milestones"
    if str(preview.get("payment_mode_required") or "").lower() == "by_milestone":
        return "el job exige milestones"
    return None


def _needs_application_method(preview: dict) -> bool:
    if _is_true(preview, "application_method_required", "requires_application_method"):
        return True
    methods = _methods(preview)
    return "cover_letter" in methods and "ai_interview" in methods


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


async def _call_json(mcp: Any, tool: str, arguments: dict) -> dict:
    try:
        return await mcp.call_json(tool, arguments)
    except BaseExceptionGroup as exc:
        leaf = _meaningful_leaf(exc)
        if leaf is exc:
            raise
        raise leaf from exc


def _list_at(payload: Any, *keys: str) -> list:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = _list_at(value, *keys)
            if nested:
                return nested
    return []


_PROPOSAL_CONTAINER_KEYS = ("proposals", "invitations", "results", "items", "data")


def _proposal_nodes(payload: Any) -> list[dict]:
    """Desenvuelve ``data.vendorProposals.edges[].node`` y acepta formas planas."""
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            vendor = data.get("vendorProposals")
            if isinstance(vendor, dict):
                edges = vendor.get("edges")
                if isinstance(edges, list):
                    return [
                        edge["node"]
                        for edge in edges
                        if isinstance(edge, dict) and isinstance(edge.get("node"), dict)
                    ]
    return [
        item
        for item in _list_at(payload, *_PROPOSAL_CONTAINER_KEYS)
        if isinstance(item, dict)
    ]


_ROOM_CONTAINER_KEYS = (
    "messages",
    "message_list",
    "messageList",
    "roomMessages",
    "room_messages",
    "thread",
    "room",
    "conversation",
    "items",
    "results",
    "data",
)
_MESSAGE_ID_KEYS = ("id", "message_id", "messageId", "uid", "key")
_SENDER_KEYS = (
    "sender_id",
    "senderId",
    "sender",
    "author_id",
    "author",
    "from",
    "created_by",
    "user",
    "owner",
)
_MESSAGE_TIME_KEYS = (
    "created_at",
    "createdAt",
    "timestamp",
    "sent_at",
    "sentAt",
    "date",
    "updated_at",
    "updatedAt",
)
_MESSAGE_TEXT_KEYS = (
    "text",
    "body",
    "message",
    "content",
    "plain_text",
    "plainText",
    "preview",
)
_MESSAGE_KIND_KEYS = (
    "type",
    "kind",
    "category",
    "message_type",
    "messageType",
    "event",
    "event_type",
    "eventType",
)


def _first_value(item: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return value
    return None


def _sender_identity(value: Any) -> str | None:
    if isinstance(value, dict):
        nested = _first_value(value, ("id", "uid", "org_uid", "orgUid", "name"))
        return str(nested) if nested not in (None, "") else None
    if value in (None, ""):
        return None
    return str(value)


def _message_time(value: Any) -> datetime | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1e11:
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _message_kind(item: dict) -> str | None:
    found = [
        str(item[key]) for key in _MESSAGE_KIND_KEYS if item.get(key) not in (None, "")
    ]
    return " ".join(found) if found else None


def _message_text(value: Any) -> str | None:
    if isinstance(value, str):
        return value if value.strip() else None
    return None


def parse_room_messages(payload: Any) -> list[dict[str, Any]]:
    """Normaliza la sala de una propuesta sin asumir los nombres exactos.

    Devuelve mensajes con ``id``, ``sender``, ``timestamp``, ``text`` y
    ``kind``. Si no reconoce la forma, registra solo las claves de primer nivel
    y no devuelve nada: nunca se registran valores.
    """
    raw = [
        item
        for item in _list_at(payload, *_ROOM_CONTAINER_KEYS)
        if isinstance(item, dict)
    ]
    messages: list[dict[str, Any]] = []
    for item in raw:
        text = _message_text(_first_value(item, _MESSAGE_TEXT_KEYS))
        if text is None:
            continue
        timestamp = _message_time(_first_value(item, _MESSAGE_TIME_KEYS))
        identifier = _first_value(item, _MESSAGE_ID_KEYS)
        if identifier in (None, ""):
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            when = timestamp.isoformat() if timestamp else "sin-fecha"
            identifier = f"{when}:{digest}"
        messages.append(
            {
                "id": str(identifier),
                "sender": _sender_identity(_first_value(item, _SENDER_KEYS)),
                "timestamp": timestamp,
                "text": text,
                "kind": _message_kind(item),
            }
        )
    if messages:
        return messages
    keys = (
        ",".join(sorted(str(key) for key in payload))
        if isinstance(payload, dict)
        else type(payload).__name__
    )
    logger.info("sala de propuesta con forma desconocida; claves=%s", keys)
    return []


def _page_info(payload: Any) -> dict | None:
    """Busca el pageInfo de la lista de propuestas, sin entrar en sus ítems."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict):
        vendor = data.get("vendorProposals")
        if isinstance(vendor, dict):
            info = vendor.get("pageInfo")
            if info is None:
                info = vendor.get("page_info")
            if isinstance(info, dict):
                return info
    info = payload.get("pageInfo")
    if info is None:
        info = payload.get("page_info")
    if isinstance(info, dict):
        return info
    for key in _PROPOSAL_CONTAINER_KEYS:
        value = payload.get(key)
        if isinstance(value, dict):
            found = _page_info(value)
            if found is not None:
                return found
    return None


def _page_cursor(payload: Any) -> str | None:
    info = _page_info(payload)
    if not info:
        return None
    cursor = info.get("endCursor") or info.get("end_cursor")
    return str(cursor) if cursor else None


def _page_has_next(payload: Any) -> bool:
    info = _page_info(payload)
    if not info:
        return True
    value = info.get("hasNextPage")
    if value is None:
        value = info.get("has_next_page")
    if value is None:
        return True
    return bool(value)


def _top_level_key_names(payload: Any) -> str:
    if not isinstance(payload, dict):
        return type(payload).__name__
    return ",".join(sorted(str(key) for key in payload))


SMART_ROW_ID_KEYS = ("id", "job_id", "jobId")


def _smart_row_id(row: Any) -> str | None:
    if not isinstance(row, dict):
        return None
    for key in SMART_ROW_ID_KEYS:
        value = row.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _looks_like_job(row: Any) -> bool:
    return _smart_row_id(row) is not None


def _with_id(row: dict) -> dict:
    job_id = _smart_row_id(row)
    if row.get("id") in (None, "") and job_id is not None:
        return {**row, "id": job_id}
    return row


def _job_like(row: Any) -> bool:
    if not isinstance(row, dict) or _smart_row_id(row) is None:
        return False
    url = row.get("url")
    return row.get("title") not in (None, "") or "/jobs/" in str(url or "")


def _job_list(rows: list) -> bool:
    return any(_job_like(row) for row in rows)


def _job_rows_anywhere(value: Any, *, depth: int = 0) -> list[dict]:
    """Busca una lista de filas con forma de job sin asumir la clave contenedora."""
    if depth > 4:
        return []
    if isinstance(value, dict):
        edges = value.get("edges")
        if isinstance(edges, list):
            nodes = [
                edge["node"]
                for edge in edges
                if isinstance(edge, dict) and isinstance(edge.get("node"), dict)
            ]
            rows = [node for node in nodes if _looks_like_job(node)]
            if rows:
                return rows
        for item in value.values():
            if isinstance(item, list) and _job_list(item):
                return [row for row in item if isinstance(row, dict)]
        for item in value.values():
            found = _job_rows_anywhere(item, depth=depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, list) and _job_list(item):
                return [row for row in item if isinstance(row, dict)]
            found = _job_rows_anywhere(item, depth=depth + 1)
            if found:
                return found
    return []


def _smart_job_rows(payload: Any) -> list[dict]:
    """Extrae filas de smart_search sin asumir una forma de respuesta concreta.

    La forma de smart_search todavía no está verificada. Las filas reconocibles
    se devuelven tal cual; las que no se reconocen se omiten y se cuentan. Si el
    payload no venía vacío y no quedó ninguna fila, se registra un aviso con
    nombres de claves, nunca con valores.
    """
    candidates = _list_at(payload, "jobs", "results", "data", "recommendations")
    if not candidates:
        candidates = _job_rows_anywhere(payload)
    kept = [_with_id(row) for row in candidates if _looks_like_job(row)]
    skipped = len(candidates) - len(kept)
    if not kept and payload:
        top = (
            ",".join(sorted(str(key) for key in payload))
            if isinstance(payload, dict)
            else type(payload).__name__
        )
        row_keys = sorted(
            {str(key) for row in candidates if isinstance(row, dict) for key in row}
        )
        logger.warning(
            "smart_search sin filas reconocibles; claves=%s claves_fila=%s omitidas=%d",
            top,
            ",".join(row_keys),
            skipped,
        )
    elif skipped:
        logger.info("smart_search filas omitidas=%d", skipped)
    return kept


class RealMcp:
    """Abre una sesión MCP corta por llamada."""

    def __init__(self, oauth_path) -> None:
        self.oauth_path = oauth_path

    async def call_json(self, tool: str, arguments: dict) -> dict:
        async with McpTransport(self.oauth_path) as transport:
            return await transport.call_json(tool, arguments)


class UpworkClient:
    def __init__(
        self,
        *,
        db: Database,
        oauth_path,
        org_uid: str | None = None,
        mcp: Any | None = None,
        limiter: RateLimiter | None = None,
        sleep: Any | None = None,
    ) -> None:
        self.db = db
        self._oauth_path = oauth_path
        self.mcp = mcp if mcp is not None else RealMcp(oauth_path)
        self._org_uid = org_uid
        self.limiter = limiter or RateLimiter()
        self._sleep = sleep

    @property
    def org_uid(self) -> str | None:
        return self._org_uid

    def _check_policy(
        self,
        tool: str,
        action: str | None,
        params: dict,
        *,
        approved: bool,
    ) -> None:
        if tool not in ALLOWED_ACTIONS:
            raise UpworkPolicyError(f"herramienta no permitida: {tool}")
        if action not in ALLOWED_ACTIONS[tool]:
            raise UpworkPolicyError(f"acción no permitida: {tool}.{action}")
        if tool == "confirm_preview":
            if not approved:
                raise UpworkPolicyError(
                    "confirm_preview solo se llama desde el flujo de aprobación"
                )
            if params.get("type") != "proposal":
                raise UpworkPolicyError("solo se confirma type=proposal")
            if set(params) - {"type", "preview_id"}:
                raise UpworkPolicyError("parámetros extra en confirm_preview")
        elif approved:
            raise UpworkPolicyError("aprobación solo válida para confirm_preview")
        create = tool == "manage_proposals" and action == "create"
        if create and "portfolio_project_ids" in params:
            ids = params["portfolio_project_ids"]
            if not (
                isinstance(ids, list)
                and len(ids) == 1
                and isinstance(ids[0], str)
                and re.fullmatch(r"[0-9]{1,24}", ids[0])
            ):
                raise UpworkPolicyError("se requiere un solo ID de portafolio")
            self._reject_forbidden(
                {k: v for k, v in params.items() if k != "portfolio_project_ids"}
            )
        else:
            self._reject_forbidden(params)
        if create:
            extra = set(params) - CREATE_KEYS
            if extra:
                raise UpworkPolicyError(
                    f"parámetros no permitidos en create: {sorted(extra)}"
                )
            for required in ("job_reference", "cover_letter", "charged_amount"):
                if params.get(required) in (None, ""):
                    raise UpworkPolicyError(f"falta {required} en create")
            if not isinstance(params.get("answers", []), list):
                raise UpworkPolicyError("answers debe ser una lista")
            duration = params.get("estimated_duration")
            if duration is not None and duration not in ESTIMATED_DURATIONS:
                raise UpworkPolicyError("estimated_duration inválido")
            method = params.get("application_method")
            if method is not None and method != "cover_letter":
                raise UpworkPolicyError("application_method no permitido")
            self._check_payment_terms(params)

    @staticmethod
    def _check_payment_terms(params: dict) -> None:
        mode = params.get("payment_mode")
        milestones = params.get("milestones")
        if mode is not None and mode not in PAYMENT_MODES:
            raise UpworkPolicyError("payment_mode inválido")
        if mode == "by_milestone":
            if milestones is None:
                raise UpworkPolicyError("faltan milestones para pago por tramos")
        elif mode == "by_project":
            if milestones is not None:
                raise UpworkPolicyError("milestones no aplican a pago por proyecto")
        elif milestones is not None:
            raise UpworkPolicyError("milestones requiere payment_mode by_milestone")
        if milestones is not None:
            try:
                validate_milestones(milestones, params.get("charged_amount"))
            except TermsError as exc:
                raise UpworkPolicyError(f"milestones inválidos: {exc}") from exc

    def _reject_forbidden(self, value: Any, path: str = "") -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in FORBIDDEN_KEYS:
                    raise UpworkPolicyError(
                        f"parámetro prohibido en el MVP: {path}{key}"
                    )
                self._reject_forbidden(item, f"{path}{key}.")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                self._reject_forbidden(item, f"{path}{index}.")

    @staticmethod
    def _category(tool: str, action: str | None) -> str:
        if tool == "find_jobs" and action in {"search", "smart_search"}:
            return "search"
        if tool in {"manage_proposals", "confirm_preview"}:
            return "proposals"
        return "read"

    def _args_hash(self, tool: str, action: str | None, params: dict) -> str:
        payload = json.dumps(
            {"tool": tool, "action": action, "params": params},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def _call(
        self,
        tool: str,
        action: str | None,
        params: dict | None = None,
        *,
        approved: bool = False,
        telegram_user_id: int | None = None,
        lead_id: int | None = None,
        paced: bool = False,
    ) -> dict:
        params = params or {}
        self._check_policy(tool, action, params, approved=approved)
        if tool != "list_accounts" and not self._org_uid:
            await self._load_org_uid()
        retryable = tool in READ_TOOLS or (
            tool == "manage_proposals" and action == "create"
        )
        backoffs = NETWORK_BACKOFF_SECONDS if retryable else ()
        attempt = 0
        while True:
            try:
                return await self._invoke(
                    tool,
                    action,
                    params,
                    telegram_user_id=telegram_user_id,
                    lead_id=lead_id,
                    paced=paced,
                )
            except (
                LocalRateLimit,
                UpworkAuthError,
                UpworkRateLimit,
                OrgUidError,
                UpworkPolicyError,
            ):
                raise
            except UpworkError as exc:
                if (
                    not retryable
                    or not is_transient_upwork_error(exc)
                    or attempt >= len(backoffs)
                ):
                    raise
                delay = backoffs[attempt]
                attempt += 1
                logger.warning(
                    "error transitorio de Upwork tool=%s action=%s reintento=%s "
                    "espera=%.0fs code=%s",
                    tool,
                    action,
                    attempt,
                    delay,
                    exc.code or "unknown",
                )
                await self._sleep_for(delay)
            except Exception as exc:
                if not retryable or attempt >= len(backoffs):
                    logger.warning(
                        "fallo de red con Upwork tool=%s action=%s tipo=%s",
                        tool,
                        action,
                        type(exc).__name__,
                    )
                    raise UpworkError(f"fallo de red con Upwork: {exc}") from exc
                delay = backoffs[attempt]
                attempt += 1
                logger.warning(
                    "fallo de red con Upwork tool=%s action=%s reintento=%s "
                    "espera=%.0fs tipo=%s",
                    tool,
                    action,
                    attempt,
                    delay,
                    type(exc).__name__,
                )
                await self._sleep_for(delay)

    async def _sleep_for(self, delay: float) -> None:
        if self._sleep is not None:
            await self._sleep(delay)
        else:
            await asyncio.sleep(delay)

    async def _invoke(
        self,
        tool: str,
        action: str | None,
        params: dict,
        *,
        telegram_user_id: int | None,
        lead_id: int | None,
        paced: bool,
    ) -> dict:
        category = self._category(tool, action)
        if paced:
            await self.limiter.wait(category)
        else:
            self.limiter.acquire(category)
        if tool == "list_accounts":
            arguments: dict[str, Any] = {}
        else:
            arguments = {}
            if action is not None:
                arguments["action"] = action
            if self._org_uid:
                arguments["org_uid"] = self._org_uid
            arguments["params"] = params
        args_hash = self._args_hash(tool, action, params)
        try:
            payload = await self._call_once(f"{TOOL_PREFIX}{tool}", arguments)
        except McpToolError as exc:
            code, message, retry = _walk_error(exc.payload)
            if code in RATE_LIMIT_CODES or (retry is not None and code is None):
                self.db.audit(
                    tool=tool,
                    action=str(action),
                    args_hash=args_hash,
                    outcome=f"rate_limit:{code}",
                    telegram_user_id=telegram_user_id,
                    lead_id=lead_id,
                )
                raise UpworkRateLimit(
                    message or "límite de Upwork", code=code, retry_after=retry
                ) from exc
            self.db.audit(
                tool=tool,
                action=str(action),
                args_hash=args_hash,
                outcome=f"error:{code or 'unknown'}",
                telegram_user_id=telegram_user_id,
                lead_id=lead_id,
            )
            raise UpworkError(
                message or "error de Upwork", code=code, retry_after=retry
            ) from exc
        except (CredentialsError, OAuthFlowError) as exc:
            self.db.audit(
                tool=tool,
                action=str(action),
                args_hash=args_hash,
                outcome="auth_error",
                telegram_user_id=telegram_user_id,
                lead_id=lead_id,
            )
            raise UpworkAuthError(
                "credenciales de Upwork vencidas", code="AUTH"
            ) from exc
        except Exception:
            self.db.audit(
                tool=tool,
                action=str(action),
                args_hash=args_hash,
                outcome="network_error",
                telegram_user_id=telegram_user_id,
                lead_id=lead_id,
            )
            raise
        self.db.audit(
            tool=tool,
            action=str(action),
            args_hash=args_hash,
            outcome="ok",
            telegram_user_id=telegram_user_id,
            lead_id=lead_id,
        )
        if self.db.get_kv("auth_notified") == "1":
            self.db.set_kv("auth_notified", "0")
        return payload

    async def _call_once(self, tool: str, arguments: dict) -> dict:
        try:
            return await _call_json(self.mcp, tool, arguments)
        except CredentialsError as exc:
            if not is_auth_refusal(exc):
                raise
            await ensure_fresh_token(
                self._oauth_path,
                force=True,
                current_access=stored_access_token(self._oauth_path),
            )
            return await _call_json(self.mcp, tool, arguments)

    async def _load_org_uid(self) -> str:
        payload = await self.list_accounts()
        accounts = payload.get("accounts") if isinstance(payload, dict) else None
        talents = [
            account
            for account in accounts or []
            if isinstance(account, dict)
            and str(account.get("role") or "").upper() == "TALENT"
        ]
        if len(talents) != 1:
            raise OrgUidError(
                "no hay una única cuenta TALENT en list_accounts; "
                "define upwork.org_uid en ronin.yaml"
            )
        uid = talents[0].get("org_uid")
        if not uid:
            raise OrgUidError(
                "la cuenta TALENT no trae org_uid; define upwork.org_uid en ronin.yaml"
            )
        self._org_uid = str(uid)
        return self._org_uid

    @staticmethod
    def _jobs(payload: dict) -> list[dict]:
        return [
            job
            for job in _list_at(payload, "jobs", "results", "data")
            if isinstance(job, dict)
        ]

    @staticmethod
    def _items(payload: dict) -> list[dict]:
        return [
            item
            for item in _list_at(
                payload, "proposals", "invitations", "results", "items", "data"
            )
            if isinstance(item, dict)
        ]

    async def list_accounts(self) -> dict:
        return await self._call("list_accounts", None, {})

    async def search_jobs(self, params: dict, *, paced: bool = False) -> list[dict]:
        rows, _ = await self.search_jobs_page(params, paced=paced)
        return rows

    async def search_jobs_page(
        self, params: dict, *, paced: bool = False, expect_cursor: bool = False
    ) -> tuple[list[dict], str | None]:
        payload = await self._call("find_jobs", "search", params, paced=paced)
        cursor = _page_cursor(payload) if _page_has_next(payload) else None
        rows = self._jobs(payload)
        if expect_cursor and rows and not cursor:
            logger.info("busqueda sin cursor; claves=%s", _top_level_key_names(payload))
        return rows, cursor

    async def smart_search(self, params: dict, *, paced: bool = False) -> list[dict]:
        rows, _ = await self.smart_search_page(params, paced=paced)
        return rows

    async def smart_search_page(
        self, params: dict, *, paced: bool = False, expect_cursor: bool = False
    ) -> tuple[list[dict], str | None]:
        payload = await self._call("find_jobs", "smart_search", params, paced=paced)
        cursor = _page_cursor(payload) if _page_has_next(payload) else None
        rows = _smart_job_rows(payload)
        if expect_cursor and rows and not cursor:
            logger.info(
                "smart_search sin cursor; claves=%s", _top_level_key_names(payload)
            )
        return rows, cursor

    async def get_job(self, job_id: str, *, paced: bool = False) -> dict:
        payload = await self._call("find_jobs", "get", {"id": job_id}, paced=paced)
        for key in ("job", "job_posting", "result"):
            value = payload.get(key)
            if isinstance(value, dict):
                return value
        return payload

    async def list_proposals(
        self, status: str = "Accepted", **extra: Any
    ) -> list[dict]:
        params = {"status": status, "limit": 25, **extra}
        return _proposal_nodes(
            await self._call("list_freelancer_proposals", "list", params)
        )

    async def proposals_page(
        self,
        status: str = "Accepted",
        *,
        limit: int = 10,
        cursor: str | None = None,
        sort_field: str | None = None,
        sort_order: str | None = None,
        paced: bool = False,
    ) -> tuple[list[dict], str | None]:
        params: dict[str, Any] = {"status": status, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        if sort_field:
            params["sort_field"] = sort_field
        if sort_order:
            params["sort_order"] = sort_order
        payload = await self._call(
            "list_freelancer_proposals", "list", params, paced=paced
        )
        cursor = _page_cursor(payload) if _page_has_next(payload) else None
        return _proposal_nodes(payload), cursor

    async def get_room(
        self, proposal_id: str, *, paced: bool = False
    ) -> list[dict[str, Any]]:
        """Lee la sala de una propuesta. Solo lectura; la forma no está verificada."""
        payload = await self._call(
            "list_freelancer_proposals",
            "get_room",
            {"proposal_id": str(proposal_id)},
            paced=paced,
        )
        return parse_room_messages(payload)

    async def list_invitations(
        self,
        job_posting_id: str | None = None,
        status: str = "pending",
        *,
        cursor: str | None = None,
        limit: int = 10,
    ) -> list[dict]:
        page = await self.invitations_page(
            job_posting_id, status, cursor=cursor, limit=limit
        )
        return page["items"]

    async def invitations_page(
        self,
        job_posting_id: str | None = None,
        status: str = "pending",
        *,
        cursor: str | None = None,
        limit: int = 10,
        paced: bool = False,
    ) -> dict:
        params: dict[str, Any] = {"status": status, "limit": limit}
        if job_posting_id:
            params["job_posting_id"] = job_posting_id
        if cursor:
            params["cursor"] = cursor
        payload = await self._call(
            "list_freelancer_proposals", "invitations", params, paced=paced
        )
        return {
            "items": self._items(payload),
            "has_next": _page_has_next(payload),
            "cursor": _page_cursor(payload),
        }

    async def dashboard(self) -> dict:
        return await self._call("get_freelancer_dashboard", "check", {})

    async def create_proposal_preview(
        self,
        *,
        job_reference: str,
        cover_letter: str,
        charged_amount: float,
        answers: list[dict[str, str]],
        estimated_duration: str | None = None,
        application_method: str | None = None,
        portfolio_project_id: str | None = None,
        payment_mode: str | None = None,
        milestones: list[dict] | None = None,
        lead_id: int | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "job_reference": str(job_reference),
            "cover_letter": cover_letter,
            "charged_amount": charged_amount,
            "answers": answers,
        }
        if portfolio_project_id is not None:
            params["portfolio_project_ids"] = [portfolio_project_id]
        if estimated_duration is not None:
            params["estimated_duration"] = estimated_duration
        if application_method is not None:
            params["application_method"] = application_method
        if payment_mode is not None:
            params["payment_mode"] = payment_mode
        if milestones is not None:
            params["milestones"] = milestones
        payload = await self._call(
            "manage_proposals", "create", params, lead_id=lead_id
        )
        preview = self._preview(payload)
        reason = _requirement_reason(preview)
        if reason:
            raise ProposalRequirementError(reason)
        if application_method is None and _needs_application_method(preview):
            params["application_method"] = "cover_letter"
            payload = await self._call(
                "manage_proposals", "create", params, lead_id=lead_id
            )
            preview = self._preview(payload)
            reason = _requirement_reason(preview)
            if reason:
                raise ProposalRequirementError(reason)
        if not (preview.get("preview_id") or preview.get("id")):
            logger.info(
                "preview sin id lead=%s keys=%s",
                lead_id,
                ",".join(sorted(str(key) for key in payload)),
            )
        return preview

    @staticmethod
    def _preview(payload: dict) -> dict:
        found: dict | None = None
        for key in ("preview", "data", "result"):
            value = payload.get(key)
            if isinstance(value, dict):
                found = value
                break
        if found is None:
            return dict(payload)
        preview = dict(found)
        for key in (
            "preview_id",
            "expires_at",
            "status",
            "next_step",
            "payment_options",
        ):
            top = payload.get(key)
            if top:
                preview[key] = top
        return preview

    async def confirm_proposal(
        self,
        *,
        preview_id: str,
        telegram_user_id: int | None,
        lead_id: int | None = None,
    ) -> dict:
        return await self._call(
            "confirm_preview",
            "confirm",
            {"type": "proposal", "preview_id": preview_id},
            approved=True,
            telegram_user_id=telegram_user_id,
            lead_id=lead_id,
        )

    async def get_preview(self, preview_type: str, preview_id: str) -> dict:
        payload = await self._call(
            "get_preview", "get", {"type": preview_type, "id": preview_id}
        )
        for key in ("preview", "data", "result"):
            value = payload.get(key)
            if isinstance(value, dict):
                return value
        return payload


__all__ = [
    "LocalRateLimit",
    "OrgUidError",
    "ProposalRequirementError",
    "RateLimiter",
    "UpworkAuthError",
    "UpworkClient",
    "UpworkError",
    "UpworkPolicyError",
    "UpworkRateLimit",
    "is_job_closed_or_private",
    "is_transient_upwork_error",
    "parse_room_messages",
]
