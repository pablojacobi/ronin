from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest

from ronin.models import Lead
from ronin.portals.upwork.client import (
    ALLOWED_ACTIONS,
    UpworkPolicyError,
    parse_room_messages,
)
from tests.conftest import make_sent


def asyncio_run(coro):
    return asyncio.run(coro)


def _sent_lead(
    env,
    job_id: str,
    *,
    proposal_id: str = "prop-1",
    title: str = "Python automation",
    sent_at: datetime | None = None,
    cover_letter: str | None = "Hola, puedo entregar esto con Python.",
) -> Lead:
    make_sent(env.db, job_id)
    lead = env.db.find_lead("upwork", job_id)
    assert lead is not None
    lead.title = title
    lead.url = f"https://www.upwork.com/jobs/~{job_id}"
    lead.cover_letter = cover_letter
    lead.meta = {"proposal_id": proposal_id, "job": {"job_type": "fixed"}}
    if sent_at is not None:
        lead.sent_at = sent_at
    env.db.update_lead(lead)
    return lead


def _room(*messages: dict) -> dict:
    return {"messages": list(messages)}


def _message(
    identifier: str,
    *,
    sender: str | None = "CLIENT",
    text: str | None = "¿Puedes el martes?",
    when: datetime | None = None,
    kind: str | None = None,
) -> dict:
    message = {
        "id": identifier,
        "sender": sender,
        "created_at": (when or datetime.now(UTC)).isoformat(),
    }
    if text is not None:
        message["text"] = text
    if kind is not None:
        message["type"] = kind
    return message


def _norm(
    identifier: str,
    *,
    sender: str | None = "CLIENT",
    text: str = "¿Puedes el martes?",
    when: datetime | None = None,
    kind: str | None = None,
) -> dict:
    return {
        "id": identifier,
        "sender": sender,
        "timestamp": when or datetime.now(UTC),
        "text": text,
        "kind": kind,
    }


def _get_room_calls(env) -> list[dict]:
    return [
        arguments["params"]
        for tool, arguments in env.mcp.calls
        if tool == "upwork__list_freelancer_proposals"
        and arguments.get("action") == "get_room"
    ]


def test_get_room_is_read_only_and_allowlisted(env) -> None:
    assert "get_room" in ALLOWED_ACTIONS["list_freelancer_proposals"]
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("m1", text="Hola, ¿avanzamos?")
    )

    messages = asyncio_run(env.upwork.get_room("prop-1"))

    assert messages[0]["text"] == "Hola, ¿avanzamos?"
    tool, arguments = env.mcp.calls[-1]
    assert tool == "upwork__list_freelancer_proposals"
    assert arguments["action"] == "get_room"
    assert arguments["params"] == {"proposal_id": "prop-1"}
    for action in ("send_message", "accept", "withdraw"):
        with pytest.raises(UpworkPolicyError):
            asyncio_run(env.upwork._call("list_freelancer_proposals", action, {}))
    with pytest.raises(UpworkPolicyError):
        asyncio_run(env.upwork._call("manage_proposals", "send", {}))


def test_new_client_reply_sends_card_draft_and_outcome(env) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-1", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message(
            "m1",
            sender="ORG",
            text=lead.cover_letter or "",
            when=now - timedelta(hours=2),
        ),
        _message(
            "m2",
            sender="CLIENT",
            text="¿Puedes el martes?",
            when=now - timedelta(minutes=5),
        ),
    )

    carded = asyncio_run(env.service.poll_client_replies(force=True))

    assert carded == 1
    assert len(env.notifier.messages) == 2
    card, draft = env.notifier.messages
    assert lead.title in card
    assert "¿Puedes el martes?" in card
    assert env.notifier.url_buttons[0] == [("Abrir en Upwork", lead.url)]
    assert draft == "```\nGracias, ¿te parece el martes?\n```"
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.outcome == "replied"
    assert stored.outcome_source == "auto"
    assert "m2" in stored.meta["client_reply_seen_ids"]
    assert (
        stored.meta["client_reply_seen_at"] == (now - timedelta(minutes=5)).isoformat()
    )
    assert env.llm.reply_draft_calls == 1
    assert env.llm.reply_draft_messages == ["¿Puedes el martes?"]


def test_same_message_twice_cards_once(env) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-2", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own", sender="ORG", text="Avance.", when=now - timedelta(hours=1)),
        _message("m2", sender="CLIENT", text="Sigo interesado.", when=now),
    )

    assert asyncio_run(env.service.poll_client_replies(force=True)) == 1
    assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    assert len(env.notifier.messages) == 2
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.meta["client_reply_seen_ids"] == ["own", "m2"]


def test_unseen_id_older_than_high_water_does_not_card(env) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-high", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own-1", sender="ORG", text="Avance enviado.", when=now)
    )
    assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own-1", sender="ORG", text="Avance enviado.", when=now),
        _message(
            "old-client",
            sender="CLIENT",
            text="Mensaje viejo.",
            when=now - timedelta(minutes=1),
        ),
    )
    assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.outcome == "none"
    assert stored.meta["client_reply_seen_at"] == now.isoformat()


def test_messages_are_ordered_by_timestamp_not_list_position(env) -> None:
    now = datetime.now(UTC)
    _sent_lead(env, "job-order", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own", sender="ORG", text="Avance.", when=now - timedelta(hours=1)),
        _message("new", sender="CLIENT", text="El nuevo.", when=now),
        _message(
            "old",
            sender="CLIENT",
            text="El viejo.",
            when=now - timedelta(minutes=20),
        ),
    )

    assert asyncio_run(env.service.poll_client_replies(force=True)) == 1

    card = env.notifier.messages[0]
    assert "El nuevo." in card
    assert "El viejo." not in card


def test_freelancer_message_does_not_card(env) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-3", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("m1", sender="ORG", text="Te comparto un avance.", when=now)
    )

    assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    assert env.notifier.messages == []
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.outcome == "none"


def test_unknown_room_shape_cards_nothing_and_logs_keys_only(env, caplog) -> None:
    now = datetime.now(UTC)
    _sent_lead(env, "job-4", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = {
        "foo": {"bar": "secreto"}
    }

    with caplog.at_level(logging.INFO):
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    assert env.notifier.messages == []
    assert "claves=foo" in caplog.text
    assert "bar" not in caplog.text
    assert "secreto" not in caplog.text


def test_parse_room_messages_uses_tolerant_fields() -> None:
    payload = {
        "data": {
            "room": {
                "messages": [
                    {
                        "message_id": "abc",
                        "author": {"id": "CLIENT-9"},
                        "createdAt": "2026-01-02T03:04:05Z",
                        "body": "Hola",
                        "type": "MESSAGE",
                    }
                ]
            }
        }
    }

    messages = parse_room_messages(payload)

    assert messages == [
        {
            "id": "abc",
            "sender": "CLIENT-9",
            "timestamp": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
            "text": "Hola",
            "kind": "MESSAGE",
        }
    ]


def test_parse_room_messages_accepts_epoch_seconds_and_milliseconds() -> None:
    payload = {
        "messages": [
            {"id": "s", "sender": "C", "timestamp": 1760000000, "text": "uno"},
            {
                "id": "ms",
                "sender": "C",
                "timestamp": 1760000000000,
                "text": "dos",
            },
        ]
    }

    messages = parse_room_messages(payload)

    assert messages[0]["timestamp"] == messages[1]["timestamp"]
    assert messages[0]["timestamp"] == datetime.fromtimestamp(1760000000, tz=UTC)


def test_message_without_timestamp_never_cards_and_logs_lead(env, caplog) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-no-time", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        {
            "id": "m1",
            "sender": "CLIENT",
            "created_at": "no-es-fecha",
            "text": "Hola",
        }
    )

    with caplog.at_level(logging.INFO):
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    assert env.notifier.messages == []
    assert "sin fecha" in caplog.text
    assert f"lead={lead.id}" in caplog.text

    with caplog.at_level(logging.INFO):
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 0
    assert caplog.text.count("sin fecha") == 1


def test_room_without_own_identity_fails_closed_once(env, monkeypatch, caplog) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(
        env,
        "job-no-own",
        sent_at=now - timedelta(hours=2),
        cover_letter=None,
    )
    env.upwork._org_uid = None

    async def fake_room(proposal_id: str):
        return [_norm("m1", sender="CLIENT", text="Hola", when=now)]

    monkeypatch.setattr(env.upwork, "get_room", fake_room)

    with caplog.at_level(logging.INFO):
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 0
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    assert env.notifier.messages == []
    assert caplog.text.count("sin identidad propia") == 1
    assert f"lead={lead.id}" in caplog.text


def test_own_identity_from_cover_letter_message(env, monkeypatch) -> None:
    now = datetime.now(UTC)
    cover = "Hola equipo, soy Alex. Puedo con Python y APIs."
    _sent_lead(
        env,
        "job-own-cover",
        sent_at=now - timedelta(hours=2),
        cover_letter=cover,
    )
    env.upwork._org_uid = None

    async def fake_room(proposal_id: str):
        return [
            _norm(
                "own-1",
                sender="me-9",
                text=f"{cover} Saludos.",
                when=now - timedelta(minutes=10),
            ),
            _norm(
                "client-1",
                sender="client-7",
                text="¿Avanzamos?",
                when=now - timedelta(minutes=5),
            ),
        ]

    monkeypatch.setattr(env.upwork, "get_room", fake_room)

    assert asyncio_run(env.service.poll_client_replies(force=True)) == 1
    assert "¿Avanzamos?" in env.notifier.messages[0]


def test_message_without_sender_fails_closed(env, monkeypatch) -> None:
    now = datetime.now(UTC)
    _sent_lead(env, "job-anon", sent_at=now - timedelta(hours=2))

    async def fake_room(proposal_id: str):
        return [_norm("m1", sender=None, text="Hola", when=now)]

    monkeypatch.setattr(env.upwork, "get_room", fake_room)

    assert asyncio_run(env.service.poll_client_replies(force=True)) == 0
    assert env.notifier.messages == []


def test_system_events_and_cover_copy_are_skipped(env) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-system", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own", sender="ORG", text="Avance enviado.", when=now),
        _message("m1", text="Sistema", when=now, kind="SYSTEM"),
        _message("m2", text="Oferta", when=now, kind="offer"),
        _message("m3", text="Invitación", when=now, kind="invitation"),
        _message("m4", text="Enviada", when=now, kind="proposal_submitted"),
        _message(
            "m5",
            text=lead.cover_letter or "",
            when=now,
        ),
        _message("m6", text=None, when=now),
    )

    assert asyncio_run(env.service.poll_client_replies(force=True)) == 0
    assert env.notifier.messages == []


def test_room_without_org_uid_sender_fails_closed_once(env, caplog) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-no-org-sender", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("m1", sender="user-1", text="Hola", when=now),
        _message("m2", sender="client-2", text="¿Avanzamos?", when=now),
    )

    with caplog.at_level(logging.INFO):
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 0

    assert env.notifier.messages == []
    assert caplog.text.count("sin identidad propia") == 1
    assert f"lead={lead.id}" in caplog.text
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.outcome == "none"


def test_sender_matching_org_uid_establishes_identity(env) -> None:
    now = datetime.now(UTC)
    _sent_lead(env, "job-org-sender", sent_at=now - timedelta(hours=2))
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own", sender="ORG", text="Te comparto un avance.", when=now),
        _message("client", sender="user-9", text="¿Avanzamos?", when=now),
    )

    assert asyncio_run(env.service.poll_client_replies(force=True)) == 1

    assert len(env.notifier.messages) == 2
    assert "¿Avanzamos?" in env.notifier.messages[0]


def test_poll_interval_respected(env) -> None:
    now = datetime.now(UTC)
    _sent_lead(
        env,
        "job-5",
        sent_at=now - timedelta(hours=2),
    )
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own", sender="ORG", text="Avance.", when=now - timedelta(hours=1)),
        _message("m1", sender="CLIENT", text="Hola", when=now),
    )
    clock = [now]
    env.service.clock = lambda: clock[0]

    assert asyncio_run(env.service.poll_client_replies()) == 1
    clock[0] = now + timedelta(minutes=5)
    assert asyncio_run(env.service.poll_client_replies()) == 0
    clock[0] = now + timedelta(minutes=31)
    assert asyncio_run(env.service.poll_client_replies()) == 0


def test_max_rooms_per_tick_caps_calls(env) -> None:
    now = datetime.now(UTC)
    for index in range(3):
        _sent_lead(
            env,
            f"job-cap-{index}",
            proposal_id=f"prop-{index}",
            sent_at=now - timedelta(hours=index + 1),
        )
    env.settings.client_replies_max_rooms_per_tick = 2
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message(
            "m1",
            sender="CLIENT",
            text="Hola",
            when=now - timedelta(minutes=1),
        )
    )

    asyncio_run(env.service.poll_client_replies(force=True))

    assert len(_get_room_calls(env)) == 2


def test_rooms_rotate_oldest_polled_first(env) -> None:
    now = datetime.now(UTC)
    for index in range(5):
        _sent_lead(
            env,
            f"job-rotate-{index}",
            proposal_id=f"prop-{index}",
            sent_at=now - timedelta(hours=index + 1),
        )
    env.settings.client_replies_max_rooms_per_tick = 2
    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own", sender="ORG", text="Avance.", when=now)
    )
    clock = [now]
    env.service.clock = lambda: clock[0]

    per_tick: list[list[str]] = []
    for _ in range(3):
        before = len(_get_room_calls(env))
        asyncio_run(env.service.poll_client_replies(force=True))
        after = _get_room_calls(env)
        per_tick.append([params["proposal_id"] for params in after[before:]])
        clock[0] += timedelta(minutes=31)

    assert [len(ids) for ids in per_tick] == [2, 2, 2]
    polled = [identifier for ids in per_tick for identifier in ids]
    assert set(polled) == {f"prop-{index}" for index in range(5)}
    assert len(set(polled)) == 5


def test_sync_outcomes_stores_proposal_id_for_the_reply_poll(env) -> None:
    now = datetime.now(UTC)
    make_sent(env.db, "job-poll", sent_at=now)
    lead = env.db.find_lead("upwork", "job-poll")
    assert lead is not None
    lead.meta = {}
    env.db.update_lead(lead)

    node = {
        "id": "prop-nested",
        "viewedByClient": True,
        "status": {"status": "Accepted", "status_label": "Submitted"},
        "marketplaceJobPosting": {"id": "job-poll", "content": {"title": "Job"}},
    }
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        {
            "data": {
                "vendorProposals": {
                    "edges": [{"node": node}],
                    "pageInfo": {"endCursor": None, "hasNextPage": False},
                }
            }
        }
        if arguments["params"].get("status") == "Accepted"
        else {"data": {"vendorProposals": {"edges": []}}}
    )

    asyncio_run(env.service.sync_outcomes())

    stored = env.db.find_lead("upwork", "job-poll")
    assert stored is not None
    assert stored.meta["proposal_id"] == "prop-nested"

    env.mcp.responses[("list_freelancer_proposals", "get_room")] = _room(
        _message("own", sender="ORG", text="Avance.", when=now)
    )
    asyncio_run(env.service.poll_client_replies(force=True))

    calls = _get_room_calls(env)
    assert calls and calls[-1]["proposal_id"] == "prop-nested"


def _purged(env, lead: Lead) -> None:
    """La purga borra `proposal_id`; el seguimiento de resultados lo repone."""
    env.db.purge_derived(datetime.now(UTC) + timedelta(hours=1))
    stored = env.db.get_lead(lead.id)
    stored.meta["proposal_id"] = "prop-1"
    env.db.update_lead(stored)


@pytest.mark.parametrize("notified_by_older_version", [False, True])
def test_a_notified_reply_is_not_notified_again_after_the_purge(
    env, notified_by_older_version
) -> None:
    now = datetime.now(UTC)
    lead = _sent_lead(env, "job-p", sent_at=now - timedelta(hours=2))
    room = [
        _message("own", sender="ORG", text=lead.cover_letter, when=lead.sent_at),
        _message("m1", text="¿Puedes el martes?", when=now - timedelta(hours=1)),
    ]
    key = ("list_freelancer_proposals", "get_room")
    env.mcp.responses[key] = _room(*room)
    if not notified_by_older_version:
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 1
    else:
        # Aquella purga no dejó rastro: se avisa una vez más y queda marcado.
        _purged(env, lead)
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 1

    for _ in range(3):
        _purged(env, lead)
        assert asyncio_run(env.service.poll_client_replies(force=True)) == 0
    assert len(env.notifier.messages) == 2
    assert env.llm.reply_draft_calls == 1

    env.mcp.responses[key] = _room(*room, _message("m2", text="¿Y el jueves?"))
    assert asyncio_run(env.service.poll_client_replies(force=True)) == 1
    assert "¿Y el jueves?" in env.notifier.messages[2]
    _purged(env, lead)
    assert asyncio_run(env.service.poll_client_replies(force=True)) == 0
    assert env.llm.reply_draft_calls == 2


def test_the_purge_keeps_only_dates_and_ids_of_replies(env) -> None:
    when = "2026-01-02T03:04:05+00:00"
    lead = _sent_lead(env, "job-k")
    lead.meta = {
        "client_reply_seen_at": when,
        "client_reply_seen_ids": ["m1", "Hola, soy Ana", "ana@example.com", 7],
        "client_reply_at": when,
        "client_reply_id": "story_1:2",
    }
    env.db.update_lead(lead)
    odd = _sent_lead(env, "job-o")
    odd.meta = {
        "client_reply_seen_at": "Hola, soy Ana",
        "client_reply_seen_ids": "Ana",
        "client_reply_at": 5,
        "client_reply_id": "Hola, soy Ana",
    }
    env.db.update_lead(odd)
    env.db.purge_derived(datetime.now(UTC) + timedelta(hours=1))

    assert env.db.get_lead(lead.id).meta == {
        "client_reply_seen_at": when,
        "client_reply_seen_ids": ["m1"],
        "client_reply_at": when,
        "client_reply_id": "story_1:2",
        "follow_up_kept": True,
    }
    assert env.db.get_lead(odd.id).meta == {"follow_up_kept": True}
