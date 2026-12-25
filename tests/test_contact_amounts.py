"""Un monto redondo agrupado con espacios no es un teléfono."""

from __future__ import annotations

import pytest

from ronin.rubric import find_contact, remove_blocked_sentences
from tests.conftest import draft_payload, job_raw
from tests.test_service import proposal_preview

USEFUL = (
    "Trabajo con Python y FastAPI todos los días. Puedo entregar una API probada "
    "y documentada con un plan claro en dos fases cortas y verificables."
)
REAL_PHONES = [
    "Escríbeme al 34 612 345 000",
    "Message 61 412 345 000 any time",
    "Звоните: 7 912 345 000",
    "Hotline 12 500 000",
    "Call me tomorrow. 12 500 000",
    "My WhatsApp is below.\n12 500 000",
    "12 500 000",
]


@pytest.mark.parametrize(
    "text",
    [
        "12 500 000 fiches",
        "12\u00a0500\u00a0000 fiches",
        "12\u202f500\u202f000 fiches",
        "J'ai importé 12 500 000 fiches.",
        "Hecho antes. Migré 12 500 000 élite. Todo quedó probado.",
        "Call me later today. The import is ready. I moved 12 500 000 rows.",
    ],
)
def test_round_amount_grouped_with_spaces_passes(text: str) -> None:
    assert find_contact(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "Migré 1 500 000 000 de filas.",
        "Procesé 10 000 000 000 de filas.",
        "Call me later today. Then I moved 12 500 000 rows.",
        "I moved 12 500 000 rows. Call me later today.",
        "I moved 12 500 000.",
        "12 500 000  fiches",
        "12 500 000\nfiches",
        "12 500 000, fiches",
        "12 500 000 _fiches",
        "612 345 678 fiches",
        "600 000 000 fiches",
        "+12 500 000 fiches",
        "(12 500 000 fiches)",
        "7 12 500 000 fiches",
        "Tel. 12 500 000 gracias",
        "Tel. int. 12 500 000 gracias",
        "612 345 678",
        "600 123 000",
        "600 000 000",
        "12 500 001",
        "02 500 000",
        "0 500 000 000",
        "12 50 000",
        "12  500  000",
        "12\t500\t000",
        "12-500-000",
        "12 500-000",
        "+12 500 000",
        "+ 12 500 000",
        "+1 500 000 000",
        "(12) 500 000",
        "(12 500 000)",
        "(1) 500 000 000",
        "34 12 500 000",
        "7 12 500 000",
        "7 1 500 000 000",
        "12 500 000 612",
        "12 500 000 7",
        "12 500 000 000 000 000 612",
        "Tel. 12 500 000",
        "TEL 12 500 000",
        "Tél. : 12 500 000",
        "Phone? 12 500 000",
        "Tel. nr. 12 500 000",
        "Call me at 12 500 000",
        "Call me, approx. 12 500 000",
        "12 500 000 is my WhatsApp",
        "Mi móvil es 12 500 000",
        "Mi mo\u0301vil es 12 500 000",
        "Meu telefone: 12 500 000",
        "Handynummer 12 500 000",
        "\U0001f4de 12 500 000",
        "Phone:\n12 500 000",
        "12 500 000 fiches, 612 345 678",
    ],
)
def test_anything_that_could_be_a_phone_is_still_held(text: str) -> None:
    assert "un teléfono" in (find_contact(text) or "")


@pytest.mark.parametrize("text", REAL_PHONES)
def test_phone_ending_in_zeros_is_held(text: str) -> None:
    assert "un teléfono" in (find_contact(text) or "")


def _arm_send(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = proposal_preview()
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}


@pytest.mark.parametrize("place", ["carta", "respuesta"])
@pytest.mark.parametrize("text", REAL_PHONES)
async def test_phone_ending_in_zeros_holds_the_card(env, text, place) -> None:
    _arm_send(env)
    if place == "carta":
        bad = draft_payload(cover_letter=f"{USEFUL} {text}")
    else:
        bad = draft_payload(
            cover_letter=USEFUL,
            answers=[{"question": "¿Qué horario tienes?", "answer": text}],
        )
    env.llm.draft_responses = [bad, bad]

    lead = await env.service.ingest_job(job_raw(), source="upwork")

    assert lead.status == "carded"
    assert [item["kind"] for item in lead.meta["contact_removed"]] == ["phone"]
    assert "000" not in f"{lead.cover_letter} {lead.screening_answers}"
    assert env.mcp.count("confirm_preview") == 0


async def test_letter_with_a_round_amount_is_sent(env) -> None:
    _arm_send(env)
    env.llm.draft_data = draft_payload(cover_letter=f"{USEFUL} Migré 12 500 000 filas.")

    lead = await env.service.ingest_job(job_raw(), source="upwork")

    assert "12 500 000 filas" in lead.cover_letter
    assert "contact_removed" not in lead.meta
    assert env.mcp.count("confirm_preview") == 1


def test_cleaning_does_not_hide_the_word_that_reveals_a_phone() -> None:
    text = "Call me or mail a@b.com. 12 500 000 anytime. Fin."
    cleaned, removed = remove_blocked_sentences(text)
    assert cleaned == "Fin."
    assert [item["kind"] for item in removed] == ["email", "phone"]
