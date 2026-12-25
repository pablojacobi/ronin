"""Lectura de las respuestas de Upwork: listas, páginas, mensajes y previews."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from typing import Any

from ...errors import BilingualText

# El nombre es el del cliente: los avisos salen igual que antes en el log.
logger = logging.getLogger("ronin.portals.upwork.client")


def _is_true(data: dict, *keys: str) -> bool:
    return any(data.get(key) is True for key in keys)


def _methods(data: dict) -> set[str]:
    raw = data.get("application_methods")
    if not isinstance(raw, list):
        return set()
    return {str(item).lower() for item in raw}


_ONLY_AI_INTERVIEW = BilingualText(
    "el job solo admite entrevista con IA", "the job only accepts an AI interview"
)
_NEEDS_MILESTONES = BilingualText(
    "el job exige milestones", "the job requires milestones"
)


def _requirement_reason(preview: dict) -> BilingualText | None:
    if _is_true(
        preview, "ai_interview_only", "requires_ai_interview", "only_ai_interview"
    ):
        return _ONLY_AI_INTERVIEW
    if _methods(preview) == {"ai_interview"}:
        return _ONLY_AI_INTERVIEW
    if str(
        preview.get("application_method") or ""
    ).lower() == "ai_interview" and "cover_letter" not in _methods(preview):
        return _ONLY_AI_INTERVIEW
    if _is_true(preview, "milestones_required", "requires_milestones"):
        return _NEEDS_MILESTONES
    if str(preview.get("payment_mode_required") or "").lower() == "by_milestone":
        return _NEEDS_MILESTONES
    return None


def _needs_application_method(preview: dict) -> bool:
    if _is_true(preview, "application_method_required", "requires_application_method"):
        return True
    methods = _methods(preview)
    return "cover_letter" in methods and "ai_interview" in methods


def _nested_field(payload: Any, key: str) -> Any:
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if key in item:
                return item[key]
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return None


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
