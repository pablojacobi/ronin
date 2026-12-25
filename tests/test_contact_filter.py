from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

from ronin.models import Lead
from ronin.rubric import (
    EMPTY_ANSWER_FALLBACK,
    DraftContactError,
    DraftLengthError,
    find_contact,
    posting_permitted_links,
    remove_blocked_sentences,
    split_sentences,
    strip_unlisted_links,
    validate_draft,
    validate_email_draft,
)
from ronin.service import ServiceError
from ronin.telegram_bot import TelegramNotifier
from tests.conftest import draft_payload, job_raw, score_payload
from tests.timing import assert_scales_linearly

AI_LINE = (
    "P.S. I use AI tools in my workflow, including to draft this note. "
    "I review everything myself, and it's part of how I deliver fast."
)

TOOL_NAMES = [
    "Frame.io",
    "frame.io",
    "Make.com",
    "Monday.com",
    "Fly.io",
    "n8n.io",
    "fal.ai",
    "draw.io",
    "customer.io",
    "close.com",
    "copy.ai",
    "jasper.ai",
    "character.ai",
    "x.ai",
    "otter.ai",
    "clay.com",
    "apollo.io",
    "instantly.ai",
    "retool.com",
    "bubble.io",
    "render.com",
    "amazon.com",
    "booking.com",
    "salesforce.com",
    "builder.io",
    "segment.io",
    "pinecone.io",
]


def draft(**overrides) -> dict:
    data = {
        "cover_letter": "Hola, puedo entregar esto con Python y FastAPI.",
        "answers": [],
        "proposed_charged_amount": 500,
    }
    data.update(overrides)
    return data


@pytest.mark.parametrize("name", TOOL_NAMES)
def test_tool_names_are_allowed_in_letter_and_answers(name: str) -> None:
    result = validate_draft(
        draft(
            cover_letter=(
                "Integro las herramientas del anuncio, entre ellas "
                f"{name}, con pruebas automatizadas y un plan claro."
            ),
            answers=[{"question": "¿Herramientas?", "answer": f"Uso {name} a diario."}],
        ),
        AI_LINE,
    )
    assert name in result["cover_letter"]


@pytest.mark.parametrize(
    "value",
    [
        "frame.io/x/abc",
        "https://frame.io/abc",
        "www.frame.io",
        "app.frame.io",
        "www.make.com",
        "sub.n8n.io",
    ],
)
def test_tool_names_only_as_bare_names(value: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"Revisa esto: {value} y hablemos."),
            AI_LINE,
        )


def test_tool_names_survive_email_link_stripping() -> None:
    body = "Uso Frame.io, Make.com y n8n.io todos los días."
    cleaned, removed = strip_unlisted_links(body, [])
    assert removed is False
    assert cleaned == body
    result = validate_email_draft(
        {"subject": "Frame.io y Make.com", "body": body},
        AI_LINE,
    )
    assert "Frame.io" in result["body"]
    assert "Make.com" in result["body"]


def test_tool_name_with_path_still_stripped_in_email() -> None:
    cleaned, removed = strip_unlisted_links("Mira frame.io/x/abc ahora.", [])
    assert removed is True
    assert "frame.io" not in cleaned.lower()


def test_offended_link_next_to_tool_name_is_reported() -> None:
    hit = find_contact("Uso Frame.io y mi web es https://example.com/portfolio")
    assert hit is not None
    assert "example.com" in hit


def test_allowed_links_accept_exact_and_segment_prefix() -> None:
    allowed = ["https://github.com/user"]
    ok = validate_draft(
        draft(
            cover_letter=(
                "Puedes ver https://github.com/user/repo y también "
                "https://github.com/user para el detalle del trabajo."
            )
        ),
        AI_LINE,
        allowed_links=allowed,
    )
    assert "github.com/user/repo" in ok["cover_letter"]


@pytest.mark.parametrize(
    "value",
    ["https://github.com/user2", "https://github.com.evil.tld/user"],
)
def test_allowed_links_respect_segment_boundaries(value: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"Puedes ver {value} para el detalle."),
            AI_LINE,
            allowed_links=["https://github.com/user"],
        )


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/user?mail=a@b.com",
        "https://github.com/user y escribe a a@b.com",
    ],
)
def test_permitted_link_does_not_hide_contact_data(value: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"Puedes ver {value} para el detalle."),
            AI_LINE,
            allowed_links=["https://github.com/user"],
        )


def test_permitted_bare_domain_from_posting_is_allowed() -> None:
    result = validate_draft(
        draft(cover_letter="Puedes revisar example.com y el detalle del caso."),
        AI_LINE,
        posting_links=["example.com"],
    )
    assert "example.com" in result["cover_letter"]


def test_posting_permitted_links_extracts_links_and_hosts() -> None:
    from ronin.rubric import posting_permitted_links

    links = posting_permitted_links(
        {
            "title": "Portfolio in Frame.io",
            "description": "Case study at https://example.com/case",
            "screening_questions": ["Do you know notch.com?"],
        }
    )
    assert "https://example.com/case" in links
    assert "example.com" in links
    assert "notch.com" in links


def test_posting_links_never_permit_contact_channels() -> None:
    from ronin.rubric import posting_permitted_links

    links = posting_permitted_links(
        {
            "title": "Contact me",
            "description": "https://calendly.com/me or call @me",
            "screening_questions": ["wa.me/56912345678"],
        }
    )
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter="Agenda aquí: https://calendly.com/me para hablar."),
            AI_LINE,
            allowed_links=links,
        )


async def test_draft_llm_receives_configured_allowed_links(env) -> None:
    env.settings.proposal_allowed_links = ["https://github.com/me"]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    assert env.llm.draft_links[0] is not None
    assert "https://github.com/me" in env.llm.draft_links[0]


async def test_upwork_allows_link_from_posting(env) -> None:
    posting = "Ver el caso en https://example.com/case antes de aplicar."
    env.llm.draft_data = draft_payload(
        cover_letter=(
            "Hola, puedo entregar esto con Python y FastAPI. Revisé el caso "
            "en https://example.com/case y lo adaptaría al alcance. Te propongo "
            "un primer paso pequeño y verificable para confirmar el enfoque."
        )
    )
    lead = await env.service.ingest_job(job_raw(description=posting), source="upwork")
    assert lead.status == "carded"
    assert "example.com/case" in (lead.cover_letter or "")
    assert not lead.meta.get("contact_removed")


async def test_non_upwork_source_gets_no_permitted_posting_links(env) -> None:
    posting = "Ver el caso en https://example.com/case antes de aplicar."
    bad = draft_payload(
        cover_letter=(
            "Hola, puedo entregar esto con Python y FastAPI. Revisé el caso "
            "en https://example.com/case y lo adaptaría al alcance. Te propongo "
            "un primer paso pequeño y verificable para confirmar el enfoque."
        )
    )
    env.llm.draft_responses = [bad, bad]
    lead = await env.service.ingest_job(
        job_raw(description=posting), source="hn", apply_filters=False
    )
    assert lead.status == "carded"
    assert "example.com" not in (lead.cover_letter or "")
    assert lead.meta.get("contact_removed")


CONTACT_CHANNELS = [
    "linkedin.com",
    "cl.linkedin.com",
    "https://wa.me/56912345678",
    "t.me/myname",
    "telegram.me/myname",
    "telegram.org",
    "calendly.com/me",
    "cal.com/me",
    "zoom.us/j/123",
    "meet.google.com/abc-defg",
    "teams.microsoft.com/l/chat",
    "skype.com/me",
    "discord.gg/invite",
    "discord.com/invite",
    "facebook.com/me",
    "m.me/myname",
    "instagram.com/me",
    "x.com/me",
    "twitter.com/me",
    "mailto:persona@example.com",
    "tel:+56912345678",
]


@pytest.mark.parametrize("value", CONTACT_CHANNELS)
def test_contact_channels_always_blocked(value: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"Escríbeme aquí: {value} y lo vemos."),
            AI_LINE,
            allowed_links=[value, "https://github.com/user"],
        )


@pytest.mark.parametrize("value", CONTACT_CHANNELS)
def test_contact_channels_blocked_without_scheme_or_with_path(value: str) -> None:
    bare = value.removeprefix("https://").removeprefix("http://")
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"Mi contacto: {bare}"),
            AI_LINE,
        )


def test_email_draft_keeps_configured_linkedin_profile() -> None:
    result = validate_email_draft(
        {
            "subject": "Hola",
            "body": "Mi perfil: https://linkedin.com/in/me. Gracias.",
        },
        AI_LINE,
        allowed_links=["https://linkedin.com/in/me"],
    )
    assert "linkedin.com/in/me" in result["body"]


def test_email_draft_strips_unconfigured_linkedin_profile() -> None:
    result = validate_email_draft(
        {
            "subject": "Hola",
            "body": "Mi perfil: https://linkedin.com/in/me. Gracias.",
        },
        AI_LINE,
    )
    assert "linkedin.com" not in result["body"]


def test_contact_channel_boundary_does_not_catch_lookalike_host() -> None:
    result = validate_draft(
        draft(cover_letter="Mira https://mylinkedin.company.com/tools y sigamos."),
        AI_LINE,
        allowed_links=["https://mylinkedin.company.com/tools"],
    )
    assert "mylinkedin.company.com" in result["cover_letter"]


def test_naming_a_product_without_domain_stays_allowed() -> None:
    result = validate_draft(
        draft(
            cover_letter=(
                "Integro la LinkedIn API, el WhatsApp Business API y un "
                "Telegram bot con pruebas y alertas claras para el equipo."
            )
        ),
        AI_LINE,
    )
    assert "LinkedIn API" in result["cover_letter"]


async def test_retry_feedback_for_length_names_the_word_limit(env) -> None:
    long_letter = " ".join(["word"] * 120)
    env.llm.draft_responses = [
        draft_payload(cover_letter=long_letter),
        draft_payload(cover_letter="Hola, puedo entregar esto con Python y FastAPI."),
    ]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    retry = env.llm.draft_reasons[1].get("retry") or ""
    assert "110" in retry
    assert "palabras" in retry
    assert "Máximo 85 palabras" not in retry


@pytest.mark.parametrize(("limit", "target"), [(110, 85), (300, 231), (50, 38), (1, 1)])
def test_retry_target_follows_the_limit_of_the_portal(
    env, monkeypatch, limit, target
) -> None:
    traits = SimpleNamespace(max_words=limit)
    monkeypatch.setattr(env.service.portals, "traits", lambda source: traits)
    text = env.service._retry_feedback(DraftLengthError("larga"), "upwork")
    assert f"límite de {limit} palabras" in text
    assert f"máximo {target} palabras" in text


async def test_retry_feedback_for_contact_names_kind_and_fragment(env) -> None:
    env.llm.draft_responses = [
        draft_payload(cover_letter="Llámame al +56 9 1234 5678 y conversamos."),
        draft_payload(cover_letter="Hola, puedo entregar esto con Python y FastAPI."),
    ]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    retry = env.llm.draft_reasons[1].get("retry") or ""
    assert "phone" in retry
    assert "+56 9 1234 5678" in retry
    assert "Máximo 85 palabras" not in retry


def test_remove_blocked_sentences_drops_only_the_offending_sentence() -> None:
    text = (
        "Hola equipo. Escríbeme a persona@example.com para detalles. "
        "Puedo entregar una API probada y documentada en dos fases cortas."
    )
    cleaned, removed = remove_blocked_sentences(text)
    assert "persona@example.com" not in cleaned
    assert "Hola equipo." in cleaned
    assert "API probada" in cleaned
    assert "  " not in cleaned
    assert len(removed) == 1
    assert removed[0]["kind"] == "email"


def test_sentence_splitting_respects_tools_versions_amounts_and_urls() -> None:
    text = (
        "Trabajo con Frame.io, Node.js v3.12.1 y gano $1.5k, e.g. por proyecto. "
        "Revisa https://example.com/case. Seguimos mañana."
    )
    sentences = split_sentences(text)
    assert len(sentences) == 3
    assert "Frame.io" in sentences[0]
    assert "Node.js v3.12.1" in sentences[0]
    assert "$1.5k" in sentences[0]
    assert "https://example.com/case" in sentences[1]


def test_remove_blocked_sentences_respects_lines_and_bullets() -> None:
    text = (
        "- Escríbeme a persona@example.com para coordinar.\n"
        "- Trabajo con Python y FastAPI a diario.\n"
        "- Llámame al +56 9 1234 5678."
    )
    cleaned, removed = remove_blocked_sentences(text)
    assert "persona@example.com" not in cleaned
    assert "+56 9 1234 5678" not in cleaned
    assert cleaned.count("- ") == 1
    assert "Python y FastAPI" in cleaned
    assert "\n\n" not in cleaned
    assert " -" not in cleaned


def test_remove_blocked_sentences_survives_long_hostile_text() -> None:
    def build(size: int) -> str:
        return "a." * size + " Escríbeme a persona@example.com. Fin."

    assert_scales_linearly(remove_blocked_sentences, build, 20000)
    cleaned, removed = remove_blocked_sentences(build(20000))
    assert "persona@example.com" not in cleaned
    assert removed


async def test_cleaning_saves_the_job_and_stores_the_rejected_draft(env) -> None:
    bad = draft_payload(
        cover_letter=(
            "Trabajo con Python y FastAPI todos los días. "
            "Escríbeme a persona@example.com para detalles. "
            "Puedo entregar una API probada y documentada con un plan claro "
            "en dos fases cortas y verificables."
        ),
        answers=[
            {
                "question": "¿Contacto?",
                "answer": "Solo por persona@example.com, gracias.",
            }
        ],
    )
    env.llm.draft_responses = [bad, bad]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    assert "persona@example.com" not in (lead.cover_letter or "")
    assert lead.screening_answers[0]["answer"] == (
        "Puedo responder esto aquí en Upwork."
    )
    removed = lead.meta.get("contact_removed") or []
    assert [item["kind"] for item in removed] == ["email", "email"]
    assert all(item["fragment"] for item in removed)
    rows = env.db.list_rejected_drafts(lead_id=lead.id)
    assert [row.attempt for row in rows] == [2, 1]
    decoded = json.loads(env.crypto.decrypt(rows[0].draft_blob))
    assert "persona@example.com" in decoded["cover_letter"]
    assert "Quité 2 frases" in env.notifier.messages[-1]


async def test_letter_too_short_after_cleaning_stays_error(env) -> None:
    bad = draft_payload(cover_letter="Hola equipo. Escríbeme a persona@example.com.")
    env.llm.draft_responses = [bad, bad]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "error"
    message = env.notifier.messages[-1]
    assert "contacto externo" in message
    assert "insistió" not in message


async def test_lead_860_tool_names_card_without_removal(env) -> None:
    long_letter = " ".join(["word"] * 120)
    good_letter = (
        "Trabajo con ClickUp, Frame.io, HeyGen y Claude todos los días en "
        "proyectos de automatización. Entrego APIs probadas, documentadas y "
        "con un plan de trabajo claro en dos fases cortas y verificables."
    )
    env.llm.draft_responses = [
        draft_payload(cover_letter=long_letter),
        draft_payload(cover_letter=good_letter),
    ]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    assert "Frame.io" in (lead.cover_letter or "")
    assert "contact_removed" not in lead.meta
    assert env.llm.draft_calls == 2
    assert "Quité una frase" not in env.notifier.messages[-1]


def _removed_flag() -> list[dict]:
    return [{"kind": "email", "fragment": "a@b.com", "label": "un correo"}]


async def test_source_auto_send_blocked_after_cleaning(env) -> None:
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    lead.meta["contact_removed"] = _removed_flag()
    env.db.update_lead(lead)
    assert env.service._source_auto_send_allowed(lead) is False


async def test_automatic_prepare_refuses_a_cleaned_draft(env) -> None:
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    lead.meta["contact_removed"] = _removed_flag()
    env.db.update_lead(lead)
    with pytest.raises(ServiceError):
        await env.service.prepare(lead.id, None, automatic=True)
    assert env.mcp.count("manage_proposals") == 0


async def test_automatic_confirm_refuses_a_cleaned_draft(env) -> None:
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    lead.preview_id = "pv-1"
    lead.preview = {"expires_at": "2099-01-01T00:00:00Z"}
    lead.meta["contact_removed"] = _removed_flag()
    env.db.set_status(lead, "preview_ready")
    env.db.update_lead(lead)
    env.settings.mode = "live"
    await env.service.confirm(lead.id, None, automatic=True)
    assert env.mcp.count("confirm_preview") == 0


def test_card_line_reports_removed_sentence_in_spanish(env) -> None:
    lead = Lead(id=1, source="upwork", job_id="j", title="Trabajo")
    lead.meta["contact_removed"] = _removed_flag()
    text = env.service.render_card(lead)
    assert "Quité una frase con un correo electrónico («a@b.com»)" in text
    assert "no se envía solo" in text


def test_card_line_reports_removed_sentences_in_english(env) -> None:
    env.settings.ui_language = "en"
    lead = Lead(id=1, source="upwork", job_id="j", title="Job")
    lead.meta["contact_removed"] = _removed_flag()
    text = env.service.render_card(lead)
    assert "Removed one sentence with an email address" in text
    assert "will not be sent automatically" in text


def test_card_line_uses_plural(env) -> None:
    lead = Lead(id=1, source="upwork", job_id="j", title="Trabajo")
    lead.meta["contact_removed"] = _removed_flag() + [
        {"kind": "phone", "fragment": "+1", "label": "un teléfono"}
    ]
    text = env.service.render_card(lead)
    assert "Quité 2 frases con datos de contacto" in text


async def test_manual_letter_replacement_clears_the_flag(env) -> None:
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    lead.meta["contact_removed"] = _removed_flag()
    env.db.update_lead(lead)
    updated = await env.service.apply_edit(
        lead.id, "Trabajo con Frame.io y Python, con pruebas y plan claro."
    )
    assert "contact_removed" not in updated.meta


async def test_manual_edit_accepts_tool_names(env) -> None:
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    updated = await env.service.apply_edit(
        lead.id,
        "Trabajo con Frame.io, Make.com y Python, con pruebas y plan claro.",
    )
    assert "Frame.io" in (updated.cover_letter or "")


async def test_manual_edit_accepts_configured_link(env) -> None:
    env.settings.proposal_allowed_links = ["https://github.com/me"]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    updated = await env.service.apply_edit(
        lead.id,
        "Puedes ver https://github.com/me/repo y el plan completo del trabajo.",
    )
    assert "github.com/me/repo" in (updated.cover_letter or "")


async def test_manual_edit_accepts_link_from_the_posting(env) -> None:
    lead = await env.service.ingest_job(
        job_raw(description="Caso en https://example.com/case para revisar."),
        source="upwork",
    )
    updated = await env.service.apply_edit(
        lead.id,
        "Revisé https://example.com/case y propongo un primer paso verificable.",
    )
    assert "example.com/case" in (updated.cover_letter or "")


@pytest.mark.parametrize(
    "value",
    [
        "persona@example.com",
        "+56 9 1234 5678",
        "@john_doe",
        "linkedin.com/in/me",
        "wa.me/56912345678",
        "calendly.com/me",
        "https://example.com/portfolio",
    ],
)
async def test_manual_edit_rejects_contact_and_unlisted_links(env, value) -> None:
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    with pytest.raises(ServiceError):
        await env.service.apply_edit(lead.id, f"Escríbeme: {value} y avanzamos.")


def test_posting_link_matches_exactly_not_by_host_prefix() -> None:
    from ronin.rubric import posting_permitted_links

    job = {"description": "Repo: https://github.com/acme/repo"}
    links = posting_permitted_links(job)
    assert (
        find_contact("See https://github.com/invented/fake", posting_links=links)
        is not None
    )


@pytest.mark.parametrize(
    "posting, invented",
    [
        (
            "https://docs.google.com/document/d/abc",
            "https://docs.google.com/document/d/other",
        ),
        ("https://loom.com/share/abc", "https://loom.com/share/other"),
        (
            "https://drive.google.com/file/d/abc",
            "https://drive.google.com/file/d/other",
        ),
    ],
)
def test_posting_links_exact_for_other_hosts(posting: str, invented: str) -> None:
    from ronin.rubric import posting_permitted_links

    links = posting_permitted_links({"description": posting})
    assert find_contact(f"See {invented}", posting_links=links) is not None


def test_posting_link_still_allows_exact_link_and_bare_host() -> None:
    from ronin.rubric import posting_permitted_links

    links = posting_permitted_links(
        {"description": "Repo: https://github.com/acme/repo"}
    )
    assert find_contact("See https://github.com/acme/repo", posting_links=links) is None
    assert find_contact("See github.com", posting_links=links) is None
    assert find_contact("See https://github.com", posting_links=links) is None


def test_configured_links_keep_prefix_matching() -> None:
    allowed = ["https://github.com/user"]
    assert find_contact("See https://github.com/user/repo", allowed) is None
    assert find_contact("See https://github.com/user2", allowed) is not None


async def test_meta_job_never_stores_posting_description(env) -> None:
    secret = "CONFIDENTIAL posting body with https://example.com/case"
    lead = await env.service.ingest_job(job_raw(description=secret), source="upwork")
    assert "description" not in (lead.meta.get("job") or {})
    assert secret not in json.dumps(lead.meta, ensure_ascii=False)
    assert "posting_links" in (lead.meta.get("job") or {})


async def test_non_upwork_draft_gets_specific_retry_feedback(env) -> None:
    env.llm.draft_responses = [
        draft_payload(cover_letter="Llámame al +56 9 1234 5678 y conversamos."),
        draft_payload(cover_letter="Hola, puedo entregar esto con Python y FastAPI."),
    ]
    lead = await env.service.ingest_job(job_raw(), source="hn", apply_filters=False)
    assert lead.status == "carded"
    retry = env.llm.draft_reasons[1].get("retry") or ""
    assert "phone" in retry
    assert "+56 9 1234 5678" in retry


async def test_non_upwork_draft_is_cleaned_instead_of_failing(env) -> None:
    bad = draft_payload(
        cover_letter=(
            "Trabajo con Python y FastAPI todos los días. "
            "Escríbeme a persona@example.com para detalles. "
            "Puedo entregar una API probada y documentada con un plan claro "
            "en dos fases cortas y verificables."
        )
    )
    env.llm.draft_responses = [bad, bad]
    lead = await env.service.ingest_job(job_raw(), source="hn", apply_filters=False)
    assert lead.status == "carded"
    assert "persona@example.com" not in (lead.cover_letter or "")
    assert lead.meta.get("contact_removed")


def test_removal_keeps_paragraph_breaks() -> None:
    text = "Para one.\n\nPara two. Mail a@b.com now. End.\n\nPara three."
    cleaned, removed = remove_blocked_sentences(text)
    assert removed
    assert cleaned == "Para one.\n\nPara two. End.\n\nPara three."


def test_fragment_spanning_lines_removes_the_whole_sentence() -> None:
    text = "Numbers 555\n123\n4567 here. Sigo disponible."
    cleaned, removed = remove_blocked_sentences(text)
    assert removed
    assert "555" not in cleaned
    assert "Numbers" not in cleaned
    assert cleaned == "Sigo disponible."


@pytest.mark.parametrize("text", ["hotel:great", "smailto:great"])
def test_mailto_and_tel_need_a_word_boundary(text: str) -> None:
    assert find_contact(text) is None


def test_real_tel_and_mailto_are_still_blocked() -> None:
    assert find_contact("tel:+56 9 1234 5678") is not None
    assert find_contact("mailto:persona@example.com") is not None


class _FakeBot:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


async def test_card_handle_fragment_cannot_make_it_undeliverable(env) -> None:
    lead = Lead(id=1, source="upwork", job_id="j", title="Trabajo")
    lead.meta["contact_removed"] = [
        {"kind": "handle", "fragment": "@john_doe", "label": "un handle"}
    ]
    text = env.service.render_card(lead)
    assert "@john\\_doe" in text
    bot = _FakeBot([BadRequest("cant parse entities"), SimpleNamespace(message_id=9)])
    notifier = TelegramNotifier(SimpleNamespace(bot=bot), 123)
    message_id = await notifier.send(text)
    assert message_id == 9
    assert len(bot.calls) == 2
    assert "parse_mode" not in bot.calls[1]
    assert "@john\\_doe" in bot.calls[1]["text"]


def _milestone_draft(*descriptions: str) -> dict:
    return draft(
        cover_letter=(
            "Trabajo con Python y FastAPI todos los días y entrego APIs "
            "probadas, documentadas y con un plan claro en dos fases."
        ),
        estimated_duration="1_to_3_months",
        milestones=[
            {"description": description, "amount": 500} for description in descriptions
        ],
    )


@pytest.mark.parametrize(
    "description",
    [
        "Kickoff via https://calendly.com/me",
        "Final delivery - call +56 9 1234 5678",
        "Email me@evil.com",
    ],
)
def test_milestone_descriptions_are_contact_checked(description: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(_milestone_draft(description), AI_LINE, job_type="fixed")


async def test_bad_milestones_are_retried_then_replaced_and_carded(env) -> None:
    bad = draft_payload(
        cover_letter=(
            "Trabajo con Python y FastAPI todos los días y entrego APIs "
            "probadas, documentadas y con un plan claro en dos fases."
        ),
        milestones=[
            {"description": "Kickoff via https://calendly.com/me", "amount": 150},
            {"description": "Final delivery - call +56 9 1234 5678", "amount": 350},
        ],
    )
    env.llm.draft_responses = [bad, bad]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    descriptions = [item["description"] for item in lead.milestones]
    assert descriptions == ["Hito 1", "Hito 2"]
    removed = lead.meta.get("contact_removed") or []
    assert len(removed) == 2
    retry = env.llm.draft_reasons[1].get("retry") or ""
    assert "calendly" in retry or "url" in retry or "channel" in retry
    assert env.mcp.count("manage_proposals") == 0


def test_manual_milestone_edit_rejects_contact(env) -> None:
    lead = Lead(
        id=None,
        source="upwork",
        job_id="manual-milestones",
        status="carded",
        charged_amount=500,
    )
    env.db.add_lead(lead)
    with pytest.raises(ServiceError):
        env.service._apply_proposal_fields(
            lead,
            {"milestones": [{"description": "Email me@evil.com", "amount": 500}]},
        )


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/user/?redirect=https://calendly.com/myname",
        "https://github.com/user/?redirect=https://t.me/myname",
        "https://github.com/user/repo?next=https://evil.com",
        "https://github.com/user/linkedin.com/in/me",
        "https://github.com/user/evil.com/page",
        "https://github.com/user/linkedin%2Ecom/in/me",
    ],
)
def test_configured_prefix_cannot_smuggle_another_destination(value: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"See {value} for details."),
            AI_LINE,
            allowed_links=["https://github.com/user"],
        )


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/user/socket.io",
        "https://github.com/user/next.js",
        "https://github.com/user/frame.io-client",
    ],
)
def test_configured_prefix_keeps_repo_names_like_tools(value: str) -> None:
    result = validate_draft(
        draft(cover_letter=f"See {value} for details."),
        AI_LINE,
        allowed_links=["https://github.com/user"],
    )
    assert value in result["cover_letter"]


def test_posting_link_with_embedded_contact_is_not_permitted() -> None:
    job = {"description": "https://example.com/redirect?to=https://calendly.com/me"}
    links = posting_permitted_links(job)
    assert (
        find_contact(
            "See https://example.com/redirect?to=https://calendly.com/me",
            posting_links=links,
        )
        is not None
    )


@pytest.mark.parametrize(
    "value",
    ["frame.io?ref=me", "frame.io#contact", "frame.io:8080", "make.com?user=bob"],
)
def test_tool_names_with_link_suffixes_are_not_names(value: str) -> None:
    assert find_contact(f"I use {value} daily") is not None


@pytest.mark.parametrize(
    "text",
    [
        "I use Frame.io.",
        "I use Frame.io's API.",
        "I use (Frame.io).",
        "Frame.io: we can start.",
        "Do you use Frame.io?",
    ],
)
def test_tool_names_with_ordinary_punctuation_stay_names(text: str) -> None:
    assert find_contact(text) is None


def test_multiline_removal_does_not_split_on_tool_dots() -> None:
    cleaned, removed = remove_blocked_sentences(
        "Call 555\n123\n4567 about Frame.io work. Next sentence."
    )
    assert removed
    assert "Frame.io" not in cleaned
    assert "io work" not in cleaned
    assert cleaned == "Next sentence."


def test_multiline_removal_does_not_split_on_abbreviations() -> None:
    cleaned, removed = remove_blocked_sentences(
        "I use e.g. Python and 555\n123\n4567 for calls. Next sentence."
    )
    assert removed
    assert "e.g." not in cleaned
    assert cleaned == "Next sentence."


def test_posting_links_drop_contact_channels_and_code_files() -> None:
    links = posting_permitted_links(
        {
            "description": (
                "calendly.com/secret-client wa.me/56912345678 "
                "linkedin.com/in/me app.py https://example.com/case"
            )
        }
    )
    joined = " ".join(links)
    assert "calendly" not in joined
    assert "wa.me" not in joined
    assert "linkedin" not in joined
    assert "app.py" not in joined
    assert "https://example.com/case" in joined


def test_removal_uses_the_match_position_not_the_first_occurrence() -> None:
    text = "My site is example.com. Also check https://example.com/allowed for details."
    cleaned, removed = remove_blocked_sentences(
        text, posting_links=["https://example.com/allowed"]
    )
    assert removed
    assert cleaned == "Also check https://example.com/allowed for details."


def test_removal_keeps_digit_or_lowercase_next_sentences() -> None:
    cleaned, _ = remove_blocked_sentences(
        "Reach me at a@b.com. 2 phases are enough. We start Monday."
    )
    assert cleaned == "2 phases are enough. We start Monday."
    cleaned, _ = remove_blocked_sentences(
        "Reach me at a@b.com. n8n.io and iOS are supported."
    )
    assert cleaned == "n8n.io and iOS are supported."


@pytest.mark.parametrize(
    "text",
    ["e.g. python works", "approx. 3 days", "No. 5 is ready", "v1. 2 is out"],
)
def test_sentence_split_keeps_abbreviation_and_version_cases(text: str) -> None:
    assert split_sentences(text) == [text]


@pytest.mark.parametrize(
    ("unit", "suffix"),
    [("a-", ".com"), ("a.", ""), ("1", ""), ("@", ""), ("+", ""), (".", "")],
)
@pytest.mark.parametrize(
    "func",
    [
        find_contact,
        remove_blocked_sentences,
        lambda value: posting_permitted_links({"description": value}),
    ],
    ids=["find", "remove", "posting"],
)
def test_contact_regexes_are_linear_on_hostile_input(func, unit, suffix) -> None:
    assert_scales_linearly(func, lambda size: unit * size + suffix, 50000)


def _preview_response() -> dict:
    return {
        "status": "preview",
        "preview_id": "pv-1",
        "expires_at": "2099-01-01T00:00:00Z",
        "preview": {"connects_cost": 8, "can_apply": True, "ask_user": False},
    }


def _arm_live(env) -> None:
    env.settings.mode = "live"
    env.settings.auto_send = True
    env.mcp.responses[("manage_proposals", "create")] = _preview_response()
    env.mcp.responses[("confirm_preview", "confirm")] = {"ok": True}


async def test_plain_posting_links_from_meta_still_work(env) -> None:
    secret = "Case at https://example.com/case for the portfolio."
    lead = await env.service.ingest_job(job_raw(description=secret), source="upwork")
    stored = (lead.meta.get("job") or {}).get("posting_links")
    assert isinstance(stored, list) and "https://example.com/case" in stored
    assert (
        find_contact("See https://example.com/case", posting_links=list(stored)) is None
    )
    letter = env.service._letter_with_ai_line(
        "I reviewed https://example.com/case and can start now.", lead
    )
    assert "example.com/case" in letter


async def test_live_auto_send_cleaned_draft_cards_with_no_upwork_call(env) -> None:
    _arm_live(env)
    bad = draft_payload(
        cover_letter=(
            "Trabajo con Python y FastAPI todos los días. "
            "Escríbeme a persona@example.com para detalles. "
            "Puedo entregar una API probada y documentada con un plan claro "
            "en dos fases cortas y verificables."
        )
    )
    env.llm.draft_responses = [bad, bad]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    assert lead.meta.get("contact_removed")
    assert env.mcp.count("manage_proposals") == 0
    assert env.mcp.count("confirm_preview") == 0


async def test_live_auto_send_control_clean_draft_is_sent(env) -> None:
    _arm_live(env)
    env.llm.score_data = score_payload(client=20)
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "sent"
    assert env.mcp.count("manage_proposals") == 1
    assert env.mcp.count("confirm_preview") == 1


async def test_short_letter_cards_when_only_an_answer_was_cleaned(env) -> None:
    bad = draft_payload(
        cover_letter="Hola equipo.",
        answers=[
            {
                "question": "¿Contacto?",
                "answer": "Solo por persona@example.com, gracias.",
            }
        ],
    )
    env.llm.draft_responses = [bad, bad]
    lead = await env.service.ingest_job(job_raw(), source="upwork")
    assert lead.status == "carded"
    assert lead.cover_letter and lead.cover_letter.startswith("Hola equipo.")
    assert lead.screening_answers[0]["answer"] == EMPTY_ANSWER_FALLBACK.format(
        site="Upwork"
    )


def test_removal_loop_removes_every_blocked_sentence() -> None:
    text = " ".join(f"Mail a{index}@b.com now." for index in range(60))
    cleaned, removed = remove_blocked_sentences(text)
    assert cleaned == ""
    assert len(removed) == 60


def test_card_escapes_markdown_in_the_fragment(env) -> None:
    lead = Lead(id=1, source="upwork", job_id="j", title="Trabajo")
    lead.meta["contact_removed"] = [
        {"kind": "handle", "fragment": "@john_doe", "label": "un handle"}
    ]
    text = env.service.render_card(lead)
    assert "@john\\_doe" in text


class _MarkdownStrictBot:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("parse_mode") and re.search(r"(?<!\\)_", kwargs["text"]):
            raise BadRequest("cant parse entities")
        return SimpleNamespace(message_id=9)


async def test_card_handle_does_not_need_the_plain_text_fallback(env) -> None:
    lead = Lead(id=1, source="upwork", job_id="j", title="Trabajo")
    lead.meta["contact_removed"] = [
        {"kind": "handle", "fragment": "@john_doe", "label": "un handle"}
    ]
    bot = _MarkdownStrictBot()
    notifier = TelegramNotifier(SimpleNamespace(bot=bot), 123)
    await notifier.send(env.service.render_card(lead))
    assert len(bot.calls) == 1
    assert bot.calls[0]["parse_mode"] == "Markdown"


async def test_meta_posting_links_drop_contact_and_code(env) -> None:
    lead = await env.service.ingest_job(
        job_raw(
            description=(
                "calendly.com/secret wa.me/56912345678 app.py https://example.com/case"
            )
        ),
        source="upwork",
    )
    stored = (lead.meta.get("job") or {}).get("posting_links") or []
    joined = " ".join(stored)
    assert "calendly" not in joined
    assert "wa.me" not in joined
    assert "app.py" not in joined
    assert "https://example.com/case" in joined


def test_removal_keeps_neighbouring_lines_and_bullets() -> None:
    text = "One.\n\n- a@b.com\n- Keep this\n\nThree."
    cleaned, removed = remove_blocked_sentences(text)
    assert removed
    assert cleaned == "One.\n\n- Keep this\n\nThree."


def test_removal_keeps_plain_lines_without_final_periods() -> None:
    text = "Scope\nMail a@b.com now\nNext step: audit"
    cleaned, removed = remove_blocked_sentences(text)
    assert removed
    assert cleaned == "Scope\nNext step: audit"


def test_removal_handles_numbered_lists_first_and_last_lines() -> None:
    cleaned, _ = remove_blocked_sentences("1. a@b.com\n2. Keep this")
    assert cleaned == "2. Keep this"
    cleaned, _ = remove_blocked_sentences("Keep this\n2. a@b.com")
    assert cleaned == "Keep this"
    cleaned, _ = remove_blocked_sentences("a@b.com\nNext line")
    assert cleaned == "Next line"


def test_removal_handles_two_blocked_bullets_and_blank_lines() -> None:
    text = "Intro.\n\n- a@b.com\n- b@c.com\n- Keep this\n\n\nEnd."
    cleaned, _ = remove_blocked_sentences(text)
    assert cleaned == "Intro.\n\n- Keep this\n\nEnd."


@pytest.mark.parametrize("suffix", ["a.m.", "p.m.", "A.M.", "P.M.", "a.m", "p.m"])
def test_removal_treats_am_pm_as_abbreviations(suffix: str) -> None:
    text = f"Write to a@b.com from 9 {suffix} to 5 p.m. daily. Next."
    cleaned, _ = remove_blocked_sentences(text)
    assert cleaned == "Next."


@pytest.mark.parametrize(
    "value",
    ["Make.com/Zapier", "Frame.io/ClickUp", "Make.com/n8n"],
)
def test_tool_lists_with_one_capitalised_segment_are_names(value: str) -> None:
    assert find_contact(f"I use {value} daily") is None


@pytest.mark.parametrize(
    "value",
    [
        "frame.io/x",
        "frame.io/x/abc",
        "frame.io/Reviews/abc",
        "https://frame.io/Zapier",
    ],
)
def test_tool_like_links_still_blocked(value: str) -> None:
    assert find_contact(f"See {value}") is not None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Visit https://evil.com. I can deliver your Python API in "
            "two clean milestones.",
            "I can deliver your Python API in two clean milestones.",
        ),
        ("Check www.evil.com. We start Monday.", "We start Monday."),
        ("See evil.com/work. I can start now.", "I can start now."),
        ("Visit https://evil.com! Next.", "Next."),
        ("Visit https://evil.com? Next.", "Next."),
        ("Visit (https://evil.com). Next.", "Next."),
        ('Visit https://evil.com." Next.', "Next."),
    ],
)
def test_trailing_punctuation_does_not_eat_the_next_sentence(
    text: str, expected: str
) -> None:
    cleaned, removed = remove_blocked_sentences(text)
    assert removed
    assert cleaned == expected


@pytest.mark.parametrize(
    "text",
    [
        "Write a@b.com. Next.",
        "Visit https://wa.me/56912345678. Next.",
        "Ping @john_doe. Next.",
        "Call tel:+56912345678. Next.",
    ],
)
def test_trailing_punctuation_trimmed_for_every_contact_kind(text: str) -> None:
    cleaned, _ = remove_blocked_sentences(text)
    assert cleaned == "Next."


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/user/linkedin%252Ecom/in/me",
        "https://github.com/user/evil%252ecom/page",
        "https://github.com/user/foo\\linkedin.com",
        "https://github.com/user/next=t.me",
        "https://github.com/user/foo;calendly.com",
        "https://github.com/user/evil.com:8080/page",
        "https://github.com/user/foo;next=evil.com",
        "https://github.com/user/foo&evil.com",
        "https://github.com/user/evil.com./page",
    ],
)
def test_configured_path_allow_rule_rejects_smuggling(value: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"See {value} for details."),
            AI_LINE,
            allowed_links=["https://github.com/user"],
        )


@pytest.mark.parametrize(
    "segment",
    [
        "frame.io-client",
        "next.js",
        "v1.2.3",
        "README.md",
        "my_repo",
        "socket.io",
        "frame.io",
    ],
)
def test_configured_path_allow_rule_accepts_clean_segments(segment: str) -> None:
    value = f"https://github.com/user/{segment}"
    result = validate_draft(
        draft(cover_letter=f"See {value} for details."),
        AI_LINE,
        allowed_links=["https://github.com/user"],
    )
    assert value in result["cover_letter"]


@pytest.mark.parametrize(
    "separator",
    ["%", "=", ";", "&", ":", "\\", "@", "?", "#", ",", "|", "$", "'", "(", "[", "{"],
)
def test_generated_path_separators_cannot_smuggle_channels(separator: str) -> None:
    value = f"https://github.com/user/clean{separator}calendly.com"
    assert (
        find_contact(f"See {value} for details.", ["https://github.com/user"])
        is not None
    )


def test_posting_link_repeated_encoding_cannot_hide_a_channel() -> None:
    value = "https://example.com/r?u=linkedin%252Ecom"
    assert find_contact(f"See {value}", posting_links=[value]) is not None


def test_posting_docs_link_with_query_is_permitted() -> None:
    value = "https://docs.google.com/document/d/abc/edit?usp=sharing"
    assert find_contact(f"See {value}", posting_links=[value]) is None


def test_email_path_strips_tool_with_link_suffix() -> None:
    cleaned, removed = strip_unlisted_links("See frame.io?ref=me for review.", [])
    assert removed
    assert "frame.io" not in cleaned.lower()
    result = validate_email_draft(
        {"subject": "Hola", "body": "See frame.io?ref=me for review."}, AI_LINE
    )
    assert "frame.io" not in result["body"].lower()


@pytest.mark.parametrize(
    "value", ["Frame.io/ClickUp's workflow", "Frame.io/ClickUp’s workflow"]
)
def test_tool_list_segment_allows_possessive(value: str) -> None:
    assert find_contact(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/user/app",
        "https://github.com/user/dev",
        "https://github.com/user/ai",
        "https://github.com/user/info",
        "https://github.com/user/my-repo/tree/main/app",
    ],
)
def test_dotless_path_segments_are_allowed(value: str) -> None:
    result = validate_draft(
        draft(cover_letter=f"See {value} for details."),
        AI_LINE,
        allowed_links=["https://github.com/user"],
    )
    assert value in result["cover_letter"]


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/user/..",
        "https://github.com/user/evil.com",
        "https://github.com/user/linkedin.com",
        "https://github.com/user/evil.com.",
    ],
)
def test_traversal_and_offplatform_paths_stay_blocked(value: str) -> None:
    with pytest.raises(DraftContactError):
        validate_draft(
            draft(cover_letter=f"See {value} for details."),
            AI_LINE,
            allowed_links=["https://github.com/user"],
        )


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com/user.",
        "https://github.com/user/.",
        "https://github.com/user",
    ],
)
def test_sentence_final_period_on_base_link_is_allowed(value: str) -> None:
    result = validate_draft(
        draft(cover_letter=f"See {value} for details."),
        AI_LINE,
        allowed_links=["https://github.com/user"],
    )
    assert "github.com/user" in result["cover_letter"]
