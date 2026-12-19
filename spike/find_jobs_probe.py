"""Read-only probe for the Upwork MCP search and proposal room schemas.

Usage:
    uv run spike/find_jobs_probe.py
    RONIN_UPWORK_ORG_UID=<uid> uv run spike/find_jobs_probe.py
    uv run spike/find_jobs_probe.py --org-uid <uid> --oauth-path <path>

When no ``--org-uid``, ``RONIN_UPWORK_ORG_UID`` or ``upwork.org_uid`` is given,
it calls ``list_accounts`` in the same MCP session and uses the single TALENT
account's ``org_uid`` without printing it. It prints the ``find_jobs`` input
schema from ``tools/list``; for three ``search`` calls, one ``smart_search``
call per mode (``best_match`` and ``most_recent``) and the proposal calls it
prints only the KEYS of the response rows, the top-level response keys and the
keys of any page-info object, never their values. Then it prints the
``list_freelancer_proposals`` input schema, lists three proposals for each
status filter the service already uses (stopping at the first filter with a
proposal id) and shows only the KEY structure of the selected proposal, and
reads that proposal's room with action ``get_room`` to print the KEY structure
of the response (dict keys and list lengths), which keys
``parse_room_messages`` looks for are present in each message-like dict, the
Python type and digit count of a timestamp-like field, and the normalized
message counts. Dynamic dict keys (ids, emails) are printed as
``<dynamic-key>``. It never prints titles, descriptions, budgets, amounts,
ids, sender identities, message text, client data or cover letters, and it
refuses anything outside the read-only allowlist below.

This probe is meant to run only on the server, through
``docker compose run --rm --entrypoint python ronin spike/find_jobs_probe.py``,
so it shares the service's data volume. It may refresh and rewrite the token
file under the same file lock the service uses, exactly like the service does;
never run it from another machine or against another data directory. It refuses
to start when the OAuth file does not already exist, so it never creates a
separate session.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ronin.config import Settings
from ronin.upwork.client import (
    _MESSAGE_ID_KEYS,
    _MESSAGE_KIND_KEYS,
    _MESSAGE_TEXT_KEYS,
    _MESSAGE_TIME_KEYS,
    _SENDER_KEYS,
    parse_room_messages,
)
from ronin.upwork.oauth import CredentialsError, McpToolError, McpTransport

ALLOWED_CALLS: dict[str, frozenset[str | None]] = {
    "list_tools": frozenset({None}),
    "list_accounts": frozenset({None}),
    "find_jobs": frozenset({"search", "get", "smart_search"}),
    "list_freelancer_proposals": frozenset({"list", "get_room"}),
}

PROPOSAL_ID_KEYS = ("id", "proposal_id", "proposalId", "uid", "key")
PROPOSAL_CONTAINER_KEYS = ("proposal", "node")
PROPOSAL_STATUSES = (
    "Accepted",
    "Pending",
    "Offered",
    "Hired",
    "Activated",
    "Declined",
    "Withdrawn",
)
DYNAMIC_KEY = "<dynamic-key>"
SAFE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")
LONG_DIGITS_RE = re.compile(r"[0-9]{4,}")
MESSAGE_LOOKUP_KEYS = (
    ("id", _MESSAGE_ID_KEYS),
    ("sender", _SENDER_KEYS),
    ("timestamp", _MESSAGE_TIME_KEYS),
    ("text", _MESSAGE_TEXT_KEYS),
    ("kind", _MESSAGE_KIND_KEYS),
)

SEARCHES: tuple[dict[str, Any], ...] = (
    # La forma que hoy manda config/searches.yaml: title y rate_min no
    # aparecen en el esquema registrado, así que esta búsqueda los prueba.
    {
        "title": "Python",
        "job_type": "hourly",
        "rate_min": 25,
        "sort": "recency",
        "limit": 10,
        "verified_payment_only": True,
        "proposals_max": 30,
    },
    {
        "query": "automatización",
        "job_type": "fixed",
        "experience_level": "intermediate",
        "limit": 10,
    },
    {
        "query": "desarrollo web",
        "sort": "relevance",
        "verified_payment_only": True,
        "proposals_max": 5,
        "client_hires_min": 1,
        "limit": 10,
    },
)

SMART_SEARCHES: tuple[dict[str, Any], ...] = (
    {"mode": "best_match", "limit": 3},
    {"mode": "most_recent", "limit": 3},
)


def check_call(tool: str, action: str | None = None) -> tuple[bool, str]:
    """Devuelve (permitido, motivo) para un par herramienta+acción."""
    if tool not in ALLOWED_CALLS:
        return False, "tool is not in the read-only allowlist"
    if action not in ALLOWED_CALLS[tool]:
        return False, f"action {action!r} is not in the read-only allowlist"
    return True, "allowed by read-only allowlist"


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


def _job_rows(payload: Any) -> list:
    return _list_at(payload, "jobs", "results", "recommendations", "data")


def row_keys(payload: dict) -> list[str]:
    """Solo los nombres de campo de cada fila; nunca sus valores."""
    rows = _job_rows(payload)
    keys: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            keys.update(str(key) for key in row)
    return sorted(keys)


def top_level_keys(payload: Any) -> list[str]:
    """Nombres de las claves del nivel superior; nunca sus valores."""
    if not isinstance(payload, dict):
        return []
    return sorted(str(key) for key in payload)


def page_info_keys(payload: Any) -> list[str]:
    """Nombres de las claves de pageInfo/page_info, esté donde esté."""
    found: dict | None = None
    for item in iter_dicts(payload):
        for key in ("pageInfo", "page_info"):
            value = item.get(key)
            if isinstance(value, dict):
                found = value
                break
        if found is not None:
            break
    if found is None:
        return []
    return sorted(str(key) for key in found)


NESTED_KEYS_LIMIT = 20


def nested_keys(payload: Any) -> dict[str, list[str]]:
    """Claves de cada entrada de nivel superior que sea un objeto; nunca valores."""
    if not isinstance(payload, dict):
        return {}
    result: dict[str, list[str]] = {}
    for key, value in payload.items():
        if not isinstance(value, dict):
            continue
        keys = sorted(str(child) for child in value)
        if len(keys) > NESTED_KEYS_LIMIT:
            omitted = len(keys) - NESTED_KEYS_LIMIT
            keys = keys[:NESTED_KEYS_LIMIT] + [f"... ({omitted} omitted)"]
        result[str(key)] = keys
    return result


def summarize_rows(payload: Any) -> dict:
    """Resumen de una respuesta de jobs: conteos y claves, nunca valores."""
    return {
        "row_count": len(_job_rows(payload)),
        "row_keys": row_keys(payload),
        "response_keys": top_level_keys(payload),
        "nested_keys": nested_keys(payload),
        "page_info_keys": page_info_keys(payload),
    }


def summarize_search(payload: dict) -> dict:
    return summarize_rows(payload)


def talent_org_uid(payload: Any) -> str | None:
    """org_uid de la única cuenta TALENT, sin exponerlo nunca."""
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    talents = [
        account
        for account in accounts or []
        if isinstance(account, dict)
        and str(account.get("role") or "").upper() == "TALENT"
    ]
    if len(talents) != 1:
        return None
    uid = talents[0].get("org_uid")
    return str(uid) if uid not in (None, "") else None


def find_tool(tools: list[dict], name: str) -> dict | None:
    for tool in tools:
        published = str(tool.get("name") or "")
        if published == name or published.endswith(f"__{name}"):
            return tool
    return None


def safe_key(key: Any) -> str:
    """Solo deja pasar claves estáticas; ids, correos y similares se ocultan."""
    text = str(key)
    if SAFE_KEY_RE.match(text) and not LONG_DIGITS_RE.search(text):
        return text
    return DYNAMIC_KEY


def key_shape(value: Any) -> Any:
    """Forma de un payload: claves, largos de lista y tipos; nunca valores."""
    if isinstance(value, dict):
        shape: dict[str, Any] = {}
        for key, item in value.items():
            shape.setdefault(safe_key(key), key_shape(item))
        return shape
    if isinstance(value, list):
        return {
            "$list_len": len(value),
            "$first": key_shape(value[0]) if value else None,
        }
    return type(value).__name__


def proposal_id(item: dict) -> str | None:
    """Busca el id de la propuesta sin imprimirlo nunca."""
    holders = [item, *(item.get(key) for key in PROPOSAL_CONTAINER_KEYS)]
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        for key in PROPOSAL_ID_KEYS:
            value = holder.get(key)
            if value not in (None, ""):
                return str(value)
    return None


def iter_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from iter_dicts(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from iter_dicts(nested)


def is_message_like(item: dict) -> bool:
    keys = set(item)
    return bool(
        keys
        & (set(_MESSAGE_TEXT_KEYS) | set(_MESSAGE_TIME_KEYS) | set(_MESSAGE_KIND_KEYS))
    )


def first_value(item: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return value
    return None


def describe_message(item: dict) -> dict:
    """Claves reconocidas presentes y tipo del campo de fecha, sin valores."""
    present = {
        name: [key for key in keys if item.get(key) not in (None, "")]
        for name, keys in MESSAGE_LOOKUP_KEYS
    }
    timestamp = first_value(item, _MESSAGE_TIME_KEYS)
    digits = None
    if isinstance(timestamp, int) and not isinstance(timestamp, bool):
        digits = len(str(abs(timestamp)))
    return {
        "keys_present": present,
        "timestamp_type": type(timestamp).__name__ if timestamp is not None else None,
        "timestamp_digits": digits,
    }


def summarize_room(payload: Any) -> dict:
    parsed = parse_room_messages(payload)
    return {
        "shape": key_shape(payload),
        "message_like": [
            describe_message(item)
            for item in iter_dicts(payload)
            if is_message_like(item)
        ],
        "parsed_counts": {
            "messages": len(parsed),
            "with_sender": sum(
                message.get("sender") not in (None, "") for message in parsed
            ),
            "with_timestamp": sum(
                message.get("timestamp") is not None for message in parsed
            ),
            "with_text": sum(bool(message.get("text")) for message in parsed),
        },
    }


def proposal_items(payload: Any) -> list[dict]:
    return [
        item
        for item in _list_at(
            payload, "proposals", "invitations", "results", "items", "data"
        )
        if isinstance(item, dict)
    ]


async def _resolve_org_uid(transport: Any, tools: list[dict]) -> str | None:
    """Pide list_accounts y devuelve el org_uid TALENT sin imprimirlo nunca."""
    accounts_tool = find_tool(tools, "list_accounts")
    if accounts_tool is None:
        print("list_accounts is not published by this server", file=sys.stderr)
        return None
    allowed, reason = check_call("list_accounts")
    if not allowed:
        print(f"refusing list_accounts: {reason}", file=sys.stderr)
        return None
    payload = await transport.call_json(str(accounts_tool["name"]), {})
    uid = talent_org_uid(payload)
    if uid is None:
        print(
            "no unique TALENT org_uid in list_accounts; set --org-uid or "
            "RONIN_UPWORK_ORG_UID",
            file=sys.stderr,
        )
    return uid


async def probe(
    oauth_path: Path,
    org_uid: str | None,
    *,
    searches: tuple[dict[str, Any], ...] = SEARCHES,
    smart_searches: tuple[dict[str, Any], ...] = SMART_SEARCHES,
    out: Any = None,
) -> int:
    stream = out if out is not None else sys.stdout
    async with McpTransport(oauth_path) as transport:
        tools = await transport.list_tools()
        if not org_uid:
            org_uid = await _resolve_org_uid(transport, tools)
            if not org_uid:
                return 1
        find_jobs = find_tool(tools, "find_jobs")
        if find_jobs is None:
            print("find_jobs is not published by this server", file=sys.stderr)
            return 1
        published_name = str(find_jobs["name"])
        schema = find_jobs.get("inputSchema")
        if schema is None:
            schema = find_jobs.get("input_schema")
        print(
            json.dumps(
                {
                    "tool": published_name,
                    "input_schema": schema,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ),
            file=stream,
        )
        for params in searches:
            allowed, reason = check_call("find_jobs", "search")
            if not allowed:
                print(f"refusing search: {reason}", file=sys.stderr)
                return 2
            payload = await transport.call_json(
                published_name,
                {"action": "search", "org_uid": org_uid, "params": params},
            )
            summary = summarize_search(payload)
            summary["search"] = params
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True), file=stream)

        for params in smart_searches:
            allowed, reason = check_call("find_jobs", "smart_search")
            if not allowed:
                print(f"refusing smart_search: {reason}", file=sys.stderr)
                return 2
            payload = await transport.call_json(
                published_name,
                {"action": "smart_search", "org_uid": org_uid, "params": params},
            )
            summary = summarize_rows(payload)
            summary["smart_search"] = params
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True), file=stream)

        proposals = find_tool(tools, "list_freelancer_proposals")
        if proposals is None:
            print(
                "list_freelancer_proposals is not published by this server",
                file=sys.stderr,
            )
            return 1
        proposals_name = str(proposals["name"])
        proposals_schema = proposals.get("inputSchema")
        if proposals_schema is None:
            proposals_schema = proposals.get("input_schema")
        print(
            json.dumps(
                {
                    "tool": proposals_name,
                    "input_schema": proposals_schema,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ),
            file=stream,
        )

        allowed, reason = check_call("list_freelancer_proposals", "list")
        if not allowed:
            print(f"refusing proposal list: {reason}", file=sys.stderr)
            return 2
        proposal = None
        for status in PROPOSAL_STATUSES:
            listed = await transport.call_json(
                proposals_name,
                {
                    "action": "list",
                    "org_uid": org_uid,
                    "params": {"status": status, "limit": 3},
                },
            )
            items = proposal_items(listed)
            print(
                json.dumps(
                    {"status": status, "item_count": len(items)},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                file=stream,
            )
            proposal = next((item for item in items if proposal_id(item)), None)
            if proposal is not None:
                break

        if proposal is None:
            print(
                json.dumps(
                    {"room": "skipped", "reason": "no proposal id in any status"},
                    sort_keys=True,
                ),
                file=stream,
            )
            return 0
        print(
            json.dumps(
                {"item_shape": key_shape(proposal)},
                ensure_ascii=False,
                sort_keys=True,
            ),
            file=stream,
        )
        allowed, reason = check_call("list_freelancer_proposals", "get_room")
        if not allowed:
            print(f"refusing proposal room: {reason}", file=sys.stderr)
            return 2
        room = await transport.call_json(
            proposals_name,
            {
                "action": "get_room",
                "org_uid": org_uid,
                "params": {"id": proposal_id(proposal)},
            },
        )
        print(
            json.dumps(summarize_room(room), ensure_ascii=False, sort_keys=True),
            file=stream,
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--org-uid",
        default=os.environ.get("RONIN_UPWORK_ORG_UID"),
        help="Upwork TALENT org_uid (default: ronin.yaml upwork.org_uid)",
    )
    parser.add_argument(
        "--oauth-path",
        type=Path,
        default=None,
        help="OAuth credentials file (default: Settings.load().oauth_path)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.load()
    org_uid = args.org_uid or settings.upwork_org_uid
    oauth_path = args.oauth_path or settings.oauth_path
    if not oauth_path.exists():
        print(
            f"No existe el archivo OAuth en {oauth_path}. Ejecuta el probe en el "
            "servidor con `docker compose run --rm --entrypoint python ronin "
            "spike/find_jobs_probe.py` para compartir el volumen de datos del "
            "servicio; nunca desde otra máquina ni otro directorio de datos.",
            file=sys.stderr,
        )
        return 2
    try:
        return asyncio.run(probe(oauth_path, str(org_uid) if org_uid else None))
    except CredentialsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except McpToolError:
        print(
            "Error: la herramienta MCP devolvió un error; revisa el log del "
            "servicio para identificar la causa.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
