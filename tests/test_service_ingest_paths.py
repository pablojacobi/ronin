"""Ingreso, borradores, retenciones, tarjetas y reporte de `RoninService`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ronin.models import Lead
from ronin.rubric import EMPTY_ANSWER_FALLBACK, REPUTATION_LANE
from ronin.service import LimitRefused, SearchStats, ServiceError, render_report
from tests.conftest import (
    draft_payload,
    email_draft_payload,
    job_raw,
    score_payload,
)

USEFUL = (
    "I can build this small async API with Python and FastAPI, cover it with "
    "tests, document every endpoint and hand it over with clear notes for "
    "your team."
)


def _enable_lane(env, **overrides) -> dict:
    config = {
        "enabled": True,
        "auto_send": False,
        "until_hired": 5,
        "budget_min": 50,
        "budget_max": 300,
        "hours_max": 10,
        "proposals_max": 10,
        "autonomy_min": 24,
        "fit_min": 15,
        "client_min_hires": 1,
        "per_week": 3,
        "connects_per_month": 40,
        "cards_per_day": 1,
    }
    config.update(overrides)
    env.service.rubric.raw["reputation"] = config
    return config


def _lane_job(**overrides) -> dict:
    values = {
        "budget": "$200.00",
        "client_record": {"jobs_with_hires": 1, "contracts_total": 1},
        "connects_cost": 8,
        "proposals_tier": "5 to 10",
    }
    values.update(overrides)
    return job_raw(**values)


def _lane_score() -> dict:
    data = score_payload(autonomy=24, fit=16)
    data["estimated_hours"] = 5
    return data


def _stored_lead(
    env,
    job_id: str,
    *,
    status: str = "carded",
    source: str = "upwork",
    meta: dict | None = None,
    **fields,
) -> Lead:
    lead = Lead(id=None, source=source, job_id=job_id, title=f"Job {job_id}")
    env.db.add_lead(lead)
    lead.status = status
    lead.meta = meta or {}
    for name, value in fields.items():
        setattr(lead, name, value)
    env.db.update_lead(lead)
    return env.db.get_lead(lead.id)


def _portal_writes(env) -> list[str]:
    return [tool for tool, _ in env.mcp.calls if "find_jobs" not in tool]


# ----------------------------------------------------------------------------
# Reporte
# ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("language", "score_band", "price_band"),
    [
        ("es", "- menos de 50: 1 enviadas", "- fijo, 1000+: 1 enviadas"),
        ("en", "- under 50: 1 sent", "- fixed, 1000+: 1 sent"),
    ],
)
def test_report_bands_low_score_and_high_price(
    env, language, score_band, price_band
) -> None:
    _stored_lead(
        env,
        "mail-1",
        source="hn",
        status="sent",
        meta={"job_kind": "fixed"},
        score=30,
        charged_amount=1500,
        sent_at=datetime.now(UTC) - timedelta(days=1),
    )

    report = render_report(env.db, language=language)

    assert score_band in report
    assert price_band in report
    # Sin envíos de Upwork no hay embudo de Upwork.
    assert "Upwork ·" not in report


# ----------------------------------------------------------------------------
# Carril reputación
# ----------------------------------------------------------------------------
async def test_lane_card_from_yesterday_does_not_use_todays_quota(env) -> None:
    _enable_lane(env)
    env.llm.score_data = _lane_score()
    _stored_lead(
        env,
        "old-card",
        meta={
            "lane": REPUTATION_LANE,
            "lane_carded_at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
        },
        decision=REPUTATION_LANE,
    )

    stats = SearchStats()
    lead = await env.service.ingest_job(
        _lane_job(), payment_verified=True, stats=stats, source="upwork"
    )

    assert lead.decision == REPUTATION_LANE
    assert lead.status == "carded"
    assert (stats.carded, stats.lane_cards) == (1, 1)
    assert env.db.get_lead(lead.id).meta["lane_carded_at"]
    assert env.notifier.messages[-1].startswith("Carril reputación")


async def test_lane_disabled_after_carding_refuses_to_prepare(env) -> None:
    config = _enable_lane(env)
    env.llm.score_data = _lane_score()
    lead = await env.service.ingest_job(
        _lane_job(), payment_verified=True, source="upwork"
    )
    config["enabled"] = False
    calls_before = len(env.mcp.calls)

    with pytest.raises(LimitRefused, match="carril reputación cerrado: apagado"):
        await env.service.prepare(lead.id, 1, payment_mode="by_project")

    assert env.db.get_lead(lead.id).status == "carded"
    assert not any(
        args.get("action") == "create" for _, args in env.mcp.calls[calls_before:]
    )


async def test_maintenance_says_nothing_about_a_disabled_lane(env) -> None:
    _enable_lane(env, enabled=False, until_hired=1)
    _stored_lead(
        env, "hired", meta={"lane": REPUTATION_LANE}, outcome="hired", status="sent"
    )

    await env.service.maintenance()

    assert not any("Carril" in text for text in env.notifier.messages)


# ----------------------------------------------------------------------------
# Borradores: limpieza y reintento
# ----------------------------------------------------------------------------
async def test_retry_cleans_answers_and_keeps_the_rest_of_them(env) -> None:
    dirty = draft_payload(
        cover_letter=f"{USEFUL} Write me at someone@example.com today.",
        answers=[
            {"question": "When?", "answer": "I can start on Monday."},
            {"question": "Contact?", "answer": "Mail someone@example.com."},
        ],
    )
    dirty.pop("milestones")
    env.llm.draft_responses = [dirty, dirty]

    lead = await env.service.ingest_job(job_raw(), source="upwork")

    assert lead.status == "carded"
    assert env.llm.draft_calls == 2
    assert "someone@example.com" not in lead.cover_letter
    assert lead.screening_answers == [
        {"question": "When?", "answer": "I can start on Monday."},
        {"question": "Contact?", "answer": EMPTY_ANSWER_FALLBACK.format(site="Upwork")},
    ]
    # Sin hitos del modelo se proponen los del programa.
    assert sum(item["amount"] for item in lead.milestones) == lead.charged_amount
    assert "Quité 2 frases con datos de contacto" in env.notifier.messages[-1]


async def test_retry_with_a_malformed_answer_leaves_the_lead_in_error(env) -> None:
    dirty = draft_payload(
        cover_letter=f"{USEFUL} Write me at someone@example.com today.",
        answers=["plain text answer"],
    )
    env.llm.draft_responses = [dirty, dirty]

    lead = await env.service.ingest_job(job_raw(), source="upwork")

    assert env.db.get_lead(lead.id).status == "error"
    assert env.llm.draft_calls == 2
    assert not lead.cover_letter
    assert env.notifier.messages[-1].startswith("Error al redactar")


async def test_retry_replaces_unusable_milestones_with_proposed_ones(env) -> None:
    dirty = draft_payload(
        cover_letter=f"{USEFUL} Write me at someone@example.com today.",
        milestones=["not an object"],
    )
    env.llm.draft_responses = [dirty, dirty]

    lead = await env.service.ingest_job(job_raw(), source="upwork")

    assert lead.status == "carded"
    assert "someone@example.com" not in lead.cover_letter
    assert sum(item["amount"] for item in lead.milestones) == lead.charged_amount


async def test_email_draft_with_contact_twice_is_held_with_a_notice(env) -> None:
    env.llm.email_draft_data = email_draft_payload(
        body="Call me on +1 415 555 0133 to talk about it.\n\nAlex Rivera"
    )
    raw = {
        "id": "hn-1",
        "title": "Python contractor",
        "description": "Contract role. Apply to jobs@acme.example.",
        "job_type": "fixed",
    }

    lead = await env.service.ingest_job(raw, source="hn", apply_filters=False)

    assert env.db.get_lead(lead.id).status == "error"
    assert env.llm.email_draft_calls == 2
    assert env.notifier.messages[-1].startswith("No pude limpiar el borrador")


async def test_contact_that_cleaning_cannot_remove_is_held(env) -> None:
    # Al quitar la palabra de apertura pedida queda un handle que la limpieza,
    # que mira la carta sin recortar, no llega a ver.
    env.llm.draft_data = draft_payload(
        cover_letter=f"BANANA.@acmehandle {USEFUL}",
        opening_request={"kind": "insert", "word": "BANANA"},
    )
    raw = job_raw(description="Start your proposal with the word BANANA. Build an API.")

    lead = await env.service.ingest_job(raw, source="upwork")

    stored = env.db.get_lead(lead.id)
    assert stored.status == "error"
    assert env.notifier.messages[-1].startswith("No pude limpiar el borrador")


@pytest.mark.parametrize(
    ("core", "line"),
    [
        (
            {"missing": True, "skill": None, "quote": "ten years of COBOL"},
            "El anuncio pide «ten years of COBOL» y el perfil no lo cubre",
        ),
        (
            {"missing": True, "skill": "COBOL", "quote": None},
            "El modelo marcó «COBOL»",
        ),
        (
            {"missing": True, "skill": None, "quote": None},
            "Quizá el perfil no cubre la experiencia central del anuncio",
        ),
    ],
    ids=["quote", "skill", "bare"],
)
async def test_missing_core_experience_is_told_on_the_card(env, core, line) -> None:
    env.llm.draft_data = draft_payload(core_experience=core)
    raw = job_raw(description="We need ten years of COBOL to maintain an API.")

    lead = await env.service.ingest_job(raw, source="upwork")

    assert lead.status == "carded"
    assert line in env.notifier.messages[-1]


@pytest.mark.parametrize(
    ("language", "alone", "extra"),
    [
        (
            "es",
            "Quité una frase con teléfonos en varias líneas",
            "También quité enteras las líneas que seguían formando teléfonos.",
        ),
        (
            "en",
            "Removed one sentence with phone numbers over several lines",
            "I also removed the lines that kept forming phone numbers.",
        ),
    ],
)
def test_a_removed_block_of_lines_is_told_on_the_card(
    env, language, alone, extra
) -> None:
    env.settings.ui_language = language
    block = {"kind": "lines", "fragment": "202 555 0143"}
    phone = {"kind": "phone", "fragment": "202-555-0143"}

    def line(*removed: dict) -> str:
        lead = Lead(id=1, source="upwork", job_id="j")
        lead.meta["contact_removed"] = list(removed)
        return env.service._contact_removed_line(lead)

    assert alone in line(block)
    assert extra in line(phone, block)
    assert extra not in line(phone, phone)


# ----------------------------------------------------------------------------
# Retenciones: tarjeta, preparación automática y confirmación automática
# ----------------------------------------------------------------------------
_HOLDS = {
    "contact_removed": (
        {"contact_removed": [{"kind": "email", "fragment": "a@b.co"}]},
        "Quité una frase con un correo electrónico",
        "el borrador tuvo datos de contacto quitados",
        "Ese borrador tuvo datos de contacto quitados",
    ),
    "opening": (
        {"opening_rule": {"kind": "hold", "hold_kind": "unsafe"}},
        "una frase de apertura que no puedo añadir con seguridad",
        "la publicación pide una frase que no puedo añadir sola",
        "La publicación pide una frase que no puedo añadir sola",
    ),
    "requested_details": (
        {"requested_details": [{"kind": "cost", "quote": "your price"}]},
        "El anuncio pide: costo («your price»)",
        "el anuncio pide datos que no pude confirmar",
        "El anuncio pide datos que no pude confirmar",
    ),
    "crowded": (
        {"job": {"proposals_tier": "20 to 50"}},
        "ya tiene 20 propuestas o más",
        "el anuncio ya tiene muchas propuestas",
        "El anuncio ya tiene muchas propuestas",
    ),
    "filled": (
        {"job": {"total_hired": 1, "persons_to_hire": 1}},
        "El cliente ya contrató para este anuncio; no se envía sola",
        "el cliente ya contrató para este anuncio",
        "El cliente ya contrató para este anuncio",
    ),
    "hired_unknown_openings": (
        {"job": {"total_hired": 1, "persons_to_hire": None}},
        "no sé si quedan cupos; no se envía sola",
        "no sé si quedan cupos; revisa la carta y prepara",
        "no sé si quedan cupos; revisa la carta y confírmala",
    ),
    "core_experience": (
        {"core_experience": {"missing": True}},
        "Quizá el perfil no cubre la experiencia central",
        "quizá el perfil no cubre la experiencia central",
        "Quizá el perfil no cubre la experiencia central",
    ),
}


@pytest.mark.parametrize("hold", sorted(_HOLDS))
async def test_hold_blocks_automatic_prepare_and_confirm(env, hold) -> None:
    meta, card_text, prepare_text, confirm_text = _HOLDS[hold]
    lead = _stored_lead(env, f"held-{hold}", meta=dict(meta), cover_letter=USEFUL)

    assert card_text in env.service.render_card(lead)

    with pytest.raises(ServiceError, match=prepare_text):
        await env.service.prepare(lead.id, None, automatic=True, auto_send=True)

    result = await env.service.confirm(lead.id, None, automatic=True)

    assert result.status == "carded"
    assert confirm_text in env.notifier.messages[-1]
    assert _portal_writes(env) == []


# ----------------------------------------------------------------------------
# Tarjeta con datos guardados incompletos
# ----------------------------------------------------------------------------
def test_card_ignores_unusable_requested_details(env) -> None:
    lead = _stored_lead(
        env,
        "details",
        meta={
            "requested_details": [
                "not an object",
                {"kind": "unknown", "quote": "x"},
                {"kind": "cost", "quote": None},
                {"kind": "cost", "quote": "   "},
                {"kind": "timeline", "quote": "two weeks"},
            ]
        },
    )

    card = env.service.render_card(lead)

    assert "El anuncio pide: plazo («two weeks»). No pude confirmar" in card


def test_card_names_unknown_contact_kind_generically(env) -> None:
    lead = _stored_lead(
        env, "kind", meta={"contact_removed": [{"kind": "fax", "fragment": "f_1"}]}
    )

    card = env.service.render_card(lead)

    assert "Quité una frase con datos de contacto («f\\_1»)" in card


def test_card_treats_unreadable_core_experience_as_a_hold(env) -> None:
    lead = _stored_lead(env, "core", meta={"core_experience": "broken"})

    card = env.service.render_card(lead)

    assert "Quizá el perfil no cubre la experiencia central del anuncio" in card


def test_card_floor_check_skips_points_that_are_not_numbers(env) -> None:
    env.service.rubric.raw["auto_send_floors"] = {"autonomy": 20, "fit": 15}
    lead = _stored_lead(
        env,
        "floors",
        score=90,
        meta={
            "breakdown": {
                "autonomy": {"points": "n/a", "max": 30, "reason": "?"},
                "fit": {"points": 3, "max": 20, "reason": "poco"},
            }
        },
    )

    card = env.service.render_card(lead)

    assert "Piso de autoenvío no cumplido: encaje 3/15" in card
    assert "autonomía" not in card


def test_unreadable_crowding_limit_falls_back_to_twenty(env) -> None:
    env.service.rubric.filters["auto_send_proposals_below"] = "many"
    lead = _stored_lead(env, "crowd", meta={"job": {"proposals_tier": "20 to 50"}})
    quiet = _stored_lead(env, "quiet", meta={"job": {"proposals_tier": "15 to 20"}})

    assert "ya tiene 20 propuestas" in env.service.render_card(lead)
    assert "propuestas o más" not in env.service.render_card(quiet)


# ----------------------------------------------------------------------------
# Invitadas y enlaces
# ----------------------------------------------------------------------------
async def test_invited_lead_without_url_is_refused_without_a_link(env) -> None:
    lead = _stored_lead(env, "invited", meta={"invited": True})

    await env.service.prepare(lead.id, 1)

    assert env.notifier.messages == ["Responde la invitación en Upwork"]
    assert env.mcp.calls == []
