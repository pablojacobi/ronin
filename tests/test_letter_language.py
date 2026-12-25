"""Lo que el programa agrega a una carta va en el idioma de esa carta."""

from __future__ import annotations

import pytest

from ronin.config import DEFAULT_AI_LINE
from ronin.rubric import validate_draft, validate_email_draft
from ronin.rules.letter_language import (
    DEFAULT_AI_LINE_ES,
    ai_line_for,
    empty_answer,
    is_spanish,
    strip_ai_line,
)
from ronin.terms import propose_milestones, rescale_milestones
from tests.conftest import draft_payload, job_raw
from tests.letter_samples import (
    HELD_OUT_ENGLISH,
    HELD_OUT_OTHERS,
    HELD_OUT_SPANISH,
    TUNING_ENGLISH,
    TUNING_OTHERS,
    TUNING_SPANISH,
)

SPANISH = (
    "Puedo revisar los textos del catálogo y entregar una primera versión con las "
    "dudas marcadas para que las resuelvas por escrito."
)
OTHERS = {
    "en": "I can review the texts of the catalogue and deliver a first version with "
    "the open questions marked, so that you can answer them in writing.",
    "pt": "Posso rever os textos do catálogo e entregar uma primeira versão com as "
    "dúvidas marcadas para que as resolva por escrito, como em outros projetos.",
    "gl": "Podo revisar os textos do catálogo e entregar unha primeira versión coas "
    "dúbidas marcadas para que as resolvas por escrito no teu tempo.",
    "ca": "Puc revisar els textos del catàleg i lliurar una primera versió amb els "
    "dubtes marcats perquè els resolguis per escrit.",
    "it": "Posso rivedere i testi del catalogo e consegnare una prima versione con i "
    "dubbi segnati, per risolverli per iscritto.",
    "fr": "Je peux relire les textes du catalogue et livrer une première version avec "
    "les questions marquées pour que vous puissiez y répondre par écrit.",
    "de": "Ich kann die Texte des Katalogs prüfen und eine erste Fassung mit den "
    "offenen Fragen liefern.",
}


def test_spanish_is_recognized():
    assert is_spanish(SPANISH)
    assert is_spanish(DEFAULT_AI_LINE_ES)


@pytest.mark.parametrize("text", [*OTHERS.values(), "", "Hola", "Python, React"])
def test_anything_else_is_not_spanish(text):
    assert not is_spanish(text)


@pytest.mark.parametrize("text", TUNING_ENGLISH)
def test_english_full_of_spanish_names_is_not_spanish(text):
    assert not is_spanish(text)


@pytest.mark.parametrize("text", TUNING_SPANISH)
def test_short_or_technical_spanish_is_recognized(text):
    assert is_spanish(text)


@pytest.mark.parametrize("text", TUNING_OTHERS)
def test_languages_close_to_spanish_are_not_spanish(text):
    assert not is_spanish(text)


def test_letters_written_after_the_function_keep_their_result():
    """El resultado medido, con sus fallos: solo puede mejorar."""
    assert sum(map(is_spanish, HELD_OUT_ENGLISH)) <= 1
    assert sum(map(is_spanish, HELD_OUT_OTHERS)) == 0
    assert sum(map(is_spanish, HELD_OUT_SPANISH)) >= 30


def test_default_ai_line_follows_the_letter():
    assert ai_line_for(SPANISH, DEFAULT_AI_LINE) == DEFAULT_AI_LINE_ES
    assert ai_line_for(OTHERS["en"], DEFAULT_AI_LINE) == DEFAULT_AI_LINE
    for text in ("", "Hola", "Python, React"):
        assert ai_line_for(text, DEFAULT_AI_LINE) == DEFAULT_AI_LINE


def test_an_ai_line_written_by_the_owner_is_never_replaced():
    assert ai_line_for(SPANISH, "My own line.\n") == "My own line."


@pytest.mark.parametrize("line", [DEFAULT_AI_LINE, DEFAULT_AI_LINE_ES])
def test_either_default_line_is_removed_before_adding_one(line):
    letter = f"{SPANISH}\n\n{line}\n"
    assert strip_ai_line(letter, DEFAULT_AI_LINE) == SPANISH
    draft = validate_draft(
        {"cover_letter": letter, "proposed_charged_amount": 100}, DEFAULT_AI_LINE
    )
    assert draft["cover_letter"] == f"{SPANISH}\n\n{DEFAULT_AI_LINE_ES}"
    email = validate_email_draft({"subject": "Textos", "body": letter}, DEFAULT_AI_LINE)
    assert email["body"] == f"{SPANISH}\n\n{DEFAULT_AI_LINE_ES}"


def test_empty_answers_follow_the_letter():
    assert (
        empty_answer("Upwork", spanish=True) == "Puedo responder esto aquí en Upwork."
    )
    assert empty_answer("", spanish=True) == "Puedo responder esto aquí."
    assert empty_answer("Upwork", spanish=False) == "I can go over this here on Upwork."
    assert empty_answer("", spanish=False) == "I can go over this here."


def test_default_milestones_follow_the_letter():
    names = [item["description"] for item in propose_milestones(200, spanish=True)]
    assert names == ["Primer tramo verificable", "Entrega final"]
    assert propose_milestones(1, spanish=True) == [
        {"description": "Entrega completa", "amount": 1.0}
    ]
    blank = [{"description": "", "amount": 10}]
    assert rescale_milestones(blank, 200, spanish=True) == propose_milestones(
        200, spanish=True
    )


async def test_spanish_letter_gets_no_english_from_the_program(env):
    contact = "Escríbeme a yo@example.com."
    env.llm.draft_data = {
        **draft_payload(),
        "cover_letter": f"{SPANISH} {SPANISH} {contact}",
        "answers": [{"question": "¿Cuándo?", "answer": contact}],
        "proposed_charged_amount": 500,
        "estimated_duration": "less_than_1_month",
        "milestones": [
            {"description": contact, "amount": 200},
            {"description": "Entrega revisada", "amount": 300},
        ],
    }
    raw = job_raw(job_type="fixed", budget="$500")
    lead = await env.service.ingest_job(raw, source="upwork")
    assert lead.cover_letter == f"{SPANISH} {SPANISH}\n\n{DEFAULT_AI_LINE_ES}"
    assert lead.screening_answers == [
        {"question": "¿Cuándo?", "answer": "Puedo responder esto aquí en Upwork."}
    ]
    assert [item["description"] for item in lead.milestones] == [
        "Hito 1",
        "Entrega revisada",
    ]
    lead.milestones = [{"description": "", "amount": 1}]
    assert env.service._rescale_lead_milestones(lead)
    assert lead.milestones[-1]["description"] == "Entrega final"
