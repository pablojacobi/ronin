from __future__ import annotations

import asyncio
import functools
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ronin.llm import LlmError
from ronin.models import Lead
from ronin.portals.upwork.client import LocalRateLimit, UpworkAuthError, UpworkError
from ronin.portals.upwork.oauth import McpToolError
from ronin.portals.upwork.ratelimit import RateLimiter
from ronin.portals.upwork.searches import search_pages
from ronin.rubric import REPUTATION_LANE
from ronin.rules.letter_language import DEFAULT_AI_LINE_ES
from ronin.service import LimitRefused, SearchStats, ServiceError, search_worth_telling
from ronin.telegram_bot import _is_owner
from tests.conftest import (
    draft_payload,
    job_detail,
    job_raw,
    make_sent,
    nested_task_group,
    save_session,
    score_payload,
    use_upwork,
)


def proposal_preview(
    preview_id: str = "pv-1",
    *,
    expires_at: str = "2099-01-01T00:00:00Z",
    connects_cost: int = 8,
    connects_balance: int = 90,
    **preview: object,
) -> dict:
    """Forma real de manage_proposals create: id y caducidad van arriba."""
    body: dict[str, object] = {
        "connects_cost": connects_cost,
        "connects_balance": connects_balance,
        "charged_amount": 50,
        "can_apply": True,
        "boost": {},
        "preview_text": "texto de la vista previa",
    }
    body.update(preview)
    return {
        "status": "preview",
        "type": "proposal",
        "preview_id": preview_id,
        "expires_at": expires_at,
        "ttl_seconds": 899,
        "supersedes_previous_preview": True,
        "trace_id": "trace-1",
        "message": "preview listo",
        "params": {},
        "review_fields": {},
        "preview": body,
    }


async def _ingest(env, **overrides) -> Lead:
    return await env.service.ingest_job(job_raw(**overrides), source="upwork")


class FlakyNotifier:
    """Falla la primera tarjeta y, si se pide, también el aviso posterior."""

    def __init__(self, *, fail_notice: bool = False) -> None:
        self.messages: list[str] = []
        self.notices: list[str] = []
        self.buttons: list[list[list[tuple[str, str]]] | None] = []
        self.ids: list[int] = []
        self.fail_notice = fail_notice
        self._fail_card = True

    async def send(self, text: str, buttons=None, url_buttons=None) -> int:
        if text.startswith("No pude entregar la tarjeta"):
            self.notices.append(text)
            if self.fail_notice:
                raise RuntimeError("aviso caído")
        else:
            if self._fail_card:
                self._fail_card = False
                raise RuntimeError("telegram caído")
        self.messages.append(text)
        self.buttons.append(buttons)
        message_id = 1000 + len(self.messages)
        self.ids.append(message_id)
        return message_id


class YieldingNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.buttons: list[list[list[tuple[str, str]]] | None] = []
        self.ids: list[int] = []

    async def send(self, text: str, buttons=None, url_buttons=None) -> int:
        await asyncio.sleep(0)
        self.messages.append(text)
        self.buttons.append(buttons)
        message_id = 1000 + len(self.messages)
        self.ids.append(message_id)
        return message_id


async def _carded_lead(env, job_id: str, *, when: datetime | None = None) -> Lead:
    lead = Lead(id=None, source="upwork", job_id=job_id, status="carded")
    env.db.add_lead(lead)
    if when is not None:
        env.db.connection.execute(
            "UPDATE leads SET updated_at=? WHERE id=?", (when.isoformat(), lead.id)
        )
        env.db.connection.commit()
    return env.db.get_lead(lead.id)


async def test_duplicate_job_ingested_once(env) -> None:
    first = await _ingest(env)
    second = await _ingest(env)
    assert first.id == second.id
    assert len(env.db.list_leads()) == 1


async def test_contact_email_stored_lowercase(env) -> None:
    lead = await _ingest(env, description="Apply at Jobs@Acme.com with your CV.")
    assert env.db.get_lead(lead.id).contact_email == "jobs@acme.com"


async def test_prompt_job_is_json_safe_with_datetime(env) -> None:
    published = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    raw = job_raw(created_date=published, published_date=published)
    lead = await env.service.ingest_job(raw, source="upwork")
    assert lead.status == "carded"
    for jobs in (env.llm.score_jobs, env.llm.draft_jobs):
        assert jobs
        assert jobs[0]["published_at"] == published


async def test_card_contains_ai_line_and_reasons(env) -> None:
    lead = await _ingest(env)
    assert lead.status == "carded"
    assert lead.cover_letter is not None
    assert lead.cover_letter.count(DEFAULT_AI_LINE_ES) == 1
    card = env.notifier.messages[0]
    assert "Puntaje" in card
    assert "async y testeable" in card
    assert "Verificación de pago: no disponible por API" in card
    assert env.notifier.buttons[0][0][0][1] == f"prepare:{lead.id}"


@pytest.mark.parametrize(("autonomy", "priority"), [(13, False), (20, True)])
async def test_priority_upwork_card_keeps_explicit_approval(
    env, autonomy, priority
) -> None:
    env.settings.mode = "live"
    env.llm.score_data = score_payload(autonomy=autonomy, fit=20)

    lead = await _ingest(
        env, job_type="hourly", budget="$25.00-$29.00/hr", connects_cost=14
    )

    card = env.notifier.messages[0]
    assert ("⭐ Postulación prioritaria" in card.splitlines()[0]) is priority
    assert "Monto propuesto: 29 USD/h" in card.splitlines()[:3]
    assert "Connects estimados: 14" in card
    assert env.notifier.buttons[0][0][0][1] == f"prepare:{lead.id}"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


@pytest.mark.parametrize("job_type", ["hourly", "fixed"])
async def test_priority_prepares_one_preview_for_explicit_confirmation(
    env, job_type
) -> None:
    env.settings.mode = "live"
    env.settings.prepare_priority = True
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview()
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    job = {
        "job_type": job_type,
        "budget": "$300" if job_type == "fixed" else "$25-$29/hr",
    }

    lead = await _ingest(env, **job)
    other = await _ingest(env, id="other", **job)

    assert lead.status == "preview_ready"
    assert other.status == "carded"
    assert env.mcp.count("manage_proposals") == 1
    assert env.mcp.count("confirm_preview") == 0
    assert env.notifier.messages[0].startswith("⭐ Postulación prioritaria")
    action, lead_id, token = env.notifier.buttons[0][0][0][1].split(":")
    assert (action, lead_id) == ("confirm", str(lead.id))
    if job_type == "fixed":
        assert lead.payment_mode == "by_milestone"
    with pytest.raises(ServiceError, match="más reciente"):
        await env.service.confirm(lead.id, 42, preview_token="old-preview")
    assert env.mcp.count("confirm_preview") == 0
    assert (
        await env.service.confirm(lead.id, 42, preview_token=token)
    ).status == "sent"
    assert env.mcp.count("confirm_preview") == 1


@pytest.mark.parametrize(
    "mode, paused, autonomy",
    [
        ("dry_run", False, 25),
        ("live", True, 25),
        ("live", False, 10),
    ],
)
async def test_auto_prepare_respects_mode_pause_and_threshold(
    env, mode, paused, autonomy
):
    env.settings.mode = mode
    env.settings.prepare_priority = True
    env.service.set_paused(paused)
    env.llm.score_data = score_payload(autonomy=autonomy, fit=15)

    lead = await _ingest(env)

    assert lead.status == "carded"
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


def _arm_send(env) -> None:
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview()
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}


@pytest.mark.parametrize("job_type", ["hourly", "fixed"])
async def test_priority_live_sends_without_confirmation(env, job_type) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    job = {
        "job_type": job_type,
        "budget": "$300" if job_type == "fixed" else "$25-$29/hr",
    }

    lead = await _ingest(env, **job)
    again = await _ingest(env, **job)

    assert lead.status == "sent"
    assert again.id == lead.id
    assert env.mcp.count("manage_proposals") == 1
    assert env.mcp.count("confirm_preview") == 1
    notice = env.notifier.messages[-1]
    assert notice.startswith("Enviada sola · 88/100")
    assert "Propuesta enviada a Upwork." in notice
    assert lead.cover_letter in notice
    assert env.notifier.buttons[-1] is None
    create = next(
        args for tool, args in env.mcp.calls if tool == "upwork__manage_proposals"
    )
    if job_type == "fixed":
        assert create["params"]["payment_mode"] == "by_milestone"
        assert create["params"]["milestones"]
    else:
        assert "payment_mode" not in create["params"]
    confirm = next(
        args for tool, args in env.mcp.calls if tool == "upwork__confirm_preview"
    )
    assert confirm["params"] == {"type": "proposal", "preview_id": "pv-1"}
    audit = [
        row
        for row in env.db.audit_rows()
        if row["tool"] == "confirm_preview" and row["outcome"] == "ok"
    ]
    assert audit[-1]["telegram_user_id"] is None


async def test_second_priority_sends_after_the_first_is_sent(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)

    first = await _ingest(env, id="one")
    second = await _ingest(env, id="two")

    assert first.status == "sent"
    assert second.status == "sent"
    assert env.mcp.count("confirm_preview") == 2


async def test_score_74_stays_on_the_card(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=10, fit=15)
    _arm_send(env)

    lead = await _ingest(env)

    assert lead.score == 74
    assert lead.status == "carded"
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"
    assert env.mcp.count("confirm_preview") == 0
    assert env.mcp.count("manage_proposals") == 0


@pytest.mark.parametrize(
    ("client_record", "client_points", "score"),
    [
        (
            {
                "hire_rate_percent": 100,
                "feedback_score": 0,
                "feedback_count": 10,
                "contracts_total": 5,
                "jobs_with_hires": 5,
            },
            16,
            85,
        ),
        (
            {
                "hire_rate_percent": 100,
                "feedback_score": 5.0,
                "feedback_count": 1,
                "contracts_total": 1,
                "jobs_with_hires": 1,
            },
            12,
            81,
        ),
    ],
)
async def test_weak_client_below_floor_is_not_auto_sent(
    env, client_record, client_points, score
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=30, fit=20)
    _arm_send(env)

    lead = await _ingest(env, client_record=client_record)

    assert lead.score == score
    assert lead.status == "carded"
    card = env.notifier.messages[-1]
    assert "Piso de autoenvío no cumplido" in card
    assert f"cliente {client_points}/18" in card
    assert env.mcp.count("confirm_preview") == 0
    assert env.mcp.count("manage_proposals") == 0


async def test_priority_floor_failure_keeps_the_card(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=11, fit=15)
    _arm_send(env)

    lead = await _ingest(env)

    assert lead.score == 75
    assert lead.status == "carded"
    card = env.notifier.messages[-1]
    assert card.startswith("*⭐ Postulación prioritaria")
    assert "Piso de autoenvío no cumplido" in card
    assert "autonomía 11/20" in card
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"
    assert env.mcp.count("confirm_preview") == 0
    assert env.mcp.count("manage_proposals") == 0


async def test_auto_send_respects_dry_run_and_pause(env) -> None:
    env.settings.auto_send = True
    env.service.set_paused(True)
    env.settings.mode = "live"
    _arm_send(env)

    paused = await _ingest(env, id="paused")
    assert paused.status == "carded"
    assert any(
        "No envié" in message and "pausa" in message
        for message in env.notifier.messages
    )
    assert env.mcp.count("confirm_preview") == 0

    env.service.set_paused(False)
    env.settings.mode = "dry_run"
    dry = await _ingest(env, id="dry")
    assert dry.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


async def test_auto_send_stops_at_the_daily_limit(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    for index in range(5):
        make_sent(env.db, f"already-{index}")
    _arm_send(env)

    lead = await _ingest(env, id="over-limit")

    assert lead.status == "carded"
    assert any("límite diario" in message for message in env.notifier.messages)
    assert env.mcp.count("confirm_preview") == 0
    assert env.mcp.count("manage_proposals") == 0


async def test_pending_preview_blocks_auto_send(env) -> None:
    env.settings.mode = "live"
    blocker = await _ingest(env, id="blocker")
    blocker.status = "preview_ready"
    blocker.preview_id = "pv-old"
    blocker.preview = {"preview_id": "pv-old", "expires_at": "2099-01-01T00:00:00Z"}
    env.db.update_lead(blocker)
    env.settings.auto_send = True
    _arm_send(env)

    lead = await _ingest(env, id="next")

    assert lead.status == "carded"
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


async def test_ask_user_is_auto_sent_accepting_terms(env, caplog) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview(
        ask_user="¿Aceptas las condiciones?"
    )
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}

    with caplog.at_level(logging.INFO):
        lead = await _ingest(env)

    assert lead.status == "sent"
    assert env.mcp.count("confirm_preview") == 1
    notice = env.notifier.messages[-1]
    assert notice.startswith("Enviada sola · 94/100")
    assert "Términos de Upwork aceptados (Dispute Assistance)." in notice
    records = [r for r in caplog.records if "aceptados automáticamente" in r.message]
    assert len(records) == 1
    assert str(lead.id) in records[0].message
    assert "¿Aceptas" not in caplog.text


async def test_fixed_without_milestones_auto_sends_by_project(env) -> None:
    env.settings.mode = "live"
    _arm_send(env)
    lead = await _ingest(env)
    lead.milestones = []
    env.db.update_lead(lead)
    env.settings.auto_send = True

    result = await env.service.prepare(lead.id, None, automatic=True, auto_send=True)

    assert result.status == "sent"
    create = next(
        args for tool, args in env.mcp.calls if tool == "upwork__manage_proposals"
    )
    assert create["params"]["payment_mode"] == "by_project"
    assert "milestones" not in create["params"]
    assert env.mcp.count("confirm_preview") == 1


async def test_manual_preview_can_apply_false_discards_with_line(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview(
        can_apply=False
    )
    lead = await _ingest(env)

    result = await env.service.prepare(lead.id, 42)

    stored = env.db.get_lead(lead.id)
    assert result.status == "discarded"
    assert stored is not None and stored.status == "discarded"
    assert stored.discard_reason == "cerrado o privado por el cliente"
    assert env.mcp.count("confirm_preview") == 0
    assert (
        env.notifier.messages[-1]
        == "Ese job ya está cerrado o privado por el cliente; no postulo."
    )
    assert env.notifier.buttons[-1] is None
    assert all("Error inesperado" not in message for message in env.notifier.messages)


async def test_auto_preview_can_apply_false_discards_silently(env, caplog) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview(
        can_apply=False
    )
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}

    with caplog.at_level(logging.INFO):
        lead = await _ingest(env)

    stored = env.db.get_lead(lead.id)
    assert lead.status == "discarded"
    assert stored is not None and stored.status == "discarded"
    assert stored.discard_reason == "cerrado o privado por el cliente"
    assert env.notifier.messages == []
    assert env.mcp.count("confirm_preview") == 0
    assert "motivo=cerrado o privado por el cliente" in caplog.text


_PERMISSION_CLOSED = {
    "error_code": "PERMISSION",
    "reason": (
        "This job can't be opened right now. It may be private or invite-only, "
        "or jobs are being opened too quickly. Slow down and try again later, "
        "and don't retry the same job repeatedly."
    ),
    "status": "error",
}


async def test_manual_permission_job_error_discards_without_retry(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = nested_task_group(
        McpToolError(_PERMISSION_CLOSED)
    )
    lead = await _ingest(env)

    result = await env.service.prepare(lead.id, 42, payment_mode="by_project")

    stored = env.db.get_lead(lead.id)
    assert result.status == "discarded"
    assert stored is not None and stored.status == "discarded"
    assert stored.discard_reason == "cerrado o privado por el cliente"
    assert env.mcp.count("manage_proposals") == 1
    assert env.mcp.count("confirm_preview") == 0
    assert (
        env.notifier.messages[-1]
        == "Ese job ya está cerrado o privado por el cliente; no postulo."
    )


async def test_auto_permission_job_error_discards_silently(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = McpToolError(_PERMISSION_CLOSED)

    lead = await _ingest(env)

    stored = env.db.get_lead(lead.id)
    assert lead.status == "discarded"
    assert stored is not None and stored.discard_reason == (
        "cerrado o privado por el cliente"
    )
    assert env.mcp.count("manage_proposals") == 1
    assert env.mcp.count("confirm_preview") == 0
    assert env.notifier.messages == []


_PAYMENT_TERMS_ERROR = {
    "error_code": "CLIENT",
    "reason": "Could not read this job's payment terms. Try again.",
}


def _capture_sleep(env) -> list[float]:
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    env.upwork._sleep = fake_sleep
    return delays


async def test_payment_terms_error_retried_then_auto_sends(env) -> None:
    delays = _capture_sleep(env)
    env.settings.mode = "live"
    env.settings.auto_send = True
    state = {"n": 0}

    def create(_arguments: dict) -> dict:
        state["n"] += 1
        if state["n"] <= 3:
            raise McpToolError(_PAYMENT_TERMS_ERROR)
        return proposal_preview()

    env.mcp.responses[("manage_proposals", "create")] = create
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}

    lead = await _ingest(env)

    assert lead.status == "sent"
    assert env.mcp.count("manage_proposals") == 4
    assert env.mcp.count("confirm_preview") == 1
    assert env.mcp.count("find_jobs") == 1
    assert delays == [2.0, 4.0, 8.0]


async def test_auto_fresh_get_job_permission_discards_before_preview(
    env, caplog
) -> None:
    delays = _capture_sleep(env)
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = nested_task_group(
        McpToolError(_PAYMENT_TERMS_ERROR)
    )
    env.mcp.responses[("find_jobs", "get")] = nested_task_group(
        McpToolError(_PERMISSION_CLOSED)
    )

    with caplog.at_level(logging.INFO):
        lead = await _ingest(env)

    stored = env.db.get_lead(lead.id)
    assert lead.status == "discarded"
    assert stored is not None and stored.status == "discarded"
    assert stored.discard_reason == "cerrado o privado por el cliente"
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("find_jobs") == 1
    assert env.mcp.count("confirm_preview") == 0
    assert env.notifier.messages == []
    assert delays == []


async def test_payment_terms_exhausted_get_job_permission_discards(env, caplog) -> None:
    delays = _capture_sleep(env)
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = nested_task_group(
        McpToolError(_PAYMENT_TERMS_ERROR)
    )
    reads = {"n": 0}

    def get(_arguments: dict) -> dict:
        reads["n"] += 1
        if reads["n"] == 1:
            return job_detail()
        raise nested_task_group(McpToolError(_PERMISSION_CLOSED))

    env.mcp.responses[("find_jobs", "get")] = get

    with caplog.at_level(logging.INFO):
        lead = await _ingest(env)

    stored = env.db.get_lead(lead.id)
    assert lead.status == "discarded"
    assert stored is not None and stored.status == "discarded"
    assert stored.discard_reason == "cerrado o privado por el cliente"
    assert env.mcp.count("manage_proposals") == 4
    assert env.mcp.count("find_jobs") == 2
    assert env.mcp.count("confirm_preview") == 0
    assert env.notifier.messages == []
    assert delays == [2.0, 4.0, 8.0]


async def test_payment_terms_exhausted_get_job_ok_offers_retry(env) -> None:
    delays = _capture_sleep(env)
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = McpToolError(
        _PAYMENT_TERMS_ERROR
    )
    env.mcp.responses[("find_jobs", "get")] = {"status": "ok"}
    lead = await _ingest(env)

    result = await env.service.prepare(lead.id, 42, payment_mode="by_project")

    assert result.status == "carded"
    assert env.mcp.count("manage_proposals") == 4
    assert env.mcp.count("find_jobs") == 1
    assert env.mcp.count("confirm_preview") == 0
    last = env.notifier.messages[-1]
    assert "No se envió nada." in last
    assert "Error inesperado" not in last
    assert env.notifier.buttons[-1] == [[("Reintentar", f"terms:{lead.id}:by_project")]]
    assert delays == [2.0, 4.0, 8.0]


async def test_manual_prepare_transient_error_notifies_with_retry(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    lead = await _ingest(env)

    async def boom(**kwargs):
        raise UpworkError("Upwork says try again later", code="SERVER_ERROR")

    monkeypatch.setattr(env.upwork, "create_proposal_preview", boom)
    result = await env.service.prepare(lead.id, 42, payment_mode="by_project")

    assert result.status == "carded"
    assert env.mcp.count("confirm_preview") == 0
    last = env.notifier.messages[-1]
    assert "No se envió nada." in last
    assert "Error inesperado" not in last
    assert env.notifier.buttons[-1] == [[("Reintentar", f"terms:{lead.id}:by_project")]]


async def test_auto_prepare_transient_error_notifies_without_retry_button(
    env, monkeypatch
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    lead = await _ingest(env)

    async def boom(**kwargs):
        raise UpworkError("Upwork says try again later", code="SERVER_ERROR")

    monkeypatch.setattr(env.upwork, "create_proposal_preview", boom)
    result = await env.service.prepare(lead.id, None, automatic=True, auto_send=True)

    assert result.status == "carded"
    assert env.mcp.count("confirm_preview") == 0
    assert "No se envió nada." in env.notifier.messages[-1]
    assert env.notifier.buttons[-1] is None


@pytest.mark.parametrize("source", ["hn", "pythonorg"])
async def test_external_without_email_stays_on_the_card(env, source: str) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    _arm_send(env)

    lead = await env.service.ingest_job(
        job_raw(id=f"{source}-1"), source=source, apply_filters=False
    )

    assert lead.score == 77
    assert lead.status == "carded"
    assert any("no trae correo" in message for message in env.notifier.messages)
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"
    assert env.mcp.count("confirm_preview") == 0
    assert (
        "Postula aquí: https://www.upwork.com/jobs/~1234567890"
        in (env.notifier.messages[-1])
    )


@pytest.mark.parametrize(
    "source",
    ["himalayas", "jobicy", "workingnomads", "contractsfinder"],
)
async def test_card_only_source_without_email_skips_the_notice(
    env, source: str
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    _arm_send(env)
    url = f"https://{source}.test/jobs/1"

    lead = await env.service.ingest_job(
        job_raw(id=f"{source}-1", url=url), source=source, apply_filters=False
    )

    assert lead.score >= 75
    assert lead.status == "carded"
    assert not any("no trae correo" in message for message in env.notifier.messages)
    assert f"Postula aquí: {url}" in env.notifier.messages[-1]
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"


@pytest.mark.parametrize(
    ("source", "attribution"),
    [
        ("himalayas", "Fuente: Himalayas (himalayas.app)"),
        ("jobicy", "Fuente: Jobicy (jobicy.com)"),
        ("workingnomads", "Fuente: Working Nomads (workingnomads.com)"),
        (
            "contractsfinder",
            "Fuente: Contracts Finder (contractsfinder.service.gov.uk)",
        ),
        ("contractsfinder", "con licencia Open Government Licence v3.0"),
    ],
)
async def test_priority_card_only_sources_show_letter_and_link(
    env, source: str, attribution: str
) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    _arm_send(env)
    url = f"https://{source}.test/jobs/1"

    lead = await env.service.ingest_job(
        job_raw(id=f"{source}-1", url=url), source=source, apply_filters=False
    )

    card = env.notifier.messages[-1]
    assert lead.status == "carded"
    assert attribution in card
    assert f"Postula aquí: {url}" in card
    assert "Borrador:" in card
    assert lead.cover_letter
    assert env.mcp.count("confirm_preview") == 0


async def test_the_required_attribution_follows_the_language(env) -> None:
    env.settings.ui_language = "en"
    await env.service.ingest_job(
        job_raw(id="jobicy-1", url="https://jobicy.test/jobs/1"),
        source="jobicy",
        apply_filters=False,
    )
    card = env.notifier.messages[-1]
    assert "Source: Jobicy (jobicy.com)" in card
    assert "Fuente" not in card


async def test_llm_score_error_marks_error(env) -> None:
    env.llm.score_error = LlmError("boom")
    lead = await _ingest(env)
    assert lead.status == "error"
    assert "boom" in (lead.last_error or "")
    assert any("Error al puntuar" in message for message in env.notifier.messages)


async def test_unexpected_score_error_marks_error(env, caplog) -> None:
    env.llm.score_error = TypeError("boom")
    lead = await _ingest(env)
    assert lead.status == "error"
    assert "TypeError" in (lead.last_error or "")
    assert any("Error inesperado al puntuar" in m for m in env.notifier.messages)
    assert "TypeError" in caplog.text
    assert "Traceback" in caplog.text


async def test_unexpected_draft_error_marks_error(env, caplog) -> None:
    env.llm.draft_error = TypeError("boom")
    lead = await _ingest(env)
    assert lead.status == "error"
    assert "TypeError" in (lead.last_error or "")
    assert any("Error inesperado al redactar" in m for m in env.notifier.messages)
    assert "Traceback" in caplog.text


async def test_llm_malformed_draft_marks_error(env) -> None:
    env.llm.draft_data = {"answers": []}
    lead = await _ingest(env)
    assert lead.status == "error"
    assert "cover_letter" in (lead.last_error or "")


async def test_dry_run_never_confirms(env) -> None:
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == "preview_ready"
    assert "DRY RUN" in env.notifier.messages[-1]
    assert env.mcp.count("manage_proposals") == 0
    confirmed = await env.service.confirm(lead.id, 42)
    assert confirmed.status == "preview_ready"
    assert env.mcp.count("confirm_preview") == 0
    assert "DRY RUN: no enviado" in env.notifier.messages[-1]


async def test_live_flow_confirms_exactly_once(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview(
        "pv-1", connects_balance=90
    )
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == "preview_ready"
    assert prepared.preview_id == "pv-1"
    assert "90" in env.notifier.messages[-1]

    await env.service.confirm(lead.id, 42)
    await env.service.confirm(lead.id, 42)
    assert env.mcp.count("confirm_preview") == 1
    assert env.mcp.count("manage_proposals") == 1

    confirm_call = next(
        args for tool, args in env.mcp.calls if tool == "upwork__confirm_preview"
    )
    assert confirm_call["params"] == {"type": "proposal", "preview_id": "pv-1"}
    assert confirm_call["org_uid"] == "ORG"
    lead = env.db.get_lead(lead.id)
    assert lead.status == "sent"
    assert lead.sent_at is not None


_JOB_UNAVAILABLE = (
    "Upwork dice que el job ya no está disponible; "
    "no se envió nada ni se gastaron Connects."
)


@pytest.mark.parametrize(
    "reason",
    [
        "Proposal submission failed: JOB_IS_NO_LONGER_AVAILABLE",
        "This job is no longer available",
    ],
)
async def test_confirm_unavailable_job_is_not_unknown(env, reason: str) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    env.mcp.responses[("confirm_preview", "confirm")] = nested_task_group(
        McpToolError(
            {
                "error_code": "CLIENT",
                "reason": reason,
                "status": "error",
                "trace_id": "trace-job-gone",
            }
        )
    )
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    result = await env.service.confirm(lead.id, 42)
    stored = env.db.get_lead(lead.id)
    assert result.status == "failed"
    assert stored is not None
    assert stored.status == "failed"
    assert reason in (stored.last_error or "")
    assert "trace-job-gone" not in (stored.last_error or "")
    assert env.notifier.messages[-1] == _JOB_UNAVAILABLE
    confirm_audit = [
        row for row in env.db.audit_rows() if row["tool"] == "confirm_preview"
    ]
    assert confirm_audit[-1]["outcome"] == "error:CLIENT"


async def test_confirm_wrapped_network_error_stays_unknown(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    env.mcp.responses[("confirm_preview", "confirm")] = nested_task_group(
        TimeoutError("timed out")
    )
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    result = await env.service.confirm(lead.id, 42)
    assert result.status == "send_unknown"
    assert "timed out" in (result.last_error or "")
    confirm_audit = [
        row for row in env.db.audit_rows() if row["tool"] == "confirm_preview"
    ]
    assert confirm_audit[-1]["outcome"] == "network_error"
    assert env.notifier.messages[-1] == (
        "No sé si Upwork alcanzó a enviar la propuesta. No reintento. "
        "Míralo en Upwork y dímelo: "
        f"`/resultado {result.id} enviado` o `/resultado {result.id} no_enviado`."
    )


@pytest.mark.parametrize(
    "reason",
    [
        "Proposal submission failed: JOB_IS_NO_LONGER_AVAILABLE",
        "This job is no longer available",
    ],
)
async def test_prepare_unavailable_job_discards(env, reason: str) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = nested_task_group(
        McpToolError(
            {
                "error_code": "CLIENT",
                "reason": reason,
                "status": "error",
                "trace_id": "trace-create",
            }
        )
    )
    lead = await _ingest(env)
    result = await env.service.prepare(lead.id, 42)
    stored = env.db.get_lead(lead.id)
    assert result.status == "discarded"
    assert stored is not None
    assert stored.status == "discarded"
    assert reason in (stored.discard_reason or "")
    assert "trace-create" not in (stored.discard_reason or "")
    assert env.mcp.count("confirm_preview") == 0
    assert env.notifier.messages[-1] == _JOB_UNAVAILABLE


async def test_confirm_error_with_code_becomes_unknown(env, monkeypatch) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)

    async def boom(**kwargs):
        raise UpworkError("rechazado", code="BAD_REQUEST")

    monkeypatch.setattr(env.upwork, "confirm_proposal", boom)
    result = await env.service.confirm(lead.id, 42)
    assert result.status == "send_unknown"
    assert any("No sé" in message for message in env.notifier.messages)


async def test_live_confirm_without_preview_id_calls_no_mcp(env) -> None:
    env.settings.mode = "live"
    lead = await _ingest(env)
    lead.status = "preview_ready"
    lead.preview_id = ""
    env.db.update_lead(lead)
    result = await env.service.confirm(lead.id, 42)
    assert result.status == "preview_ready"
    assert env.mcp.count("confirm_preview") == 0
    assert any("preview" in message.lower() for message in env.notifier.messages)


async def test_concurrent_confirm_sends_exactly_once(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    await asyncio.gather(
        env.service.confirm(lead.id, 42),
        env.service.confirm(lead.id, 42),
    )
    assert env.mcp.count("confirm_preview") == 1


async def test_existing_proposal_blocks_prepare(env) -> None:
    lead = await _ingest(env)
    env.mcp.responses[("list_freelancer_proposals", "list")] = {
        "proposals": [{"status": "Accepted", "job_id": lead.job_id}]
    }
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "discarded"
    assert "ya existe" in (result.discard_reason or "")
    assert env.mcp.count("manage_proposals") == 0


async def test_existing_invitation_blocks_prepare(env) -> None:
    lead = await _ingest(env)
    env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": [{"id": "inv-1", "jobPosting": {"id": lead.job_id}}]
    }
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "discarded"
    assert env.mcp.count("manage_proposals") == 0


@pytest.mark.parametrize("kind", ["proposal", "invitation"])
@pytest.mark.parametrize(
    ("ours", "listed", "refused"),
    [
        ("~021234", "1234", True),
        ("1234", "~021234", True),
        ("~021234", "~021234", True),
        ("~021234", "12345", False),
        ("1234", "~0212345", False),
        ("1234", None, False),
    ],
)
async def test_send_is_refused_with_either_form_of_the_job_id(
    env, kind, ours, listed, refused
) -> None:
    lead = await _ingest(env, id=ours)
    item = {"status": "Accepted", "job_id": listed}
    if kind == "proposal":
        env.mcp.responses[("list_freelancer_proposals", "list")] = {"proposals": [item]}
    else:
        env.mcp.responses[("list_freelancer_proposals", "invitations")] = {
            "invitations": [item]
        }
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == ("discarded" if refused else "preview_ready")
    assert env.db.get_lead(lead.id).job_id == ours


async def test_restart_sending_becomes_unknown_and_resolves_sent(env) -> None:
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    prepared.status = "sending"
    env.db.update_lead(prepared)
    env.mcp.responses[("list_freelancer_proposals", "list")] = {
        "proposals": [{"status": "Accepted", "job_id": lead.job_id}]
    }
    recovered = await env.service.recover_sending()
    assert recovered[0].status == "sent"
    assert "sí se envió" in env.notifier.messages[-1]


async def test_restart_sending_not_found_stays_unknown(env) -> None:
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    prepared.status = "sending"
    env.db.update_lead(prepared)
    recovered = await env.service.recover_sending()
    assert recovered[0].status == "send_unknown"
    assert "no prueba que no haya salido" in env.notifier.messages[-1]


async def test_daily_cap_refuses(env) -> None:
    for index in range(5):
        make_sent(env.db, f"old-{index}")
    lead = await _ingest(env)
    with pytest.raises(Exception) as error:
        await env.service.prepare(lead.id, 42)
    assert "diario" in str(error.value)
    assert env.mcp.count("manage_proposals") == 0


async def test_daily_cap_uses_the_configured_timezone_day(env) -> None:
    env.settings.timezone = "Etc/GMT+3"
    fixed = datetime(2026, 1, 2, 2, 0, tzinfo=UTC)
    env.service.clock = lambda: fixed
    for index in range(5):
        make_sent(
            env.db,
            f"late-{index}",
            sent_at=datetime(2026, 1, 1, 23, 0, tzinfo=UTC),
        )
    lead = await _ingest(env, created_date=fixed.isoformat())
    with pytest.raises(LimitRefused):
        await env.service.prepare(lead.id, 42)


async def test_daily_cap_counts_unresolved_sends(env) -> None:
    for index in range(5):
        env.db.add_lead(
            Lead(
                id=None,
                source="upwork",
                job_id=f"unknown-{index}",
                status="send_unknown",
            )
        )
    lead = await _ingest(env)
    with pytest.raises(LimitRefused):
        await env.service.prepare(lead.id, 42)


async def test_monthly_connects_counts_unresolved_sends(env) -> None:
    env.db.add_lead(
        Lead(
            id=None,
            source="upwork",
            job_id="sending-connects",
            status="sending",
            connects_cost=118,
        )
    )
    lead = await _ingest(env)
    with pytest.raises(LimitRefused):
        await env.service.prepare(lead.id, 42)


async def test_stop_loss_counts_unresolved_sends(env) -> None:
    for index in range(15):
        env.db.add_lead(
            Lead(
                id=None,
                source="upwork",
                job_id=f"unknown-stop-{index}",
                status="send_unknown",
            )
        )
    lead = await _ingest(env)
    with pytest.raises(LimitRefused):
        await env.service.prepare(lead.id, 42)


async def test_monthly_connects_refuses(env) -> None:
    make_sent(env.db, "old-connects", connects=118)
    lead = await _ingest(env)
    lead.connects_cost = 8
    env.db.update_lead(lead)
    with pytest.raises(Exception) as error:
        await env.service.prepare(lead.id, 42)
    assert "Connects" in str(error.value)


async def test_stop_loss_refuses(env) -> None:
    old = datetime.now(UTC) - timedelta(days=60)
    for index in range(15):
        make_sent(env.db, f"stop-{index}", connects=1, sent_at=old)
    lead = await _ingest(env)
    with pytest.raises(Exception) as error:
        await env.service.prepare(lead.id, 42)
    assert "stop-loss" in str(error.value)
    assert (
        str(error.value)
        == "stop-loss: 15 propuestas sin respuesta desde el último engagement"
    )


async def test_stop_loss_uses_the_configured_limit(env) -> None:
    env.service.rubric.raw.setdefault("limits", {})["stop_loss_proposals"] = 2
    old = datetime.now(UTC) - timedelta(days=60)
    for index in range(2):
        make_sent(env.db, f"stop-configured-{index}", connects=1, sent_at=old)
    lead = await _ingest(env)
    with pytest.raises(LimitRefused) as error:
        await env.service.prepare(lead.id, 42)
    assert (
        str(error.value)
        == "stop-loss: 2 propuestas sin respuesta desde el último engagement"
    )


async def test_edit_amount_and_cover(env) -> None:
    lead = await _ingest(env)
    await env.service.apply_edit(lead.id, "monto 640")
    assert env.db.get_lead(lead.id).charged_amount == 640
    await env.service.apply_edit(lead.id, "Nueva carta breve")
    updated = env.db.get_lead(lead.id)
    assert updated.cover_letter.count(env.settings.ai_line.strip()) == 1
    assert updated.cover_letter.startswith("Nueva carta breve")


async def test_maintenance_does_not_send_the_daily_digest(env) -> None:
    env.llm.score = lambda _rubric, _job, **_kwargs: score_payload(autonomy=5, fit=5)
    lead = await _ingest(env, id="mid-score")
    assert lead.status == "digest"
    await env.service.maintenance()
    assert all("Resumen diario" not in message for message in env.notifier.messages)


async def test_purge_after_24_hours(env) -> None:
    lead = await _ingest(env)
    assert env.db.get_raw(lead.id) is not None
    old = datetime.now(UTC) - timedelta(hours=25)
    blob, _ = env.db.get_raw(lead.id)
    env.db.store_raw(lead.id, blob, old)
    await env.service.maintenance()
    assert env.db.get_raw(lead.id) is None


async def test_audit_rows_written(env) -> None:
    await _ingest(env)
    rows = env.db.audit_rows()
    actions = {(row["tool"], row["action"], row["outcome"]) for row in rows}
    assert ("claude", "score", "ok") in actions
    assert ("claude", "draft", "ok") in actions


async def test_auth_notified_once(env) -> None:
    use_upwork(env)
    save_session(env)
    await env.service.notify_portal_problem(UpworkAuthError("sesión vencida"))
    await env.service.notify_portal_problem(UpworkAuthError("sesión vencida"))
    assert sum("volver a iniciar sesión" in m for m in env.notifier.messages) == 1


async def test_wrong_chat_ignored(env) -> None:
    env.settings.telegram_chat_id = 123
    wrong = SimpleNamespace(effective_chat=SimpleNamespace(id=999))
    owner = SimpleNamespace(effective_chat=SimpleNamespace(id=123))
    assert _is_owner(wrong, env.settings) is False
    assert _is_owner(owner, env.settings) is True


async def test_pasted_text_scores_without_upwork_filters(env) -> None:
    lead = await env.service.ingest_pasted(
        "Necesito una automatización en Python.\nPago 200 USD."
    )
    assert lead.source == "pasted"
    assert lead.status == "carded"
    assert lead.url is None


async def test_pasted_approval_returns_final_text(env) -> None:
    lead = await env.service.ingest_pasted(
        "Necesito una automatización en Python.\nPago 200 USD."
    )
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == "preview_ready"
    assert env.mcp.count("manage_proposals") == 0
    await env.service.confirm(lead.id, 42)
    assert "Copia y pega este texto" in env.notifier.messages[-1]
    assert DEFAULT_AI_LINE_ES in env.notifier.messages[-1]
    assert env.mcp.count("confirm_preview") == 0


async def test_pasted_approval_uses_english_when_configured(env) -> None:
    env.settings.ui_language = "en"
    lead = await env.service.ingest_pasted(
        "Necesito una automatización en Python.\nPago 200 USD."
    )
    await env.service.prepare(lead.id, 42)
    await env.service.confirm(lead.id, 42)
    assert env.notifier.messages[-1].startswith(
        "Copy and paste this text on the platform:"
    )


async def test_prepare_requires_carded_lead(env) -> None:
    lead = Lead(id=None, source="upwork", job_id="x")
    env.db.add_lead(lead)
    with pytest.raises(ServiceError):
        await env.service.prepare(lead.id, 42)


async def test_mobile_app_job_is_discarded_with_stored_reason(env) -> None:
    env.llm.score_data = score_payload(
        discard_reason="mobile apps (iOS, Android, React Native, Flutter)"
    )
    lead = await _ingest(
        env,
        title="React Native mobile app",
        description="Build an iOS and Android app with React Native.",
        skills=["React Native", "Mobile Development"],
    )
    assert lead.status == "discarded"
    assert lead.decision == "discard"
    stored = env.db.get_lead(lead.id)
    assert stored.status == "discarded"
    assert "mobile apps" in (stored.discard_reason or "")


async def test_draft_with_contact_regenerates_once(env) -> None:
    env.llm.draft_responses = [
        draft_payload(cover_letter="Mail me at me@example.com"),
        draft_payload(cover_letter="Clean letter"),
    ]
    lead = await _ingest(env)
    assert lead.status == "carded"
    assert env.llm.draft_calls == 2
    assert lead.cover_letter.startswith("Clean letter")


async def test_screening_answer_contact_also_regenerates(env) -> None:
    env.llm.draft_responses = [
        draft_payload(
            answers=[{"question": "¿Web?", "answer": "example.com"}],
        ),
        draft_payload(),
    ]
    lead = await _ingest(env)
    assert lead.status == "carded"
    assert env.llm.draft_calls == 2


async def test_draft_contact_twice_marks_error(env) -> None:
    bad = draft_payload(cover_letter="Call +56 9 1234 5678")
    env.llm.draft_responses = [bad, bad]
    lead = await _ingest(env)
    assert lead.status == "error"
    assert any("contacto externo" in message for message in env.notifier.messages)


async def test_search_reprocesses_lead_stuck_in_new(env) -> None:
    use_upwork(env)
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw()]}
    stuck = Lead(id=None, source="upwork", job_id="1234567890")
    env.db.add_lead(stuck)

    leads = await env.service.search_query("python")

    assert env.llm.score_calls == 1
    assert [lead.id for lead in leads] == [stuck.id]
    assert env.db.get_lead(stuck.id).status == "carded"


async def test_search_skips_lead_already_discarded(env) -> None:
    use_upwork(env)
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw(connects_cost=99)]}
    first = await env.service.ingest_job(job_raw(connects_cost=99), source="upwork")
    assert first.status == "discarded"

    await env.service.search_query("python")

    assert env.llm.score_calls == 0
    assert len(env.db.list_leads()) == 1


async def test_search_skips_lead_already_in_error(env) -> None:
    use_upwork(env)
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw()]}
    env.llm.score_error = LlmError("boom")
    first = await env.service.ingest_job(job_raw(), source="upwork")
    assert first.status == "error"
    env.llm.score_error = None

    await env.service.search_query("python")

    assert env.llm.score_calls == 1
    assert len(env.db.list_leads()) == 1


async def test_llm_calls_run_outside_the_event_loop_thread(env, monkeypatch) -> None:
    seen: list[tuple[str, bool]] = []
    loop_thread = threading.get_ident()

    def spy(name: str):
        real = getattr(env.llm, name)

        @functools.wraps(real)
        def call(*args, **kwargs):
            seen.append((name, threading.get_ident() == loop_thread))
            return real(*args, **kwargs)

        monkeypatch.setattr(env.llm, name, call)

    spy("score")
    spy("draft")
    lead = await _ingest(env)
    assert lead.status == "carded"
    assert seen == [("score", False), ("draft", False)]


async def test_scheduled_run_paces_across_windows(env) -> None:
    now = [0.0]

    async def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    env.upwork.limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    env.service.searches = [{"title": f"q{index}"} for index in range(20)]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}
    await env.service.run_searches(paced=True)
    assert env.mcp.count("find_jobs") == 20
    assert now[0] >= 60


async def test_search_defaults_reach_mcp_for_saved_and_query(env) -> None:
    env.service.search_defaults = {"verified_payment_only": True, "proposals_max": 50}
    env.service.searches = [{"name": "python", "title": "Python"}]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}
    await env.service.run_searches()
    await env.service.search_query("fastapi")
    searches = [
        args
        for tool, args in env.mcp.calls
        if tool == "upwork__find_jobs" and args.get("action") == "search"
    ]
    assert len(searches) == 2
    for args in searches:
        assert args["params"]["verified_payment_only"] is True
        assert args["params"]["proposals_max"] == 50


async def test_search_entry_overrides_defaults(env) -> None:
    env.service.search_defaults = {"verified_payment_only": True, "proposals_max": 50}
    env.service.searches = [
        {"name": "x", "proposals_max": 10, "verified_payment_only": False}
    ]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}
    await env.service.run_searches()
    args = next(args for tool, args in env.mcp.calls if tool == "upwork__find_jobs")
    assert args["params"]["proposals_max"] == 10
    assert args["params"]["verified_payment_only"] is False


async def test_payment_line_depends_on_search_filter(env) -> None:
    searched = await env.service.ingest_job(
        job_raw(), source="upwork", payment_verified=True
    )
    assert searched.meta["payment_verified"] is True
    stored = env.db.find_lead("upwork", searched.job_id)
    assert stored is not None
    assert stored.meta["payment_verified"] is True
    assert "Pago verificado (filtro de Upwork)" in env.notifier.messages[0]
    await env.service.ingest_pasted("Pegado sin enlace")
    pasted_card = env.notifier.messages[-1]
    assert "Verificación de pago: no disponible por API" in pasted_card
    assert "Pago verificado (filtro de Upwork)" not in pasted_card


async def test_prepare_answers_local_limit_without_crashing(env, monkeypatch) -> None:
    env.settings.mode = "live"
    lead = await _ingest(env)

    async def boom(**kwargs):
        raise LocalRateLimit(30, "proposals")

    monkeypatch.setattr(env.upwork, "create_proposal_preview", boom)
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "carded"
    assert any("límite local, reintenta en 30 s" in m for m in env.notifier.messages)


async def test_purge_leaves_no_job_plaintext(env) -> None:
    lead = await _ingest(
        env,
        title="Secret Job Title",
        description="Secret description body",
        screening_questions=["Secret screening question"],
        client_country="Secretland",
    )
    blob, _ = env.db.get_raw(lead.id)
    old = datetime.now(UTC) - timedelta(hours=25)
    env.db.store_raw(lead.id, blob, old)
    await env.service.maintenance()
    row = env.db.connection.execute(
        "SELECT * FROM leads WHERE id=?", (lead.id,)
    ).fetchone()
    assert row["title"] == ""
    assert row["raw_blob"] is None
    assert row["preview_json"] == "{}"
    forbidden = [
        "Secret Job Title",
        "Secret description body",
        "Secret screening question",
        "Secretland",
    ]
    keys = row.keys()
    for key in keys:
        value = row[key]
        if isinstance(value, str):
            for token in forbidden:
                assert token not in value, (key, token)
    meta = json.loads(row["meta_json"])
    assert meta["job"] == {"job_type": "fixed"}
    assert meta["breakdown"]["autonomy"]["reason"] == "async y testeable"


async def test_engagement_resets_the_stop_loss_count(env) -> None:
    old = datetime.now(UTC) - timedelta(days=60)
    for index in range(15):
        make_sent(env.db, f"engaged-{index}", connects=1, sent_at=old)
    make_sent(env.db, "engaged-hired", connects=1, sent_at=old)
    env.mcp.responses[("list_freelancer_proposals", "list")] = {
        "proposals": [{"status": "Hired", "job_id": "engaged-hired"}]
    }
    await env.service.maintenance()
    assert env.db.get_kv("stop_loss_base") == "16"
    assert env.db.get_kv("paused") != "1"


async def test_a_repeated_engagement_does_not_reset_the_stop_loss_base(env) -> None:
    make_sent(env.db, "engaged-repeat", connects=1)
    env.mcp.responses[("list_freelancer_proposals", "list")] = {
        "proposals": [{"status": "Hired", "job_id": "engaged-repeat"}]
    }
    assert await env.service.sync_outcomes() is True
    assert await env.service.sync_outcomes() is False


async def test_stop_loss_fires_when_the_only_engagement_is_old(env) -> None:
    old = datetime.now(UTC) - timedelta(days=60)
    make_sent(env.db, "engaged-old", connects=1, sent_at=old)
    env.mcp.responses[("list_freelancer_proposals", "list")] = {
        "proposals": [{"status": "Hired", "job_id": "engaged-old"}]
    }
    await env.service.maintenance()
    assert env.db.get_kv("stop_loss_base") == "1"
    for index in range(15):
        make_sent(env.db, f"after-engagement-{index}", connects=1)
    await env.service.maintenance()
    assert env.db.get_kv("paused") == "1"


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("es", "Stop-loss: 3 propuestas sin respuesta"),
        ("en", "Stop-loss: 3 proposals with no reply"),
    ],
)
async def test_stop_loss_says_the_configured_number(env, language, text) -> None:
    env.settings.ui_language = language
    env.service.rubric.raw["limits"]["stop_loss_proposals"] = 3
    old = datetime.now(UTC) - timedelta(days=60)
    for index in range(3):
        make_sent(env.db, f"unanswered-{index}", connects=1, sent_at=old)
    await env.service.maintenance()
    assert any(text in message for message in env.notifier.messages)


async def test_stop_loss_pauses_and_reanudar_resets(env) -> None:
    old = datetime.now(UTC) - timedelta(days=60)
    for index in range(15):
        make_sent(env.db, f"unanswered-{index}", connects=1, sent_at=old)
    await env.service.maintenance()
    assert env.db.get_kv("paused") == "1"
    assert any("Stop-loss" in message for message in env.notifier.messages)
    env.service.set_paused(False)
    assert env.db.get_kv("stop_loss_base") == "15"
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == "preview_ready"


async def test_live_create_sends_estimated_duration(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    create = next(
        args for tool, args in env.mcp.calls if tool == "upwork__manage_proposals"
    )
    assert create["params"]["estimated_duration"] == "1_to_3_months"


async def test_create_retries_with_application_method(env) -> None:
    env.settings.mode = "live"
    responses = [
        {
            "status": "preview",
            "type": "proposal",
            "preview_id": "pv-a",
            "expires_at": "2099-01-01T00:00:00Z",
            "preview": {"application_method_required": True},
        },
        proposal_preview("pv-b"),
    ]

    def responder(arguments):
        return responses.pop(0)

    env.mcp.responses[("manage_proposals", "create")] = responder
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.preview_id == "pv-b"
    assert env.mcp.count("manage_proposals") == 2
    second = [
        args for tool, args in env.mcp.calls if tool == "upwork__manage_proposals"
    ][-1]
    assert second["params"]["application_method"] == "cover_letter"


@pytest.mark.parametrize(
    ("response", "needle"),
    [
        ({"preview": {"ai_interview_only": True}}, "entrevista"),
        ({"preview": {"milestones_required": True}}, "milestones"),
    ],
)
async def test_create_requires_cannot_be_applied(env, response, needle) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = response
    lead = await _ingest(env)
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "discarded"
    assert needle in (result.discard_reason or "")
    assert env.mcp.count("confirm_preview") == 0


async def test_edit_rejects_offplatform_contact(env) -> None:
    lead = await _ingest(env)
    with pytest.raises(ServiceError):
        await env.service.apply_edit(lead.id, "Escribeme a me@example.com")


async def test_search_summary_counts_every_outcome(env) -> None:
    use_upwork(env)
    make_sent(env.db, "seen")
    jobs = [
        job_raw(id="filter-conn", connects_cost=21),
        job_raw(id="filter-rate", job_type="hourly", budget="$20.00-$22.00/hr"),
        job_raw(id="filter-budget", budget="$40.00"),
        job_raw(id="score-discard", title="Titulo Del Descarte"),
        job_raw(id="stored"),
        job_raw(id="digest"),
        job_raw(id="card", title="Titulo De La Tarjeta"),
        job_raw(id="error"),
        job_raw(id="seen"),
    ]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": jobs}
    scores = {
        "score-discard": score_payload(discard_reason="motivo del LLM"),
        "stored": score_payload(autonomy=0, fit=0),
        "digest": score_payload(autonomy=5, fit=5),
        "card": score_payload(),
    }

    def fake_score(rubric, job, **kwargs):
        if job["job_id"] == "error":
            raise LlmError("boom")
        return scores[job["job_id"]]

    env.llm.score = fake_score

    await env.service.search_query("python")

    assert env.service.last_search_summary == (
        "Búsqueda «python»: 9 ofertas · 1 ya vistas · 3 descartadas por filtros "
        "(Connects > 20: 1, tarifa < 25 USD/h: 1, presupuesto < 50 USD: 1) · "
        "1 descartada al puntuar · 1 bajo 50 · 1 al resumen diario · "
        "1 tarjetas · 1 con error."
    )
    assert "Titulo" not in env.service.last_search_summary
    assert env.service.search_worth_telling is True


async def test_search_summary_with_zero_results(env) -> None:
    use_upwork(env)
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    await env.service.search_query("python")

    assert env.service.last_search_summary == (
        "Búsqueda «python»: 0 ofertas · 0 ya vistas · 0 descartadas por filtros · "
        "0 descartada al puntuar · 0 bajo 50 · 0 al resumen diario · "
        "0 tarjetas · 0 con error."
    )
    assert env.service.search_worth_telling is False


def test_empty_scan_is_not_worth_telling() -> None:
    assert search_worth_telling([SearchStats(digest=2, stored=1, errors=1)]) is False
    assert search_worth_telling([SearchStats(carded=1)]) is True


async def test_saved_search_summary_one_line_each(env) -> None:
    env.service.searches = [
        {"name": "python", "query": "python"},
        {"name": "fastapi", "query": "fastapi"},
    ]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}

    await env.service.run_searches()

    summary = env.service.last_search_summary or ""
    lines = summary.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("Búsqueda «python»:")
    assert lines[1].startswith("Búsqueda «fastapi»:")
    assert env.service.search_worth_telling is False


async def test_live_prepare_keeps_top_level_preview_id(env) -> None:
    env.settings.mode = "live"
    preview_id = "6f1c0e2a-4b7d-4e1a-9c2f-111111111111"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview(
        preview_id,
        expires_at="2026-12-13T18:18:26Z",
        connects_cost=18,
        connects_balance=164,
        charged_amount=50,
    )
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.status == "preview_ready"
    assert prepared.preview_id == preview_id
    assert prepared.preview["expires_at"] == "2026-12-13T18:18:26Z"
    assert prepared.preview["connects_cost"] == 18
    assert prepared.connects_cost == 18
    stored = env.db.get_lead(lead.id)
    assert stored is not None
    assert stored.preview_id == preview_id
    assert stored.preview["expires_at"] == "2026-12-13T18:18:26Z"


async def test_live_prepare_accepts_nested_preview_id(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = {
        "preview": {
            "preview_id": "pv-nested",
            "expires_at": "2099-01-01T00:00:00Z",
            "connects_cost": 8,
        }
    }
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    assert prepared.preview_id == "pv-nested"
    assert prepared.preview["expires_at"] == "2099-01-01T00:00:00Z"


async def test_live_prepare_without_preview_id_stays_carded(env, caplog) -> None:
    caplog.set_level(logging.INFO)
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = {
        "status": "preview",
        "next_step": "Upwork no generó el borrador; revisa los términos.",
        "type": "proposal",
        "trace_id": "trace-1",
        "message": "sin id",
        "params": {"cover_letter": "CARTA SECRETA"},
        "review_fields": {},
        "preview": {
            "connects_cost": 18,
            "preview_text": "TEXTO SECRETO",
            "token": "TOKEN SECRETO",
        },
    }
    lead = await _ingest(env)
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "carded"
    assert env.db.get_lead(lead.id).status == "carded"
    assert env.mcp.count("confirm_preview") == 0
    buttons = env.notifier.buttons[-1]
    assert not buttons
    assert "Confirmar" not in env.notifier.messages[-1]
    assert (
        env.notifier.messages[-1]
        == "Upwork no generó el borrador; revisa los términos."
    )
    logged = " ".join(record.message for record in caplog.records)
    assert "keys=" in logged
    for key in ("status", "type", "trace_id", "params", "preview"):
        assert key in logged
    for secret in ("CARTA SECRETA", "TEXTO SECRETO", "TOKEN SECRETO"):
        assert secret not in caplog.text
        assert secret not in env.notifier.messages[-1]


async def test_confirm_expired_preview_does_not_call_upwork(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview(
        "pv-1", expires_at="2026-12-13T18:18:26Z"
    )
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    env.service.clock = lambda: datetime(2026, 12, 13, 18, 30, tzinfo=UTC)
    result = await env.service.confirm(lead.id, 42)
    assert result.status == "carded"
    assert env.db.get_lead(lead.id).status == "carded"
    assert env.mcp.count("confirm_preview") == 0
    assert (
        env.notifier.messages[-1]
        == "La vista previa de Upwork caducó; pulsa Preparar envío de nuevo."
    )
    assert env.notifier.buttons[-1] == [[("Preparar envío", f"prepare:{lead.id}")]]


@pytest.mark.parametrize("message", ["preview expired", "Preview not found"])
async def test_confirm_upwork_expired_error_returns_to_carded(
    env, message: str
) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    env.mcp.responses[("confirm_preview", "confirm")] = McpToolError(
        {"error_code": "BAD_REQUEST", "message": message}
    )
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    result = await env.service.confirm(lead.id, 42)
    await env.service.confirm(lead.id, 42)
    assert result.status == "carded"
    assert env.db.get_lead(lead.id).status == "carded"
    assert env.mcp.count("confirm_preview") == 1
    assert (
        env.notifier.messages[-2]
        == "La vista previa de Upwork caducó; pulsa Preparar envío de nuevo."
    )
    assert env.notifier.buttons[-2] == [[("Preparar envío", f"prepare:{lead.id}")]]


async def test_prepare_again_while_preview_ready_skips_mcp(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    again = await env.service.prepare(lead.id, 42)
    assert again.status == "preview_ready"
    assert env.mcp.count("manage_proposals") == 1
    assert (
        env.notifier.messages[-1]
        == "Ya está preparado; usa los botones del último mensaje."
    )


async def test_amount_edit_invalidates_upwork_preview(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42, payment_mode="by_project")
    prepared = env.db.get_lead(lead.id)
    assert prepared.preview_id == "pv-1"
    token = env.notifier.buttons[-1][0][0][1].split(":")[2]

    await env.service.apply_edit(lead.id, "monto 640")

    updated = env.db.get_lead(lead.id)
    assert updated.status == "carded"
    assert updated.preview_id is None
    assert updated.preview == {}
    assert updated.charged_amount == 640
    assert "ya no sirve" in env.notifier.messages[-1]
    assert env.notifier.buttons[-1] == [[("Preparar envío", f"prepare:{lead.id}")]]
    with pytest.raises(ServiceError, match="vista previa más reciente"):
        await env.service.confirm(lead.id, 42, preview_token=token)
    assert env.mcp.count("confirm_preview") == 0

    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-2")
    await env.service.prepare(lead.id, 42, payment_mode="by_project")
    create = [
        args
        for tool, args in env.mcp.calls
        if tool == "upwork__manage_proposals" and args.get("action") == "create"
    ][-1]
    assert create["params"]["charged_amount"] == 640
    assert env.db.get_lead(lead.id).preview_id == "pv-2"


async def test_letter_edit_invalidates_upwork_preview(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42, payment_mode="by_project")
    token = env.notifier.buttons[-1][0][0][1].split(":")[2]

    await env.service.apply_edit(lead.id, "Nueva carta breve")

    updated = env.db.get_lead(lead.id)
    assert updated.status == "carded"
    assert updated.preview_id is None
    assert updated.preview == {}
    assert "ya no sirve" in env.notifier.messages[-1]
    with pytest.raises(ServiceError, match="vista previa más reciente"):
        await env.service.confirm(lead.id, 42, preview_token=token)
    assert env.mcp.count("confirm_preview") == 0


async def test_back_to_back_confirm_calls_preview_once(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    await env.service.confirm(lead.id, 42)
    await env.service.confirm(lead.id, 42)
    assert env.mcp.count("confirm_preview") == 1
    assert env.db.get_lead(lead.id).status == "sent"
    assert env.notifier.messages[-1] == "Ya se envió."


async def test_confirm_while_sending_does_not_call_preview(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview("pv-1")
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}
    lead = await _ingest(env)
    prepared = await env.service.prepare(lead.id, 42)
    prepared.status = "sending"
    prepared.idempotency_key = "used"
    env.db.update_lead(prepared)
    result = await env.service.confirm(lead.id, 42)
    assert result.status == "sending"
    assert env.mcp.count("confirm_preview") == 0
    assert env.notifier.messages[-1] == "Ya se envió."


async def test_cancel_when_not_preview_ready_keeps_status(env) -> None:
    lead = await _ingest(env)
    assert lead.status == "carded"
    result = await env.service.cancel(lead.id)
    assert result.status == "carded"
    assert env.db.get_lead(lead.id).status == "carded"
    assert env.notifier.messages[-1] == "Ese lead ya no está en vista previa."


async def test_cancel_preview_ready_returns_to_carded(env) -> None:
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42)
    result = await env.service.cancel(lead.id)
    assert result.status == "carded"
    assert env.notifier.messages[-1] == "Envío cancelado."


async def test_charged_amount_comes_from_pricing_not_llm(env) -> None:
    env.llm.draft_data["proposed_charged_amount"] = 999
    env.llm.score_data["estimated_hours"] = 14
    lead = await _ingest(env, budget="$25.00-$29.00/hr", job_type="hourly")
    stored = env.db.get_lead(lead.id)
    assert stored.charged_amount == 29
    assert stored.meta["amount_reason"]
    assert "Monto propuesto: 29" in env.service.render_card(stored)
    assert env.llm.draft_jobs[-1]["pricing"]["small_job"] is True
    assert env.llm.draft_jobs[-1]["pricing"]["amount"] == 29


async def test_discard_twice_changes_status_once(env, monkeypatch) -> None:
    lead = Lead(id=None, source="upwork", job_id="discard-twice", status="carded")
    env.db.add_lead(lead)
    changes: list[tuple[str, str]] = []
    original = env.db.set_status

    def spy(target: Lead, new_status: str) -> Lead:
        changes.append((target.status, new_status))
        return original(target, new_status)

    monkeypatch.setattr(env.db, "set_status", spy)

    first = await env.service.discard(lead.id)
    second = await env.service.discard(lead.id)

    assert first.outcome == "discarded"
    assert first.lead.status == "discarded"
    assert second.outcome == "already_discarded"
    assert second.lead.status == "discarded"
    assert changes == [("carded", "discarded")]
    assert env.db.get_lead(lead.id).status == "discarded"


async def test_discard_sent_lead_is_refused(env) -> None:
    lead = Lead(id=None, source="upwork", job_id="discard-sent", status="sent")
    env.db.add_lead(lead)

    result = await env.service.discard(lead.id)

    assert result.outcome == "protected"
    assert result.lead.status == "sent"
    assert env.db.get_lead(lead.id).status == "sent"


async def test_discard_unknown_status_raises_service_error(env) -> None:
    lead = Lead(id=None, source="upwork", job_id="discard-unknown", status="weird")
    env.db.add_lead(lead)

    with pytest.raises(ServiceError) as error:
        await env.service.discard(lead.id)
    assert str(error.value) == "no se puede descartar un lead en estado weird"


async def test_contact_rejection_stores_both_attempts_encrypted(env) -> None:
    env.llm.draft_data = draft_payload(
        cover_letter="Hola, llámame al +56 9 1234 5678 y conversamos."
    )
    lead = await _ingest(env)

    assert lead.status == "error"
    assert env.llm.draft_calls == 2
    rows = env.db.list_rejected_drafts(lead_id=lead.id)
    assert [row.attempt for row in rows] == [2, 1]
    assert [row.kind for row in rows] == ["phone", "phone"]
    assert rows[0].fragment == "+56 9 1234 5678"
    assert rows[0].reason and "teléfono" in rows[0].reason
    assert b"+56 9 1234 5678" not in rows[0].draft_blob
    decoded = json.loads(env.crypto.decrypt(rows[0].draft_blob))
    assert decoded["cover_letter"] == env.llm.draft_data["cover_letter"]
    assert decoded["proposed_charged_amount"] == 500
    message = env.notifier.messages[-1]
    assert "contacto externo" in message
    assert "teléfono" in message
    assert "+56 9 1234 5678" in message
    assert "+56 9 1234 5678" in (lead.last_error or "")


async def test_validation_failure_stores_rejected_draft(env) -> None:
    env.llm.draft_data = draft_payload(cover_letter="")
    lead = await _ingest(env)

    assert lead.status == "error"
    rows = env.db.list_rejected_drafts(lead_id=lead.id)
    assert len(rows) == 1
    assert rows[0].attempt == 1
    assert rows[0].kind == "validation"
    assert rows[0].reason and "cover_letter" in rows[0].reason
    decoded = json.loads(env.crypto.decrypt(rows[0].draft_blob))
    assert decoded["proposed_charged_amount"] == 500


async def test_unexpected_validation_error_stores_draft(env, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("ronin.service.drafting.validate_draft", boom)
    lead = await _ingest(env)

    assert lead.status == "error"
    rows = env.db.list_rejected_drafts(lead_id=lead.id)
    assert len(rows) == 1
    assert rows[0].kind == "unexpected"
    assert rows[0].reason == "boom"
    decoded = json.loads(env.crypto.decrypt(rows[0].draft_blob))
    assert decoded["cover_letter"]


async def test_rejected_draft_store_failure_does_not_break_draft_flow(
    env, monkeypatch, caplog
) -> None:
    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(env.db, "store_rejected_draft", boom)
    env.llm.draft_data = draft_payload(cover_letter="Escríbeme a persona@example.com")
    lead = await _ingest(env)

    assert lead.status == "error"
    assert env.llm.draft_calls == 2
    assert any("contacto externo" in message for message in env.notifier.messages)
    assert "disk full" in caplog.text


async def test_maintenance_purges_rejected_drafts_after_30_days(env) -> None:
    lead = await _ingest(env)
    now = datetime.now(UTC)
    env.db.store_rejected_draft(
        lead.id, 1, "phone", "viejo", "+1", b"old", now - timedelta(days=31)
    )
    env.db.store_rejected_draft(
        lead.id, 1, "phone", "nuevo", "+2", b"new", now - timedelta(days=29)
    )
    await env.service.maintenance()
    rows = env.db.list_rejected_drafts(lead_id=lead.id)
    assert [row.reason for row in rows] == ["nuevo"]


async def test_sharing_error_lead_url_redrafts_it(env, monkeypatch) -> None:
    env.llm.draft_data = draft_payload(cover_letter="Escríbeme a persona@example.com")
    lead = await _ingest(env)
    assert lead.status == "error"

    env.llm.draft_data = draft_payload(
        cover_letter="Hola, puedo entregar esto con Python y FastAPI."
    )

    async def fake_get_job(url: str, *, paced: bool = False) -> dict:
        return job_raw()

    monkeypatch.setattr(env.upwork, "get_job", fake_get_job)
    redone = await env.service.ingest_link("https://www.upwork.com/jobs/~1234567890")

    assert redone.id == lead.id
    assert redone.status == "carded"
    assert redone.cover_letter and "persona@example.com" not in redone.cover_letter
    assert len(env.db.list_leads()) == 1
    stored = env.db.get_lead(lead.id)
    assert stored is not None and stored.status == "carded"


async def test_sharing_error_lead_that_fails_again_stays_error(
    env, monkeypatch
) -> None:
    env.llm.draft_data = draft_payload(cover_letter="Escríbeme a persona@example.com")
    lead = await _ingest(env)
    assert lead.status == "error"

    async def fake_get_job(url: str, *, paced: bool = False) -> dict:
        return job_raw()

    monkeypatch.setattr(env.upwork, "get_job", fake_get_job)
    again = await env.service.ingest_link("https://www.upwork.com/jobs/~1234567890")

    assert again.id == lead.id
    assert again.status == "error"
    assert len(env.db.list_rejected_drafts(lead_id=lead.id)) == 4


async def test_saved_search_follows_cursor_until_page_limit(env) -> None:
    env.service.search_defaults = {}
    env.service.searches = [{"name": "python", "query": "python", "pages": 2}]
    pages = [
        {
            "jobs": [{"id": "1"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
        {
            "jobs": [{"id": "2"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "c2"},
        },
    ]
    env.mcp.responses[("find_jobs", "search")] = lambda arguments: pages.pop(0)
    env.mcp.responses[("find_jobs", "get")] = lambda arguments: job_raw(
        id=arguments["params"]["id"]
    )
    env.llm.score = lambda rubric, job, **kwargs: score_payload()

    await env.service.run_searches()

    searches = [
        arguments
        for tool, arguments in env.mcp.calls
        if tool == "upwork__find_jobs" and arguments.get("action") == "search"
    ]
    assert len(searches) == 2
    assert "cursor" not in searches[0]["params"]
    assert searches[1]["params"]["cursor"] == "c1"
    assert searches[0]["params"]["limit"] == 10


async def test_saved_search_stops_on_empty_page_before_page_limit(env) -> None:
    env.service.search_defaults = {}
    env.service.searches = [{"name": "python", "query": "python", "pages": 3}]
    pages = [
        {
            "jobs": [{"id": "1"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
        {"jobs": [], "pageInfo": {"hasNextPage": True, "endCursor": "c2"}},
    ]
    env.mcp.responses[("find_jobs", "search")] = lambda arguments: pages.pop(0)
    env.mcp.responses[("find_jobs", "get")] = lambda arguments: job_raw(
        id=arguments["params"]["id"]
    )
    env.llm.score = lambda rubric, job, **kwargs: score_payload()

    await env.service.run_searches()

    searches = [
        arguments
        for tool, arguments in env.mcp.calls
        if tool == "upwork__find_jobs" and arguments.get("action") == "search"
    ]
    assert len(searches) == 2


def test_saved_search_page_limit_is_three() -> None:
    assert search_pages({"pages": 9}) == 3
    assert search_pages({"pages": True}) == 1
    assert search_pages({}) == 1


async def test_smart_search_action_uses_smart_params_and_omits_proposals_max(
    env,
) -> None:
    env.service.search_defaults = {"verified_payment_only": True, "proposals_max": 30}
    env.service.searches = [
        {
            "name": "best",
            "action": "smart_search",
            "mode": "best_match",
            "days_posted": 3,
            "pages": 2,
            "limit": 50,
        }
    ]
    env.mcp.responses[("find_jobs", "smart_search")] = {
        "recommendations": [],
        "pageInfo": {"hasNextPage": False},
    }

    await env.service.run_searches()

    calls = [
        arguments for tool, arguments in env.mcp.calls if tool == "upwork__find_jobs"
    ]
    assert len(calls) == 1
    assert calls[0]["action"] == "smart_search"
    assert calls[0]["params"] == {
        "mode": "best_match",
        "days_posted": 3,
        "verified_payment_only": True,
        "limit": 10,
    }


async def test_search_skips_saturated_rows_and_counts_them(env) -> None:
    env.service.search_defaults = {"proposals_max": 30}
    env.service.searches = [{"name": "python", "query": "python"}]
    env.mcp.responses[("find_jobs", "search")] = {
        "jobs": [
            {"id": "wide", "title": "x", "proposals_tier": "50+"},
            {"id": "above", "title": "y", "proposals_tier": "31 to 50"},
            {"id": "boundary", "title": "b", "proposals_tier": "30 to 50"},
            {"id": "unknown", "title": "z", "proposals_tier": "weird"},
            {"id": "ok", "title": "w", "proposals_tier": "5 to 10"},
        ]
    }

    async def fake_get_job(job_id, *, paced=False):
        return job_raw(id=job_id)

    env.upwork.get_job = fake_get_job
    env.llm.score = lambda rubric, job, **kwargs: score_payload()

    await env.service.run_searches()

    assert env.db.find_lead("upwork", "wide") is None
    assert env.db.find_lead("upwork", "above") is None
    assert env.db.find_lead("upwork", "boundary") is not None
    assert env.db.find_lead("upwork", "ok") is not None
    assert env.db.find_lead("upwork", "unknown") is not None
    assert "2 descartadas por saturación" in (env.service.last_search_summary or "")


async def test_already_seen_jobs_count_as_seen_before_saturation(env) -> None:
    await env.service.ingest_job(
        job_raw(id="seen", proposals_tier="5 to 10"), source="upwork"
    )
    env.service.search_defaults = {"proposals_max": 30}
    env.service.searches = [{"name": "python", "query": "python"}]
    env.mcp.responses[("find_jobs", "search")] = {
        "jobs": [{"id": "seen", "title": "x", "proposals_tier": "50+"}]
    }

    await env.service.run_searches()

    summary = env.service.last_search_summary or ""
    assert "1 ya vistas" in summary
    assert "saturación" not in summary


async def test_paged_search_logs_missing_cursor_keys_once(env, caplog) -> None:
    env.service.search_defaults = {}
    env.service.searches = [{"name": "paged", "query": "python", "pages": 2}]
    env.mcp.responses[("find_jobs", "search")] = {"jobs": [job_raw(id="page-1")]}
    env.mcp.responses[("find_jobs", "get")] = job_raw(id="page-1")

    with caplog.at_level("INFO"):
        await env.service.run_searches()

    assert caplog.text.count("sin cursor") == 1
    assert "claves=jobs" in caplog.text
    assert "Python automation" not in caplog.text


async def test_card_notifier_failure_does_not_abort_the_run(env) -> None:
    env.service.notifier = FlakyNotifier()

    first = await _ingest(env, id="1234567891")
    second = await _ingest(env, id="1234567892")

    assert first.status == "carded"
    assert second.status == "carded"
    assert env.service.notifier.notices == [
        f"No pude entregar la tarjeta del lead {first.id}: RuntimeError. "
        "La reintento en la próxima búsqueda."
    ]
    assert env.db.latest_message_lead() == second.id
    pending = env.db.carded_leads_without_message(
        datetime.now(UTC) - timedelta(hours=72)
    )
    assert [lead.id for lead in pending] == [first.id]


async def test_card_notice_failure_is_swallowed(env) -> None:
    env.service.notifier = FlakyNotifier(fail_notice=True)

    lead = await _ingest(env)

    assert lead.status == "carded"
    assert len(env.service.notifier.notices) == 1
    assert env.db.latest_message_lead() is None


async def test_redeliver_cards_resends_pending_card_with_buttons(env) -> None:
    lead = await _carded_lead(env, "2001", when=datetime.now(UTC) - timedelta(hours=1))

    sent = await env.service.redeliver_cards()

    assert [item.id for item in sent] == [lead.id]
    assert len(env.notifier.messages) == 1
    assert env.notifier.buttons[0] is not None
    callbacks = [data for row in env.notifier.buttons[0] for _label, data in row]
    assert f"prepare:{lead.id}" in callbacks
    assert env.db.latest_message_lead() == lead.id


async def test_redeliver_cards_skips_lead_with_message(env) -> None:
    lead = await _carded_lead(env, "2002", when=datetime.now(UTC) - timedelta(hours=1))
    env.db.record_message(555, lead.id, datetime.now(UTC))

    sent = await env.service.redeliver_cards()

    assert sent == []
    assert env.notifier.messages == []


async def test_redeliver_cards_skips_lead_outside_window(env) -> None:
    await _carded_lead(env, "2003", when=datetime.now(UTC) - timedelta(hours=73))

    sent = await env.service.redeliver_cards()

    assert sent == []
    assert env.notifier.messages == []


async def test_redeliver_cards_survives_one_failure(env) -> None:
    now = datetime.now(UTC)
    first = await _carded_lead(env, "2004", when=now - timedelta(hours=2))
    second = await _carded_lead(env, "2005", when=now - timedelta(hours=1))
    env.service.notifier = FlakyNotifier()

    sent = await env.service.redeliver_cards()

    assert [item.id for item in sent] == [second.id]
    assert env.service.notifier.notices == []
    assert env.db.latest_message_lead() == second.id
    pending = env.db.carded_leads_without_message(now - timedelta(hours=72))
    assert [lead.id for lead in pending] == [first.id]


async def test_redeliver_cards_skips_while_search_lock_is_held(env, caplog) -> None:
    lead = await _carded_lead(env, "2006", when=datetime.now(UTC) - timedelta(hours=1))

    with caplog.at_level("INFO"):
        async with env.service._search_lock:
            sent = await env.service.redeliver_cards()

    assert sent == []
    assert env.notifier.messages == []
    assert env.db.latest_message_lead() is None
    assert f"lead_ids=[{lead.id}]" in caplog.text


async def test_redeliver_cards_skips_recent_lead_during_grace(env) -> None:
    await _carded_lead(env, "2008", when=datetime.now(UTC) - timedelta(minutes=5))

    sent = await env.service.redeliver_cards()

    assert sent == []
    assert env.notifier.messages == []


async def test_redeliver_cards_resends_lead_past_grace(env) -> None:
    lead = await _carded_lead(
        env, "2009", when=datetime.now(UTC) - timedelta(minutes=31)
    )

    sent = await env.service.redeliver_cards()

    assert [item.id for item in sent] == [lead.id]


async def test_overlapping_redeliveries_send_each_card_once(env) -> None:
    now = datetime.now(UTC)
    first = await _carded_lead(env, "2010", when=now - timedelta(hours=2))
    second = await _carded_lead(env, "2011", when=now - timedelta(hours=1))
    env.service.notifier = YieldingNotifier()

    results = await asyncio.gather(
        env.service.redeliver_cards(), env.service.redeliver_cards()
    )

    sent_ids = [lead.id for batch in results for lead in batch]
    assert sorted(sent_ids) == sorted([first.id, second.id])
    assert len(env.service.notifier.messages) == 2


async def test_send_invite_or_card_records_lane_carded_at_before_send(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="2012",
        status="carded",
        decision=REPUTATION_LANE,
        meta={"lane": REPUTATION_LANE},
    )
    env.db.add_lead(lead)
    env.service.notifier = FlakyNotifier()

    with pytest.raises(RuntimeError):
        await env.service._send_invite_or_card(lead, invited=False)

    assert env.db.get_lead(lead.id).meta.get("lane_carded_at") is not None


async def test_redeliver_cards_backfills_lane_carded_at(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="2013",
        status="carded",
        decision=REPUTATION_LANE,
        meta={"lane": REPUTATION_LANE},
    )
    env.db.add_lead(lead)
    env.db.connection.execute(
        "UPDATE leads SET updated_at=? WHERE id=?",
        ((datetime.now(UTC) - timedelta(hours=1)).isoformat(), lead.id),
    )
    env.db.connection.commit()

    sent = await env.service.redeliver_cards()

    assert [item.id for item in sent] == [lead.id]
    assert env.db.get_lead(lead.id).meta.get("lane_carded_at") is not None


class _MutatingNotifier:
    def __init__(self, env, callback) -> None:
        self.env = env
        self.callback = callback
        self.messages: list[str] = []

    async def send(self, text: str, buttons=None, url_buttons=None) -> int:
        await asyncio.sleep(0)
        self.messages.append(text)
        self.callback()
        return 2000 + len(self.messages)


async def test_redeliver_cards_skips_lead_discarded_during_redelivery(env) -> None:
    now = datetime.now(UTC)
    first = await _carded_lead(env, "2014", when=now - timedelta(hours=2))
    second = await _carded_lead(env, "2015", when=now - timedelta(hours=1))

    def discard_second() -> None:
        fresh = env.db.get_lead(second.id)
        fresh.status = "discarded"
        fresh.decision = "discard"
        env.db.update_lead(fresh)

    env.service.notifier = _MutatingNotifier(env, discard_second)

    sent = await env.service.redeliver_cards()

    assert [item.id for item in sent] == [first.id]
    assert len(env.service.notifier.messages) == 1
    assert env.db.get_lead(second.id).status == "discarded"
    assert env.db.latest_message_lead() == first.id


async def test_send_card_keeps_status_changed_during_its_own_send(env) -> None:
    lead = await _carded_lead(env, "2016")
    lead.meta["invited"] = True
    lead.meta["invite_card_pending"] = True
    env.db.update_lead(lead)

    def discard_lead() -> None:
        fresh = env.db.get_lead(lead.id)
        fresh.status = "discarded"
        fresh.decision = "discard"
        env.db.update_lead(fresh)

    env.service.notifier = _MutatingNotifier(env, discard_lead)

    await env.service._send_card(env.db.get_lead(lead.id))

    fresh = env.db.get_lead(lead.id)
    assert fresh.status == "discarded"
    assert fresh.decision == "discard"
    assert fresh.meta["invite_card_pending"] is False


async def test_send_card_non_invited_keeps_invite_upgrade_pending(env) -> None:
    lead = await _carded_lead(env, "2017")

    def upgrade_invite() -> None:
        fresh = env.db.get_lead(lead.id)
        fresh.meta["invited"] = True
        fresh.meta["invite_card_pending"] = True
        env.db.update_lead(fresh)

    env.service.notifier = _MutatingNotifier(env, upgrade_invite)

    await env.service._send_card(env.db.get_lead(lead.id))

    fresh = env.db.get_lead(lead.id)
    assert fresh.meta["invite_card_pending"] is True


async def test_send_card_does_not_add_invite_pending_to_meta(env) -> None:
    lead = await _carded_lead(env, "2018")
    env.service.notifier = YieldingNotifier()

    await env.service._send_card(lead)

    assert "invite_card_pending" not in lead.meta
