"""Un aviso de Upwork con las dos formas de su id es un solo lead."""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import count

import httpx
import pytest

from ronin.http import Http
from ronin.llm import LlmError, LlmUnavailable
from ronin.models import STATUSES, Lead
from ronin.portals.base import Portal
from ronin.portals.testing import contract_problems
from ronin.portals.upwork.client import UpworkError
from ronin.portals.upwork.portal import Upwork
from ronin.portals.upwork.records import bare_job_id, other_job_ids
from ronin.service import _JOB_CLOSED_REASON, _unseen_jobs
from ronin.service.core import _LOOKUP_ORDER
from tests.conftest import FakeEntryPoint, job_raw, use_upwork
from tests.test_invitations import _feed, _get_job, _invitation, _invite_cards
from tests.test_outcomes import _PROPOSALS, _proposal_node, _proposal_page
from tests.test_portals_third_party import (
    SECRET,
    AcmePortal,
    _acme_env,
    _acme_http,
    _service,
    _sources,
)

BARE, LONG = "1234", "~021234"
both_orders = pytest.mark.parametrize(
    ("saved", "given"), [(BARE, LONG), (LONG, BARE)], ids=["bare-first", "long-first"]
)
CLOSED = (
    "This job can't be opened right now. It may be private or invite-only, "
    "or it's no longer available."
)


@pytest.fixture
def upwork(env):
    return use_upwork(env)


def _add(env, job_id: str, status: str = "new", source="upwork", **meta) -> Lead:
    lead = Lead(id=None, source=source, job_id=job_id, status=status)
    lead.meta = meta
    if status == "discarded":
        lead.discard_reason = "tarifa baja"
    return env.db.add_lead(lead)


def _rows(env) -> list[tuple[int, str, str]]:
    return [(lead.id, lead.job_id, lead.status) for lead in env.db.list_leads()]


# ----------------------------------------------------------------------
# Las formas
# ----------------------------------------------------------------------
@pytest.mark.parametrize("job_id", [BARE, LONG, "~011234", "u-1", "~1234", "~02"])
def test_other_forms_are_the_ones_the_comparison_accepts(job_id) -> None:
    others = other_job_ids(job_id)
    assert job_id not in others
    assert len(others) == len(set(others)) == 10
    assert {bare_job_id(form) for form in others} == {bare_job_id(job_id)}
    assert all(job_id in other_job_ids(form) for form in others)


def test_an_empty_id_has_no_other_forms() -> None:
    assert other_job_ids("") == []


def test_only_upwork_has_other_forms(env) -> None:
    portals = {portal.info.name: portal for portal in env.service.portals}
    assert portals["upwork"].other_job_ids(BARE) == other_job_ids(BARE)
    del portals["upwork"]
    assert portals
    assert all(tuple(item.other_job_ids(BARE)) == () for item in portals.values())


def test_every_status_has_a_place_in_the_lookup() -> None:
    assert sorted(_LOOKUP_ORDER) == sorted(STATUSES)


def test_lookup_uses_the_index(env) -> None:
    ids = (BARE, *other_job_ids(BARE))
    seen: list[str] = []
    env.db.connection.set_trace_callback(seen.append)
    env.db.find_leads("upwork", ids)
    env.db.connection.set_trace_callback(None)
    (query,) = seen
    plan = env.db.connection.execute(f"EXPLAIN QUERY PLAN {query}").fetchall()
    details = [row["detail"] for row in plan]
    assert any("(source=? AND job_id=?)" in detail for detail in details)
    assert not any(detail.startswith("SCAN") for detail in details)


# ----------------------------------------------------------------------
# Dos leads guardados para un mismo aviso
# ----------------------------------------------------------------------
@pytest.mark.parametrize("asked", [BARE, LONG, "~011234"])
@pytest.mark.parametrize("sent", ["sent", "sending", "send_unknown"])
@pytest.mark.parametrize("sent_first", [True, False])
def test_the_lookup_never_hides_a_sent_proposal(env, asked, sent, sent_first) -> None:
    for status in set(STATUSES) - {"sent", "sending", "send_unknown"}:
        env.db.connection.execute("DELETE FROM leads")
        pair = [(BARE, sent), (LONG, status)]
        for job_id, value in pair if sent_first else reversed(pair):
            _add(env, job_id, value, invited=value == status)
        assert env.service.known_lead("upwork", asked).status == sent


@pytest.mark.parametrize("asked", [BARE, LONG])
def test_the_most_advanced_lead_wins(env, asked) -> None:
    for index, status in enumerate(_LOOKUP_ORDER[:-1]):
        for other in _LOOKUP_ORDER[index + 1 :]:
            for first, second in ((status, other), (other, status)):
                env.db.connection.execute("DELETE FROM leads")
                _add(env, BARE, first)
                _add(env, LONG, second)
                assert env.service.known_lead("upwork", asked).status == status


def test_with_the_same_status_the_invited_one_wins_and_then_the_id_asked(env) -> None:
    _add(env, BARE, "carded")
    twin = _add(env, LONG, "carded")
    assert env.service.known_lead("upwork", BARE).job_id == BARE
    assert env.service.known_lead("upwork", LONG).job_id == LONG
    twin.meta["invited"] = True
    env.db.update_lead(twin)
    assert env.service.known_lead("upwork", BARE).job_id == LONG


# ----------------------------------------------------------------------
# Ingreso
# ----------------------------------------------------------------------
@both_orders
@pytest.mark.parametrize("status", sorted(set(STATUSES) - {"new", "error"}))
async def test_ingest_returns_the_known_lead(env, saved, given, status) -> None:
    known = _add(env, saved, status)
    lead = await env.service.ingest_job(job_raw(id=given), source="upwork")
    assert lead.id == known.id
    assert _rows(env) == [(known.id, saved, status)]
    assert env.llm.score_calls == 0
    assert env.notifier.messages == []


@both_orders
@pytest.mark.parametrize("status", ["new", "error"])
async def test_ingest_scores_the_waiting_lead(env, saved, given, status) -> None:
    known = _add(env, saved, status)
    lead = await env.service.ingest_job(job_raw(id=given), source="upwork")
    assert lead.id == known.id
    assert _rows(env) == [(known.id, saved, "carded")]


@pytest.mark.parametrize("asked", [BARE, LONG])
@pytest.mark.parametrize("waiting", ["new", "error"])
async def test_a_discarded_job_does_not_come_back_through_its_twin(
    env, asked, waiting
) -> None:
    _add(env, BARE, waiting)
    _add(env, LONG, "discarded")
    before = _rows(env)
    lead = await env.service.ingest_job(job_raw(id=asked), source="upwork")
    assert lead.status == "discarded"
    assert _rows(env) == before
    assert env.llm.score_calls == 0


@pytest.mark.parametrize("source", ["hn", "pasted", "freelancer"])
async def test_other_sources_compare_the_id_as_is(env, source) -> None:
    for job_id in (BARE, LONG):
        await env.service.ingest_job(job_raw(id=job_id), source=source)
    assert [row[1] for row in _rows(env)] == [BARE, LONG]
    assert env.service.known_lead(source, "~011234") is None
    assert env.service.known_lead("upwork", BARE) is None


# ----------------------------------------------------------------------
# Búsquedas
# ----------------------------------------------------------------------
def _listing(env, monkeypatch, *ids: str, error: Exception | None = None) -> list[str]:
    details: list[str] = []

    async def search(params, **kwargs):
        return [job_raw(id=job_id) for job_id in ids], None

    async def get_job(job_id, *, paced=False):
        details.append(job_id)
        if error is not None:
            raise error
        return job_raw(id=job_id)

    monkeypatch.setattr(env.upwork, "search_jobs_page", search)
    monkeypatch.setattr(env.upwork, "get_job", get_job)
    return details


async def _search(env, kind: str) -> list[Lead]:
    if kind == "query":
        return await env.service.search_query("python")
    env.service.searches = [{"name": "s0", "query": "python"}]
    return await env.service.run_searches(manual=True)


@both_orders
@pytest.mark.parametrize("kind", ["saved", "query"])
@pytest.mark.parametrize("status", ["sent", "send_unknown", "carded", "error"])
async def test_search_skips_a_known_job(
    upwork, monkeypatch, saved, given, kind, status
) -> None:
    known = _add(upwork, saved, status)
    details = _listing(upwork, monkeypatch, given)
    assert await _search(upwork, kind) == []
    # Ni siquiera gasta cuota en leer el detalle.
    assert details == []
    assert _rows(upwork) == [(known.id, saved, status)]


@both_orders
async def test_search_leaves_an_invitation_that_waits(
    upwork, monkeypatch, saved, given
) -> None:
    known = _add(upwork, saved, "new", invited=True)
    details = _listing(upwork, monkeypatch, given)
    assert await _search(upwork, "query") == []
    assert details == []
    assert _rows(upwork) == [(known.id, saved, "new")]


@both_orders
async def test_one_listing_with_both_forms_makes_one_card(
    upwork, monkeypatch, saved, given
) -> None:
    _listing(upwork, monkeypatch, saved, given)
    leads = await _search(upwork, "query")
    assert [lead.job_id for lead in leads] == [saved]
    assert len(_rows(upwork)) == 1
    assert upwork.llm.score_calls == 1


@both_orders
async def test_a_closed_job_discards_the_waiting_lead(
    upwork, monkeypatch, saved, given
) -> None:
    known = _add(upwork, saved)
    _listing(upwork, monkeypatch, given, error=UpworkError(CLOSED))
    await _search(upwork, "query")
    assert _rows(upwork) == [(known.id, saved, "discarded")]
    assert upwork.db.get_lead(known.id).discard_reason == str(_JOB_CLOSED_REASON)


@both_orders
def test_retries_are_recognised_with_either_form(env, saved, given) -> None:
    _add(env, saved, "new", score_retry={"failed_at": 7})
    assert env.service._failed_at("upwork", {"id": given}) == 7
    assert env.service._only_retries("upwork", [{"id": given}]) is True


@both_orders
def test_a_known_job_is_not_pending(env, saved, given) -> None:
    _add(env, saved, "carded")
    find = env.service.known_lead
    assert _unseen_jobs(find, "upwork", [{"id": given}]) == 0
    assert _unseen_jobs(find, "hn", [{"id": given}]) == 1


# ----------------------------------------------------------------------
# Invitaciones
# ----------------------------------------------------------------------
def _invite(env, job_id: str) -> None:
    _feed(env, [_invitation(job_id, "inv-1")])
    env.mcp.responses[("find_jobs", "get")] = _get_job({job_id: job_raw(id=job_id)})


@both_orders
@pytest.mark.parametrize("status", ["sent", "sending", "send_unknown", "failed"])
async def test_invitation_marks_the_lead_already_sent(
    upwork, saved, given, status
) -> None:
    known = _add(upwork, saved, status)
    _invite(upwork, given)
    assert await upwork.service.sync_invitations() == []
    assert _rows(upwork) == [(known.id, saved, status)]
    meta = upwork.db.get_lead(known.id).meta
    assert (meta["invited"], meta["invitation_uid"]) == (True, "inv-1")
    assert _invite_cards(upwork) == 0


@both_orders
@pytest.mark.parametrize("status", ["carded", "digest", "discarded", "preview_ready"])
async def test_invitation_updates_its_lead_once(upwork, saved, given, status) -> None:
    known = _add(upwork, saved, status)
    _invite(upwork, given)
    (lead,) = await upwork.service.sync_invitations()
    assert lead.id == known.id
    assert await upwork.service.sync_invitations() == []
    _invite(upwork, saved)
    assert await upwork.service.sync_invitations() == []
    assert _rows(upwork) == [(known.id, saved, "carded")]
    assert upwork.db.get_lead(known.id).meta["invited"] is True
    assert _invite_cards(upwork) == 1


@both_orders
async def test_invitation_without_a_score_is_retried(upwork, saved, given) -> None:
    _invite(upwork, saved)
    upwork.llm.score_error = LlmUnavailable("sin modelo")
    await upwork.service.sync_invitations()
    ((lead_id, _, status),) = _rows(upwork)
    assert status == "new"

    upwork.llm.score_error = None
    _invite(upwork, given)
    await upwork.service.sync_invitations()
    assert _rows(upwork) == [(lead_id, saved, "carded")]
    assert _invite_cards(upwork) == 1


@both_orders
@pytest.mark.parametrize("best", ["sent", "preview_ready", "carded"])
async def test_an_invitation_holds_every_lead_of_the_job(
    upwork, saved, given, best
) -> None:
    _add(upwork, saved, best)
    twin = _add(upwork, given, "digest")
    other = _add(upwork, "~029999", "carded")
    _invite(upwork, given)
    await upwork.service.sync_invitations()

    leads = {lead.job_id: lead for lead in upwork.db.list_leads()}
    assert leads[saved].meta["invited"] is True
    assert leads[given].meta["invited"] is True
    assert "invited" not in leads[other.job_id].meta
    held = await upwork.service.prepare(twin.id, 1)
    assert held.status == "digest"
    assert "Responde la invitación" in upwork.notifier.messages[-1]
    assert upwork.mcp.count("manage_proposals") == 0


async def _nothing_to_apply_with(env) -> None:
    """Ningún lead del aviso se puede preparar: pide responder la invitación."""
    for lead in env.db.list_leads():
        assert lead.meta.get("invited") is True
        env.notifier.messages.clear()
        await env.service.prepare(lead.id, 1)
        assert "Responde la invitación" in env.notifier.messages[-1]
        assert env.db.get_lead(lead.id).status != "preview_ready"
    assert env.mcp.count("manage_proposals") == 0


@pytest.mark.parametrize("given", [BARE, LONG])
@pytest.mark.parametrize("status", STATUSES)
async def test_two_equal_leads_give_the_card_of_one(upwork, given, status) -> None:
    for job_id in (BARE, LONG):
        _add(upwork, job_id, status)
    _invite(upwork, given)
    leads = await upwork.service.sync_invitations()
    active = {"sent", "sending", "send_unknown", "failed"}
    expected = 0 if status in active else 1
    assert len(leads) == _invite_cards(upwork) == expected
    for job_id in (LONG, BARE):
        _invite(upwork, job_id)
        assert await upwork.service.sync_invitations() == []
    assert _invite_cards(upwork) == expected
    assert len(_rows(upwork)) == 2
    await _nothing_to_apply_with(upwork)


@both_orders
@pytest.mark.parametrize("status", ["carded", "preview_ready", "sent", "new"])
async def test_an_invitation_already_answered_makes_no_other_card(
    upwork, saved, given, status
) -> None:
    done = _add(upwork, saved, "discarded", invited=True)
    twin = _add(upwork, given, status)
    _invite(upwork, given)
    assert await upwork.service.sync_invitations() == []
    assert _invite_cards(upwork) == 0
    assert _rows(upwork) == [(done.id, saved, "discarded"), (twin.id, given, status)]
    await _nothing_to_apply_with(upwork)


async def test_a_failed_read_does_not_lose_the_invitation(upwork) -> None:
    for job_id in (BARE, LONG):
        _add(upwork, job_id, "carded")
    _feed(upwork, [_invitation(BARE, "inv-1")])
    upwork.mcp.responses[("find_jobs", "get")] = UpworkError("caído")
    assert await upwork.service.sync_invitations() == []
    assert [lead.meta for lead in upwork.db.list_leads()] == [{}, {}]
    _invite(upwork, BARE)
    assert len(await upwork.service.sync_invitations()) == 1
    assert _invite_cards(upwork) == 1


@both_orders
async def test_the_invitation_that_waits_is_the_one_retried(
    upwork, saved, given
) -> None:
    waiting = _add(upwork, saved, invited=True)
    _add(upwork, given)
    upwork.llm.score_error = LlmUnavailable("sin modelo")
    for job_id in (BARE, LONG):
        _invite(upwork, job_id)
        await upwork.service.sync_invitations()
    told = [text for text in upwork.notifier.messages if "Te invitaron" in text]
    assert len(told) == 1
    upwork.llm.score_error = None
    (lead,) = await upwork.service.sync_invitations()
    assert lead.id == waiting.id
    assert _invite_cards(upwork) == 1
    await _nothing_to_apply_with(upwork)


@pytest.mark.parametrize("given", [BARE, LONG])
@pytest.mark.parametrize("status", ["new", "error"])
@pytest.mark.parametrize("twin", [False, True])
async def test_a_shared_link_keeps_the_invitation(
    upwork, monkeypatch, given, status, twin
) -> None:
    if twin:
        _add(upwork, LONG, "error")
    known = _add(upwork, BARE, status, invited=True, invitation_uid="inv-1")

    async def get_job(job_id, *, paced=False):
        return job_raw(id=given)

    monkeypatch.setattr(upwork.upwork, "get_job", get_job)
    lead = await upwork.service.ingest_link(f"https://www.upwork.com/jobs/{LONG}")
    assert lead.status == "carded"
    assert lead.meta["invited"] is True
    if not twin:
        assert lead.id == known.id
        assert lead.meta["invitation_uid"] == "inv-1"
    assert _invite_cards(upwork) == 1
    _invite(upwork, given)
    monkeypatch.undo()
    assert await upwork.service.sync_invitations() == []
    assert _invite_cards(upwork) == 1
    await _nothing_to_apply_with(upwork)


async def _share_link(env, monkeypatch, given: str, error: LlmError | None) -> Lead:
    async def get_job(job_id, *, paced=False):
        return job_raw(id=given)

    env.llm.score_error = error
    with monkeypatch.context() as patch:
        patch.setattr(env.upwork, "get_job", get_job)
        lead = await env.service.ingest_link(f"https://www.upwork.com/jobs/{LONG}")
    assert lead.meta["invited"] is True
    return lead


@both_orders
@pytest.mark.parametrize("still_down", [False, True])
async def test_an_invitation_survives_a_link_that_cannot_be_scored(
    upwork, monkeypatch, saved, given, still_down
) -> None:
    _invite(upwork, saved)
    upwork.llm.score_error = LlmUnavailable("sin modelo")
    await upwork.service.sync_invitations()
    assert _invite_cards(upwork) == 0

    failed = await _share_link(upwork, monkeypatch, given, LlmError("no sirve"))
    assert failed.status == "error"
    held = await upwork.service.prepare(failed.id, 1)
    assert held.status == "error"
    assert "Responde la invitación" in upwork.notifier.messages[-1]

    if not still_down:
        upwork.llm.score_error = None
    (lead,) = await upwork.service.sync_invitations()
    assert (lead.id, lead.status) == (failed.id, "carded")
    assert "invitation_waiting" not in upwork.db.get_lead(lead.id).meta
    assert await upwork.service.sync_invitations() == []
    assert _invite_cards(upwork) == 1
    assert len(_rows(upwork)) == 1
    await _nothing_to_apply_with(upwork)


@both_orders
@pytest.mark.parametrize(
    "error", [LlmUnavailable("sin modelo"), LlmError("no sirve")], ids=["down", "bad"]
)
async def test_a_failed_link_does_not_lose_the_invitation_of_the_other_lead(
    upwork, monkeypatch, saved, given, error
) -> None:
    known = _add(upwork, saved, "error")
    _add(upwork, given, "new", invited=True)
    failed = await _share_link(upwork, monkeypatch, given, error)
    assert (failed.id, failed.status) == (known.id, "error")

    upwork.llm.score_error = None
    _invite(upwork, given)
    (lead,) = await upwork.service.sync_invitations()
    assert lead.id == known.id
    assert await upwork.service.sync_invitations() == []
    assert _invite_cards(upwork) == 1
    await _nothing_to_apply_with(upwork)


async def test_a_link_and_then_a_failed_retry_still_give_the_card(
    upwork, monkeypatch
) -> None:
    known = _add(upwork, BARE, "new", invited=True)
    down = LlmUnavailable("sin modelo")
    failed = await _share_link(upwork, monkeypatch, LONG, down)
    assert (failed.id, failed.status) == (known.id, "new")
    upwork.llm.score_error = LlmError("no sirve")
    _invite(upwork, BARE)
    await upwork.service.sync_invitations()
    assert _rows(upwork) == [(known.id, BARE, "error")]
    upwork.llm.score_error = None
    assert len(await upwork.service.sync_invitations()) == 1
    assert await upwork.service.sync_invitations() == []
    assert _invite_cards(upwork) == 1


async def test_the_first_link_that_works_answers_the_invitation(
    upwork, monkeypatch
) -> None:
    _add(upwork, BARE, "new", invited=True)
    await _share_link(upwork, monkeypatch, BARE, LlmError("no sirve"))
    lead = await _share_link(upwork, monkeypatch, LONG, None)
    assert lead.status == "carded"
    assert "invitation_waiting" not in lead.meta
    assert _invite_cards(upwork) == 1
    _invite(upwork, BARE)
    assert await upwork.service.sync_invitations() == []
    assert _invite_cards(upwork) == 1


# ----------------------------------------------------------------------
# Resultados
# ----------------------------------------------------------------------
@both_orders
@pytest.mark.parametrize("twin", [None, "discarded", "carded"])
async def test_outcome_is_saved_in_the_sent_lead(env, saved, given, twin) -> None:
    if twin:
        _add(env, given, twin)
    sent = _add(env, saved, "sent")
    env.mcp.responses[_PROPOSALS] = lambda args: _proposal_page(
        [_proposal_node(given, "Hired")] if args["params"]["status"] == "Hired" else []
    )
    assert await env.service.sync_outcomes() is True
    stored = env.db.get_lead(sent.id)
    assert (stored.outcome, stored.outcome_source) == ("hired", "upwork_api")
    assert stored.meta["proposal_id"] == f"prop-{given}"


# ----------------------------------------------------------------------
# Portales de terceros
# ----------------------------------------------------------------------
def _exits(*args):
    raise SystemExit(SECRET)


def _raises(*args):
    raise ValueError(SECRET)


def _acme(tmp_path, install_portals, *listed: str, hook=None):
    env = _acme_env(tmp_path, install_portals)
    body = {} if hook is None else {"other_job_ids": classmethod(hook)}
    install_portals(FakeEntryPoint("acme", type("Own", (AcmePortal,), body)))
    ids = list(listed)

    def answer(request: httpx.Request) -> httpx.Response:
        jobs = [job_raw(id=job_id) for job_id in ids]
        return httpx.Response(200, text=json.dumps(jobs, default=str))

    http = Http(transport=httpx.MockTransport(answer))
    return env, _service(env, http=http)


@pytest.mark.parametrize(
    "hook",
    [
        None,
        _exits,
        _raises,
        lambda cls, job_id: None,
        lambda cls, job_id: job_id,
        lambda cls, job_id: [1],
        lambda cls, job_id: [str(n) for n in range(300_000)],
        lambda cls, job_id: (str(n) for n in count()),
        lambda cls, job_id: ["x" * 201],
        lambda cls, job_id: ["\ud800"],
    ],
)
async def test_a_portal_without_a_usable_hook_compares_the_id_as_is(
    tmp_path, install_portals, caplog, hook
) -> None:
    env, service = _acme(tmp_path, install_portals, BARE, LONG, hook=hook)
    _, (stats,) = await service.run_enabled_sources()
    assert (stats.new_found, stats.errors) == (2, 0)
    assert sorted(row[1] for row in _rows(env)) == [BARE, LONG]
    assert ("other_job_ids() no sirve" in caplog.text) is (hook is not None)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("bad", [["7"] * 300_000, ["\ud800"]], ids=["many", "utf8"])
async def test_a_bad_hook_does_not_stop_the_other_portals(
    tmp_path, install_portals, bad
) -> None:
    env = _acme_env(tmp_path, install_portals)
    broken = type("Broken", (AcmePortal,), {"other_job_ids": lambda job_id: bad})
    broken.other_job_ids = staticmethod(broken.other_job_ids)
    info = replace(AcmePortal.info, name="healthy", label="Healthy")
    healthy = type("Healthy", (AcmePortal,), {"info": info})
    install_portals(FakeEntryPoint("acme", broken), FakeEntryPoint("healthy", healthy))
    entry = {"enabled": True, "topic": "python"}
    _sources(env, {"acme": entry, "healthy": entry})
    (env.settings.config_dir / "healthy.env").write_text(f"ACME_TOKEN={SECRET}\n")
    service = _service(env, http=_acme_http([]))
    _, stats = await service.run_enabled_sources()
    assert [(item.new_found, item.errors) for item in stats] == [(1, 0), (1, 0)]
    assert [lead.source for lead in env.db.list_leads()] == ["acme", "healthy"]


async def test_a_portal_can_name_its_other_ids(tmp_path, install_portals) -> None:
    env, service = _acme(
        tmp_path,
        install_portals,
        "job-7",
        "7",
        hook=lambda cls, job_id: (
            {"job-" + job_id, job_id.removeprefix("job-")} - {job_id}
        ),
    )
    _, (stats,) = await service.run_enabled_sources()
    assert (stats.new_found, stats.seen) == (1, 1)
    assert [row[1] for row in _rows(env)] == ["job-7"]


def test_contract_checks_the_hook() -> None:
    assert contract_problems(Upwork) == []
    assert Portal.other_job_ids("x") == ()
    plain = type("Plain", (AcmePortal,), {"other_job_ids": lambda self, job_id: ()})
    assert contract_problems(plain) == ["other_job_ids() debe ser classmethod o static"]
