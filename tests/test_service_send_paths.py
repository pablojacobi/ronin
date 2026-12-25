"""Contrato de preparar y confirmar envíos, visto desde RoninService."""

from __future__ import annotations

import logging

import pytest

from ronin.models import Lead
from ronin.portals.upwork.client import (
    LocalRateLimit,
    UpworkAuthError,
    UpworkError,
    UpworkRateLimit,
)
from ronin.service import AlreadySent, ServiceError
from tests.conftest import Env, build_env, job_detail


@pytest.fixture
def live(tmp_path) -> Env:
    return build_env(tmp_path, mode="live")


def _lead(env: Env, **fields) -> Lead:
    lead = Lead(
        id=None,
        source=fields.pop("source", "upwork"),
        job_id=fields.pop("job_id", "1234567890"),
    )
    values = {
        "status": "carded",
        "title": "Python automation",
        "url": "https://www.upwork.com/jobs/~1234567890",
        "score": 90,
        "cover_letter": "Hola, puedo entregar esto.",
        "charged_amount": 500,
        "connects_cost": 8,
        "meta": {"job": {"job_type": "hourly"}},
    }
    values.update(fields)
    for key, value in values.items():
        setattr(lead, key, value)
    env.db.add_lead(lead)
    return env.db.get_lead(lead.id)


def _accept_sends(env: Env) -> None:
    env.mcp.responses[("manage_proposals", "create")] = {
        "preview_id": "pv-1",
        "expires_at": "2099-01-01T00:00:00Z",
        "preview": {"connects_cost": 8, "can_apply": True},
    }


def _portal_calls(env: Env) -> list[str]:
    return [tool.removeprefix("upwork__") for tool, _ in env.mcp.calls]


@pytest.mark.parametrize(
    "call",
    [
        lambda service: service.start_prepare(404, 1),
        lambda service: service.ask_payment(404),
        lambda service: service.prepare(404, 1),
        lambda service: service.confirm(404, 1),
        lambda service: service.cancel(404),
        lambda service: service.discard(404),
        lambda service: service.apply_edit(404, "texto"),
    ],
)
async def test_unknown_lead_is_refused(live: Env, call) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        await call(live.service)

    assert live.mcp.calls == []
    assert live.notifier.messages == []


@pytest.mark.parametrize(
    "call",
    [
        lambda service, lead_id: service.start_prepare(lead_id, 1),
        lambda service, lead_id: service.prepare(lead_id, 1),
        lambda service, lead_id: service.confirm(lead_id, 1),
    ],
)
async def test_invited_lead_loses_its_preview_and_is_not_sent(live: Env, call) -> None:
    lead = _lead(
        live,
        status="preview_ready",
        preview_id="pv-old",
        preview={"connects_cost": 8},
        meta={"invited": True, "job": {"job_type": "fixed"}},
    )

    await call(live.service, lead.id)

    stored = live.db.get_lead(lead.id)
    assert (stored.status, stored.preview_id, stored.preview) == ("carded", None, {})
    assert live.notifier.messages == [f"Responde la invitación en Upwork: {lead.url}"]
    assert live.mcp.calls == []


async def test_removed_portfolio_sample_blocks_the_preview(live: Env) -> None:
    _accept_sends(live)
    lead = _lead(live, meta={"job": {"job_type": "hourly"}, "portfolio_id": "999"})

    with pytest.raises(ServiceError, match="Elige otra muestra"):
        await live.service.prepare(lead.id, 1)

    assert "manage_proposals" not in _portal_calls(live)
    assert live.db.get_lead(lead.id).status == "carded"


def _raising(error: Exception):
    async def get_job(job_id: str, *, paced: bool = False):
        raise error

    return get_job


def _returning(value):
    async def get_job(job_id: str, *, paced: bool = False):
        return value

    return get_job


class _BrokenPosting(dict):
    """Pasa la comprobación de posting y revienta al normalizarse."""

    def get(self, key, default=None):
        if key == "id":
            return "1234567890"
        if key == "data":
            return None
        raise TypeError("forma inesperada")


@pytest.mark.parametrize(
    ("get_job", "logged"),
    [
        (_raising(UpworkAuthError("sin sesión")), "UpworkAuthError"),
        (_raising(UpworkRateLimit("despacio")), "UpworkRateLimit"),
        (_raising(LocalRateLimit(30, "reads")), "LocalRateLimit"),
        (_raising(UpworkError("fallo de red")), "UpworkError"),
        (_raising(RuntimeError("inesperado")), "RuntimeError"),
        (_returning(["no es un dict"]), "list"),
        (_returning({"status": "ok"}), "sin posting"),
        (_returning(_BrokenPosting()), "TypeError"),
    ],
)
async def test_failed_fresh_read_does_not_block_the_automatic_send(
    live: Env, caplog, get_job, logged: str
) -> None:
    _accept_sends(live)
    live.upwork.get_job = get_job
    lead = _lead(live)

    with caplog.at_level(logging.WARNING):
        sent = await live.service.prepare(lead.id, None, automatic=True, auto_send=True)

    assert sent.status == "sent"
    assert "confirm_preview" in _portal_calls(live)
    assert f"tipo={logged}" in caplog.text


async def test_fresh_read_fills_in_competition_when_the_lead_had_none(
    live: Env,
) -> None:
    _accept_sends(live)
    detail = job_detail()
    detail["data"]["marketplaceJobPosting"]["activityStat"]["jobActivity"][
        "totalHired"
    ] = 0
    detail["proposals_tier"] = "Less than 5"
    live.mcp.responses[("find_jobs", "get")] = detail
    lead = _lead(live, meta={})

    await live.service.prepare(lead.id, None, automatic=True, auto_send=True)

    stored = live.db.get_lead(lead.id)
    assert stored.status == "sent"
    assert stored.meta["job"]["persons_to_hire"] == 1
    assert stored.meta["job"]["total_hired"] == 0


async def test_fresh_read_that_shows_crowding_sends_a_digest_lead_back_to_cards(
    live: Env,
) -> None:
    _accept_sends(live)
    detail = job_detail()
    detail["id"] = "1234567890"
    detail["proposals_tier"] = "50+"
    live.mcp.responses[("find_jobs", "get")] = detail
    lead = _lead(live, status="digest")

    held = await live.service.prepare(lead.id, None, automatic=True, auto_send=True)

    assert held.status == "carded"
    stored = live.db.get_lead(lead.id)
    assert stored.status == "carded"
    assert stored.meta["job"]["proposals_tier"] == "50+"
    assert "manage_proposals" not in _portal_calls(live)


@pytest.mark.parametrize("silent", [True, False])
async def test_confirm_while_a_send_is_unresolved_never_resends(
    live: Env, silent: bool
) -> None:
    lead = _lead(live, status="send_unknown", preview_id="pv-1")

    if silent:
        with pytest.raises(AlreadySent):
            await live.service.confirm(lead.id, 1, silent_if_sent=True)
        assert live.notifier.messages == []
    else:
        result = await live.service.confirm(lead.id, 1)
        assert result.status == "send_unknown"
        assert live.notifier.messages == [
            "No sé si ese envío salió. No reintento. Míralo en Upwork y dímelo: "
            f"`/resultado {lead.id} enviado` o `/resultado {lead.id} no_enviado`."
        ]
    assert live.mcp.calls == []


@pytest.mark.parametrize("silent", [True, False])
async def test_confirm_that_loses_the_claim_does_not_call_the_portal(
    live: Env, silent: bool
) -> None:
    lead = _lead(
        live, status="preview_ready", preview_id="pv-1", preview={"connects_cost": 8}
    )
    claim = live.db.claim_for_sending

    def claimed_by_someone_else(lead_id, key, now):
        claim(lead_id, "otra-pulsación", now)
        return claim(lead_id, key, now)

    live.db.claim_for_sending = claimed_by_someone_else

    if silent:
        with pytest.raises(AlreadySent):
            await live.service.confirm(lead.id, 1, silent_if_sent=True)
        assert live.notifier.messages == []
    else:
        result = await live.service.confirm(lead.id, 1)
        assert result.status == "sending"
        assert live.notifier.messages == ["Ya se envió."]
    assert live.mcp.calls == []


async def test_edit_that_leaves_only_the_requested_opening_is_refused(env: Env) -> None:
    lead = _lead(env, meta={"opening_rule": {"kind": "insert", "phrase": "BANANA"}})

    with pytest.raises(ServiceError, match="la carta no puede quedar vacía"):
        await env.service.apply_edit(lead.id, "BANANA")

    assert env.db.get_lead(lead.id).cover_letter == "Hola, puedo entregar esto."
