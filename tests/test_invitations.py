from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ronin.portals.upwork.ratelimit import LocalRateLimit, RateLimiter
from ronin.service import (
    _JOB_CLOSED_REASON,
    _PROPOSAL_GUARD_CAP,
    _PROPOSAL_GUARD_LIMIT,
    SearchStats,
)
from tests.conftest import build_env, job_raw, score_payload, use_upwork


def _invitation(job_id: str, uid: str | None) -> dict:
    item = {"jobPosting": {"id": job_id, "title": f"Job {job_id}"}}
    if uid is not None:
        item["id"] = uid
    return item


def _get_job(jobs: dict[str, dict]):
    def response(args):
        return {"job": jobs[str(args["params"]["id"])]}

    return response


def _feed(env, items: list[dict]) -> None:
    env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": items,
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }


def _invite_cards(env) -> int:
    return sum("📩 Invitación de cliente" in text for text in env.notifier.messages)


class _FlakyInviteNotifier:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.fail_once = True
        self.notices: list[str] = []

    async def send(self, text: str, buttons=None, url_buttons=None) -> int:
        if text.startswith("No pude entregar la invitación"):
            self.notices.append(text)
            return await self.inner.send(text, buttons=buttons, url_buttons=url_buttons)
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("telegram caído")
        return await self.inner.send(text, buttons=buttons, url_buttons=url_buttons)


async def test_sync_pages_until_cursor_stops(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    pages = {
        None: (
            [_invitation("111", "inv-1")],
            True,
            "c1",
        ),
        "c1": (
            [_invitation("222", "inv-2")],
            True,
            "c2",
        ),
        "c2": ([], False, None),
    }

    def invitations(args):
        items, has_next, cursor = pages[args["params"].get("cursor")]
        return {
            "invitations": items,
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
        }

    env.mcp.responses[("list_freelancer_proposals", "invitations")] = invitations
    env.mcp.responses[("find_jobs", "get")] = _get_job(
        {"111": job_raw(id="111"), "222": job_raw(id="222")}
    )

    leads = await env.service.sync_invitations()

    assert [lead.job_id for lead in leads] == ["111", "222"]
    calls = [
        args
        for (tool, args) in env.mcp.calls
        if tool == "upwork__list_freelancer_proposals"
        and args.get("action") == "invitations"
    ]
    assert [call["params"].get("cursor") for call in calls] == [None, "c1", "c2"]
    assert all(call["params"]["limit"] == 10 for call in calls)


async def test_sync_stops_when_cursor_does_not_change(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": [_invitation("111", "inv-1")],
        "pageInfo": {"hasNextPage": True, "endCursor": "same"},
    }
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    first = await env.service.sync_invitations()
    second = await env.service.sync_invitations()

    assert [lead.job_id for lead in first] == ["111"]
    assert second == []
    assert _invite_cards(env) == 1


async def test_invitation_makes_card_and_never_sends(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path, mode="live"))
    env.settings.auto_send = True
    env.settings.prepare_priority = True
    env.llm.score_data = score_payload(
        autonomy=1, fit=1, rate=1, client=1, competition=1, recurring=0
    )
    _feed(env, [_invitation("111", "inv-9")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert len(leads) == 1
    lead = leads[0]
    assert lead.source == "upwork"
    assert lead.status == "carded"
    assert lead.meta["invited"] is True
    assert lead.meta["invitation_uid"] == "inv-9"
    assert lead.meta["invite_card_sent"] is True
    assert env.notifier.messages[0].splitlines()[0] == "📩 Invitación de cliente"
    assert "Responde la invitación en Upwork:" in env.notifier.messages[0]
    assert "https://www.upwork.com/jobs" in env.notifier.messages[0]
    assert "Preparar envío" not in {
        label for row in (env.notifier.buttons[0] or []) for label, _ in row
    }
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


async def test_invited_lead_with_low_score_is_not_discarded(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    env.llm.score_data = score_payload(
        autonomy=0, fit=0, rate=0, client=0, competition=0, recurring=0
    )
    _feed(env, [_invitation("111", "inv-low")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert len(leads) == 1
    lead = leads[0]
    assert lead.meta["invited"] is True
    assert lead.score is not None
    assert lead.score < env.service.rubric.decisions["digest_min"]
    assert lead.status == "carded"
    assert lead.discard_reason is None
    assert _invite_cards(env) == 1


async def test_invitation_without_uid_still_marks_invited(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    _feed(env, [_invitation("111", None)])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert len(leads) == 1
    assert leads[0].meta["invited"] is True
    assert "invitation_uid" not in leads[0].meta
    assert _invite_cards(env) == 1


async def test_known_job_is_upgraded_not_duplicated(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    existing = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    cards = _invite_cards(env)
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert [lead.id for lead in leads] == [existing.id]
    assert len(env.db.list_leads()) == 1
    updated = env.db.get_lead(existing.id)
    assert updated.source == "upwork"
    assert updated.meta["invited"] is True
    assert updated.meta["invitation_uid"] == "inv-1"
    assert updated.status == "carded"
    assert _invite_cards(env) == cards + 1


async def test_discarded_by_filter_is_upgraded_and_rescored(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    lead.status = "discarded"
    lead.decision = "discard"
    lead.discard_reason = "filtro duro"
    lead.score = None
    env.db.update_lead(lead)
    score_calls = env.llm.score_calls
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert len(leads) == 1
    upgraded = env.db.get_lead(lead.id)
    assert upgraded.status == "carded"
    assert upgraded.meta["invited"] is True
    assert upgraded.discard_reason is None
    assert upgraded.score is not None
    assert env.llm.score_calls == score_calls + 1
    assert _invite_cards(env) == 1


async def test_discarded_by_score_is_upgraded_without_rescoring(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    lead.status = "discarded"
    lead.decision = "discard"
    lead.discard_reason = "puntaje bajo"
    env.db.update_lead(lead)
    score_calls = env.llm.score_calls
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert len(leads) == 1
    upgraded = env.db.get_lead(lead.id)
    assert upgraded.status == "carded"
    assert upgraded.meta["invited"] is True
    assert upgraded.score is not None
    assert env.llm.score_calls == score_calls
    assert _invite_cards(env) == 1


async def test_upgrade_send_failure_keeps_tick_and_retries_card(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    first = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    second = await env.service.ingest_job(job_raw(id="222"), source="upwork")
    for lead in (first, second):
        lead.status = "discarded"
        lead.decision = "discard"
        lead.discard_reason = "puntaje bajo"
        env.db.update_lead(lead)
    flaky = _FlakyInviteNotifier(env.notifier)
    env.service.notifier = flaky
    _feed(env, [_invitation("111", "inv-1"), _invitation("222", "inv-2")])
    env.mcp.responses[("find_jobs", "get")] = _get_job(
        {"111": job_raw(id="111"), "222": job_raw(id="222")}
    )

    leads = await env.service.sync_invitations()

    assert [lead.id for lead in leads] == [first.id, second.id]
    assert flaky.notices == [
        f"No pude entregar la invitación del lead {first.id}: RuntimeError. "
        "La reintento en la próxima búsqueda."
    ]
    failed = env.db.get_lead(first.id)
    assert failed.status == "carded"
    assert failed.meta["invite_card_pending"] is True
    assert env.db.get_lead(second.id).meta.get("invite_card_pending") is False
    assert _invite_cards(env) == 1

    env.service.notifier = env.notifier
    env.db.connection.execute(
        "UPDATE leads SET updated_at=? WHERE id=?",
        ((datetime.now(UTC) - timedelta(hours=1)).isoformat(), first.id),
    )
    env.db.connection.commit()
    sent = await env.service.redeliver_cards()

    assert [lead.id for lead in sent] == [first.id]
    assert _invite_cards(env) == 2
    assert env.db.get_lead(first.id).meta.get("invite_card_pending") is False


async def test_preview_ready_is_expired_and_carded(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == "preview_ready"
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert len(leads) == 1
    upgraded = env.db.get_lead(lead.id)
    assert upgraded.status == "carded"
    assert upgraded.preview_id is None
    assert upgraded.meta["invited"] is True
    assert _invite_cards(env) == 1


@pytest.mark.parametrize("status", ["sending", "sent", "send_unknown", "failed"])
async def test_active_statuses_are_only_marked(tmp_path, status) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    lead.status = status
    env.db.update_lead(lead)
    messages = len(env.notifier.messages)
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert leads == []
    upgraded = env.db.get_lead(lead.id)
    assert upgraded.status == status
    assert upgraded.meta["invited"] is True
    assert upgraded.meta["invitation_uid"] == "inv-1"
    assert len(env.notifier.messages) == messages


async def test_owner_discard_during_get_job_is_not_overwritten(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    cards = _invite_cards(env)

    def get_job(args):
        row = env.db.get_lead(lead.id)
        row.status = "discarded"
        row.decision = "discard"
        env.db.update_lead(row)
        return {"job": job_raw(id="111")}

    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = get_job

    leads = await env.service.sync_invitations()

    assert leads == []
    fresh = env.db.get_lead(lead.id)
    assert fresh.status == "discarded"
    assert fresh.meta.get("invited") is None
    assert _invite_cards(env) == cards


async def test_clearable_discard_during_get_job_is_upgraded(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    lead.status = "discarded"
    lead.decision = "discard"
    lead.discard_reason = None
    lead.score = None
    env.db.update_lead(lead)
    cards = _invite_cards(env)

    def get_job(args):
        row = env.db.get_lead(lead.id)
        row.discard_reason = "filtro duro"
        env.db.update_lead(row)
        return {"job": job_raw(id="111")}

    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = get_job

    leads = await env.service.sync_invitations()

    assert [lead.id for lead in leads] == [lead.id]
    fresh = env.db.get_lead(lead.id)
    assert fresh.status == "carded"
    assert fresh.discard_reason is None
    assert fresh.score is not None
    assert fresh.meta["invited"] is True
    assert _invite_cards(env) == cards + 1


async def test_status_change_during_scoring_is_not_overwritten(
    tmp_path, monkeypatch
) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    lead.status = "discarded"
    lead.decision = "discard"
    lead.discard_reason = "filtro duro"
    lead.score = None
    env.db.update_lead(lead)
    cards = _invite_cards(env)

    async def score_and_change(job, stale):
        row = env.db.get_lead(lead.id)
        row.status = "preview_ready"
        env.db.update_lead(row)
        return {
            "score": 70,
            "breakdown": {},
            "bonus": {},
            "risks": "",
            "autonomy_notes": "",
            "estimated_hours": 10,
        }

    monkeypatch.setattr(env.service, "_score", score_and_change)
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert leads == []
    fresh = env.db.get_lead(lead.id)
    assert fresh.status == "preview_ready"
    assert fresh.score is None
    assert fresh.meta.get("invited") is None
    assert _invite_cards(env) == cards


async def test_job_closed_during_scoring_is_not_carded(tmp_path, monkeypatch) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    lead.status = "discarded"
    lead.decision = "discard"
    lead.discard_reason = "filtro duro"
    lead.score = None
    env.db.update_lead(lead)
    cards = _invite_cards(env)

    async def score_and_close(job, stale):
        row = env.db.get_lead(lead.id)
        row.discard_reason = _JOB_CLOSED_REASON
        env.db.update_lead(row)
        return {
            "score": 70,
            "breakdown": {},
            "bonus": {},
            "risks": "",
            "autonomy_notes": "",
            "estimated_hours": 10,
        }

    monkeypatch.setattr(env.service, "_score", score_and_close)
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert leads == []
    fresh = env.db.get_lead(lead.id)
    assert fresh.status == "discarded"
    assert fresh.discard_reason == _JOB_CLOSED_REASON
    assert fresh.meta.get("invited") is None
    assert _invite_cards(env) == cards


async def test_invited_during_scoring_gets_no_second_card(
    tmp_path, monkeypatch
) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    lead.status = "discarded"
    lead.decision = "discard"
    lead.discard_reason = "filtro duro"
    lead.score = None
    env.db.update_lead(lead)
    cards = _invite_cards(env)

    async def score_and_invite(job, stale):
        row = env.db.get_lead(lead.id)
        row.meta["invited"] = True
        env.db.update_lead(row)
        return {
            "score": 70,
            "breakdown": {},
            "bonus": {},
            "risks": "",
            "autonomy_notes": "",
            "estimated_hours": 10,
        }

    monkeypatch.setattr(env.service, "_score", score_and_invite)
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})

    leads = await env.service.sync_invitations()

    assert leads == []
    fresh = env.db.get_lead(lead.id)
    assert fresh.status == "discarded"
    assert fresh.discard_reason == "filtro duro"
    assert fresh.score is None
    assert fresh.meta["invited"] is True
    assert _invite_cards(env) == cards


async def test_sent_during_get_job_keeps_sent(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")

    def get_job(args):
        row = env.db.get_lead(lead.id)
        row.status = "sent"
        env.db.update_lead(row)
        return {"job": job_raw(id="111")}

    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = get_job

    leads = await env.service.sync_invitations()

    assert leads == []
    fresh = env.db.get_lead(lead.id)
    assert fresh.status == "sent"
    assert fresh.meta["invited"] is True


async def test_search_skips_an_invited_lead(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})
    await env.service.sync_invitations()

    row = job_raw(id="111")
    leads = await env.service._ingest_rows(
        [row],
        portal=env.service._portal("upwork"),
        payment_verified=False,
        stats=SearchStats(),
    )

    assert leads == []
    assert len(env.db.list_leads()) == 1


async def test_invited_lead_refuses_prepare_confirm_and_stays_carded(
    tmp_path,
) -> None:
    env = use_upwork(build_env(tmp_path, mode="live"))
    env.settings.auto_send = True
    env.settings.prepare_priority = True
    _feed(env, [_invitation("111", "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({"111": job_raw(id="111")})
    lead = (await env.service.sync_invitations())[0]

    started = await env.service.start_prepare(lead.id, 1)
    prepared = await env.service.prepare(lead.id, 1, automatic=True)
    confirmed = await env.service.confirm(lead.id, 1)

    assert {started.status, prepared.status, confirmed.status} == {"carded"}
    assert all(
        "Responde la invitación en Upwork" in message
        for message in env.notifier.messages[1:]
    )
    assert env.mcp.count("manage_proposals") == 0


async def test_per_tick_cap_defers_the_rest(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    env.settings.invitations_max_new_per_tick = 2
    items = [_invitation(str(100 + index), f"inv-{index}") for index in range(3)]
    _feed(env, items)
    env.mcp.responses[("find_jobs", "get")] = _get_job(
        {str(100 + index): job_raw(id=str(100 + index)) for index in range(3)}
    )

    first = await env.service.sync_invitations()
    second = await env.service.sync_invitations()

    assert len(first) == 2
    assert len(second) == 1
    assert len(env.db.list_leads()) == 3


async def test_mandatory_checks_find_an_invitation_on_a_later_page(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")

    def invitations(args):
        cursor = args["params"].get("cursor")
        if cursor is None:
            return {
                "invitations": [{"id": "other", "jobPosting": {"id": "999"}}],
                "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
            }
        return {
            "invitations": [{"id": "inv-1", "jobPosting": {"id": "111"}}],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        }

    env.mcp.responses[("list_freelancer_proposals", "invitations")] = invitations

    result = await env.service.prepare(lead.id, 42)

    assert result.status == "discarded"
    calls = [
        args
        for (tool, args) in env.mcp.calls
        if tool == "upwork__list_freelancer_proposals"
        and args.get("action") == "invitations"
    ]
    assert [call["params"].get("cursor") for call in calls] == [None, "c1"]
    assert all(call["params"]["limit"] == 10 for call in calls)


async def test_mandatory_checks_find_a_nested_proposal(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")

    env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": [],
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }

    def proposals(args):
        status = args["params"].get("status")
        edges = []
        if status == "Accepted":
            edges = [
                {
                    "node": {
                        "id": "prop-1",
                        "status": {"status": "Accepted"},
                        "marketplaceJobPosting": {"id": "111"},
                    }
                }
            ]
        return {
            "data": {
                "vendorProposals": {
                    "edges": edges,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }

    env.mcp.responses[("list_freelancer_proposals", "list")] = proposals

    result = await env.service.prepare(lead.id, 42)

    assert result.status == "discarded"
    assert any("propuesta" in message for message in env.notifier.messages)


def _proposal_page(nodes: list[dict], *, cursor=None, has_next: bool = False) -> dict:
    return {
        "data": {
            "vendorProposals": {
                "edges": [{"node": node} for node in nodes],
                "pageInfo": {"endCursor": cursor, "hasNextPage": has_next},
            }
        }
    }


def _proposal_node(job_id: str) -> dict:
    return {
        "id": f"prop-{job_id}",
        "status": {"status": "Accepted"},
        "marketplaceJobPosting": {"id": job_id},
    }


def _proposal_list_calls(env) -> list[dict]:
    return [
        args
        for (tool, args) in env.mcp.calls
        if tool == "upwork__list_freelancer_proposals" and args.get("action") == "list"
    ]


async def test_mandatory_checks_follow_the_cursor_to_the_second_page(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")

    env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": [],
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }

    def proposals(args):
        params = args["params"]
        if params.get("status") != "Accepted":
            return _proposal_page([])
        if params.get("cursor") is None:
            return _proposal_page([], cursor="c1", has_next=True)
        return _proposal_page([_proposal_node("111")])

    env.mcp.responses[("list_freelancer_proposals", "list")] = proposals

    result = await env.service.prepare(lead.id, 42)

    assert result.status == "discarded"
    params = [call["params"] for call in _proposal_list_calls(env)]
    accepted = [item for item in params if item["status"] == "Accepted"]
    assert [item.get("cursor") for item in accepted] == [None, "c1"]
    assert all(item["limit"] == _PROPOSAL_GUARD_LIMIT for item in params)
    assert all(
        item["sort_field"] == "CREATEDDATETIME" and item["sort_order"] == "DESC"
        for item in params
    )


async def test_mandatory_checks_stop_at_the_page_cap(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")

    env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": [],
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }

    counter = {"n": 0}

    def proposals(args):
        if args["params"].get("status") != "Accepted":
            return _proposal_page([])
        counter["n"] += 1
        return _proposal_page([], cursor=f"c{counter['n']}", has_next=True)

    env.mcp.responses[("list_freelancer_proposals", "list")] = proposals

    result = await env.service.prepare(lead.id, 42)

    assert result.status != "discarded"
    accepted = [
        call["params"]
        for call in _proposal_list_calls(env)
        if call["params"]["status"] == "Accepted"
    ]
    assert _PROPOSAL_GUARD_CAP == 4
    assert len(accepted) == _PROPOSAL_GUARD_CAP


async def test_mandatory_checks_wait_when_paced(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    for _ in range(20):
        limiter.record("read")
    env.upwork.limiter = limiter

    await env.service._mandatory_checks(lead.job_id, paced=True)

    assert slept
    assert now[0] >= 60


async def test_mandatory_checks_raise_local_limit_when_unpaced(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    limiter = RateLimiter(clock=lambda: 0.0)
    for _ in range(20):
        limiter.record("read")
    env.upwork.limiter = limiter

    with pytest.raises(LocalRateLimit):
        await env.service._mandatory_checks(lead.job_id)


def _full_minute_read_window(env) -> tuple[list[float], list[float]]:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    for _ in range(20):
        limiter.record("read")
    env.upwork.limiter = limiter
    return now, slept


async def test_automatic_prepare_paces_the_guard(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    now, slept = _full_minute_read_window(env)

    prepared = await env.service.prepare(lead.id, None, automatic=True)

    assert slept
    assert now[0] >= 60
    assert not any("límite local" in text for text in env.notifier.messages)
    assert prepared.status != "sent"
    assert prepared.status == "preview_ready"
    assert not env.service._prepare_lock.locked()


async def test_manual_prepare_notifies_instead_of_sleeping(tmp_path) -> None:
    env = use_upwork(build_env(tmp_path))
    lead = await env.service.ingest_job(job_raw(id="111"), source="upwork")
    now, slept = _full_minute_read_window(env)

    prepared = await env.service.prepare(lead.id, 42, automatic=False)

    assert slept == []
    assert now[0] == 0.0
    assert any("límite local" in text for text in env.notifier.messages)
    assert prepared.status != "sent"
    assert prepared.status == "carded"
    assert not env.service._prepare_lock.locked()
