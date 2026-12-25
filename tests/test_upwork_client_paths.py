"""Formas de respuesta poco frecuentes del cliente de Upwork, por su API pública."""

from __future__ import annotations

import hashlib
import logging
import weakref
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ronin.db import Database
from ronin.portals.upwork.client import UpworkClient, parse_room_messages
from ronin.portals.upwork.oauth import MAX_TOOL_PAGES, McpTransport
from ronin.portals.upwork.ratelimit import LocalRateLimit, RateLimiter
from tests.conftest import FakeMcp


@pytest.fixture(autouse=True)
def info_logs(caplog) -> None:
    # En el paquete, no en el módulo: vale aunque el cliente se mueva y aunque
    # otra prueba haya dejado el logger raíz en otro nivel.
    caplog.set_level(logging.INFO, logger="ronin")


def make_client(tmp_path, mcp: FakeMcp) -> UpworkClient:
    return UpworkClient(
        db=Database(tmp_path / "db.sqlite3"),
        oauth_path=tmp_path / "oauth.json",
        org_uid="ORG",
        mcp=mcp,
    )


def messages_of(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records]


# --- Salas de propuestas ---------------------------------------------------


@pytest.mark.parametrize("sender", [None, "", {}, {"name": ""}])
def test_room_message_without_usable_sender(sender) -> None:
    message = {"id": "m1", "text": "Hi", "sender": sender}

    assert parse_room_messages({"messages": [message]})[0]["sender"] is None


@pytest.mark.parametrize("stamp", [True, 1e40, "   ", ["2026-01-01"]])
def test_room_message_with_unusable_timestamp_keeps_the_text(stamp) -> None:
    payload = {"messages": [{"id": "m1", "text": "Hi", "created_at": stamp}]}

    [message] = parse_room_messages(payload)

    assert message["text"] == "Hi"
    assert message["timestamp"] is None


def test_room_message_without_id_gets_a_stable_one() -> None:
    digest = hashlib.sha256(b"Hi").hexdigest()[:16]
    payload = {
        "messages": [
            {"text": "Hi", "created_at": "2026-01-02T03:04:05Z"},
            {"text": "Hi"},
        ]
    }

    dated, undated = parse_room_messages(payload)

    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).isoformat()
    assert dated["id"] == f"{when}:{digest}"
    assert undated["id"] == f"sin-fecha:{digest}"


# --- Paginación de propuestas ----------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        {"vendorProposals": ["x"]},
        {"vendorProposals": {"edges": "x"}},
        {},
    ],
)
async def test_proposals_without_vendor_edges_fall_back_to_flat_list(
    tmp_path, data
) -> None:
    mcp = FakeMcp()
    mcp.responses[("list_freelancer_proposals", "list")] = {
        "data": data,
        "proposals": [{"id": "p1"}],
    }

    assert await make_client(tmp_path, mcp).list_proposals() == [{"id": "p1"}]


async def test_proposals_page_sends_sort_and_reads_snake_case_page_info(
    tmp_path,
) -> None:
    mcp = FakeMcp()
    mcp.responses[("list_freelancer_proposals", "list")] = {
        "proposals": [{"id": "p1"}],
        "page_info": {"has_next_page": True, "end_cursor": "c2"},
    }

    rows, cursor = await make_client(tmp_path, mcp).proposals_page(
        cursor="c1", sort_field="created", sort_order="desc"
    )

    assert (rows, cursor) == ([{"id": "p1"}], "c2")
    params = mcp.calls[-1][1]["params"]
    assert params["cursor"] == "c1"
    assert params["sort_field"] == "created"
    assert params["sort_order"] == "desc"


@pytest.mark.parametrize(
    ("page_info", "expected"),
    [
        ({"endCursor": "c2"}, "c2"),
        ({"has_next_page": False, "endCursor": "c2"}, None),
    ],
)
async def test_proposals_page_cursor_depends_on_has_next(
    tmp_path, page_info, expected
) -> None:
    mcp = FakeMcp()
    mcp.responses[("list_freelancer_proposals", "list")] = {
        "proposals": [],
        "pageInfo": page_info,
    }

    _, cursor = await make_client(tmp_path, mcp).proposals_page()

    assert cursor == expected


async def test_bare_list_response_has_rows_and_no_cursor(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("list_freelancer_proposals", "list")] = [{"id": "p1"}]

    rows, cursor = await make_client(tmp_path, mcp).proposals_page()

    assert (rows, cursor) == ([{"id": "p1"}], None)


# --- Búsquedas --------------------------------------------------------------


async def test_search_page_with_bare_list_logs_its_type(tmp_path, caplog) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = [{"id": "1"}]

    rows, cursor = await make_client(tmp_path, mcp).search_jobs_page(
        {"query": "python"}, expect_cursor=True
    )

    assert (rows, cursor) == ([{"id": "1"}], None)
    assert "busqueda sin cursor; claves=list" in messages_of(caplog)


@pytest.mark.parametrize(
    ("filters", "logged"),
    [(["budget", "category"], "budget,category"), ("budget", "")],
)
async def test_empty_search_is_logged_once_a_day_with_filter_names(
    tmp_path, caplog, monkeypatch, filters, logged
) -> None:
    now = [datetime(2026, 1, 2, 23, 59, 59, tzinfo=UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    # Los globales de la función siguen siendo válidos si el cliente se mueve.
    module = UpworkClient.search_jobs_page.__globals__
    assert module["datetime"] is datetime
    monkeypatch.setitem(module, "datetime", Clock)
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = {
        "jobs": [],
        "empty_reason": "no_matches",
        "filters_applied": filters,
    }
    client = make_client(tmp_path, mcp)

    await client.search_jobs_page({"title": "Python work"})
    await client.search_jobs_page({"title": "Python work"})

    empty = [m for m in messages_of(caplog) if m.startswith("busqueda sin resultados")]
    line = (
        "busqueda sin resultados name=Python work empty_reason=no_matches "
        f"filtros_aplicados={logged}"
    )
    assert empty == [line]

    now[0] += timedelta(seconds=1)
    await client.search_jobs_page({"title": "Python work"})

    assert messages_of(caplog).count(line) == 2


async def test_smart_search_without_cursor_logs_top_level_keys(
    tmp_path, caplog
) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {"jobs": [{"id": "1"}]}

    rows, cursor = await make_client(tmp_path, mcp).smart_search_page(
        {}, expect_cursor=True
    )

    assert (rows, cursor) == ([{"id": "1"}], None)
    assert "smart_search sin cursor; claves=jobs" in messages_of(caplog)


async def test_smart_search_drops_non_object_rows(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {"jobs": ["x", {"job_id": "7"}]}

    rows = await make_client(tmp_path, mcp).smart_search({})

    assert rows == [{"job_id": "7", "id": "7"}]


JOB = {"id": "9", "title": "API"}


@pytest.mark.parametrize(
    "payload",
    [
        {"wrapper": [[JOB]]},
        {"wrapper": [{"inner": [JOB]}]},
        {"wrapper": {"edges": [{"node": {"x": 1}}], "other": [JOB]}},
    ],
    ids=["list-in-list", "object-in-list", "edges-without-jobs"],
)
async def test_smart_search_finds_rows_in_unknown_containers(tmp_path, payload) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = payload

    assert await make_client(tmp_path, mcp).smart_search({}) == [JOB]


async def test_smart_search_gives_up_on_rows_nested_too_deep(tmp_path, caplog) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "a": {"b": {"c": {"d": {"e": {"f": [JOB]}}}}}
    }

    assert await make_client(tmp_path, mcp).smart_search({}) == []
    assert any("smart_search sin filas" in m for m in messages_of(caplog))


# --- Transporte y limitador --------------------------------------------------


async def test_list_tools_stops_at_the_page_cap(tmp_path) -> None:
    cursors: list[str | None] = []

    class Endless:
        async def list_tools(self, cursor=None):
            cursors.append(cursor)
            return SimpleNamespace(tools=[], next_cursor=f"c{len(cursors)}")

    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = Endless()

    assert await transport.list_tools() == []
    assert len(cursors) == MAX_TOOL_PAGES


def test_limiter_forgets_calls_older_than_a_day() -> None:
    class Moment(float):
        """Instante del reloj que permite saber si el limitador lo soltó."""

    now = [0.0]
    moments: list[weakref.ref] = []

    def clock() -> float:
        moment = Moment(now[0])
        moments.append(weakref.ref(moment))
        return moment

    limiter = RateLimiter(clock=clock)
    for _ in range(15):
        limiter.acquire("search")
    with pytest.raises(LocalRateLimit):
        limiter.acquire("search")
    old = list(moments)

    now[0] = 86_401.0

    for _ in range(15):
        limiter.acquire("search")
    assert [ref() for ref in old if ref() is not None] == []
