"""Búsquedas guardadas, reenvío de tarjetas e invitaciones de `RoninService`."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ronin.llm import LlmError
from ronin.models import Lead
from ronin.portals.upwork.client import UpworkError, UpworkRateLimit
from ronin.portals.upwork.ratelimit import LocalRateLimit
from tests.conftest import job_raw, use_upwork

NOW = datetime(2026, 1, 14, 12, 0, tzinfo=UTC)
INVITATIONS = ("list_freelancer_proposals", "invitations")
GET_JOB = ("find_jobs", "get")


def _searches(env, *names: str, **extra) -> None:
    env.service.searches = [{"name": name, "query": name, **extra} for name in names]


def _record_searches(env, monkeypatch, *, method: str = "search_jobs_page") -> list:
    calls: list[dict] = []

    async def fake(params, **kwargs):
        calls.append(params)
        return [], None

    monkeypatch.setattr(env.upwork, method, fake)
    return calls


def _state(env, name: str) -> dict:
    return json.loads(env.db.get_kv(f"search_state:{name}"))


def _queries(calls: list) -> list[str]:
    return [params["query"] for params in calls]


# ----------------------------------------------------------------------------
# Estado guardado de búsquedas
# ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "stored",
    [
        "{not json",
        json.dumps({"failures": "x", "last_new": "y", "last_run": "yesterday"}),
    ],
    ids=["broken-json", "broken-fields"],
)
async def test_unreadable_search_state_counts_as_never_run(
    env, monkeypatch, stored
) -> None:
    env.service.clock = lambda: NOW
    _searches(env, "a")
    env.db.set_kv("search_state:a", stored)
    calls = _record_searches(env, monkeypatch)

    await env.service.run_searches()

    assert _queries(calls) == ["a"]
    assert _state(env, "a") == {
        "failures": 1,
        "last_run": NOW.isoformat(),
        "last_new": 0,
    }


@pytest.mark.parametrize(
    ("active_hours", "ran"),
    [
        (("22:00", "02:00"), ["a", "b"]),
        (("bad", "02:00"), ["a"]),
    ],
    ids=["wraps-midnight", "unreadable"],
)
async def test_tick_budget_follows_the_active_hours(
    env, monkeypatch, active_hours, ran
) -> None:
    env.service.settings = replace(
        env.settings, search_interval_minutes=1, active_hours=active_hours
    )
    _searches(env, "a", "b", "c")
    calls = _record_searches(env, monkeypatch)

    await env.service.run_searches()

    assert _queries(calls) == ran


@pytest.mark.parametrize("limit", [True, "25"])
async def test_search_limit_that_is_not_a_number_uses_the_page_size(
    env, monkeypatch, limit
) -> None:
    _searches(env, "a", limit=limit)
    calls = _record_searches(env, monkeypatch)

    await env.service.run_searches()

    assert calls[0]["limit"] == 10


async def test_smart_search_without_days_posted_does_not_send_it(
    env, monkeypatch
) -> None:
    env.service.searches = [{"name": "smart", "action": "smart_search"}]
    calls = _record_searches(env, monkeypatch, method="smart_search_page")

    await env.service.run_searches()

    assert calls[0]["mode"] == "best_match"
    assert "days_posted" not in calls[0]


async def test_manual_run_hitting_upwork_keeps_the_pending_cycle(
    env, monkeypatch
) -> None:
    _searches(env, "a", "b")
    calls: list[str] = []
    failures = {2: LocalRateLimit(30, "search"), 3: UpworkRateLimit("slow down")}

    async def fake(params, **kwargs):
        calls.append(params["query"])
        if error := failures.get(len(calls)):
            raise error
        return [], None

    monkeypatch.setattr(env.upwork, "search_jobs_page", fake)
    now = [NOW]
    env.service.clock = lambda: now[0]
    with pytest.raises(LocalRateLimit):
        await env.service.run_searches()
    with pytest.raises(UpworkRateLimit):
        await env.service.run_searches(manual=True)
    # «a» vuelve a tocar: un ciclo armado de nuevo la incluiría.
    now[0] = NOW + timedelta(days=1)
    await env.service.run_searches(resume=True)

    # El manual no tocó el ciclo automático: se retoma en «b».
    assert calls[:2] == ["a", "b"]
    assert calls[3:] == ["b"]


# ----------------------------------------------------------------------------
# Reenvío de tarjetas
# ----------------------------------------------------------------------------
async def test_redelivery_skips_a_card_that_got_a_message_meanwhile(env) -> None:
    ids = []
    for job_id in ("first", "second"):
        lead = Lead(id=None, source="upwork", job_id=job_id, title=job_id)
        env.db.add_lead(lead)
        lead.status = "carded"
        env.db.update_lead(lead)
        ids.append(lead.id)
    env.service.clock = lambda: datetime.now(UTC) + timedelta(hours=1)
    send = env.notifier.send

    async def send_and_deliver_the_other(text, buttons=None, url_buttons=None):
        env.db.record_message(9999, ids[1], datetime.now(UTC))
        return await send(text, buttons=buttons, url_buttons=url_buttons)

    env.notifier.send = send_and_deliver_the_other

    sent = await env.service.redeliver_cards()

    assert [lead.id for lead in sent] == [ids[0]]
    assert len(env.notifier.messages) == 1


# ----------------------------------------------------------------------------
# Invitaciones
# ----------------------------------------------------------------------------
def _feed(env, *items: dict) -> None:
    use_upwork(env)
    env.mcp.responses[INVITATIONS] = {
        "invitations": list(items),
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }


def _invitation(job_id: str = "555", uid: str | None = "inv-1") -> dict:
    item: dict = {"jobPosting": {"id": job_id, "title": f"Job {job_id}"}}
    if uid is not None:
        item["id"] = uid
    return item


def _detail(env, job_id: str = "555", **overrides) -> None:
    env.mcp.responses[GET_JOB] = {"job": job_raw(id=job_id, **overrides)}


def _existing(env, *, status: str, job_id: str = "555", **fields) -> Lead:
    lead = Lead(id=None, source="upwork", job_id=job_id, title="Old title")
    env.db.add_lead(lead)
    lead.status = status
    for name, value in fields.items():
        setattr(lead, name, value)
    env.db.update_lead(lead)
    return lead


async def test_invitation_sync_stops_at_the_page_cap(env) -> None:
    def endless(args):
        page = int(args["params"].get("cursor") or 0)
        return {
            "invitations": [],
            "pageInfo": {"hasNextPage": True, "endCursor": str(page + 1)},
        }

    use_upwork(env)
    env.mcp.responses[INVITATIONS] = endless

    assert await env.service.sync_invitations() == []
    assert env.mcp.count("list_freelancer_proposals") == 5


async def test_invitation_without_job_id_is_ignored(env) -> None:
    _feed(env, {"id": "inv-1"})

    assert await env.service.sync_invitations() == []
    assert env.mcp.count("find_jobs") == 0
    assert env.db.list_leads() == []


async def test_invitation_without_posting_object_is_read_from_the_job(env) -> None:
    _feed(env, {"job_id": "555", "jobPosting": "555", "id": "inv-1"})
    _detail(env)

    leads = await env.service.sync_invitations()

    assert [(lead.job_id, lead.meta["invitation_uid"]) for lead in leads] == [
        ("555", "inv-1")
    ]


@pytest.mark.parametrize(
    "response",
    [UpworkError("boom"), {"job": {"id": "555", "can_apply": False}}],
    ids=["unreadable", "closed-to-applications"],
)
async def test_invitation_that_cannot_be_used_is_left_for_later(env, response) -> None:
    _feed(env, _invitation())
    env.mcp.responses[GET_JOB] = response

    assert await env.service.sync_invitations() == []
    assert env.db.list_leads() == []
    assert env.notifier.messages == []


async def test_invitation_marked_while_reading_the_job_is_not_repeated(env) -> None:
    _feed(env, _invitation())

    def marked_meanwhile(args):
        _existing(env, status="carded", meta={"invited": True})
        return {"job": job_raw(id="555")}

    env.mcp.responses[GET_JOB] = marked_meanwhile

    assert await env.service.sync_invitations() == []
    assert env.notifier.messages == []


@pytest.mark.parametrize("uid", ["inv-1", None])
async def test_invitation_for_a_sent_proposal_only_marks_it(env, uid) -> None:
    lead = _existing(env, status="sent")
    _feed(env, _invitation(uid=uid))
    _detail(env)

    assert await env.service.sync_invitations() == []

    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.title) == ("sent", "Old title")
    assert stored.meta["invited"] is True
    assert stored.meta.get("invitation_uid") == uid


async def test_invitation_for_a_closed_job_keeps_it_discarded(env) -> None:
    lead = _existing(
        env, status="discarded", discard_reason="cerrado o privado por el cliente"
    )
    _feed(env, _invitation())
    _detail(env)

    assert await env.service.sync_invitations() == []
    assert env.db.get_lead(lead.id).status == "discarded"
    assert env.notifier.messages == []


async def test_invitation_whose_job_has_no_id_changes_nothing(env) -> None:
    lead = _existing(env, status="carded")
    _feed(env, _invitation())
    env.mcp.responses[GET_JOB] = {"job": {"id": "", "title": "Nameless"}}

    assert await env.service.sync_invitations() == []
    assert env.db.get_lead(lead.id).title == "Old title"


async def test_invitation_upgrades_even_when_scoring_fails(env) -> None:
    lead = _existing(env, status="error", last_error="earlier failure")
    env.llm.score_error = LlmError("down")
    _feed(env, _invitation(uid=None))
    _detail(env)

    leads = await env.service.sync_invitations()

    assert [item.id for item in leads] == [lead.id]
    stored = env.db.get_lead(lead.id)
    assert (stored.status, stored.score, stored.last_error) == ("carded", None, None)
    assert "invitation_uid" not in stored.meta
    assert "📩 Invitación de cliente" in env.notifier.messages[-1]


async def test_invitation_stays_pending_when_telegram_is_down(env) -> None:
    lead = _existing(env, status="carded", score=80)
    _feed(env, _invitation())
    _detail(env)
    attempts: list[str] = []

    async def down(text, buttons=None, url_buttons=None):
        attempts.append(text)
        raise RuntimeError("telegram down")

    env.notifier.send = down

    leads = await env.service.sync_invitations()

    assert [item.id for item in leads] == [lead.id]
    assert len(attempts) == 2
    assert env.db.get_lead(lead.id).meta["invite_card_pending"] is True
