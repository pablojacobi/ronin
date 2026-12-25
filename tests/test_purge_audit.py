"""Lo que la purga de 24 h deja para no enviar algo distinto ni bloquear un lead."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ronin.portals.freelancer.client import DEFAULT_PERIOD_DAYS
from ronin.service import ServiceError
from tests.conftest import Env, build_env, job_raw


def _purge(env: Env) -> None:
    env.db.purge_derived(datetime.now(UTC) + timedelta(hours=1))


@pytest.fixture
def live(tmp_path) -> Env:
    return build_env(tmp_path, mode="live")


def _spy_preview(env: Env, monkeypatch, **extra) -> list[dict]:
    seen: list[dict] = []

    async def create(**kwargs):
        seen.append(kwargs)
        return {"preview_id": f"p-{len(seen)}", "connects_cost": 4, **extra}

    monkeypatch.setattr(env.upwork, "create_proposal_preview", create)
    return seen


@pytest.mark.parametrize("older", [False, True])
async def test_a_fixed_upwork_job_keeps_its_payment_terms(
    live, monkeypatch, older
) -> None:
    seen = _spy_preview(live, monkeypatch)
    lead = await live.service.ingest_job(job_raw(), source="upwork")
    lead.meta["estimated_duration"] = "less_than_1_month"
    live.db.update_lead(lead)
    if older:
        # Una versión anterior dejaba `job_kind`, pero no `job`.
        del lead.meta["job"]
        live.db.update_lead(lead)
    _purge(live)

    assert live.service.needs_payment_terms(lead.id) is True
    await live.service.prepare(lead.id, 1, payment_mode="by_milestone")
    assert seen[0]["payment_mode"] == "by_milestone"
    assert seen[0]["milestones"] == lead.milestones != []
    assert seen[0]["estimated_duration"] == "less_than_1_month"


async def test_the_chosen_sample_survives_the_purge(live, monkeypatch) -> None:
    seen = _spy_preview(live, monkeypatch)
    live.service.portfolio = {"42": "Panel"}
    lead = await live.service.ingest_job(job_raw(), source="upwork")
    await live.service.choose_portfolio(lead.id, "42")
    _purge(live)

    await live.service.prepare(lead.id, 1, payment_mode="by_project")
    assert seen[0]["portfolio_project_id"] == "42"


async def test_an_invited_lead_is_still_not_sent_as_a_proposal(
    live, monkeypatch
) -> None:
    seen = _spy_preview(live, monkeypatch)
    lead = await live.service.ingest_job(job_raw(), source="upwork", invited=True)
    lead.meta["invite_card_pending"] = True
    lead.meta["invitation_waiting"] = True
    live.db.update_lead(lead)
    _purge(live)

    await live.service.prepare(lead.id, 1, payment_mode="by_project")
    assert seen == []
    assert "Responde la invitación" in live.notifier.messages[-1]
    assert live.db.get_lead(lead.id).meta["invite_card_pending"] is True
    assert live.db.get_lead(lead.id).meta["invitation_waiting"] is True


async def test_an_expired_preview_does_not_hold_the_others_after_the_purge(
    live, monkeypatch
) -> None:
    live.settings.prepare_priority = True
    live.settings.auto_send = False
    expires = datetime.now(UTC) + timedelta(hours=2)
    _spy_preview(live, monkeypatch, expires_at=expires.isoformat(), title="Secreto")
    first = await live.service.ingest_job(job_raw(id="1"), source="upwork")
    second = await live.service.ingest_job(job_raw(id="2"), source="upwork")
    if first.status != "preview_ready":
        await live.service.prepare(first.id, 1, payment_mode="by_project")
    _purge(live)
    assert live.db.get_lead(first.id).preview == {"expires_at": expires.isoformat()}

    with pytest.raises(ServiceError, match="pendiente de Upwork"):
        await live.service.prepare(second.id, 1, payment_mode="by_project")
    live.service.clock = lambda: expires + timedelta(minutes=1)
    ready = await live.service.prepare(second.id, 1, payment_mode="by_project")
    assert ready.status == "preview_ready"
    assert (await live.service.confirm(first.id, 1)).status == "carded"


@pytest.mark.parametrize(("stored", "kept"), [(12, 12), ("texto del aviso", None)])
async def test_a_bid_keeps_its_period(live, stored, kept) -> None:
    lead = await live.service.ingest_job(job_raw(), source="freelancer")
    lead.meta["period_days"] = stored
    live.db.update_lead(lead)
    _purge(live)

    lead = live.db.get_lead(lead.id)
    assert lead.meta.get("period_days") == kept
    portal = live.service._portal("freelancer")
    preview = await portal.prepare(lead, "carta")
    assert preview["period_days"] == (kept or DEFAULT_PERIOD_DAYS)


@pytest.mark.parametrize("expires", [None, "mañana", 5])
async def test_a_preview_without_a_date_expires_after_a_day(live, expires) -> None:
    """También la que una versión anterior ya dejó vacía."""
    lead = await live.service.ingest_job(job_raw(), source="upwork")
    lead.preview = {} if expires is None else {"expires_at": expires}
    lead.preview_id = "p-1"
    live.db.set_status(lead, "preview_ready")
    live.db.connection.execute("UPDATE leads SET raw_fetched_at='2020-01-01'")
    live.db.purge_derived(datetime.now(UTC) - timedelta(hours=24))
    assert live.db.get_lead(lead.id).preview == {}

    cutoff = datetime.now(UTC) + timedelta(hours=1)
    live.db.purge_derived(cutoff)
    assert live.db.get_lead(lead.id).preview == {"expires_at": cutoff.isoformat()}
