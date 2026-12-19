from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from ronin.db import SCHEMA, Database
from ronin.models import Lead
from ronin.service import (
    _UPWORK_OUTCOMES,
    ServiceError,
    render_report,
)
from ronin.upwork.client import _page_cursor, _page_has_next
from tests.conftest import job_raw, make_sent


def _sent_lead(
    env,
    job_id: str,
    *,
    source: str = "upwork",
    score: int | None = None,
    job_type: str = "fixed",
    amount: float | None = 500,
    search_name: str | None = None,
    sent_at: datetime | None = None,
) -> Lead:
    lead = Lead(id=None, source=source, job_id=job_id)
    env.db.add_lead(lead)
    lead.status = "sent"
    lead.score = score
    lead.meta = {"job": {"job_type": job_type}}
    if search_name:
        lead.meta["search_name"] = search_name
    lead.charged_amount = amount
    lead.sent_at = sent_at or datetime.now(UTC)
    env.db.update_lead(lead)
    return lead


def test_migration_adds_outcome_columns_to_old_database(tmp_path) -> None:
    path = tmp_path / "old.sqlite3"
    schema = (
        SCHEMA.replace("    outcome TEXT NOT NULL DEFAULT 'none',\n", "")
        .replace("    outcome_at TEXT,\n", "")
        .replace("    outcome_source TEXT,\n", "")
    )
    connection = sqlite3.connect(path)
    connection.executescript(schema)
    connection.execute(
        "INSERT INTO leads (source, job_id, status, created_at, updated_at) "
        "VALUES ('upwork', '1', 'sent', '2024-01-01', '2024-01-01')"
    )
    connection.commit()
    connection.close()

    db = Database(path)
    columns = {row["name"] for row in db.connection.execute("PRAGMA table_info(leads)")}
    assert {"outcome", "outcome_at", "outcome_source"} <= columns
    lead = db.get_lead(1)
    assert lead is not None
    assert lead.outcome == "none"
    assert lead.outcome_source is None


def _proposal_page(
    nodes: list[dict], *, cursor: str | None = None, has_next: bool = False
) -> dict:
    return {
        "status": "ok",
        "data": {
            "vendorProposals": {
                "edges": [{"node": node} for node in nodes],
                "pageInfo": {
                    "endCursor": cursor,
                    "hasNextPage": has_next,
                },
                "totalCount": len(nodes),
            }
        },
    }


def _proposal_node(job_id: str, status: str | None = None, **extra) -> dict:
    node = {
        "id": f"prop-{job_id}",
        "marketplaceJobPosting": {"id": job_id, "content": {"title": "Job"}},
    }
    if status is not None:
        node["status"] = {"status": status, "status_label": status}
    node.update(extra)
    return node


async def test_upwork_statuses_map_to_outcomes(env) -> None:
    mapping = {
        "Accepted": "none",
        "Activated": "none",
        "Pending": "none",
        "Offered": "offer",
        "Hired": "hired",
        "Declined": "declined",
        "Withdrawn": "declined",
        "Archived": "no_response",
    }
    for status in mapping:
        _sent_lead(env, f"job-{status}")

    def respond(arguments):
        requested = arguments["params"].get("status")
        node = _proposal_node(f"job-{requested}", requested)
        return _proposal_page([node])

    env.mcp.responses[("list_freelancer_proposals", "list")] = respond

    engaged = await env.service.sync_upwork_outcomes()

    assert engaged is True
    for status, outcome in mapping.items():
        lead = env.db.find_lead("upwork", f"job-{status}")
        assert lead is not None
        assert lead.outcome == outcome
        if outcome != "none":
            assert lead.outcome_source == "upwork_api"
            assert lead.outcome_at is not None
        assert lead.meta["proposal_id"] == f"prop-job-{status}"


async def test_activated_is_not_hired(env) -> None:
    lead = _sent_lead(env, "job-activated")
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        _proposal_page([_proposal_node("job-activated", "Activated")])
        if arguments["params"].get("status") == "Activated"
        else _proposal_page([])
    )

    engaged = await env.service.sync_upwork_outcomes()

    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "none"
    assert engaged is False


async def test_sync_upwork_outcomes_asks_for_newest_modified_first(env) -> None:
    _sent_lead(env, "job-order")
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        _proposal_page([])
    )

    await env.service.sync_upwork_outcomes()

    calls = [
        args
        for (tool, args) in env.mcp.calls
        if tool == "upwork__list_freelancer_proposals" and args.get("action") == "list"
    ]
    assert calls
    for args in calls:
        assert args["params"]["sort_field"] == "MODIFIEDDATETIME"
        assert args["params"]["sort_order"] == "DESC"


async def test_viewed_by_client_marks_a_proposal_viewed(env) -> None:
    lead = _sent_lead(env, "job-seen")
    node = _proposal_node("job-seen", "Accepted", viewedByClient=True)
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        _proposal_page([node])
        if arguments["params"].get("status") == "Accepted"
        else _proposal_page([])
    )

    await env.service.sync_upwork_outcomes()

    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "viewed"
    assert stored.meta["viewed_by_client"] is True


async def test_archived_only_sets_no_response_when_nothing_better_is_known(env) -> None:
    blank = _sent_lead(env, "job-archived")
    advanced = _sent_lead(env, "job-archived-kept")
    env.db.set_outcome(advanced, "interview", source="owner")

    def respond(arguments):
        if arguments["params"].get("status") != "Archived":
            return _proposal_page([])
        return _proposal_page(
            [
                _proposal_node("job-archived", "Archived"),
                _proposal_node("job-archived-kept", "Archived"),
            ]
        )

    env.mcp.responses[("list_freelancer_proposals", "list")] = respond

    await env.service.sync_upwork_outcomes()

    stored_blank = env.db.get_lead(blank.id)
    stored_advanced = env.db.get_lead(advanced.id)
    assert stored_blank is not None and stored_blank.outcome == "no_response"
    assert stored_advanced is not None and stored_advanced.outcome == "interview"


async def test_outcome_never_moves_backwards(env) -> None:
    lead = _sent_lead(env, "job-back")
    env.db.set_outcome(lead, "interview", source="owner")
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: {
        "proposals": [{"job_id": "job-back"}]
        if arguments["params"].get("status") == "Viewed"
        else []
    }

    await env.service.sync_upwork_outcomes()

    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.outcome == "interview"
    with pytest.raises(ServiceError, match="retroceder"):
        env.service.set_outcome_manual(lead.id, "visto")


def test_manual_outcome_with_aliases_and_guards(env) -> None:
    lead = _sent_lead(env, "job-manual")
    updated = env.service.set_outcome_manual(lead.id, "respondió")
    assert updated.outcome == "replied"
    assert updated.outcome_source == "owner"

    again = env.service.set_outcome_manual(lead.id, "entrevista")
    assert again.outcome == "interview"

    with pytest.raises(ServiceError, match="no válido"):
        env.service.set_outcome_manual(lead.id, "quizás")

    draft = Lead(id=None, source="upwork", job_id="job-draft")
    env.db.add_lead(draft)
    with pytest.raises(ServiceError, match="enviadas"):
        env.service.set_outcome_manual(draft.id, "hired")


async def test_no_response_after_14_days(env) -> None:
    old = _sent_lead(env, "job-old", sent_at=datetime.now(UTC) - timedelta(days=15))
    fresh = _sent_lead(env, "job-fresh", sent_at=datetime.now(UTC) - timedelta(days=13))

    await env.service.maintenance()

    stored_old = env.db.get_lead(old.id)
    stored_fresh = env.db.get_lead(fresh.id)
    assert stored_old is not None and stored_old.outcome == "no_response"
    assert stored_old.outcome_source == "auto"
    assert stored_fresh is not None and stored_fresh.outcome == "none"


async def test_sync_follows_cursor_and_links_marketplace_job_posting(env) -> None:
    first = _sent_lead(env, "job-a")
    second = _sent_lead(env, "job-b")

    def respond(arguments):
        if arguments["params"].get("status") != "Accepted":
            return _proposal_page([])
        if arguments["params"].get("cursor") is None:
            return _proposal_page(
                [_proposal_node("job-a", "Accepted", viewedByClient=True)],
                cursor="next",
                has_next=True,
            )
        return _proposal_page([_proposal_node("job-b", "Offered")])

    env.mcp.responses[("list_freelancer_proposals", "list")] = respond

    await env.service.sync_upwork_outcomes()

    stored_first = env.db.get_lead(first.id)
    stored_second = env.db.get_lead(second.id)
    assert stored_first is not None and stored_first.outcome == "viewed"
    assert stored_second is not None and stored_second.outcome == "offer"


async def test_sync_pages_are_capped(env) -> None:
    _sent_lead(env, "job-loop")
    calls: list[dict] = []

    def respond(arguments):
        calls.append(dict(arguments["params"]))
        return _proposal_page([], cursor=f"more-{len(calls)}", has_next=True)

    env.mcp.responses[("list_freelancer_proposals", "list")] = respond
    env.upwork.limiter.acquire = lambda category: None

    await env.service.sync_upwork_outcomes()

    assert len(calls) == 5 * len(_UPWORK_OUTCOMES)


async def test_sync_stops_when_there_is_no_next_page(env) -> None:
    _sent_lead(env, "job-next")
    calls: list[dict] = []

    def respond(arguments):
        if arguments["params"].get("status") != "Accepted":
            return _proposal_page([])
        calls.append(dict(arguments["params"]))
        if arguments["params"].get("cursor") is None:
            return _proposal_page([], cursor="next", has_next=True)
        return _proposal_page([], cursor="unused", has_next=False)

    env.mcp.responses[("list_freelancer_proposals", "list")] = respond

    await env.service.sync_upwork_outcomes()

    assert len(calls) == 2


async def test_sync_stops_when_cursor_repeats(env) -> None:
    _sent_lead(env, "job-repeat")
    calls: list[dict] = []

    def respond(arguments):
        if arguments["params"].get("status") != "Accepted":
            return _proposal_page([])
        calls.append(dict(arguments["params"]))
        return _proposal_page([], cursor="same", has_next=True)

    env.mcp.responses[("list_freelancer_proposals", "list")] = respond

    await env.service.sync_upwork_outcomes()

    assert len(calls) == 2


def test_page_cursor_uses_only_the_proposals_connection() -> None:
    payload = {
        "proposals": [{"job_id": "a", "pageInfo": {"endCursor": "nested"}}],
        "pageInfo": {"endCursor": "top", "hasNextPage": True},
    }
    assert _page_cursor(payload) == "top"
    assert _page_has_next(payload) is True

    connection = {
        "data": {
            "proposals": {
                "items": [],
                "pageInfo": {"endCursor": "conn", "hasNextPage": False},
            }
        }
    }
    assert _page_cursor(connection) == "conn"
    assert _page_has_next(connection) is False

    only_nested = {"proposals": [{"pageInfo": {"endCursor": "nested"}}]}
    assert _page_cursor(only_nested) is None

    vendor = _proposal_page([], cursor="vendor-cursor", has_next=True)
    assert _page_cursor(vendor) == "vendor-cursor"
    assert _page_has_next(vendor) is True


async def test_unknown_proposal_status_is_logged_by_name_only(env, caplog) -> None:
    lead = _sent_lead(env, "job-unknown")
    node = _proposal_node("job-unknown")
    node["status"] = {"status": "SomethingNew", "status_label": "Etiqueta nueva"}
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        _proposal_page([node])
        if arguments["params"].get("status") == "Accepted"
        else _proposal_page([])
    )

    with caplog.at_level(logging.INFO, logger="ronin.service"):
        await env.service.sync_upwork_outcomes()

    assert "SomethingNew" in caplog.text
    assert "Etiqueta nueva" in caplog.text
    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "none"


async def test_hired_filter_without_status_resets_stop_loss_base(env) -> None:
    lead = _sent_lead(env, "job-hired-filter")
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        {"proposals": [{"job_id": "job-hired-filter"}]}
        if arguments["params"].get("status") == "Hired"
        else {"proposals": []}
    )

    await env.service.maintenance()

    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "hired"
    assert env.db.get_kv("stop_loss_base") == "1"


async def test_unknown_status_under_hired_records_hired_and_engages(
    env, caplog
) -> None:
    lead = _sent_lead(env, "job-unknown-hired")
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        {"proposals": [{"job_id": "job-unknown-hired", "status": "Mystery"}]}
        if arguments["params"].get("status") == "Hired"
        else {"proposals": []}
    )

    with caplog.at_level(logging.INFO, logger="ronin.service"):
        engaged = await env.service.sync_upwork_outcomes()

    assert engaged is True
    assert "Mystery" in caplog.text
    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "hired"


def test_declined_does_not_block_a_later_positive_outcome(env) -> None:
    lead = _sent_lead(env, "job-rank-up")
    env.db.set_outcome(lead, "viewed", source="owner")
    assert env.db.set_outcome(lead, "declined", source="upwork_api") is True
    assert env.db.set_outcome(lead, "offer", source="upwork_api") is True
    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "offer"


def test_hired_blocks_a_later_declined(env) -> None:
    lead = _sent_lead(env, "job-rank-hired")
    env.db.set_outcome(lead, "hired", source="owner")
    assert env.db.set_outcome(lead, "declined", source="upwork_api") is False
    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "hired"


def test_sent_leads_between_only_counts_sends_inside_the_window(env) -> None:
    now = datetime.now(UTC)
    _sent_lead(env, "job-in", sent_at=now - timedelta(days=1))
    _sent_lead(env, "job-old", sent_at=now - timedelta(days=40))
    sending = _sent_lead(env, "job-sending", sent_at=now - timedelta(days=2))
    sending.status = "sending"
    env.db.update_lead(sending)
    unknown = _sent_lead(env, "job-unknown-old", sent_at=now - timedelta(days=40))
    unknown.status = "send_unknown"
    env.db.update_lead(unknown)
    env.db.connection.execute(
        "UPDATE leads SET sent_at=NULL, updated_at=? WHERE id=?",
        ((now - timedelta(days=40)).isoformat(), unknown.id),
    )
    env.db.connection.commit()

    leads = env.db.sent_leads_between(now - timedelta(days=28), now)

    assert {lead.job_id for lead in leads} == {"job-in", "job-sending"}


def test_multiword_spanish_outcome_is_accepted(env) -> None:
    lead = _sent_lead(env, "job-multiword")
    updated = env.service.set_outcome_manual(lead.id, "sin respuesta")
    assert updated.outcome == "no_response"


async def test_ingest_stores_search_name(env) -> None:
    lead = await env.service.ingest_job(
        job_raw(id="job-search"), source="upwork", search_name="backend python"
    )
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.meta["search_name"] == "backend python"


def test_report_groups_sent_leads(env) -> None:
    now = datetime.now(UTC)
    a = _sent_lead(
        env,
        "a",
        score=80,
        search_name="backend python",
        job_type="hourly",
        amount=50,
        sent_at=now - timedelta(days=1),
    )
    env.db.set_outcome(a, "replied", source="owner")
    b = _sent_lead(
        env,
        "b",
        source="hn",
        score=65,
        job_type="fixed",
        amount=700,
        sent_at=now - timedelta(days=2),
    )
    env.db.set_outcome(b, "hired", source="owner")
    c = _sent_lead(
        env,
        "c",
        source="hn",
        score=55,
        search_name="backend python",
        job_type="fixed",
        amount=200,
        sent_at=now - timedelta(days=3),
    )
    env.db.set_outcome(c, "no_response", source="auto")

    text = render_report(env.db, days=28, now=now)

    assert "Resultados (28 días): 3 enviadas" in text
    assert "2 respuestas (67%)" in text
    assert "1 entrevistas (33%)" in text
    assert "1 contratados (33%)" in text
    assert "Por fuente:" in text
    assert "- upwork: 1 enviadas" in text
    assert "- hn: 2 enviadas" in text
    assert "Por búsqueda:" in text
    assert "backend python: 2 enviadas" in text
    assert "Por puntaje:" in text
    assert "75+: 1 enviadas" in text
    assert "60-74: 1 enviadas" in text
    assert "Por tipo y precio:" in text
    assert "fijo, 500-999" in text
    assert "por hora, menos de 500" in text


def test_report_empty_window(env) -> None:
    text = render_report(env.db, days=28, now=datetime.now(UTC))
    assert text == "Resultados (28 días): sin envíos en el período."


def test_report_excludes_leads_outside_window(env) -> None:
    make_sent(env.db, "too-old", sent_at=datetime.now(UTC) - timedelta(days=40))
    text = render_report(env.db, days=28)
    assert "sin envíos" in text
