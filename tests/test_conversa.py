from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from ronin.cli import main
from ronin.db import Database
from ronin.llm import LlmError
from ronin.models import Lead
from ronin.service import ServiceError
from tests.conftest import draft_payload, job_raw, score_payload


def preview(
    preview_id: str = "pv-1",
    *,
    expires_at: str = "2099-01-01T00:00:00Z",
    **body: object,
) -> dict:
    payload: dict[str, object] = {
        "connects_cost": 8,
        "connects_balance": 90,
        "charged_amount": 200,
        "can_apply": True,
        "boost": {"suggested_bid": 999},
    }
    payload.update(body)
    return {
        "status": "preview",
        "type": "proposal",
        "preview_id": preview_id,
        "expires_at": expires_at,
        "preview": payload,
    }


async def _ingest(env, **overrides) -> Lead:
    return await env.service.ingest_job(job_raw(**overrides), source="upwork")


# ----------------------------------------------------------------------
# 1. Términos de pago
# ----------------------------------------------------------------------
async def test_fixed_job_draft_proposes_milestones(env) -> None:
    lead = await _ingest(env)
    assert lead.milestones
    assert len(lead.milestones) == 2
    total = sum(item["amount"] for item in lead.milestones)
    assert round(total, 2) == round(lead.charged_amount, 2)
    assert [item["description"] for item in lead.milestones] == [
        "Research and confirm the integration scope",
        "Deliver the tested API and handover notes",
    ]
    assert "Milestones" in env.notifier.messages[0]
    stored = env.db.get_lead(lead.id)
    assert stored.milestones == lead.milestones


async def test_fixed_job_without_draft_milestones_falls_back_in_spanish(
    env,
) -> None:
    env.llm.draft_data = draft_payload(milestones=[])
    lead = await _ingest(env)
    assert [item["description"] for item in lead.milestones] == [
        "Primer tramo verificable",
        "Entrega final",
    ]
    assert round(sum(item["amount"] for item in lead.milestones), 2) == 500


async def test_start_prepare_asks_payment_choice_for_fixed_job(env) -> None:
    env.settings.mode = "live"
    lead = await _ingest(env)
    result = await env.service.start_prepare(lead.id, 42)
    assert result.status == "carded"
    assert env.mcp.count("manage_proposals") == 0
    message = env.notifier.messages[-1]
    assert "milestones" in message.lower()
    for item in lead.milestones:
        assert item["description"] in message
    assert env.notifier.buttons[-1] == [
        [
            ("Por milestones", f"terms:{lead.id}:by_milestone"),
            ("Por proyecto", f"terms:{lead.id}:by_project"),
        ]
    ]


async def test_hourly_job_skips_payment_choice(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = preview()
    lead = await _ingest(env, job_type="hourly", budget="$45.00-$60.00/hr")
    result = await env.service.start_prepare(lead.id, 42)
    assert result.status == "preview_ready"
    assert env.mcp.count("manage_proposals") == 1


async def test_prepare_by_project_creates_without_milestones(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = preview()
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42, payment_mode="by_project")
    create = next(
        args for tool, args in env.mcp.calls if tool == "upwork__manage_proposals"
    )
    assert create["params"]["payment_mode"] == "by_project"
    assert "milestones" not in create["params"]
    assert env.db.get_lead(lead.id).payment_mode == "by_project"


async def test_prepare_by_milestone_sends_proposed_split(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = preview()
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42, payment_mode="by_milestone")
    create = next(
        args for tool, args in env.mcp.calls if tool == "upwork__manage_proposals"
    )
    assert create["params"]["payment_mode"] == "by_milestone"
    assert create["params"]["milestones"] == lead.milestones


async def test_prepare_shows_upwork_next_step_when_terms_required(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = {
        "status": "terms_required",
        "next_step": "Pregunta al dueño cómo quiere cobrar.",
        "payment_options": ["by_milestone", "by_project"],
    }
    lead = await _ingest(env)
    result = await env.service.prepare(lead.id, 42)
    assert result.status == "carded"
    assert env.db.get_lead(lead.id).status == "carded"
    assert env.notifier.messages[-1] == "Pregunta al dueño cómo quiere cobrar."
    assert "preview_id" not in env.notifier.messages[-1]


async def test_preview_shows_ask_user_and_confirm_label(env) -> None:
    env.settings.mode = "live"
    ask = (
        "Antes de enviar una propuesta de precio fijo debes aceptar las "
        "condiciones de Dispute Assistance.\n\n¿Do you understand?"
    )
    env.mcp.responses[("manage_proposals", "create")] = preview(
        ask_user=ask,
        payment="By milestone",
        milestones=[{"description": "Avance", "amount": 60}],
    )
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42, payment_mode="by_milestone")
    message = env.notifier.messages[-1]
    assert ask in message
    assert "By milestone" in message
    assert "999" not in message
    labels = [label for row in env.notifier.buttons[-1] for label, _ in row]
    assert "Entiendo y confirmo" in labels


# ----------------------------------------------------------------------
# 2. Hablar con una tarjeta
# ----------------------------------------------------------------------
async def test_message_id_maps_to_lead(env) -> None:
    lead = await _ingest(env)
    when = datetime.now(UTC)
    env.db.record_message(555, lead.id, when)
    assert env.db.lead_for_message(555) == lead.id
    assert env.service.lead_for_reply(555) == lead.id
    assert env.service.lead_for_reply(999) is None


async def test_converse_answers_and_maps_message(env) -> None:
    env.llm.answer_data = {
        "answer": "Sí, se puede armar un scraper.",
        "research_queries": [],
    }
    lead = await _ingest(env)
    await env.service.converse(lead.id, "¿podemos armar un scraper?")
    assert env.llm.answer_calls == 1
    payload = env.llm.answer_payloads[0]
    assert payload["job_text"] == "Build a small async API with FastAPI."
    assert payload["profile"]
    assert "rubric" in payload
    assert payload["current_letter"] == lead.cover_letter
    assert payload["thread"][-1] == {
        "role": "owner",
        "text": "¿podemos armar un scraper?",
    }
    assert env.notifier.messages[-1] == "Sí, se puede armar un scraper."
    assert env.db.lead_for_message(env.notifier.ids[-1]) == lead.id
    assert env.db.get_thread(lead.id) is not None


@pytest.mark.parametrize("status", ["carded", "digest", "stored", "preview_ready"])
async def test_converse_and_apply_on_low_score_lead_any_status(
    env, status: str
) -> None:
    env.llm.score_data = score_payload(autonomy=10, fit=10)
    env.llm.answer_data = {
        "answer": "Puedes elegir por proyecto.",
        "proposal": {"cover_letter": "Nueva carta corta"},
    }
    lead = await _ingest(env)
    assert lead.score < 75
    lead.status = status
    env.db.update_lead(lead)

    await env.service.converse(
        lead.id, "puedo elegir o el cliente solo quiere por milestone?"
    )
    assert env.llm.answer_calls == 1

    await env.service.apply_proposal(lead.id)
    updated = env.db.get_lead(lead.id)
    assert updated.cover_letter.startswith("Nueva carta corta")
    assert updated.status == ("carded" if status == "preview_ready" else status)


async def test_latest_lead_is_the_last_one_shown(env) -> None:
    first = await _ingest(env, id="one")
    second = await _ingest(env, id="two")
    assert env.service.latest_lead() == second.id
    assert first.id != second.id


async def test_converse_without_raw_job_text_says_it_was_purged(env) -> None:
    env.llm.answer_data = {
        "answer": "Ya no tengo el texto del job.",
        "research_queries": [],
    }
    lead = await _ingest(env)
    env.db.purge_raw(datetime.now(UTC) + timedelta(days=1))
    await env.service.converse(lead.id, "¿por qué 68?")
    payload = env.llm.answer_payloads[0]
    assert payload["job_text"] is None
    assert payload["job_text_purged"] is True


async def test_converse_llm_error_is_one_line(env) -> None:
    env.llm.answer_error = LlmError("tiempo agotado")
    lead = await _ingest(env)
    await env.service.converse(lead.id, "¿por qué 68?")
    assert len(env.notifier.messages[-1].splitlines()) == 1
    assert "No pude responder" in env.notifier.messages[-1]


async def test_proposal_button_applies_changes(env) -> None:
    env.llm.answer_data = {
        "answer": "Te propongo una versión más directa.",
        "proposal": {"cover_letter": "Versión nueva y breve", "charged_amount": 150},
    }
    lead = await _ingest(env)
    await env.service.converse(lead.id, "hazla más vendida")
    labels = [label for row in env.notifier.buttons[-1] for label, _ in row]
    assert labels == ["Usar esta versión", "Descartar"]

    await env.service.apply_proposal(lead.id)
    updated = env.db.get_lead(lead.id)
    assert updated.cover_letter.startswith("Versión nueva y breve")
    assert updated.cover_letter.count(env.settings.ai_line.strip()) == 1
    assert updated.charged_amount == 150


async def test_proposal_discard_changes_nothing(env) -> None:
    env.llm.answer_data = {
        "answer": "Te propongo otra cosa.",
        "proposal": {"cover_letter": "Otra versión", "charged_amount": 999},
    }
    lead = await _ingest(env)
    original = lead.cover_letter
    await env.service.converse(lead.id, "súbela")
    await env.service.discard_proposal(lead.id)
    updated = env.db.get_lead(lead.id)
    assert updated.cover_letter == original
    assert updated.charged_amount == lead.charged_amount


async def test_proposal_with_contact_is_not_applied(env) -> None:
    env.llm.answer_data = {
        "answer": "Prueba con esta.",
        "proposal": {"cover_letter": "Escríbeme a me@example.com"},
    }
    lead = await _ingest(env)
    original = lead.cover_letter
    await env.service.converse(lead.id, "mándala")
    await env.service.apply_proposal(lead.id)
    assert env.db.get_lead(lead.id).cover_letter == original
    assert "No apliqué" in env.notifier.messages[-1]


async def test_proposal_with_bad_milestones_is_not_applied(env) -> None:
    env.llm.answer_data = {
        "answer": "Con estos milestones.",
        "proposal": {
            "milestones": [
                {"description": "Uno", "amount": 10},
                {"description": "Dos", "amount": 10},
            ]
        },
    }
    lead = await _ingest(env)
    await env.service.converse(lead.id, "milestones 10/10")
    await env.service.apply_proposal(lead.id)
    assert "No apliqué" in env.notifier.messages[-1]


async def test_preview_ready_goes_back_to_carded_on_apply(env) -> None:
    env.settings.mode = "live"
    env.mcp.responses[("manage_proposals", "create")] = preview()
    env.llm.answer_data = {
        "answer": "Cambio la carta y el monto.",
        "proposal": {"cover_letter": "Nueva carta", "charged_amount": 300},
    }
    lead = await _ingest(env)
    await env.service.prepare(lead.id, 42, payment_mode="by_project")
    prepared = env.db.get_lead(lead.id)
    assert prepared.status == "preview_ready"
    token = env.notifier.buttons[-1][0][0][1].split(":")[2]

    await env.service.converse(lead.id, "cámbiala")
    await env.service.apply_proposal(lead.id)

    updated = env.db.get_lead(lead.id)
    assert updated.status == "carded"
    assert updated.preview_id is None
    assert updated.preview == {}
    assert updated.charged_amount == 300
    assert "ya no sirve" in env.notifier.messages[-1]
    assert env.notifier.buttons[-1] == [[("Preparar envío", f"prepare:{lead.id}")]]
    with pytest.raises(ServiceError, match="vista previa más reciente"):
        await env.service.confirm(lead.id, 42, preview_token=token)
    assert env.mcp.count("confirm_preview") == 0

    env.mcp.responses[("manage_proposals", "create")] = preview("pv-2")
    await env.service.prepare(lead.id, 42, payment_mode="by_project")
    create = [
        args for tool, args in env.mcp.calls if tool == "upwork__manage_proposals"
    ][-1]
    assert create["params"]["charged_amount"] == 300


async def test_apply_edit_amount_rescales_milestones(env) -> None:
    lead = await _ingest(env)
    await env.service.apply_edit(lead.id, "monto 200")
    updated = env.db.get_lead(lead.id)
    assert updated.charged_amount == 200
    assert [item["description"] for item in updated.milestones] == [
        "Research and confirm the integration scope",
        "Deliver the tested API and handover notes",
    ]
    assert [item["amount"] for item in updated.milestones] == [60, 140]
    assert "Milestones reescalados" in env.notifier.messages[-1]


async def test_proposal_amount_rescales_milestones(env) -> None:
    env.llm.answer_data = {
        "answer": "Bajo el monto.",
        "proposal": {"charged_amount": 300},
    }
    lead = await _ingest(env)
    before = [item["description"] for item in lead.milestones]
    await env.service.converse(lead.id, "baja a 300")
    await env.service.apply_proposal(lead.id)
    updated = env.db.get_lead(lead.id)
    assert updated.charged_amount == 300
    assert [item["description"] for item in updated.milestones] == before
    assert round(sum(item["amount"] for item in updated.milestones), 2) == 300
    assert "Milestones reescalados" in env.notifier.messages[-1]


async def test_threads_are_purged_with_raw_text(env) -> None:
    env.llm.answer_data = {"answer": "ok", "research_queries": []}
    lead = await _ingest(env)
    await env.service.converse(lead.id, "hola")
    assert env.db.get_thread(lead.id) is not None
    blob, _ = env.db.get_raw(lead.id)
    env.db.store_raw(lead.id, blob, datetime.now(UTC) - timedelta(hours=25))
    await env.service.maintenance()
    assert env.db.get_thread(lead.id) is None


# ----------------------------------------------------------------------
# 3. Investigación web aparte
# ----------------------------------------------------------------------
async def test_research_button_runs_isolated_prompt_then_answers_again(env) -> None:
    env.llm.answer_data = {
        "answer": "Necesito buscar.",
        "research_queries": ["¿Discogs permite scraping?"],
    }
    lead = await _ingest(env, description="Contrato secreto para Discogs")
    await env.service.converse(lead.id, "¿Discogs permite scraping?")
    labels = [label for row in env.notifier.buttons[-1] for label, _ in row]
    assert labels == ["Buscar: ¿Discogs permite scraping?"]

    await env.service.research(lead.id, 0)
    assert env.llm.research_queries == ["¿Discogs permite scraping?"]
    assert env.llm.answer_calls == 2
    assert any(
        "Discogs usa una API pública" in item["text"]
        for item in env.llm.answer_payloads[-1]["thread"]
    )


async def test_research_refuses_upwork_domains(env) -> None:
    env.llm.answer_data = {
        "answer": "Necesito buscar.",
        "research_queries": ["https://www.upwork.com/jobs/~123"],
    }
    lead = await _ingest(env)
    await env.service.converse(lead.id, "mira este enlace")
    await env.service.research(lead.id, 0)
    assert env.llm.research_calls == 0
    assert "upwork.com" in env.notifier.messages[-1]


def _stored_thread(env, lead) -> dict:
    stored = env.db.get_thread(lead.id)
    return json.loads(env.crypto.decrypt(stored[0]))


async def test_failed_research_still_answers_with_failure_in_thread(env) -> None:
    query = "¿Discogs permite scraping?"
    env.llm.answer_data = {"answer": "Necesito buscar.", "research_queries": [query]}
    lead = await _ingest(env)
    await env.service.converse(lead.id, query)
    env.llm.research_error = LlmError("tiempo de espera agotado")
    env.llm.answer_data = {
        "answer": "No lo pude verificar.",
        "research_queries": [query],
    }

    await env.service.research(lead.id, 0)

    assert env.llm.research_calls == 1
    assert env.llm.answer_calls == 2
    thread = env.llm.answer_payloads[-1]["thread"]
    assert any(
        "No se pudo completar la búsqueda" in item["text"] and query in item["text"]
        for item in thread
    )
    assert (
        env.notifier.messages[-2]
        == "No pude completar la búsqueda; te respondo con lo que tengo."
    )
    assert env.notifier.messages[-1] == "No lo pude verificar."
    assert _stored_thread(env, lead)["pending_research"] == []


async def test_empty_research_findings_trigger_answer_again(env) -> None:
    query = "¿Discogs permite scraping?"
    env.llm.answer_data = {"answer": "Necesito buscar.", "research_queries": [query]}
    lead = await _ingest(env)
    await env.service.converse(lead.id, query)
    env.llm.research_data = {"findings": "", "sources": []}
    env.llm.answer_data = {"answer": "No tengo datos.", "research_queries": [query]}

    await env.service.research(lead.id, 0)

    assert env.llm.answer_calls == 2
    assert (
        env.notifier.messages[-2]
        == "No pude completar la búsqueda; te respondo con lo que tengo."
    )
    assert env.notifier.messages[-1] == "No tengo datos."
    assert _stored_thread(env, lead)["pending_research"] == []


# ----------------------------------------------------------------------
# 4. /nota
# ----------------------------------------------------------------------
def test_notes_cli_prints_owner_notes(tmp_path, monkeypatch, capsys) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "searches.yaml").write_text("searches: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data_dir))
    db = Database(data_dir / "ronin.sqlite3")
    db.add_note("mejorar el tono de las cartas", datetime.now(UTC))
    db.close()

    assert main(["notas"]) == 0
    captured = capsys.readouterr()
    assert "mejorar el tono de las cartas" in captured.out


async def test_add_note_stores_and_returns(env) -> None:
    await env.service.add_note("arreglar el botón de milestones")
    notes = env.db.list_notes()
    assert len(notes) == 1
    assert notes[0]["text"] == "arreglar el botón de milestones"


@pytest.mark.parametrize("text", ["", "   "])
async def test_blank_note_is_rejected(env, text: str) -> None:
    with pytest.raises(ServiceError):
        await env.service.add_note(text)
