"""Seguimiento de lo enviado: resultados, respuestas del cliente y conversación."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from ronin.models import Lead
from ronin.service import ServiceError
from tests.conftest import Env, make_sent

COVER = "Hola, puedo entregar esto con Python."


def _sent(env: Env, job_id: str = "job-1", *, meta=None, **fields) -> Lead:
    make_sent(env.db, job_id)
    lead = env.db.find_lead("upwork", job_id)
    lead.title = "Python automation"
    lead.cover_letter = COVER
    lead.meta = {"proposal_id": f"prop-{job_id}"} if meta is None else meta
    for key, value in fields.items():
        setattr(lead, key, value)
    env.db.update_lead(lead)
    return env.db.get_lead(lead.id)


def _later(minutes: int) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()


def _room(env: Env, *messages: tuple[str, str, str, str]) -> None:
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = {
        "messages": [
            {"id": identifier, "sender": sender, "text": text, "created_at": when}
            for identifier, sender, text, when in messages
        ]
    }


def _own_message() -> tuple[str, str, str, str]:
    return ("own", "ORG", COVER, _later(1))


@pytest.mark.parametrize(
    "call",
    [
        lambda service: service.converse(404, "hola"),
        lambda service: service.research(404, 0),
        lambda service: service.apply_proposal(404),
        lambda service: service.discard_proposal(404),
    ],
)
async def test_conversation_refuses_an_unknown_lead(env: Env, call) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        await call(env.service)

    assert env.llm.answer_calls == 0


def test_manual_outcome_refuses_an_unknown_lead(env: Env) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        env.service.set_outcome_manual(404, "replied")


def test_repeating_a_manual_outcome_keeps_the_first_record(env: Env) -> None:
    lead = _sent(env)
    first = env.service.set_outcome_manual(lead.id, "replied")

    env.service.set_outcome_manual(lead.id, "respondió")

    stored = env.db.get_lead(lead.id)
    assert (stored.outcome, stored.outcome_at) == ("replied", first.outcome_at)


async def test_outcome_sync_skips_items_it_cannot_attach(env: Env) -> None:
    pending = Lead(id=None, source="upwork", job_id="not-sent", status="carded")
    env.db.add_lead(pending)
    sent = _sent(env, "seen", meta={"proposal_id": "p-1", "viewed_by_client": True})
    items = [
        {"id": "p-0", "status": "Hired"},
        {"id": "p-9", "job_id": "unknown-job", "status": "Hired"},
        {"id": "p-2", "job_id": "not-sent", "status": "Hired"},
        {"id": "p-1", "job_id": "seen", "viewedByClient": False},
    ]
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: {
        "proposals": items if arguments["params"]["status"] == "Accepted" else []
    }

    engaged = await env.service.sync_outcomes()

    assert engaged is False
    untouched = env.db.get_lead(pending.id)
    assert (untouched.status, untouched.outcome) == ("carded", "none")
    stored = env.db.get_lead(sent.id)
    assert stored.meta["viewed_by_client"] is True
    assert stored.outcome == "none"


async def test_disabled_client_replies_never_reads_rooms(env: Env) -> None:
    env.settings.client_replies_enabled = False
    _sent(env)

    assert await env.service.poll_client_replies(force=True) == 0
    assert env.mcp.calls == []


async def test_only_recent_upwork_proposals_with_a_room_are_polled(env: Env) -> None:
    other = Lead(id=None, source="freelancer", job_id="f-1", status="sent")
    other.sent_at = datetime.now(UTC)
    other.meta = {"proposal_id": "freelancer-room"}
    env.db.add_lead(other)
    _sent(env, "old", sent_at=datetime.now(UTC) - timedelta(days=31))
    _sent(env, "no-room", meta={})
    _sent(env, "ok")

    await env.service.poll_client_replies(force=True)

    asked = [arguments["params"]["proposal_id"] for _, arguments in env.mcp.calls]
    assert asked == ["prop-ok"]


async def test_corrupt_failure_counter_does_not_stop_polling(env: Env) -> None:
    _sent(env, meta={"proposal_id": "p-1", "client_replies_failures": "x"})

    await env.service.poll_client_replies(force=True)

    assert len(env.mcp.calls) == 1


async def test_old_or_already_seen_messages_do_not_card_again(env: Env) -> None:
    lead = _sent(
        env,
        meta={"proposal_id": "p-1", "client_reply_id": "seen"},
    )
    _room(
        env,
        _own_message(),
        ("before", "CLIENT", "mensaje previo al envío", _later(-60)),
        ("seen", "CLIENT", "ya avisado", _later(5)),
    )

    assert await env.service.poll_client_replies(force=True) == 0

    assert env.notifier.messages == []
    stored = env.db.get_lead(lead.id)
    assert stored.outcome == "none"
    assert {"seen", "before", "own"} <= set(stored.meta["client_reply_seen_ids"])


@pytest.mark.parametrize("failure", ["no_profile", "llm", "empty"])
async def test_reply_card_arrives_even_without_a_draft(
    env: Env, caplog, failure: str
) -> None:
    lead = _sent(env)
    _room(env, _own_message(), ("c-1", "CLIENT", "¿Puedes el martes?", _later(5)))
    if failure == "no_profile":
        env.service.profile = ""
    elif failure == "llm":

        def broken(*args, **kwargs):
            raise RuntimeError("modelo caído")

        env.llm.draft_reply = broken
    else:
        env.llm.reply_draft_data = {"reply": "  "}

    with caplog.at_level(logging.INFO):
        carded = await env.service.poll_client_replies(force=True)

    assert carded == 1
    assert env.notifier.messages == [
        "💬 *Python automation*\n\nEl cliente respondió:\n¿Puedes el martes?"
    ]
    assert env.db.get_lead(lead.id).outcome == "replied"
    assert ("no pude redactar" in caplog.text) is (failure == "llm")


async def test_system_entries_and_blank_messages_are_not_client_replies(
    env: Env,
) -> None:
    _sent(env)
    now = datetime.now(UTC)

    async def get_room(proposal_id: str, *, paced: bool = False):
        entries = [
            ("own", "ORG", COVER, "message"),
            ("sys", "UPWORK", "El cliente vio la propuesta", "system_event"),
            ("blank", "CLIENT", "   ", "message"),
        ]
        return [
            {
                "id": identifier,
                "sender": sender,
                "text": text,
                "kind": kind,
                "timestamp": now + timedelta(minutes=index + 1),
            }
            for index, (identifier, sender, text, kind) in enumerate(entries)
        ]

    env.upwork.get_room = get_room

    assert await env.service.poll_client_replies(force=True) == 0
    assert env.notifier.messages == []
