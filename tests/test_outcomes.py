from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from ronin.db import SCHEMA, Database
from ronin.models import Lead
from ronin.portals.upwork.client import UpworkError, _page_cursor, _page_has_next
from ronin.portals.upwork.ratelimit import HOURLY, RateLimiter
from ronin.portals.upwork.records import OUTCOMES_BY_STATUS
from ronin.service import (
    ServiceError,
    render_report,
)
from ronin.service.outcomes import settled_send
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


_PROPOSALS = ("list_freelancer_proposals", "list")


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

    engaged = await env.service.sync_outcomes()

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

    engaged = await env.service.sync_outcomes()

    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.outcome == "none"
    assert engaged is False


async def test_sync_outcomes_asks_for_newest_modified_first(env) -> None:
    _sent_lead(env, "job-order")
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        _proposal_page([])
    )

    await env.service.sync_outcomes()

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

    await env.service.sync_outcomes()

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

    await env.service.sync_outcomes()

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

    await env.service.sync_outcomes()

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

    await env.service.sync_outcomes()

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

    await env.service.sync_outcomes()

    assert len(calls) == 5 * len(OUTCOMES_BY_STATUS)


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

    await env.service.sync_outcomes()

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

    await env.service.sync_outcomes()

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
        await env.service.sync_outcomes()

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


async def test_an_offer_during_a_send_gives_no_extra_proposal(env) -> None:
    _sent_lead(env, "job-offer")
    sending = _sent_lead(env, "job-sending")
    sending.status = "sending"
    env.db.update_lead(sending)
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        {"proposals": [{"job_id": "job-offer"}]}
        if arguments["params"].get("status") == "Hired"
        else {"proposals": []}
    )

    await env.service.maintenance()

    assert env.db.get_kv("stop_loss_base") == "1"
    assert env.service._sent_since_engagement() == 1
    env.db.set_status(sending, "failed")
    assert env.service._sent_since_engagement() == 0
    make_sent(env.db, "after")
    assert env.service._sent_since_engagement() == 1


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
        engaged = await env.service.sync_outcomes()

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


def _unknown_lead(
    env, job_id: str = "job-unknown", *, source: str = "upwork", **changes
) -> Lead:
    attempt = datetime.now(UTC) - timedelta(days=70)
    lead = _sent_lead(env, job_id, sent_at=attempt, source=source)
    lead.status = "send_unknown"
    lead.title = "Panel"
    for name, value in changes.items():
        setattr(lead, name, value)
    env.db.update_lead(lead)
    return lead


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize(
    ("value", "sent"),
    [
        ("enviado", True),
        ("Enviada", True),
        ("sent", True),
        ("no_enviado", False),
        ("no enviado", False),
        ("not_sent", False),
        ("not sent", False),
    ],
)
def test_owner_settles_an_unknown_send(env, language, value, sent) -> None:
    env.settings.ui_language = language
    lead = _unknown_lead(env)
    attempt = lead.sent_at
    assert settled_send(value) is sent

    env.service.settle_send(lead.id, sent=sent)

    stored = env.db.get_lead(lead.id)
    expected = ("sent", attempt) if sent else ("failed", None)
    assert (stored.status, stored.sent_at) == expected
    assert env.mcp.calls == []
    assert env.notifier.messages == []


@pytest.mark.parametrize("status", ["sent", "sending", "failed", "carded"])
def test_only_an_unknown_send_can_be_settled(env, status) -> None:
    lead = _sent_lead(env, "job-settled")
    lead.status = status
    env.db.update_lead(lead)
    for sent in (True, False):
        with pytest.raises(ServiceError, match="solo un envío en duda"):
            env.service.settle_send(lead.id, sent=sent)
    assert env.db.get_lead(lead.id).status == status
    with pytest.raises(ServiceError, match="lead inexistente"):
        env.service.settle_send(999, sent=True)


def test_outcome_of_an_unknown_send_asks_to_settle_it_first(env) -> None:
    lead = _unknown_lead(env)
    with pytest.raises(ServiceError) as error:
        env.service.set_outcome_manual(lead.id, "entrevista")
    assert str(error.value) == (
        "primero hay que saber si ese envío salió. Míralo en Upwork y dímelo: "
        f"`/resultado {lead.id} enviado` o `/resultado {lead.id} no_enviado`."
    )


@pytest.mark.parametrize(
    ("language", "source", "expected"),
    [
        (
            "es",
            "getonbrd",
            "Había un envío a medias para «Panel» y no sé si salió. No reintento. "
            "Mira la carpeta de enviados y dímelo: `/resultado 1 enviado` o "
            "`/resultado 1 no_enviado`.",
        ),
        (
            "en",
            "getonbrd",
            "A send for “Panel” was left halfway and I do not know whether it went "
            "out. I will not retry. Check the Sent folder and tell me: "
            "`/resultado 1 sent` or `/resultado 1 not_sent`.",
        ),
        (
            "es",
            "freelancer",
            "Había un envío a medias para «Panel» y no sé si salió. No reintento. "
            "Míralo en Freelancer y dímelo: `/resultado 1 enviado` o "
            "`/resultado 1 no_enviado`.",
        ),
    ],
)
async def test_restart_asks_the_owner_about_sends_it_cannot_check(
    env, language, source, expected
) -> None:
    env.settings.ui_language = language
    lead = _unknown_lead(env, source=source)
    lead.status = "sending"
    env.db.update_lead(lead)

    await env.service.recover_sending()

    assert env.notifier.messages == [expected]
    assert env.mcp.calls == []


async def test_owner_answer_wins_over_a_check_in_progress(env) -> None:
    lead = _unknown_lead(env)

    def respond(arguments):
        if env.db.get_lead(lead.id).status == "send_unknown":
            env.service.settle_send(lead.id, sent=True)
        return _proposal_page([])

    env.mcp.responses[_PROPOSALS] = respond

    result = await env.service.resolve_send_unknown(lead)

    assert result.status == "sent"
    assert env.db.get_lead(lead.id).status == "sent"
    assert env.notifier.messages == []


@pytest.mark.parametrize("sent_between", [0, 5])
async def test_unsent_proposals_never_add_to_the_stop_loss(env, sent_between) -> None:
    unknown = [_unknown_lead(env, f"unknown-{number}") for number in range(6)]
    env.service.set_paused(True)
    env.service.set_paused(False)
    for number in range(sent_between):
        make_sent(env.db, f"between-{number}")

    for lead in unknown:
        env.service.settle_send(lead.id, sent=False)

    assert env.db.proposal_count() == sent_between
    assert env.db.get_kv("stop_loss_base") == "0"
    sent = sent_between
    while env.service._sent_since_engagement() < 15:
        make_sent(env.db, f"after-{sent}")
        sent += 1
    assert sent == 15


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize("url", ["https://example.com/1", None])
def test_unsent_proposal_says_to_apply_by_hand(env, language, url) -> None:
    env.settings.ui_language = language
    lead = _unknown_lead(env, url=url)
    settled = env.service.settle_send(lead.id, sent=False)
    hint = {
        "es": "Si todavía te interesa, postula a mano",
        "en": "If you are still interested, apply by hand",
    }[language]
    assert env.service.not_sent_hint(settled) == (
        f"{hint}: {url}" if url else f"{hint}."
    )


@pytest.mark.parametrize("language", ["es", "en"])
def test_unsent_email_says_it_can_be_prepared_again(env, language) -> None:
    env.settings.ui_language = language
    lead = _unknown_lead(
        env,
        source="hn",
        contact_email="jobs@acme.test",
        last_error="email: sin respuesta",
    )
    settled = env.service.settle_send(lead.id, sent=False)
    assert (
        env.service.not_sent_hint(settled)
        == {
            "es": "Puedes prepararlo de nuevo con «Preparar envío» en su tarjeta.",
            "en": "You can prepare it again with “Prepare proposal” on its card.",
        }[language]
    )


async def test_failed_check_does_not_ask_what_the_owner_already_said(env) -> None:
    lead = _unknown_lead(env)

    def respond(arguments):
        env.service.settle_send(lead.id, sent=False)
        raise UpworkError("caído")

    env.mcp.responses[_PROPOSALS] = respond

    assert (await env.service.resolve_send_unknown(lead)).status == "failed"
    assert env.notifier.messages == []


# --- Envíos en duda: búsqueda diaria -----------------------------------------


def _in_doubt(env, job_id: str = "job-unknown", *, days: float = 1, **changes) -> Lead:
    attempt = datetime.now(UTC) - timedelta(days=days)
    return _unknown_lead(env, job_id, sent_at=attempt, **changes)


def _without_quota(env) -> None:
    """Sin cuota local: varios días seguidos no esperan de verdad."""
    env.upwork.limiter._wait = lambda category, now: 0.0


def _status(env, lead: Lead) -> str:
    return env.db.get_lead(lead.id).status


@pytest.mark.parametrize("requested", ["Accepted", "Archived"])
async def test_daily_check_finds_a_sent_proposal_and_says_it_once(
    env, requested
) -> None:
    lead = _in_doubt(env)
    env.mcp.responses[_PROPOSALS] = lambda arguments: _proposal_page(
        [_proposal_node(lead.job_id)]
        if arguments["params"]["status"] == requested
        else []
    )
    _without_quota(env)

    await env.service.maintenance()
    await env.service.maintenance()

    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.sent_at) == ("sent", lead.sent_at)
    # La limpieza ya borró el título.
    (message,) = env.notifier.messages
    assert "sí se envió" in message
    assert env.mcp.count("manage_proposals") == 0


@pytest.mark.parametrize(
    ("ours", "listed"),
    [("~021234", "1234"), ("1234", "~021234"), ("~011234", "~021234")],
)
async def test_job_ids_match_without_their_prefix(env, ours, listed) -> None:
    lead = _in_doubt(env, ours)
    env.mcp.responses[_PROPOSALS] = _proposal_page([_proposal_node(listed)])
    await env.service.recheck_unknown_sends()
    assert _status(env, lead) == "sent"


def _endless(arguments):
    cursor = int(arguments["params"].get("cursor") or 0) + 1
    return _proposal_page([_proposal_node("other")], cursor=str(cursor), has_next=True)


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize("url", ["https://example.com/1", None])
@pytest.mark.parametrize(
    "response",
    [_proposal_page([_proposal_node("other")]), _proposal_page([]), {}, _endless],
    ids=["otras", "vacia", "ilegible", "tope de paginas"],
)
async def test_not_found_is_never_settled_as_not_sent(
    env, language, url, response
) -> None:
    env.settings.ui_language = language
    lead = _in_doubt(env, days=2, url=url)
    env.mcp.responses[_PROPOSALS] = response
    _without_quota(env)

    # A diario, en silencio.
    await env.service.recheck_unknown_sends()
    await env.service.recheck_unknown_sends()
    assert _status(env, lead) == "send_unknown"
    assert env.notifier.messages == []

    # Al arrancar se dice qué se sabe y cómo cerrarlo.
    result = await env.service.resolve_send_unknown(env.db.get_lead(lead.id))
    assert result.status == "send_unknown"
    expected = {
        "es": "No encontré la propuesta de «Panel» en la lista de Upwork. Eso no "
        "prueba que no haya salido. La busco de nuevo cada día. Míralo en Upwork y "
        f"dímelo: `/resultado {lead.id} enviado` o `/resultado {lead.id} no_enviado`.",
        "en": "I did not find the proposal for “Panel” in the Upwork list. That does "
        "not prove it was not sent. I will look for it again every day. Check on "
        f"Upwork and tell me: `/resultado {lead.id} sent` or "
        f"`/resultado {lead.id} not_sent`.",
    }[language]
    assert env.notifier.messages == [f"{expected}\n{url}" if url else expected]
    assert env.mcp.count("manage_proposals") == 0


async def test_daily_check_reads_at_most_four_pages_per_status(env) -> None:
    _in_doubt(env)
    env.mcp.responses[_PROPOSALS] = _endless
    _without_quota(env)
    await env.service.recheck_unknown_sends()
    assert len(env.mcp.calls) == 4 * len(OUTCOMES_BY_STATUS)


async def test_found_before_an_error_is_settled(env) -> None:
    found, missing = _in_doubt(env, "found"), _in_doubt(env, "missing")

    def respond(arguments):
        if arguments["params"]["status"] != "Accepted":
            raise UpworkError("caído")
        return _proposal_page([_proposal_node("found")])

    env.mcp.responses[_PROPOSALS] = respond
    await env.service.recheck_unknown_sends()
    assert (_status(env, found), _status(env, missing)) == ("sent", "send_unknown")


async def test_lost_notice_does_not_stop_the_others(env) -> None:
    found = [_in_doubt(env, f"found-{n}") for n in range(2)]
    doubts = [_in_doubt(env, f"doubt-{n}", days=5) for n in range(2)]
    env.mcp.responses[_PROPOSALS] = _proposal_page(
        [_proposal_node(lead.job_id) for lead in found]
    )
    _without_quota(env)
    send = env.notifier.send
    tried: list[str] = []

    async def flaky(text, **kwargs):
        tried.append(text)
        if len(tried) in {1, 3}:
            raise RuntimeError("sin Telegram")
        return await send(text, **kwargs)

    env.notifier.send = flaky
    await env.service.recheck_unknown_sends()

    assert [_status(env, lead) for lead in found] == ["sent", "sent"]
    assert len(tried) == 4
    # El de 3 días que no salió se repite al otro día; el que salió, no.
    await env.service.recheck_unknown_sends()
    await env.service.recheck_unknown_sends()
    assert len(tried) == 5
    assert f"/resultado {doubts[0].id} " in tried[2]
    assert f"/resultado {doubts[0].id} " in tried[4]


@pytest.mark.parametrize("sent", [True, False])
async def test_owner_answer_during_the_notice_is_kept(env, sent) -> None:
    lead = _in_doubt(env, days=5)

    async def answer(text, **kwargs):
        env.service.settle_send(lead.id, sent=sent)

    env.notifier.send = answer
    await env.service.recheck_unknown_sends()
    assert _status(env, lead) == ("sent" if sent else "failed")


async def test_daily_check_takes_a_few_oldest_first_with_one_reading(env) -> None:
    leads = [_in_doubt(env, f"doubt-{n}", days=1 + n / 10) for n in range(7)]
    oldest_first = leads[::-1]
    checked: list[set[str]] = []
    read = env.service._proposed_jobs

    async def spy(leads, *, paced=False):
        checked.append({lead.job_id for lead in leads})
        assert paced
        return await read(leads, paced=paced)

    env.service._proposed_jobs = spy
    env.mcp.responses[_PROPOSALS] = {}

    await env.service.recheck_unknown_sends()
    assert len(env.mcp.calls) == len(OUTCOMES_BY_STATUS)
    # Unos que no se pueden cerrar no dejan fuera a los demás.
    await env.service.recheck_unknown_sends()

    first = {lead.job_id for lead in oldest_first[:5]}
    second = {lead.job_id for lead in oldest_first[5:] + oldest_first[:3]}
    assert checked == [first, second]


async def test_daily_check_stops_at_the_first_error_after_everything_else(
    env, monkeypatch
) -> None:
    lead = _in_doubt(env)
    order: list[str] = []
    calls: list[str] = []

    async def reputation() -> None:
        order.append("lo demás")

    async def down(status, **kwargs):
        order.append("envíos en duda")
        calls.append(status)
        raise UpworkError("caído")

    monkeypatch.setattr(env.service, "_notify_reputation_closed", reputation)
    monkeypatch.setattr(env.upwork, "proposals_page", down)
    monkeypatch.setattr(env.service, "_portal_followed", lambda name: False)

    await env.service.maintenance()

    assert order == ["lo demás", "envíos en duda"]
    assert len(calls) == 1
    assert _status(env, lead) == "send_unknown"
    assert env.notifier.messages == []


async def test_daily_check_respects_the_local_quota(env) -> None:
    lead = _in_doubt(env)
    limiter = RateLimiter(clock=lambda: 0.0)
    for _ in range(HOURLY["read"][1]):
        limiter.record("read")
    env.upwork.limiter = limiter
    env.mcp.responses[_PROPOSALS] = _proposal_page([])

    await env.service.recheck_unknown_sends()

    assert env.mcp.calls == []
    assert _status(env, lead) == "send_unknown"
    assert env.notifier.messages == []


@pytest.mark.parametrize("sent", [True, False])
async def test_owner_answer_wins_over_the_daily_check(env, sent) -> None:
    lead = _in_doubt(env, days=5)

    def respond(arguments):
        if _status(env, lead) == "send_unknown":
            env.service.settle_send(lead.id, sent=sent)
        # La lista dice lo contrario que el dueño.
        return _proposal_page([] if sent else [_proposal_node(lead.job_id)])

    env.mcp.responses[_PROPOSALS] = respond

    await env.service.recheck_unknown_sends()

    assert _status(env, lead) == ("sent" if sent else "failed")
    assert env.notifier.messages == []


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize("url", ["https://example.com/1", None])
@pytest.mark.parametrize("down", [True, False])
async def test_after_three_days_in_doubt_the_owner_is_told_once(
    env, language, url, down
) -> None:
    env.settings.ui_language = language
    lead = _in_doubt(env, days=2.9, url=url)
    env.mcp.responses[_PROPOSALS] = UpworkError("caído") if down else {}
    env.service._portal_followed = lambda name: False
    _without_quota(env)

    await env.service.maintenance()
    assert env.notifier.messages == []

    env.service.clock = lambda: datetime.now(UTC) + timedelta(days=1)
    # La marca sobrevive a la limpieza diaria.
    for _ in range(3):
        await env.service.maintenance()

    (message,) = env.notifier.messages
    told, how = {
        "es": ("Pasaron 3 días", f"`/resultado {lead.id} no_enviado`."),
        "en": ("After 3 days", f"`/resultado {lead.id} not_sent`."),
    }[language]
    assert message.startswith(told)
    assert message.endswith(f"{how}\n{url}" if url else how)
    assert _status(env, lead) == "send_unknown"


async def test_owner_settling_during_the_reminders_is_not_asked(env) -> None:
    first = _in_doubt(env, "first", days=6)
    second = _in_doubt(env, "second", days=5)
    env.mcp.responses[_PROPOSALS] = {}
    send = env.notifier.send

    async def answer(text, **kwargs):
        env.service.settle_send(second.id, sent=True)
        return await send(text, **kwargs)

    env.notifier.send = answer
    await env.service.recheck_unknown_sends()

    (message,) = env.notifier.messages
    assert f"/resultado {first.id} " in message


@pytest.mark.parametrize("source", ["freelancer", "getonbrd"])
async def test_daily_check_leaves_other_portals_and_email_to_the_owner(
    env, source
) -> None:
    lead = _in_doubt(env, days=5, source=source)

    await env.service.recheck_unknown_sends()

    assert _status(env, lead) == "send_unknown"
    assert env.notifier.messages == []
    assert env.mcp.calls == []


async def test_check_at_start_says_the_connects_left(env) -> None:
    lead = _in_doubt(env)
    env.mcp.responses[("get_freelancer_dashboard", "check")] = {"connects_balance": 42}
    env.mcp.responses[_PROPOSALS] = _proposal_page([_proposal_node(lead.job_id)])

    await env.service.resolve_send_unknown(lead)

    (message,) = env.notifier.messages
    assert message.endswith("sí se envió. Connects disponibles: 42.")


async def test_lost_notice_at_start_does_not_stop_the_others(env, caplog) -> None:
    leads = [_unknown_lead(env, f"half-{n}", status="sending") for n in range(3)]
    env.mcp.responses[_PROPOSALS] = _proposal_page(
        [_proposal_node(lead.job_id) for lead in leads]
    )
    _without_quota(env)
    send = env.notifier.send
    tried: list[str] = []

    async def flaky(text, **kwargs):
        tried.append(text)
        if len(tried) == 1:
            raise RuntimeError("sin Telegram")
        return await send(text, **kwargs)

    env.notifier.send = flaky
    # El error llega al final, para que el arranque avise que algo faltó.
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        await env.service.recover_sending()

    assert [_status(env, lead) for lead in leads] == ["send_unknown", "sent", "sent"]
    assert sum("sí se envió" in text for text in env.notifier.messages) == 2
    lost = [r.getMessage() for r in caplog.records if "sin entregar" in r.getMessage()]
    assert lost == [
        f"aviso de envio en duda sin entregar lead={leads[0].id}: RuntimeError"
    ]
