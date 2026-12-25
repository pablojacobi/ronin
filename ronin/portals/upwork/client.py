"""Cliente MCP de Upwork con lista blanca, límites y auditoría."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from ...db import Database
from ...errors import english
from ...terms import PAYMENT_MODES, TermsError, validate_milestones
from .errors import (  # noqa: F401  (se siguen importando desde aquí)
    OrgUidError,
    ProposalRequirementError,
    UpworkAuthError,
    UpworkError,
    UpworkPolicyError,
    UpworkRateLimit,
    _meaningful_leaf,
    _walk_error,
    is_job_closed_or_private,
    is_transient_upwork_error,
)
from .oauth import (
    CredentialsError,
    McpToolError,
    McpTransport,
    OAuthFlowError,
    ensure_fresh_token,
    is_auth_refusal,
    stored_access_token,
)
from .payloads import (  # noqa: F401  (se siguen importando desde aquí)
    _MESSAGE_ID_KEYS,
    _MESSAGE_KIND_KEYS,
    _MESSAGE_TEXT_KEYS,
    _MESSAGE_TIME_KEYS,
    _SENDER_KEYS,
    _list_at,
    _needs_application_method,
    _nested_field,
    _page_cursor,
    _page_has_next,
    _page_info,
    _proposal_nodes,
    _requirement_reason,
    _smart_job_rows,
    _top_level_key_names,
    parse_room_messages,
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


async def _call_json(mcp: Any, tool: str, arguments: dict) -> dict:
    try:
        return await mcp.call_json(tool, arguments)
    except BaseExceptionGroup as exc:
        leaf = _meaningful_leaf(exc)
        if leaf is exc:
            raise
        raise leaf from exc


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
        self._pending_search_name: str | None = None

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
            raise UpworkPolicyError(
                f"herramienta no permitida: {tool}", f"tool not allowed: {tool}"
            )
        if action not in ALLOWED_ACTIONS[tool]:
            raise UpworkPolicyError(
                f"acción no permitida: {tool}.{action}",
                f"action not allowed: {tool}.{action}",
            )
        if tool == "confirm_preview":
            if not approved:
                raise UpworkPolicyError(
                    "confirm_preview solo se llama desde el flujo de aprobación",
                    "confirm_preview is only called from the approval flow",
                )
            if params.get("type") != "proposal":
                raise UpworkPolicyError(
                    "solo se confirma type=proposal", "only type=proposal is confirmed"
                )
            if set(params) - {"type", "preview_id"}:
                raise UpworkPolicyError(
                    "parámetros extra en confirm_preview",
                    "extra parameters in confirm_preview",
                )
        elif approved:
            raise UpworkPolicyError(
                "aprobación solo válida para confirm_preview",
                "approval is only valid for confirm_preview",
            )
        create = tool == "manage_proposals" and action == "create"
        if create and "portfolio_project_ids" in params:
            ids = params["portfolio_project_ids"]
            if not (
                isinstance(ids, list)
                and len(ids) == 1
                and isinstance(ids[0], str)
                and re.fullmatch(r"[0-9]{1,24}", ids[0])
            ):
                raise UpworkPolicyError(
                    "se requiere un solo ID de portafolio",
                    "exactly one portfolio ID is required",
                )
            self._reject_forbidden(
                {k: v for k, v in params.items() if k != "portfolio_project_ids"}
            )
        else:
            self._reject_forbidden(params)
        if create:
            extra = set(params) - CREATE_KEYS
            if extra:
                raise UpworkPolicyError(
                    f"parámetros no permitidos en create: {sorted(extra)}",
                    f"parameters not allowed in create: {sorted(extra)}",
                )
            for required in ("job_reference", "cover_letter", "charged_amount"):
                if params.get(required) in (None, ""):
                    raise UpworkPolicyError(
                        f"falta {required} en create",
                        f"{required} is missing in create",
                    )
            if not isinstance(params.get("answers", []), list):
                raise UpworkPolicyError(
                    "answers debe ser una lista", "answers must be a list"
                )
            duration = params.get("estimated_duration")
            if duration is not None and duration not in ESTIMATED_DURATIONS:
                raise UpworkPolicyError(
                    "estimated_duration inválido", "estimated_duration is not valid"
                )
            method = params.get("application_method")
            if method is not None and method != "cover_letter":
                raise UpworkPolicyError(
                    "application_method no permitido", "application_method not allowed"
                )
            self._check_payment_terms(params)

    @staticmethod
    def _check_payment_terms(params: dict) -> None:
        mode = params.get("payment_mode")
        milestones = params.get("milestones")
        if mode is not None and mode not in PAYMENT_MODES:
            raise UpworkPolicyError(
                "payment_mode inválido", "payment_mode is not valid"
            )
        if mode == "by_milestone":
            if milestones is None:
                raise UpworkPolicyError(
                    "faltan milestones para pago por tramos",
                    "milestones are missing for payment by milestone",
                )
        elif mode == "by_project":
            if milestones is not None:
                raise UpworkPolicyError(
                    "milestones no aplican a pago por proyecto",
                    "milestones do not apply to payment by project",
                )
        elif milestones is not None:
            raise UpworkPolicyError(
                "milestones requiere payment_mode by_milestone",
                "milestones requires payment_mode by_milestone",
            )
        if milestones is not None:
            try:
                validate_milestones(milestones, params.get("charged_amount"))
            except TermsError as exc:
                raise UpworkPolicyError(
                    f"milestones inválidos: {exc}",
                    f"invalid milestones: {english(exc)}",
                ) from exc

    def _reject_forbidden(self, value: Any, path: str = "") -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in FORBIDDEN_KEYS:
                    raise UpworkPolicyError(
                        f"parámetro prohibido en el MVP: {path}{key}",
                        f"parameter forbidden in the MVP: {path}{key}",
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
                    raise UpworkError(
                        f"fallo de red con Upwork: {exc}",
                        f"network failure with Upwork: {exc}",
                    ) from exc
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
                    message or "límite de Upwork",
                    message or "Upwork limit",
                    code=code,
                    retry_after=retry,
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
                message or "error de Upwork",
                message or "Upwork error",
                code=code,
                retry_after=retry,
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
            if stored_access_token(self._oauth_path) is None:
                raise UpworkAuthError(
                    "no hay una sesión de Upwork que se pueda usar",
                    "there is no usable Upwork session",
                    code="AUTH",
                ) from exc
            raise UpworkAuthError(
                "credenciales de Upwork vencidas",
                "expired Upwork credentials",
                code="AUTH",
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
                "define upwork.org_uid en ronin.yaml",
                "there is no single TALENT account in list_accounts; set "
                "upwork.org_uid "
                "in ronin.yaml",
            )
        uid = talents[0].get("org_uid")
        if not uid:
            raise OrgUidError(
                "la cuenta TALENT no trae org_uid; define upwork.org_uid en ronin.yaml",
                "the TALENT account has no org_uid; set upwork.org_uid in ronin.yaml",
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
        self,
        params: dict,
        *,
        paced: bool = False,
        expect_cursor: bool = False,
        search_name: str | None = None,
    ) -> tuple[list[dict], str | None]:
        pending = getattr(self, "_pending_search_name", None)
        self._pending_search_name = None
        name = search_name if search_name is not None else pending
        payload = await self._call("find_jobs", "search", params, paced=paced)
        cursor = _page_cursor(payload) if _page_has_next(payload) else None
        rows = self._jobs(payload)
        if not rows:
            self._log_empty_search(name, params, payload)
        if expect_cursor and rows and not cursor:
            logger.info("busqueda sin cursor; claves=%s", _top_level_key_names(payload))
        return rows, cursor

    def _log_empty_search(
        self, search_name: str | None, params: dict, payload: Any
    ) -> None:
        reason = _nested_field(payload, "empty_reason")
        if not reason:
            return
        filters = _nested_field(payload, "filters_applied")
        if isinstance(filters, dict):
            keys = sorted(str(key) for key in filters)
        elif isinstance(filters, list):
            keys = sorted(str(item) for item in filters)
        else:
            keys = []
        if search_name:
            label = str(search_name)
        else:
            label = str(params.get("query") or params.get("title") or "")
        day = datetime.now(UTC).date().isoformat()
        kv_key = f"empty_search_log:{label}"
        if self.db.get_kv(kv_key) == day:
            return
        self.db.set_kv(kv_key, day)
        logger.info(
            "busqueda sin resultados name=%s empty_reason=%s filtros_aplicados=%s",
            label,
            reason,
            ",".join(keys),
        )

    async def smart_search(self, params: dict, *, paced: bool = False) -> list[dict]:
        rows, _ = await self.smart_search_page(params, paced=paced)
        return rows

    async def smart_search_page(
        self, params: dict, *, paced: bool = False, expect_cursor: bool = False
    ) -> tuple[list[dict], str | None]:
        pending = getattr(self, "_pending_search_name", None)
        self._pending_search_name = None
        payload = await self._call("find_jobs", "smart_search", params, paced=paced)
        cursor = _page_cursor(payload) if _page_has_next(payload) else None
        rows = _smart_job_rows(payload)
        if not rows:
            self._log_empty_search(pending, params, payload)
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
            raise ProposalRequirementError(reason, reason.en)
        if application_method is None and _needs_application_method(preview):
            params["application_method"] = "cover_letter"
            payload = await self._call(
                "manage_proposals", "create", params, lead_id=lead_id
            )
            preview = self._preview(payload)
            reason = _requirement_reason(preview)
            if reason:
                raise ProposalRequirementError(reason, reason.en)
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
