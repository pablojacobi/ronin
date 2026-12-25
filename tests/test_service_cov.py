from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from ronin.llm import LlmError
from ronin.models import Lead
from ronin.portals.freelancer.client import (
    FreelancerAmbiguousError,
    FreelancerApiError,
    FreelancerAuthError,
    FreelancerError,
)
from ronin.portals.freelancer.portal import Freelancer
from ronin.portals.registry import PortalRegistry
from ronin.portals.upwork.client import (
    LocalRateLimit,
    OrgUidError,
    ProposalRequirementError,
    UpworkAuthError,
    UpworkError,
    UpworkRateLimit,
)
from ronin.portals.upwork.records import job_id_of
from ronin.rubric import DraftContactError
from ronin.service import (
    SearchBusy,
    SearchStats,
    ServiceError,
    _as_utc,
    _find_key,
    _lead_kwargs,
    _preview_is_expired,
    _unseen_jobs,
    json_safe,
)
from tests.conftest import (
    build_env,
    job_raw,
    make_sent,
    save_session,
    score_payload,
    use_upwork,
)


async def _ingest(env, **overrides) -> Lead:
    return await env.service.ingest_job(job_raw(**overrides), source="upwork")


def _proposal_preview(
    preview_id: str = "pv-1",
    *,
    expires_at: str = "2099-01-01T00:00:00Z",
    connects_cost: int = 8,
    **body: object,
) -> dict:
    payload: dict[str, object] = {
        "connects_cost": connects_cost,
        "connects_balance": 90,
        "charged_amount": 500,
        "can_apply": True,
    }
    payload.update(body)
    return {
        "status": "preview",
        "type": "proposal",
        "preview_id": preview_id,
        "expires_at": expires_at,
        "preview": payload,
    }


def _write_freelancer_token(env) -> None:
    path = env.settings.config_dir / "freelancer.env"
    path.write_text("FREELANCER_TOKEN=tok-test\n", encoding="utf-8")
    path.chmod(0o600)


def _write_smtp(env) -> None:
    path = env.settings.smtp_env_path
    path.write_text(
        "SMTP_HOST=smtp.example.com\n"
        "SMTP_PORT=587\n"
        "SMTP_USER=owner@example.com\n"
        "SMTP_PASSWORD=secret\n"
        "SMTP_FROM=owner@example.com\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


class FakeFreelancerClient:
    def __init__(
        self,
        *,
        bidder: int | Exception = 77,
        bid: dict | Exception | None = None,
    ) -> None:
        self.bidder = bidder
        self.bid = bid if bid is not None else {"id": 991, "status": "active"}
        self.calls: list[dict] = []

    async def bidder_id(self) -> int:
        if isinstance(self.bidder, Exception):
            raise self.bidder
        return self.bidder

    async def place_bid(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        if isinstance(self.bid, Exception):
            raise self.bid
        return self.bid


def _use_client(env, client: FakeFreelancerClient) -> None:
    class Fake(Freelancer):
        def _client(self):
            return client

    env.service.portals = PortalRegistry([Fake])


def _freelancer_lead(env, *, status: str = "preview_ready", **overrides) -> Lead:
    defaults = {
        "source": "freelancer",
        "job_id": "40872001",
        "status": status,
        "title": "FastAPI backend",
        "url": "https://www.freelancer.com/projects/python/FastAPI-Backend",
        "score": 80,
        "cover_letter": "Hola, puedo entregar esto con Python y FastAPI.",
        "charged_amount": 500,
        "preview": {
            "freelancer": True,
            "amount": 500,
            "period_days": 7,
            "description": "Hola, puedo entregar esto con Python y FastAPI.",
            "url": "https://www.freelancer.com/projects/python/FastAPI-Backend",
            "dry_run": False,
        },
    }
    defaults.update(overrides)
    lead = Lead(id=None, source=defaults.pop("source"), job_id=defaults.pop("job_id"))
    for key, value in defaults.items():
        setattr(lead, key, value)
    env.db.add_lead(lead)
    return env.db.get_lead(lead.id)


# ----------------------------------------------------------------------
# Helpers y ramas de ingest_job
# ----------------------------------------------------------------------
def test_lead_kwargs_handles_uninspectable_and_signature_variants() -> None:
    lead = Lead(id=5, source="hn", job_id="j1")

    assert _lead_kwargs(object(), lead) == {}

    def only_source(source):
        return source

    def no_source(value):
        return value

    assert _lead_kwargs(only_source, lead) == {"source": "hn"}
    assert _lead_kwargs(no_source, lead) == {}

    def with_kwargs(**kwargs):
        return kwargs

    assert _lead_kwargs(with_kwargs, lead) == {"source": "hn", "lead_id": 5}


def test_as_utc_accepts_naive_and_aware_datetimes() -> None:
    naive = datetime(2026, 1, 2, 3, 4, 5)
    aware = datetime(2026, 1, 2, 5, 4, 5, tzinfo=UTC)
    assert _as_utc(naive) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert _as_utc(aware) == aware


def test_preview_is_expired_edge_shapes() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert _preview_is_expired(None, now) is False
    assert _preview_is_expired({}, now) is False
    assert _preview_is_expired({"expires_at": None}, now) is False
    assert _preview_is_expired({"expires_at": "  "}, now) is False
    assert _preview_is_expired({"expires_at": "not-a-date"}, now) is False
    assert _preview_is_expired({"expires_at": "2025-12-31T23:59:59"}, now) is True
    assert _preview_is_expired({"expires_at": "2026-01-02T00:00:00"}, now) is False


def test_unseen_jobs_counts_missing_new_and_non_new(env) -> None:
    existing = Lead(id=None, source="hn", job_id="seen", status="carded")
    env.db.add_lead(existing)
    fresh = Lead(id=None, source="hn", job_id="fresh", status="new")
    env.db.add_lead(fresh)

    jobs = [{"id": "seen"}, {"id": "fresh"}, {"id": "missing"}, {"title": "no id"}]
    assert _unseen_jobs(env.service.known_lead, "hn", jobs) == 3


def test_json_safe_serialises_unknown_values_and_containers() -> None:
    class Thing:
        def __str__(self) -> str:
            return "thing"

    when = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    assert json_safe({"when": when, "items": (1, "x"), "obj": Thing()}) == {
        "when": "2026-01-02T03:04:00+00:00",
        "items": [1, "x"],
        "obj": "thing",
    }


def test_job_id_from_proposal_and_find_key_variants() -> None:
    assert job_id_of({"jobPosting": {"id": 123}}) == "123"
    assert job_id_of({"job_posting": {"job_id": "abc"}}) == "abc"
    assert job_id_of({"jobPosting": {"title": "no id"}}) is None
    assert job_id_of({"job": "not a dict"}) is None
    assert job_id_of({}) is None

    assert _find_key({"a": {"connects_balance": 12}}, "connects_balance") == 12
    assert _find_key({"a": [{"b": {"connects_balance": 7}}]}, "connects_balance") == 7
    assert _find_key({"a": [1, 2]}, "missing") is None


def test_service_without_profile_file_keeps_empty_profile(tmp_path) -> None:
    from ronin.config import Rubric
    from ronin.crypto import Crypto
    from ronin.db import Database
    from ronin.portals.upwork.client import UpworkClient
    from ronin.service import RoninService

    env = build_env(tmp_path)
    env.settings.profile_path.unlink()
    service = RoninService(
        settings=env.settings,
        db=Database(env.settings.db_path),
        rubric=Rubric.load(env.settings.config_dir / "rubric.yaml"),
        upwork=UpworkClient(
            db=env.db, oauth_path=env.settings.oauth_path, org_uid="ORG", mcp=env.mcp
        ),
        llm=env.llm,
        notifier=env.notifier,
        crypto=Crypto(env.settings.data_key_path),
    )
    assert service.profile == ""


async def test_ingest_rejects_missing_job_id_and_counts_unexpected_score(env) -> None:
    with pytest.raises(ServiceError, match="no tiene id"):
        await env.service.ingest_job({"title": "sin id"}, source="upwork")

    env.llm.score_error = RuntimeError("boom")
    stats = SearchStats(label="x")
    lead = await env.service.ingest_job(job_raw(), source="upwork", stats=stats)

    assert lead.status == "error"
    assert stats.errors == 1
    assert any("Error inesperado al puntuar" in m for m in env.notifier.messages)


async def test_ingest_counts_fixed_rate_and_draft_failures(env) -> None:
    env.llm.score_data["estimated_hours"] = 100
    stats = SearchStats(label="fixed")
    discarded = await env.service.ingest_job(job_raw(), source="upwork", stats=stats)
    assert discarded.status == "discarded"
    assert stats.score_discarded == 1

    env.llm.score_data = score_payload()
    env.llm.draft_error = LlmError("sin borrador")
    stats2 = SearchStats(label="draft")
    failed = await env.service.ingest_job(
        job_raw(id="other"), source="upwork", stats=stats2
    )
    assert failed.status == "error"
    assert stats2.errors == 1


async def test_ingest_counts_stored_and_digest_decisions(env) -> None:
    env.llm.score_data = score_payload(autonomy=0, fit=0)
    stats = SearchStats(label="stored")
    stored = await env.service.ingest_job(
        job_raw(id="stored"), source="upwork", stats=stats
    )
    assert stored.status == "scored"
    assert stats.stored == 1

    env.llm.score_data = score_payload(autonomy=5, fit=5)
    stats2 = SearchStats(label="digest")
    digest = await env.service.ingest_job(
        job_raw(id="digest"), source="upwork", stats=stats2
    )
    assert digest.status == "digest"
    assert stats2.digest == 1


async def test_ingest_auto_prepare_auth_error_notifies_once(env, monkeypatch) -> None:
    use_upwork(env)
    save_session(env)
    env.settings.mode = "live"
    env.settings.auto_send = True

    async def boom(job_id: str, *, paced: bool = False):
        raise UpworkAuthError("cred", code="AUTH")

    monkeypatch.setattr(env.service, "_mandatory_checks", boom)
    lead = await _ingest(env)

    assert lead.status == "carded"
    assert env.db.get_kv("auth_notified") == "1"
    assert any("volver a iniciar sesión" in m for m in env.notifier.messages)


async def test_ingest_auto_prepare_limit_refusal_returns_advanced_lead(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True

    async def refuse(*args, **kwargs):
        target = env.db.find_lead("upwork", "1234567890")
        env.db.set_status(target, "discarded")
        raise LimitRefused("sin cupo")

    from ronin.service import LimitRefused

    monkeypatch.setattr(env.service, "prepare", refuse)
    lead = await _ingest(env)

    assert lead.status == "discarded"
    assert any("No envié" in m for m in env.notifier.messages)


async def test_ingest_auto_prepare_freelancer_service_error_notifies(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    env.service.sources["freelancer"] = {"enabled": True, "bids_enabled": True}

    async def fail(*args, **kwargs):
        raise ServiceError("sin token")

    monkeypatch.setattr(env.service, "prepare", fail)
    lead = await env.service.ingest_job(
        job_raw(id="fl-1"), source="freelancer", apply_filters=False
    )

    assert lead.status == "carded"
    assert any("No envié" in m for m in env.notifier.messages)


async def test_ingest_auto_prepare_skips_card_for_advanced_lead(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True

    async def fail(*args, **kwargs):
        target = env.db.find_lead("upwork", "1234567890")
        env.db.set_status(target, "discarded")
        raise UpworkError("upwork caído")

    monkeypatch.setattr(env.service, "prepare", fail)
    lead = await _ingest(env)
    assert lead.status == "discarded"
    assert not any("Puntaje" in m for m in env.notifier.messages)


async def test_mark_error_when_already_error_updates_lead(env) -> None:
    lead = await _ingest(env)
    lead.status = "error"
    env.db.update_lead(lead)
    env.service._mark_error(lead, "nuevo error")
    assert env.db.get_lead(lead.id).last_error == "nuevo error"


def test_store_rejected_draft_ignores_unsaved_lead(env) -> None:
    env.service._store_rejected_draft(
        Lead(id=None, source="upwork", job_id="x"), 1, {"a": 1}, kind="contact"
    )
    assert env.db.list_rejected_drafts() == []


async def test_draft_without_profile_fails_with_profile_message(env) -> None:

    env.settings.profile_path.unlink()
    env.service.profile = ""
    lead = await _ingest(env)
    assert lead.status == "error"
    assert "falta el perfil" in (lead.last_error or "")


async def test_draft_llm_error_logs_audit_and_fails(env) -> None:
    env.llm.draft_error = LlmError("modelo caído")
    lead = await _ingest(env)
    assert lead.status == "error"
    assert "modelo caído" in (lead.last_error or "")
    rows = [row for row in env.db.audit_rows() if row["action"] == "draft"]
    assert rows[-1]["outcome"] == "error"


async def test_email_draft_llm_error_logs_audit_and_fails(env, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise LlmError("sin correo")

    monkeypatch.setattr(env.llm, "draft_email", boom)
    lead = await env.service.ingest_job(
        job_raw(id="hn-err", description="Write to jobs@acme.test"),
        source="hn",
        apply_filters=False,
    )
    assert lead.status == "error"
    rows = [row for row in env.db.audit_rows() if row["action"] == "draft_email"]
    assert rows[-1]["outcome"] == "error"


async def test_draft_second_attempt_errors_after_contact_rejection(
    env, monkeypatch
) -> None:
    calls = {"n": 0}
    original = env.llm.draft

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DraftContactError("teléfono", kind="phone", fragment="+1")
        return original(*args, **kwargs)

    monkeypatch.setattr(env.llm, "draft", flaky)
    env.llm.draft_error = LlmError("segunda falla")
    lead = await _ingest(env)
    assert lead.status == "error"
    assert "segunda falla" in (lead.last_error or "")

    calls["n"] = 0
    env.llm.draft_error = None

    def flaky_unexpected(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DraftContactError("teléfono", kind="phone", fragment="+1")
        raise RuntimeError("inesperado")

    monkeypatch.setattr(env.llm, "draft", flaky_unexpected)
    other = await _ingest(env, id="other-2")
    assert other.status == "error"
    assert "Error inesperado al redactar" in (other.last_error or "")


async def test_notify_for_lead_skips_record_without_lead_id(env) -> None:
    lead = Lead(id=None, source="upwork", job_id="no-id")
    await env.service._notify_for_lead(lead, "texto")
    assert env.notifier.messages[-1] == "texto"
    assert env.db.latest_message_lead() is None or env.service.latest_lead() is None


def test_render_card_branches(env) -> None:
    minimal = Lead(id=1, source="upwork", job_id="j", title="Sin extras", score=None)
    text = env.service.render_card(minimal)
    assert "Monto propuesto" not in text
    assert "Riesgos" not in text
    assert "Borrador:" not in text
    assert "Milestones" not in text

    detailed = Lead(
        id=2,
        source="freelancer",
        job_id="j2",
        title="Con extras",
        score=80,
        charged_amount=120,
        connects_cost=4,
        url="https://www.freelancer.com/projects/x",
        cover_letter="Carta",
        milestones=[
            {
                "description": "Entrega",
                "amount": 120,
                "due_date": "2026-12-31",
            }
        ],
    )
    detailed.meta = {
        "job": {
            "job_type": "hourly",
            "hourly_min": None,
            "hourly_max": None,
        },
        "amount_reason": "",
        "period_days": None,
        "bid_count": None,
        "bonus": {"recurring": {"points": 5}},
        "risks": "riesgo leve",
    }
    card = env.service.render_card(detailed)
    assert "Monto propuesto: 120 USD/h" in card
    assert "Tarifa:" not in card
    assert "Plazo sugerido" not in card
    assert "Bids recibidos" not in card
    assert "(2026-12-31)" in card
    assert "- bonus recurring: +5" in card
    assert "Riesgos: riesgo leve" in card
    assert "Proyecto: https://www.freelancer.com/projects/x" in card
    assert "Borrador:\nCarta" in card


# ----------------------------------------------------------------------
# Búsquedas y fuentes
# ----------------------------------------------------------------------
async def test_run_searches_without_any_specs_clears_summary(env) -> None:
    env.service.searches = []
    env.service.sources = {}
    await env.service.run_searches()
    assert env.service.last_search_summary is None
    assert env.service.search_worth_telling is False


async def test_run_searches_guard_rejects_overlap_and_releases(env) -> None:
    env.service.searches = [{"name": "x", "query": "x"}]
    env.service.sources = {}
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(params, *, paced=False, expect_cursor=False):
        started.set()
        await release.wait()
        return [], None

    env.upwork.search_jobs_page = slow
    task = asyncio.create_task(env.service.run_searches())
    await asyncio.wait_for(started.wait(), timeout=30)

    assert env.service.search_in_progress is True
    with pytest.raises(SearchBusy):
        await asyncio.wait_for(env.service.run_searches(), timeout=30)
    assert (
        await asyncio.wait_for(env.service.run_searches_if_idle(), timeout=30) is None
    )

    release.set()
    await asyncio.wait_for(task, timeout=30)
    assert env.service.search_in_progress is False


async def test_search_and_source_paths_reject_overlap_with_full_run(
    env, monkeypatch
) -> None:
    env.service.searches = [{"name": "x", "query": "x"}]
    env.service.sources = {"hn": {"enabled": True, "contract_only": False}}
    started = asyncio.Event()
    release = asyncio.Event()

    async def no_fetch(http, config):
        return []

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", no_fetch)

    async def slow(params, *, paced=False, expect_cursor=False):
        started.set()
        await release.wait()
        return [], None

    env.upwork.search_jobs_page = slow
    task = asyncio.create_task(env.service.run_searches())
    await asyncio.wait_for(started.wait(), timeout=30)

    with pytest.raises(SearchBusy):
        await asyncio.wait_for(env.service.search_query("python"), timeout=30)
    with pytest.raises(SearchBusy):
        await asyncio.wait_for(env.service.run_source_now("hn"), timeout=30)

    release.set()
    await asyncio.wait_for(task, timeout=30)
    assert env.service.search_in_progress is False


async def test_full_run_rejected_while_search_query_holds_guard(env) -> None:
    env.service.searches = [{"name": "x", "query": "x"}]
    env.service.sources = {}
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(params, *, paced=False):
        started.set()
        await release.wait()
        return []

    env.upwork.search_jobs = slow
    task = asyncio.create_task(env.service.search_query("python"))
    await asyncio.wait_for(started.wait(), timeout=30)

    assert env.service.search_in_progress is True
    with pytest.raises(SearchBusy):
        await asyncio.wait_for(env.service.run_searches(), timeout=30)
    assert (
        await asyncio.wait_for(env.service.run_searches_if_idle(), timeout=30) is None
    )

    release.set()
    await asyncio.wait_for(task, timeout=30)
    assert env.service.search_in_progress is False


async def test_full_run_rejected_while_source_run_holds_guard(env, monkeypatch) -> None:
    env.service.searches = [{"name": "x", "query": "x"}]
    env.service.sources = {"hn": {"enabled": True, "contract_only": False}}
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(http, config):
        started.set()
        await release.wait()
        return []

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", slow)
    task = asyncio.create_task(env.service.run_source_now("hn"))
    await asyncio.wait_for(started.wait(), timeout=30)

    assert env.service.search_in_progress is True
    with pytest.raises(SearchBusy):
        await asyncio.wait_for(env.service.run_searches(), timeout=30)
    with pytest.raises(SearchBusy):
        await asyncio.wait_for(env.service.search_query("python"), timeout=30)

    release.set()
    await asyncio.wait_for(task, timeout=30)
    assert env.service.search_in_progress is False


async def test_search_query_and_source_guards_release_after_error(
    env, monkeypatch
) -> None:
    use_upwork(env)

    async def boom(params, *, paced=False):
        raise UpworkAuthError("expired")

    env.upwork.search_jobs = boom
    with pytest.raises(UpworkAuthError):
        await env.service.search_query("python")
    assert env.service.search_in_progress is False

    async def boom_fetch(http, config):
        raise RuntimeError("source down")

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", boom_fetch)
    env.service.sources["hn"] = {"enabled": True}
    await env.service.run_source_now("hn")
    assert env.service.search_in_progress is False


async def test_run_searches_guard_releases_after_error(env) -> None:
    env.service.searches = [{"name": "x", "query": "x"}]
    env.service.sources = {}

    async def boom(params, *, paced=False, expect_cursor=False):
        raise UpworkAuthError("expired")

    env.upwork.search_jobs_page = boom
    with pytest.raises(UpworkAuthError):
        await env.service.run_searches()

    assert env.service.search_in_progress is False
    env.service.searches = []
    assert await env.service.run_searches() == []


async def test_run_source_now_unknown_and_freelancer(env, monkeypatch) -> None:
    with pytest.raises(ServiceError, match="no está configurada"):
        await env.service.run_source_now("mystery")

    env.service.sources["mystery"] = {"enabled": True}
    assert await env.service.run_source_now("mystery") == []
    assert "con error" in (env.service.last_search_summary or "")

    calls: list[tuple[dict, str | None]] = []

    async def fake_fetch(http, config, token=None):
        calls.append((config, token))
        return []

    monkeypatch.setattr("ronin.portals.freelancer.portal.fetch_freelancer", fake_fetch)
    env.service.sources["freelancer"] = {"enabled": True}
    _write_freelancer_token(env)
    assert await env.service.run_source_now("freelancer") == []
    assert calls == [({"enabled": True}, "tok-test")]


async def test_run_source_dispatches_workingnomads_and_applies_age(
    env, monkeypatch
) -> None:
    calls: list[dict] = []
    fresh = datetime.now(UTC).isoformat()
    old = "2026-01-02T12:00:00+00:00"

    async def fake_fetch(http, config):
        calls.append(config)
        return [
            {
                "id": "new",
                "title": "Contract role",
                "url": "https://www.workingnomads.com/job/go/new/",
                "description": "Remote contract work",
                "created_at": fresh,
            },
            {
                "id": "old",
                "title": "Old contract role",
                "url": "https://www.workingnomads.com/job/go/old/",
                "description": "Remote contract work",
                "created_at": old,
            },
        ]

    monkeypatch.setattr("ronin.portals.workingnomads.fetch_workingnomads", fake_fetch)
    config = {
        "enabled": True,
        "categories": ["development"],
        "contract_only": True,
        "max_age_hours": 168,
        "max_new_per_run": 15,
    }
    env.service.sources["workingnomads"] = config

    leads = await env.service.run_source_now("workingnomads")

    assert calls == [config]
    assert [lead.job_id for lead in leads if lead.status != "discarded"] == ["new"]
    assert env.service.last_search_summary is not None


async def test_run_source_counts_ingest_errors(env, monkeypatch) -> None:
    async def fake_fetch(http, config):
        return [
            {
                "id": "h1",
                "title": "Job",
                "url": "https://example.com/1",
                "description": "Remoto contract",
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]

    async def broken(*args, **kwargs):
        raise RuntimeError("ingest boom")

    monkeypatch.setattr("ronin.portals.hn.fetch_hn", fake_fetch)
    monkeypatch.setattr(env.service, "ingest_job", broken)
    env.service.sources["hn"] = {"enabled": True, "contract_only": False}
    leads = await env.service.run_source_now("hn")
    assert leads == []
    summary = env.service.last_search_summary or ""
    assert "1 con error" in summary


async def test_ingest_rows_handles_missing_id_closed_and_generic_error(
    env, monkeypatch
) -> None:
    stats = SearchStats(label="q")

    async def closed(job_id: str, *, paced: bool = False):
        raise UpworkError("job is private or invite-only", code="PERMISSION")

    monkeypatch.setattr(env.upwork, "get_job", closed)
    leads = await env.service._ingest_rows(
        [
            {"title": "sin id"},
            {"id": "closed-1", "title": "Cerrado", "url": "https://x"},
        ],
        portal=env.service._portal("upwork"),
        payment_verified=False,
        stats=stats,
    )
    assert stats.found == 2
    assert stats.seen == 2
    assert len(leads) == 1
    assert leads[0].status == "discarded"
    assert leads[0].discard_reason == "cerrado o privado por el cliente"

    async def transient(job_id: str, *, paced: bool = False):
        raise UpworkError("temporal")

    monkeypatch.setattr(env.upwork, "get_job", transient)
    row = job_raw(id="fallback-row")
    leads2 = await env.service._ingest_rows(
        [row], portal=env.service._portal("upwork"), payment_verified=False, stats=stats
    )
    assert leads2 and leads2[0].job_id == "fallback-row"


async def test_ingest_link_closed_and_other_errors(env, monkeypatch) -> None:
    async def closed(url: str, *, paced: bool = False):
        raise UpworkError("private or invite-only", code="PERMISSION")

    monkeypatch.setattr(env.upwork, "get_job", closed)
    with pytest.raises(ServiceError, match="cerrado o privado"):
        await env.service.ingest_link("https://www.upwork.com/jobs/~1")

    async def other(url: str, *, paced: bool = False):
        raise UpworkError("otro")

    monkeypatch.setattr(env.upwork, "get_job", other)
    with pytest.raises(UpworkError, match="otro"):
        await env.service.ingest_link("https://www.upwork.com/jobs/~1")


async def test_ingest_pasted_rejects_blank_text(env) -> None:
    with pytest.raises(ServiceError, match="texto vacío"):
        await env.service.ingest_pasted("   \n ")


# ----------------------------------------------------------------------
# Preparar y confirmar
# ----------------------------------------------------------------------
async def test_needs_payment_terms_and_ask_payment_branches(env) -> None:
    assert env.service.needs_payment_terms(999) is False
    pasted = Lead(id=None, source="pasted", job_id="p", status="carded")
    env.db.add_lead(pasted)
    assert env.service.needs_payment_terms(pasted.id) is False

    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.ask_payment(999)

    bare = Lead(
        id=None,
        source="upwork",
        job_id="fixed-bare",
        status="preview_ready",
        title="Fijo",
    )
    env.db.add_lead(bare)
    same = await env.service.ask_payment(bare.id)
    assert same.status == "preview_ready"
    assert env.notifier.messages[-1] == (
        "Ya está preparado; usa los botones del último mensaje."
    )

    carded = Lead(
        id=None,
        source="upwork",
        job_id="fixed-carded",
        status="carded",
        title="Fijo",
        meta={"job": {"job_type": "fixed"}},
    )
    env.db.add_lead(carded)
    asked = await env.service.ask_payment(carded.id)
    assert asked.status == "carded"
    message = env.notifier.messages[-1]
    assert "Monto:" not in message
    assert "Propuesta por milestones" not in message
    assert env.notifier.buttons[-1][0][0][1] == f"terms:{carded.id}:by_milestone"


async def test_prepare_missing_lead_and_pending_preview(env) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.prepare(999, 42)

    env.settings.mode = "live"
    env.settings.prepare_priority = True
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview()
    first = await _ingest(env, id="first")
    second = await _ingest(env, id="second")
    await env.service.prepare(first.id, 42)
    with pytest.raises(ServiceError, match="vista previa pendiente"):
        await env.service.prepare(second.id, 42)


async def test_manual_priority_prepare_without_pending(env) -> None:
    env.settings.mode = "live"
    env.settings.prepare_priority = True
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview()
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == "preview_ready"


async def test_prepare_mandatory_check_errors(env, monkeypatch) -> None:
    lead = await _ingest(env)

    async def auth(*args, **kwargs):
        raise UpworkAuthError("credenciales", code="AUTH")

    monkeypatch.setattr(env.upwork, "invitations_page", auth)
    dry = await env.service.prepare(lead.id, 42)
    assert dry.status == "preview_ready"
    assert any("sigo en DRY RUN" in m for m in env.notifier.messages)

    env.settings.mode = "live"
    auth_lead = await _ingest(env, id="auth-live")
    with pytest.raises(UpworkAuthError):
        await env.service.prepare(auth_lead.id, 42)

    async def rate(*args, **kwargs):
        raise UpworkRateLimit("límite", retry_after=10)

    monkeypatch.setattr(env.upwork, "invitations_page", rate)
    rate_lead = await _ingest(env, id="rate-lead")
    with pytest.raises(UpworkRateLimit):
        await env.service.prepare(rate_lead.id, 42)

    env.settings.mode = "live"
    closed_lead = await _ingest(env, id="closed-lead")

    async def closed(*args, **kwargs):
        raise UpworkError("private or invite-only", code="PERMISSION")

    monkeypatch.setattr(env.upwork, "invitations_page", closed)
    discarded = await env.service.prepare(closed_lead.id, 42)
    assert discarded.status == "discarded"

    env.settings.mode = "live"
    failed_lead = await _ingest(env, id="failed-lead")

    async def generic(*args, **kwargs):
        raise UpworkError("caído")

    monkeypatch.setattr(env.upwork, "invitations_page", generic)
    failed = await env.service.prepare(failed_lead.id, 42)
    assert failed.status == "carded"
    assert "Upwork falló" in env.notifier.messages[-1]
    assert env.notifier.buttons[-1] == [[("Reintentar", f"prepare:{failed.id}")]]

    env.settings.mode = "dry_run"
    dry_failed = await _ingest(env, id="dry-failed")
    dry_result = await env.service.prepare(dry_failed.id, 42)
    assert dry_result.status == "preview_ready"
    assert any("No pude verificar Upwork: caído" in m for m in env.notifier.messages)

    env.settings.mode = "dry_run"
    limited = await _ingest(env, id="local-limited")

    async def local(*args, **kwargs):
        raise LocalRateLimit(30, "read")

    monkeypatch.setattr(env.upwork, "invitations_page", local)
    local_result = await env.service.prepare(limited.id, 42)
    assert local_result.status == "carded"
    assert any("límite local, reintenta en 30 s" in m for m in env.notifier.messages)


async def test_prepare_rejects_invalid_payment_mode_and_milestones(env) -> None:
    lead = await _ingest(env)
    with pytest.raises(ServiceError, match="modo de pago inválido"):
        await env.service.prepare(lead.id, 42, payment_mode="other")
    with pytest.raises(ServiceError):
        await env.service.prepare(
            lead.id,
            42,
            payment_mode="by_milestone",
            milestones=[{"description": "x", "amount": -1}],
        )


async def test_prepare_preview_creation_errors(env, monkeypatch) -> None:
    env.settings.mode = "live"
    lead = await _ingest(env)

    async def auth(**kwargs):
        raise UpworkAuthError("credenciales", code="AUTH")

    monkeypatch.setattr(env.upwork, "create_proposal_preview", auth)
    with pytest.raises(UpworkAuthError):
        await env.service.prepare(lead.id, 42)

    async def rate(**kwargs):
        raise UpworkRateLimit("límite", retry_after=3)

    monkeypatch.setattr(env.upwork, "create_proposal_preview", rate)
    with pytest.raises(UpworkRateLimit):
        await env.service.prepare(lead.id, 42)


async def test_prepare_automatic_expired_preview_stays_carded(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview(
        expires_at="2000-01-01T00:00:00Z"
    )
    lead = await _ingest(env)
    result = await env.service.prepare(lead.id, None, automatic=True)
    assert result.status == "carded"
    assert not result.preview_id
    assert env.mcp.count("confirm_preview") == 0


async def test_prepare_without_preview_id_messages(env) -> None:
    env.settings.mode = "live"
    lead = await _ingest(env)
    lead.status = "digest"
    env.db.update_lead(lead)
    env.mcp.responses[("manage_proposals", "create")] = {
        "status": "paused",
        "preview": {},
    }
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "carded"
    assert env.notifier.messages[-1] == (
        "Upwork no preparó la propuesta (estado: paused)."
    )

    env.mcp.responses[("manage_proposals", "create")] = {"preview": {}}
    lead2 = await _ingest(env, id="no-status")
    result2 = await env.service.prepare(lead2.id, 42)
    assert result2.status == "carded"
    assert "no devolvió preview_id" in env.notifier.messages[-1]


async def test_prepare_ignores_non_numeric_connects_cost(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview(
        connects_cost="muchos"  # type: ignore[arg-type]
    )
    lead = await _ingest(env, connects_cost=7)
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "preview_ready"
    assert result.connects_cost == 7


async def test_prepare_probe_local_rate_limit_is_not_closed(env, monkeypatch) -> None:
    env.settings.mode = "live"

    async def generic(**kwargs):
        raise UpworkError("glitch temporal")

    async def local(job_id: str, *, paced: bool = False):
        raise LocalRateLimit(30, "read")

    monkeypatch.setattr(env.upwork, "create_proposal_preview", generic)
    monkeypatch.setattr(env.upwork, "get_job", local)
    lead = await _ingest(env)
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "carded"
    assert "Upwork falló" in env.notifier.messages[-1]

    async def closed(job_id: str, *, paced: bool = False):
        raise UpworkError("private or invite-only", code="PERMISSION")

    monkeypatch.setattr(env.upwork, "get_job", closed)
    discarded = await env.service.prepare(lead.id, 42)
    assert discarded.status == "discarded"


async def test_confirm_missing_and_send_unknown_statuses(env) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.confirm(999, 42)

    unknown = Lead(
        id=None,
        source="upwork",
        job_id="unknown",
        status="send_unknown",
        title="Dudoso",
    )
    env.db.add_lead(unknown)
    result = await env.service.confirm(unknown.id, 42)
    assert result.status == "send_unknown"
    assert env.notifier.messages[-1] == (
        "No sé si ese envío salió. No reintento. Míralo en Upwork y dímelo: "
        f"`/resultado {unknown.id} enviado` o `/resultado {unknown.id} no_enviado`."
    )


async def test_confirm_claim_failure_with_invalidated_preview_raises(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview()
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)

    def stale_claim(*args, **kwargs) -> bool:
        env.db.set_status(env.db.get_lead(lead.id), "carded")
        return False

    monkeypatch.setattr(env.db, "claim_for_sending", stale_claim)
    with pytest.raises(ServiceError, match="vista previa más reciente"):
        await env.service.confirm(lead.id, 42)
    assert env.mcp.count("confirm_preview") == 0


async def test_confirm_local_and_upwork_rate_limits(env, monkeypatch) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview()

    async def local(**kwargs):
        raise LocalRateLimit(45, "proposals")

    monkeypatch.setattr(env.upwork, "confirm_proposal", local)
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    failed = await env.service.confirm(lead.id, 42)
    assert failed.status == "failed"
    assert any("reintenta en 45 s" in m for m in env.notifier.messages)

    async def rate(**kwargs):
        raise UpworkRateLimit("límite", retry_after=2)

    monkeypatch.setattr(env.upwork, "confirm_proposal", rate)
    lead2 = await _ingest(env, id="rate-2")
    await env.service.prepare(lead2.id, 42)
    unknown = await env.service.confirm(lead2.id, 42)
    assert unknown.status == "send_unknown"
    assert env.notifier.messages[-1] == (
        "No sé si Upwork alcanzó a enviar la propuesta. No reintento. "
        "Míralo en Upwork y dímelo: "
        f"`/resultado {unknown.id} enviado` o `/resultado {unknown.id} no_enviado`."
    )


async def test_confirm_pre_execution_rejection_code_is_failed(env, monkeypatch) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview()
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)

    async def rejected(**kwargs):
        raise UpworkError("rechazado", code="NOPE")

    monkeypatch.setattr(env.upwork, "confirm_proposal", rejected)
    monkeypatch.setattr(
        "ronin.service.confirm.PRE_EXECUTION_REJECTION_CODES", frozenset({"NOPE"})
    )
    result = await env.service.confirm(lead.id, 42)
    assert result.status == "failed"
    assert "Upwork rechazó el envío" in env.notifier.messages[-1]


async def test_confirm_notice_automatic_prefix(env) -> None:
    lead = Lead(id=1, source="upwork", job_id="j", title="Titulo", score=88)
    await env.service._confirm_notice(lead, "DRY RUN: no enviado", automatic=True)
    assert env.notifier.messages[-1] == ("*Titulo* · 88/100\nDRY RUN: no enviado")


def test_auto_sent_text_branches(env) -> None:
    bare = Lead(
        id=1,
        source="freelancer",
        job_id="j",
        title="Sin monto ni carta",
        score=80,
    )
    bare.meta = {"job": {"job_type": "hourly"}}
    text = env.service._auto_sent_text(bare)
    assert "Monto:" not in text
    assert "Plazo:" not in text
    assert "Connects:" not in text
    assert "Propuesta enviada a Freelancer." in text
    assert "Términos de Upwork" not in text

    with_letter = Lead(
        id=2,
        source="upwork",
        job_id="j2",
        title="Con carta",
        score=90,
        charged_amount=300,
        connects_cost=6,
        cover_letter="Carta final",
        preview={"ask_user": "terms"},
    )
    with_letter.meta = {"job": {"job_type": "fixed"}}
    text2 = env.service._auto_sent_text(with_letter)
    assert "Monto: 300 USD" in text2
    assert "Connects: 6" in text2
    assert "Propuesta enviada a Upwork." in text2
    assert "Términos de Upwork aceptados" in text2
    assert text2.endswith("Carta final")


def test_auto_email_sent_text_without_cover(env) -> None:
    lead = Lead(
        id=1,
        source="hn",
        job_id="j",
        title="Sin carta",
        score=70,
        contact_email="a@b.test",
        cover_letter=None,
    )
    text = env.service._auto_email_sent_text(lead)
    assert text == "Enviada sola · 70/100\nSin carta\nCorreo enviado a a@b.test."


def test_auto_sent_texts_follow_ui_language(env) -> None:
    env.settings.ui_language = "en"
    lead = Lead(
        id=1,
        source="freelancer",
        job_id="j",
        title="Backend",
        score=90,
        charged_amount=300,
        connects_cost=6,
        cover_letter="Letter",
    )
    lead.meta = {"job": {"job_type": "fixed"}, "period_days": 7}
    text = env.service._auto_sent_text(lead)
    assert text.startswith("Sent automatically · 90/100")
    assert "Amount: 300 USD" in text
    assert "Period: 7 days" in text
    assert "Proposal sent to Freelancer." in text
    assert "Enviada sola" not in text

    email = Lead(
        id=2,
        source="hn",
        job_id="e",
        title="Email",
        score=70,
        contact_email="a@b.test",
        cover_letter=None,
    )
    assert env.service._auto_email_sent_text(email) == (
        "Sent automatically · 70/100\nEmail\nEmail sent to a@b.test."
    )


def test_preview_and_followup_labels_follow_ui_language(env) -> None:
    env.settings.ui_language = "en"
    freelancer = Lead(id=1, source="freelancer", job_id="f", title="Bid")
    freelancer.preview = {
        "freelancer": True,
        "amount": 500,
        "period_days": 7,
        "dry_run": True,
    }
    text = env.service.render_preview(freelancer)
    assert text.splitlines()[0] == "Bid for Freelancer: Bid"
    assert "DRY RUN: not sent" in text
    assert "Amount: 500 USD" in text
    assert "Period: 7 days" in text
    assert "Initial milestone: 100%" in text
    assert "Monto:" not in text and "Plazo:" not in text

    email = Lead(id=2, source="hn", job_id="e", title="Email")
    email.preview = {
        "email": True,
        "to": "a@b.test",
        "subject": "Subject",
        "dry_run": True,
    }
    text = env.service.render_preview(email)
    assert text.splitlines()[0] == "Email draft: Email"
    assert "To: a@b.test" in text
    assert "Subject: Subject" in text
    assert "Para:" not in text and "Asunto:" not in text

    followup = Lead(id=3, source="hn", job_id="fu", title="Follow")
    followup.contact_email = "a@b.test"
    followup.meta["follow_up"] = {"subject": "Subj", "body": "Body"}
    text = env.service.render_followup(followup)
    assert text.startswith("*Email follow-up: Follow*")
    assert "DRY RUN: not sent" in text
    assert "To: a@b.test" in text
    assert "Subject: Subj" in text


async def test_prepare_upwork_verification_error_follows_ui_language(
    env, monkeypatch
) -> None:
    env.settings.ui_language = "en"
    lead = await _ingest(env)

    async def down(*args, **kwargs):
        raise UpworkError("down")

    monkeypatch.setattr(env.upwork, "invitations_page", down)
    await env.service.prepare(lead.id, 42)
    assert any("Could not verify Upwork: down" in m for m in env.notifier.messages)


async def test_prepare_requirement_discard_follows_ui_language(
    env, monkeypatch
) -> None:
    env.settings.ui_language = "en"
    env.settings.mode = "live"

    async def requirement(**kwargs):
        raise ProposalRequirementError("needs an interview")

    monkeypatch.setattr(env.upwork, "create_proposal_preview", requirement)
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    assert any(
        "Not applying: needs an interview. Lead discarded." in m
        for m in env.notifier.messages
    )


async def test_email_manual_without_recipient_and_url(env) -> None:
    lead = Lead(
        id=None,
        source="hn",
        job_id="manual-no-url",
        status="preview_ready",
        title="Sin correo",
        cover_letter="Carta",
        url=None,
    )
    lead.preview = {"manual": True}
    env.db.add_lead(lead)
    result = await env.service.confirm(lead.id, 1)
    assert result.status == "preview_ready"
    assert env.notifier.messages[-1].startswith(
        "Copia y pega este texto donde corresponda:"
    )
    assert "(" not in env.notifier.messages[-1].splitlines()[0]


async def test_email_auto_without_smtp_sets_carded(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    lead = await env.service.ingest_job(
        job_raw(id="auto-no-smtp", description="Write jobs@acme.test"),
        source="hn",
        apply_filters=False,
    )
    assert lead.status == "carded"
    assert any("No hay correo configurado" in m for m in env.notifier.messages)
    assert env.db.get_lead(lead.id).status == "carded"


async def test_email_auto_duplicate_recipient_sets_carded(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    _write_smtp(env)
    from tests.test_email import FakeSmtp

    FakeSmtp.instances.clear()
    env.service.smtp_factory = FakeSmtp
    first = await env.service.ingest_job(
        job_raw(id="dup-1", description="Write jobs@acme.test"),
        source="hn",
        apply_filters=False,
    )
    assert first.status == "sent"
    second = await env.service.ingest_job(
        job_raw(id="dup-2", description="Write jobs@acme.test"),
        source="hn",
        apply_filters=False,
    )
    assert second.status == "carded"
    assert any("últimos 30 días" in m for m in env.notifier.messages)
    assert len(FakeSmtp.instances) == 1


async def test_email_confirm_claim_failure_returns_current(env, monkeypatch) -> None:
    env.settings.mode = "live"
    _write_smtp(env)
    lead = Lead(
        id=None,
        source="hn",
        job_id="claim-fail",
        status="preview_ready",
        title="Acme",
        contact_email="jobs@acme.test",
        cover_letter="Carta",
    )
    lead.preview = {"email": True}
    env.db.add_lead(lead)
    monkeypatch.setattr(env.db, "claim_for_sending", lambda *a, **k: False)
    result = await env.service.confirm(lead.id, 1)
    assert result.status == "preview_ready"
    assert env.notifier.messages[-1] == "Ese lead no está listo para confirmar."

    def lost(lead_id, key, now):
        current = env.db.get_lead(lead_id)
        current.status = "send_unknown"
        env.db.update_lead(current)
        return False

    monkeypatch.setattr(env.db, "claim_for_sending", lost)
    result = await env.service.confirm(lead.id, 1)
    assert result.status == "send_unknown"
    assert env.notifier.messages[-1] == (
        "No sé si ese envío salió. No reintento. Mira la carpeta de enviados y "
        f"dímelo: `/resultado {lead.id} enviado` o `/resultado {lead.id} no_enviado`."
    )


# ----------------------------------------------------------------------
# Freelancer
# ----------------------------------------------------------------------
def _enable_freelancer(env) -> None:
    env.service.sources["freelancer"] = {
        "enabled": True,
        "bids_enabled": True,
        "bids_per_day": 2,
        "bids_per_month": 6,
    }
    _write_freelancer_token(env)


async def test_freelancer_prepare_dry_run_enabled_has_no_token_check(env) -> None:
    env.service.sources["freelancer"] = {"enabled": True, "bids_enabled": True}
    lead = _freelancer_lead(env, status="carded", preview={})
    result = await env.service.prepare(lead.id, 1)
    assert result.status == "preview_ready"
    assert result.preview["dry_run"] is True
    assert "DRY RUN" in env.notifier.messages[-1]

    bare = Lead(
        id=None,
        source="freelancer",
        job_id="fl-bare",
        title="Bare",
    )
    bare.preview = {
        "freelancer": True,
        "amount": 100,
        "period_days": 3,
        "url": None,
        "dry_run": True,
        "description": None,
    }
    text = env.service.render_preview(bare)
    assert "Monto: 100 USD" in text
    assert "DRY RUN: no enviado" in text
    assert "http" not in text


def test_other_preview_titles_and_auto_sent_text_have_no_asterisks(env) -> None:
    freelancer = Lead(id=1, source="freelancer", job_id="f", title="Bid")
    freelancer.preview = {
        "freelancer": True,
        "amount": 500,
        "period_days": 7,
        "description": "Hola",
    }
    email = Lead(id=2, source="hn", job_id="e", title="Email")
    email.preview = {"email": True, "to": "a@b.test", "subject": "Asunto"}
    manual = Lead(id=3, source="hn", job_id="m", title="Manual")
    manual.preview = {"manual": True}
    pasted = Lead(id=4, source="pasted", job_id="p", title="Pegado")
    pasted.preview = {"pasted": True}

    for lead in (freelancer, email, manual, pasted):
        assert "*" not in env.service.render_preview(lead), lead.title

    auto = Lead(
        id=5,
        source="upwork",
        job_id="a",
        title="Auto",
        score=90,
        charged_amount=50,
    )
    auto.meta["job"] = {"job_type": "hourly"}
    assert "*" not in env.service._auto_sent_text(auto)


async def test_freelancer_render_preview_manual_url_and_preview_branches(env) -> None:
    manual = Lead(id=1, source="hn", job_id="j", title="Manual", cover_letter="")
    manual.preview = {"manual": True, "url": None}
    assert "http" not in env.service.render_preview(manual)

    lead = Lead(
        id=2,
        source="upwork",
        job_id="j2",
        title="Preview",
        charged_amount=400,
        payment_mode="by_milestone",
        screening_answers=[{"question": "¿Horario?", "answer": "Flexible"}],
        milestones=[
            {
                "description": "Entrega",
                "amount": 400,
                "due_date": "2026-12-31",
            }
        ],
        cover_letter=None,
    )
    lead.preview = {
        "connects_cost": 5,
        "connects_balance": 20,
        "charged_amount": 400,
    }
    text = env.service.render_preview(lead)
    assert text.splitlines()[0] == "Preview de propuesta: Preview"
    assert "*" not in text
    assert "Monto propuesto: 400 USD" in text
    assert "Forma de pago: Por milestones" in text
    assert "Entrega: 400 (2026-12-31)" in text
    assert "- ¿Horario?: Flexible" in text
    assert "Sin boost, sin adjuntos." in text


async def test_freelancer_confirm_disabled_and_dry_run_and_missing_token(env) -> None:
    lead = _freelancer_lead(env)
    result = await env.service.confirm(lead.id, 1)
    assert result.status == "preview_ready"
    assert "apagados" in env.notifier.messages[-1].lower()

    env.service.sources["freelancer"] = {"enabled": True, "bids_enabled": True}
    dry = await env.service.confirm(lead.id, 1)
    assert dry.status == "preview_ready"
    assert env.notifier.messages[-1] == "DRY RUN: no enviado"

    env.settings.mode = "live"
    with pytest.raises(ServiceError, match="FREELANCER_TOKEN"):
        await env.service.confirm(lead.id, 1)


async def test_freelancer_confirm_caps_paused_and_invalid_bidder_cache(env) -> None:
    env.settings.mode = "live"
    _enable_freelancer(env)
    env.db.set_kv("paused", "1")
    lead = _freelancer_lead(env)
    with pytest.raises(Exception) as exc_info:
        await env.service.confirm(lead.id, 1)
    assert "pausa" in str(exc_info.value)

    env.db.set_kv("paused", "0")
    client = FakeFreelancerClient(bidder=42)
    _use_client(env, client)
    env.db.set_kv("freelancer_bidder_id", "not-a-number")
    await env.service.confirm(lead.id, 1)
    assert client.calls[0]["bidder_id"] == 42
    assert env.db.get_kv("portal:freelancer:bidder_id") == "42"
    assert env.db.get_kv("freelancer_bidder_id") == "not-a-number"


async def test_freelancer_confirm_bidder_errors_set_failed(env) -> None:
    env.settings.mode = "live"
    _enable_freelancer(env)
    lead = _freelancer_lead(env)

    _use_client(env, FakeFreelancerClient(bidder=FreelancerAuthError("bad token")))
    auth = await env.service.confirm(lead.id, 1)
    assert auth.status == "failed"
    assert (auth.last_error or "").endswith(": Freelancer rechazó el token")

    second = _freelancer_lead(env, job_id="40872002")
    _use_client(env, FakeFreelancerClient(bidder=FreelancerError("caído")))
    broken = await env.service.confirm(second.id, 1)
    assert broken.status == "failed"
    assert "no pude leer usuario" in (broken.last_error or "")


async def test_freelancer_confirm_bidder_auth_error_from_preview_ready(env) -> None:
    env.settings.mode = "live"
    _enable_freelancer(env)
    lead = _freelancer_lead(env)
    _use_client(env, FakeFreelancerClient(bidder=FreelancerAuthError("bad token")))
    result = await env.service.confirm(lead.id, 1)
    assert result.status == "failed"


async def test_freelancer_confirm_bidder_error_from_preview_ready(env) -> None:
    env.settings.mode = "live"
    _enable_freelancer(env)
    lead = _freelancer_lead(env, job_id="40872003")
    _use_client(env, FakeFreelancerClient(bidder=FreelancerError("caído")))
    result = await env.service.confirm(lead.id, 1)
    assert result.status == "failed"


async def test_freelancer_bid_sent_text_follows_ui_language(env) -> None:
    env.settings.mode = "live"
    env.settings.ui_language = "en"
    _enable_freelancer(env)
    lead = _freelancer_lead(env)
    _use_client(env, FakeFreelancerClient(bid={"id": 556, "status": "active"}))

    result = await env.service.confirm(lead.id, 1)

    assert result.status == "sent"
    assert env.notifier.messages[-1] == "Bid sent to Freelancer (id 556)."


async def test_freelancer_confirm_place_bid_errors(env) -> None:
    env.settings.mode = "live"
    _enable_freelancer(env)
    cases = [
        (FreelancerAuthError("bad token"), "failed", "rechazó el token"),
        (FreelancerAmbiguousError("timeout"), "send_unknown", "No sé"),
        (FreelancerApiError("rechazado"), "failed", "Freelancer rechazó el bid"),
        (FreelancerError("desconectado"), "send_unknown", "No sé"),
    ]
    for index, (error, expected_status, needle) in enumerate(cases):
        lead = _freelancer_lead(env, job_id=str(40872010 + index))
        client = FakeFreelancerClient(bid=error)
        _use_client(env, client)
        result = await env.service.confirm(lead.id, 1)
        assert result.status == expected_status
        assert needle in env.notifier.messages[-1]


async def test_freelancer_confirm_claim_failure_and_manual_success(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    _enable_freelancer(env)
    lead = _freelancer_lead(env)
    client = FakeFreelancerClient(bid={"id": 555, "status": "active"})
    _use_client(env, client)

    duplicate_lead = _freelancer_lead(env, job_id="40872099")

    original_claim = env.db.claim_for_sending

    def sent_claim(*args, **kwargs) -> bool:
        env.db.set_status(env.db.get_lead(duplicate_lead.id), "sending")
        return False

    monkeypatch.setattr(env.db, "claim_for_sending", sent_claim)
    duplicate = await env.service.confirm(duplicate_lead.id, 1)
    assert duplicate.status == "sending"
    assert env.notifier.messages[-1] == "Ya se envió."
    monkeypatch.setattr(env.db, "claim_for_sending", original_claim)

    sent = await env.service.confirm(lead.id, 1)
    assert sent.status == "sent"
    assert sent.meta["freelancer_bid"]["id"] == 555
    assert env.notifier.messages[-1] == "Bid enviado a Freelancer (id 555)."
    assert client.calls and client.calls[0]["amount"] == 500.0


async def test_freelancer_claim_failure_with_invalidated_preview_raises(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    _enable_freelancer(env)
    lead = _freelancer_lead(env)
    _use_client(env, FakeFreelancerClient(bid={"id": 556, "status": "active"}))

    def stale_claim(*args, **kwargs) -> bool:
        env.db.set_status(env.db.get_lead(lead.id), "carded")
        return False

    monkeypatch.setattr(env.db, "claim_for_sending", stale_claim)
    with pytest.raises(ServiceError, match="vista previa más reciente"):
        await env.service.confirm(lead.id, 1)


# ----------------------------------------------------------------------
# Cancelar, editar y descartar
# ----------------------------------------------------------------------
async def test_cancel_missing_and_priority_preview(env) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.cancel(999)

    env.settings.prepare_priority = True
    lead = Lead(
        id=None,
        source="upwork",
        job_id="cancel-priority",
        status="preview_ready",
        title="Prio",
    )
    env.db.add_lead(lead)
    result = await env.service.cancel(lead.id)
    assert result.status == "carded"
    assert env.notifier.buttons[-1] == [[("Preparar envío", f"prepare:{lead.id}")]]


async def test_expire_preview_already_carded_does_not_change_status(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="expire-carded",
        status="carded",
        title="Carded",
    )
    env.db.add_lead(lead)
    result = await env.service._expire_preview(lead)
    assert result.status == "carded"
    assert result.preview_id is None
    assert result.last_error == "preview de Upwork caducada"


async def test_discard_and_edit_missing_leads(env) -> None:
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.discard(999)
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.apply_edit(999, "nuevo texto")


async def test_apply_edit_without_milestones_and_non_preview_status(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="edit-bare",
        status="carded",
        title="Bare",
        charged_amount=100,
        milestones=[],
    )
    env.db.add_lead(lead)
    result = await env.service.apply_edit(lead.id, "monto 250,50")
    assert result.charged_amount == 250.5
    assert env.notifier.messages[-1] == "Monto actualizado a 250.50."

    updated = await env.service.apply_edit(lead.id, "Nueva carta")
    assert updated.cover_letter and "Nueva carta" in updated.cover_letter
    assert env.db.get_lead(lead.id).status == "carded"


async def test_letter_with_ai_line_edge_cases(env) -> None:
    marker = env.settings.ai_line.strip()
    with pytest.raises(ServiceError, match="vacía"):
        env.service._letter_with_ai_line(marker)
    with pytest.raises(ServiceError, match="supera 5000"):
        env.service._letter_with_ai_line("a" * 4990)
    stripped = env.service._letter_with_ai_line(f"Hola\n\n{marker}")
    assert stripped == f"Hola\n\n{marker}"


# ----------------------------------------------------------------------
# Hilos, conversación y propuestas
# ----------------------------------------------------------------------
async def test_load_thread_handles_corrupt_and_bad_shapes(env) -> None:
    lead = await _ingest(env)
    env.db.store_thread(lead.id, b"no-es-json-cifrado", datetime.now(UTC))
    assert env.service._load_thread(lead) == env.service._empty_thread()

    env.db.store_thread(
        lead.id,
        env.crypto.encrypt(json.dumps(["lista"])),
        datetime.now(UTC),
    )
    assert env.service._load_thread(lead) == env.service._empty_thread()

    env.db.store_thread(
        lead.id,
        env.crypto.encrypt(
            json.dumps(
                {
                    "messages": "no-lista",
                    "pending_proposal": "no-dict",
                    "pending_research": "no-lista",
                }
            )
        ),
        datetime.now(UTC),
    )
    thread = env.service._load_thread(lead)
    assert thread == {
        "messages": [],
        "pending_proposal": None,
        "pending_research": [],
    }


async def test_discarded_pieces_and_missing_leads_for_threads(env) -> None:
    assert env.service.lead_for_reply(None) is None
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.converse(999, "hola")
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.research(999, 0)
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.apply_proposal(999)
    with pytest.raises(ServiceError, match="lead inexistente"):
        await env.service.discard_proposal(999)

    lead = await _ingest(env)
    await env.service.research(lead.id, 0)
    assert env.notifier.messages[-1] == "Esa búsqueda ya no está disponible."
    await env.service.apply_proposal(lead.id)
    assert env.notifier.messages[-1] == "No hay propuesta pendiente."
    await env.service.discard_proposal(lead.id)
    assert env.notifier.messages[-1] == "No hay propuesta pendiente."


@pytest.mark.parametrize(
    ("proposal", "needle"),
    [
        ({"charged_amount": "abc"}, "monto inválido"),
        ({"charged_amount": 0}, "el monto debe ser positivo"),
        ({}, "no trae cambios válidos"),
    ],
)
async def test_apply_proposal_invalid_payloads(env, proposal, needle) -> None:
    env.llm.answer_data = {"answer": "Propongo.", "proposal": proposal}
    lead = await _ingest(env)
    original = lead.cover_letter
    await env.service.converse(lead.id, "cambia")
    await env.service.apply_proposal(lead.id)
    assert needle in env.notifier.messages[-1]
    assert env.db.get_lead(lead.id).cover_letter == original


async def test_apply_proposal_with_valid_milestones_sets_payment_mode(env) -> None:
    milestone_payload = [
        {"description": "Inicio", "amount": 200},
        {"description": "Entrega", "amount": 300},
    ]
    env.llm.answer_data = {
        "answer": "Propongo hitos.",
        "proposal": {
            "charged_amount": 500,
            "milestones": milestone_payload,
        },
    }
    lead = await _ingest(env)
    await env.service.converse(lead.id, "hitos")
    await env.service.apply_proposal(lead.id)
    updated = env.db.get_lead(lead.id)
    assert updated.payment_mode == "by_milestone"
    assert [item["description"] for item in updated.milestones] == [
        "Inicio",
        "Entrega",
    ]


# ----------------------------------------------------------------------
# Recuperación, mantenimiento, notificaciones y estado
# ----------------------------------------------------------------------
async def test_resolve_send_unknown_dashboard_and_list_errors(env, monkeypatch) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="unk-1",
        status="send_unknown",
        title="Dudoso",
    )
    env.db.add_lead(lead)

    async def broken_dash():
        raise UpworkError("dashboard caído")

    monkeypatch.setattr(env.upwork, "dashboard", broken_dash)
    result = await env.service.resolve_send_unknown(lead)
    assert result.status == "send_unknown"
    assert "no prueba que no haya salido" in env.notifier.messages[-1]

    async def broken_page(status="Accepted", *, limit=10, cursor=None, **kwargs):
        raise UpworkError("listado caído")

    monkeypatch.setattr(env.upwork, "proposals_page", broken_page)
    pending = Lead(
        id=None,
        source="upwork",
        job_id="unk-2",
        status="send_unknown",
        title="Dudoso también",
    )
    env.db.add_lead(pending)
    result2 = await env.service.resolve_send_unknown(pending)
    assert result2.status == "send_unknown"
    assert "No pude resolver el envío dudoso" in env.notifier.messages[-1]


async def test_maintenance_swallows_upwork_error(env, monkeypatch) -> None:
    async def broken(status="Accepted", *, limit=10, cursor=None, **kwargs):
        raise UpworkError("caído")

    monkeypatch.setattr(env.upwork, "proposals_page", broken)
    await env.service.maintenance()
    assert env.db.get_kv("paused") is None


async def test_resolve_send_unknown_finds_a_proposal_only_under_archived(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="unk-archived",
        status="send_unknown",
        title="Archivada",
    )
    env.db.add_lead(lead)
    env.mcp.responses[("list_freelancer_proposals", "list")] = lambda arguments: (
        {"proposals": [{"job_id": "unk-archived"}]}
        if arguments["params"].get("status") == "Archived"
        else {"proposals": []}
    )

    result = await env.service.resolve_send_unknown(lead)

    assert result.status == "sent"
    assert any("sí se envió" in message for message in env.notifier.messages)


async def test_resolve_send_unknown_swallows_local_rate_limit(env, monkeypatch) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="unk-limited",
        status="send_unknown",
        title="Limitada",
    )
    env.db.add_lead(lead)

    async def limited(status="Accepted", *, limit=10, cursor=None, **kwargs):
        raise LocalRateLimit(20, "reads")

    monkeypatch.setattr(env.upwork, "proposals_page", limited)

    result = await env.service.resolve_send_unknown(lead)

    assert result.status == "send_unknown"
    assert any("No pude resolver el envío dudoso" in m for m in env.notifier.messages)


async def test_maintenance_swallows_local_rate_limit_and_keeps_other_steps(
    env, monkeypatch
) -> None:
    async def limited(status="Accepted", *, limit=10, cursor=None, **kwargs):
        raise LocalRateLimit(20, "reads")

    monkeypatch.setattr(env.upwork, "proposals_page", limited)
    old = datetime.now(UTC) - timedelta(days=15)
    stale = Lead(id=None, source="upwork", job_id="stale-limited")
    env.db.add_lead(stale)
    stale.status = "sent"
    stale.sent_at = old
    env.db.update_lead(stale)
    for index in range(15):
        make_sent(env.db, f"unanswered-limited-{index}")

    await env.service.maintenance()

    stored = env.db.get_lead(stale.id)
    assert stored is not None and stored.outcome == "no_response"
    assert env.db.get_kv("paused") == "1"


async def test_the_organization_notice_is_sent_once(env) -> None:
    use_upwork(env)
    await env.service.notify_portal_problem(OrgUidError("falta la organización"))
    await env.service.notify_portal_problem(OrgUidError("falta la organización"))
    assert env.db.get_kv("org_uid_notified") == "1"
    assert sum("única cuenta TALENT" in m for m in env.notifier.messages) == 1


def test_status_text_with_and_without_sends(env) -> None:
    empty = env.service.status_text()
    assert "Enviadas hoy: 0" in empty
    assert "Enviadas hoy por fuente: ninguna" in empty
    assert "Email: no configurado" in empty
    assert "Pausado: no" in empty

    make_sent(env.db, "sent-1")
    env.service.set_paused(True)
    with_send = env.service.status_text()
    assert "Enviadas hoy: 1" in with_send
    assert "Enviadas hoy por fuente: upwork: 1" in with_send
    assert "Pausado: sí" in with_send

    _write_smtp(env)
    env.service.set_paused(False)
    assert "Email: configurado" in env.service.status_text()
    assert env.db.get_kv("stop_loss_base") == "1"


# ----------------------------------------------------------------------
# Cobertura adicional: ramas de ingesta, preparación e investigación
# ----------------------------------------------------------------------
async def test_ingest_stored_decision_without_stats(env) -> None:
    env.llm.score_data = score_payload(
        autonomy=5, fit=5, rate=5, client=5, competition=5
    )
    lead = await env.service.ingest_job(
        job_raw(id="store-nostats"), source="hn", apply_filters=False
    )

    assert lead.status == "scored"
    assert lead.decision == "stored"


async def test_ingest_existing_advanced_during_scoring(env, monkeypatch) -> None:
    original = env.service._score

    async def advance(job, lead):
        env.db.set_status(lead, "scored")
        return await original(job, lead)

    monkeypatch.setattr(env.service, "_score", advance)
    env.llm.score_data = score_payload(
        autonomy=5, fit=5, rate=5, client=5, competition=5
    )
    lead = await env.service.ingest_job(
        job_raw(id="race-advance"), source="hn", apply_filters=False
    )

    assert lead.status == "scored"
    assert env.db.get_lead(lead.id).status == "scored"


async def test_ingest_rows_closed_keeps_existing_new_lead(env, monkeypatch) -> None:
    existing = Lead(
        id=None, source="upwork", job_id="closed-existing", status="new", title="Viejo"
    )
    env.db.add_lead(existing)

    async def closed(job_id: str, *, paced: bool = False):
        raise UpworkError("job is private", code="PERMISSION")

    monkeypatch.setattr(env.upwork, "get_job", closed)
    leads = await env.service._ingest_rows(
        [{"id": "closed-existing", "title": "Cerrado"}],
        portal=env.service._portal("upwork"),
        payment_verified=False,
        stats=SearchStats(label="q"),
    )

    assert len(leads) == 1
    assert leads[0].id == existing.id
    assert leads[0].status == "discarded"


async def test_ingest_rows_closed_after_concurrent_discard(env, monkeypatch) -> None:
    existing = Lead(
        id=None, source="upwork", job_id="race-closed", status="new", title="Carrera"
    )
    env.db.add_lead(existing)

    async def closed(job_id: str, *, paced: bool = False):
        target = env.db.find_lead("upwork", job_id)
        env.db.set_status(target, "discarded")
        raise UpworkError("private", code="PERMISSION")

    monkeypatch.setattr(env.upwork, "get_job", closed)
    leads = await env.service._ingest_rows(
        [{"id": "race-closed", "title": "Carrera"}],
        portal=env.service._portal("upwork"),
        payment_verified=False,
        stats=SearchStats(label="q"),
    )

    assert len(leads) == 1
    assert leads[0].status == "discarded"
    assert env.db.get_lead(existing.id).decision == "discard"


async def test_manual_priority_prepare_skips_automatic_limit_check(env) -> None:
    env.settings.mode = "live"
    env.settings.prepare_priority = True
    env.mcp.responses[("manage_proposals", "create")] = _proposal_preview()
    lead = Lead(
        id=None,
        source="upwork",
        job_id="manual-priority",
        status="carded",
        title="Manual",
        cover_letter="Carta",
        charged_amount=500,
        meta={"job": {"job_type": "hourly"}},
    )
    env.db.add_lead(lead)

    prepared = await env.service.prepare(lead.id, 42)

    assert prepared.status == "preview_ready"
    assert prepared.preview_id


async def test_apply_edit_preview_ready_reverts_to_carded(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="edit-preview",
        status="preview_ready",
        title="Preview",
        cover_letter="Vieja carta",
    )
    env.db.add_lead(lead)

    updated = await env.service.apply_edit(lead.id, "Nueva carta")

    assert env.db.get_lead(lead.id).status == "carded"
    assert "Nueva carta" in (updated.cover_letter or "")
    assert env.notifier.messages[-1].startswith("Borrador actualizado.")
    assert updated.preview_id is None
    assert updated.preview == {}


async def test_decrypted_job_text_returns_none_on_bad_ciphertext(env) -> None:
    lead = await _ingest(env)
    env.db.store_raw(lead.id, b"no-es-cifrado", datetime.now(UTC))

    assert env.service._decrypted_job_text(lead) is None


async def test_research_without_sources_omits_fuentes(env) -> None:
    query = "¿Discogs permite scraping?"
    env.llm.answer_data = {"answer": "Necesito buscar.", "research_queries": [query]}
    lead = await _ingest(env)
    await env.service.converse(lead.id, query)

    env.llm.research_data = {"findings": "Solo hallazgos.", "sources": []}
    env.llm.answer_data = {"answer": "Listo.", "research_queries": []}
    await env.service.research(lead.id, 0)

    thread = env.llm.answer_payloads[-1]["thread"]
    research = [item["text"] for item in thread if item.get("role") == "research"]
    assert research[-1] == "Solo hallazgos."
    assert "Fuentes:" not in research[-1]


async def test_apply_edit_amount_word_only_in_english(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="edit-amount-language",
        status="carded",
        title="Amount language",
        charged_amount=100,
    )
    env.db.add_lead(lead)
    updated = await env.service.apply_edit(lead.id, "amount 500")
    assert updated.charged_amount == 100
    assert "amount 500" in (updated.cover_letter or "")
