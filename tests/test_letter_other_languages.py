"""Una carta que no va en español ni en inglés no lleva trozos en esos idiomas."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from ronin.config import DEFAULT_AI_LINE
from ronin.llm import LlmClient
from ronin.llm.schemas import (
    DRAFT_SCHEMA,
    EMAIL_DRAFT_SCHEMA,
    EMAIL_FOLLOWUP_SCHEMA,
)
from ronin.models import Lead
from ronin.owner import Owner
from ronin.portals.freelancer.client import MAX_BID_DESCRIPTION, bid_description
from ronin.rubric import remove_blocked_sentences, split_sentences, validate_draft
from ronin.rules.errors import DraftLengthError
from ronin.rules.letter_language import (
    DEFAULT_AI_LINE_ES,
    ai_line_for,
    count_words,
    lacks_ai_line,
    letter_language,
    may_need_other_texts,
    other_texts,
    spanish_texts,
)
from ronin.service import ServiceError
from ronin.terms import propose_milestones, rescale_milestones
from tests.conftest import (
    build_env,
    draft_payload,
    email_draft_payload,
    job_raw,
    score_payload,
)
from tests.letter_samples import (
    HELD_OUT_ENGLISH,
    HELD_OUT_SPANISH,
    TUNING_ENGLISH,
    TUNING_SPANISH,
)

LETTERS = {
    "de": "Ich kann die Texte des Katalogs prüfen und eine erste Fassung mit den "
    "offenen Fragen liefern. Danach arbeite ich Ihre Antworten ein und wir schließen "
    "die Arbeit in einer Woche ab.",
    "pt": "Posso rever os textos do catálogo e entregar uma primeira versão com as "
    "dúvidas marcadas para que as resolva por escrito. Depois faço os ajustes que "
    "você pedir e não deixo nada em aberto.",
    "ja": "カタログの文章を確認し、疑問点に印を付けた初稿をお届けします。"
    "その後、ご回答を反映して一週間以内に作業を完了します。"
    "これまでにも同じような仕事を担当してきました。",
    "th": "ผมสามารถตรวจทานข้อความในแค็ตตาล็อกและส่งฉบับร่างแรกพร้อมทำเครื่องหมายคำถามที่ยังค้างอยู่\n"
    "หลังจากนั้นผมจะแก้ไขตามคำตอบของคุณและส่งงานให้เสร็จภายในหนึ่งสัปดาห์",
}
LINES = {
    "de": "P.S. Ich nutze KI-Werkzeuge bei der Arbeit und prüfe alles selbst.",
    "pt": "P.S. Uso ferramentas de IA no meu trabalho e reviso tudo pessoalmente.",
    "ja": "追伸：作業にはAIツールを使い、内容はすべて自分で確認しています。",
    "th": "ป.ล. ผมใช้เครื่องมือ AI ในการทำงานและตรวจทานทุกอย่างด้วยตัวเอง",
}
ANSWERS = {
    "de": "Das kann ich hier auf Upwork besprechen.",
    "pt": "Posso falar sobre isso aqui na Upwork.",
    "ja": "この点はUpworkでご説明します。",
    "th": "ผมอธิบายเรื่องนี้ได้ที่นี่บน Upwork",
}
FIXED_TEXTS = ("Hito", "Milestone", "delivery", "Entrega", "P.S. I use", "I can go")


def use_owner(env, **fields) -> None:
    env.service.settings = dataclasses.replace(
        env.service.settings, owner=Owner(**fields)
    )


def payload(language: str, *, written: bool = True) -> dict:
    contact = "yo@example.com"
    data = {
        **draft_payload(),
        "cover_letter": f"{LETTERS[language]}\n{contact}",
        "answers": [{"question": "?", "answer": contact}],
        "proposed_charged_amount": 500,
        "estimated_duration": "less_than_1_month",
        "milestones": [
            {"description": contact, "amount": 200},
            {"description": LETTERS[language][:20], "amount": 300},
        ],
    }
    if written:
        data["program_texts"] = {
            "ai_line": LINES[language],
            "empty_answer": ANSWERS[language],
        }
    return data


@pytest.mark.parametrize("language", LETTERS)
def test_other_languages_are_recognized(language):
    assert letter_language(LETTERS[language]) == language
    assert spanish_texts(LETTERS[language]) is None


@pytest.mark.parametrize(
    "text", [*TUNING_ENGLISH, *HELD_OUT_ENGLISH, *TUNING_SPANISH, *HELD_OUT_SPANISH]
)
def test_english_and_spanish_are_never_taken_for_another(text):
    assert letter_language(text) in ("es", "en", None)
    assert spanish_texts(text) is not None
    # Repetir una frase no la cambia de idioma.
    assert letter_language(f"{text} " * 40) in ("es", "en", None)


@pytest.mark.parametrize("language", LETTERS)
async def test_the_client_reads_one_language(env, language):
    use_owner(env)
    env.llm.draft_data = payload(language)
    raw = job_raw(
        job_type="fixed", budget="$500", description=LETTERS[language], title="Katalog"
    )
    lead = await env.service.ingest_job(raw, source="upwork")

    assert DEFAULT_AI_LINE in env.llm.draft_reasons[0]["program_texts"]
    assert lead.cover_letter == f"{LETTERS[language]}\n\n{LINES[language]}"
    assert lead.screening_answers == [{"question": "?", "answer": ANSWERS[language]}]
    assert [item["description"] for item in lead.milestones] == [
        "1/2",
        LETTERS[language][:20].strip(),
    ]
    edited = env.service._letter_with_ai_line(lead.cover_letter, lead)
    assert edited == lead.cover_letter
    lead.milestones = [{"description": "", "amount": 1}]
    assert env.service._rescale_lead_milestones(lead)
    assert [item["description"] for item in lead.milestones] == ["1/2", "2/2"]


@pytest.mark.parametrize("language", LETTERS)
async def test_what_the_model_did_not_write_is_left_out(env, language):
    use_owner(env)
    env.llm.draft_data = payload(language, written=False)
    raw = job_raw(job_type="fixed", budget="$500", description=LETTERS[language])
    lead = await env.service.ingest_job(raw, source="upwork")
    assert lead.cover_letter == LETTERS[language]
    assert lead.screening_answers == []
    assert "letter_ai_line" not in lead.meta
    sent = lead.cover_letter + str(lead.milestones)
    assert not [text for text in FIXED_TEXTS if text in sent]


@pytest.mark.parametrize(
    ("owner", "posting", "asks"),
    [
        (None, LETTERS["de"], False),
        ({}, LETTERS["de"], True),
        ({}, TUNING_ENGLISH[0], False),
        ({}, TUNING_SPANISH[0], False),
        ({"languages": ("español", "inglés")}, LETTERS["de"], False),
        ({"languages": ("alemán",)}, TUNING_ENGLISH[0], True),
        ({"languages": ("alemán", "español")}, TUNING_ENGLISH[0], True),
        ({"languages": ("español", "alemán")}, TUNING_ENGLISH[0], False),
        ({"languages": ("portugués", "inglés")}, TUNING_ENGLISH[0], False),
        ({"languages": ("portugués", "inglés")}, "", True),
        ({"letter_language": "alemán"}, TUNING_ENGLISH[0], True),
        ({"letter_language": "Inglés"}, LETTERS["de"], False),
    ],
)
def test_the_texts_are_asked_only_if_they_may_be_needed(env, owner, posting, asks):
    if owner is not None:
        use_owner(env, **owner)
    lead = Lead(id=None, source="upwork", job_id="1")
    reason = env.service._other_texts_reason({"description": posting}, lead)
    assert bool(reason) is asks


def test_undetected_posting_without_languages_asks_nothing():
    assert not may_need_other_texts("Python, React", None, ())


def test_the_line_of_the_owner_stays_in_its_language():
    line = "Ich nutze Werkzeuge mit KI und prüfe die Arbeit selbst, wie bei der Texte."
    assert ai_line_for(LETTERS["de"], line, LINES["de"]) == line
    assert ai_line_for(LETTERS["ja"], line, LINES["ja"]) == LINES["ja"]
    assert ai_line_for(LETTERS["ja"], line) == ""


def test_a_written_line_in_a_third_language_is_not_used():
    assert ai_line_for(LETTERS["de"], DEFAULT_AI_LINE, LINES["ja"]) == ""


@pytest.mark.parametrize(
    "line",
    [
        None,
        7,
        " ",
        "x" * 501,
        DEFAULT_AI_LINE,
        DEFAULT_AI_LINE_ES,
        "Schreiben Sie mir an yo@example.com",
    ],
)
def test_unusable_texts_of_the_model_are_ignored(line):
    assert other_texts({"program_texts": {"ai_line": line}}, DEFAULT_AI_LINE) == {}


@pytest.mark.parametrize("data", [None, {}, {"program_texts": "x"}])
def test_missing_texts_of_the_model_are_ignored(data):
    assert other_texts(data, DEFAULT_AI_LINE) == {}


def test_a_spanish_letter_ignores_the_texts_of_the_model():
    draft = validate_draft(
        {
            "cover_letter": TUNING_SPANISH[0],
            "proposed_charged_amount": 100,
            "program_texts": {"ai_line": LINES["de"]},
        },
        DEFAULT_AI_LINE,
    )
    assert draft["cover_letter"].endswith(DEFAULT_AI_LINE_ES)


def test_words_are_counted_without_spaces():
    assert count_words("one two  three") == 3
    assert count_words("あ" * 250) == 100
    assert count_words("ก" * 250) == 50
    assert count_words("カタログの確認とPython 3の作業を担当します。") == 9
    assert count_words("한국어는 띄어쓰기를 합니다") == 3
    # Una carta en inglés que nombra algo en japonés se cuenta como siempre.
    text = f"{TUNING_ENGLISH[0]} 東京都"
    assert count_words(text) == len(text.split())


@pytest.mark.parametrize(("size", "fits"), [(270, True), (290, False)])
def test_the_word_limit_applies_to_japanese(size, fits):
    data = {"cover_letter": "あ" * size, "proposed_charged_amount": 100}
    if fits:
        assert validate_draft(data, DEFAULT_AI_LINE, max_words=110)
    else:
        with pytest.raises(DraftLengthError):
            validate_draft(data, DEFAULT_AI_LINE, max_words=110)


def test_japanese_loses_only_the_sentence_with_contact():
    text = "初稿をお届けします。連絡先はyo@example.com。一週間で完了します。"
    clean, removed = remove_blocked_sentences(text)
    assert clean == "初稿をお届けします。一週間で完了します。"
    assert len(removed) == 1
    assert split_sentences("はい。「どうぞ。」次です") == [
        "はい。",
        "「どうぞ。」",
        "次です",
    ]


def test_milestones_in_another_language_only_have_their_number():
    names = [item["description"] for item in propose_milestones(200, spanish=None)]
    assert names == ["1/2", "2/2"]
    assert propose_milestones(1, spanish=None)[0]["description"] == "1/1"
    blank = [{"description": "", "amount": 10}]
    assert rescale_milestones(blank, 200, spanish=None) == propose_milestones(
        200, spanish=None
    )


def test_a_long_bid_without_spaces_keeps_its_text():
    text = "はい " + "あ" * (MAX_BID_DESCRIPTION * 2)
    cut = bid_description(text)
    assert MAX_BID_DESCRIPTION - 5 < len(cut) <= MAX_BID_DESCRIPTION


@pytest.mark.parametrize("written", [True, False])
async def test_followup_uses_the_stored_line(env, written):
    use_owner(env)
    lead = Lead(id=None, source="hn", job_id="1", cover_letter=LETTERS["de"])
    lead.meta = {"letter_ai_line": LINES["de"]}
    other = "P.S. Ich arbeite mit KI und prüfe die Texte selbst."
    env.llm.email_followup_data = {"subject": "Katalog", "body": LETTERS["de"]}
    if written:
        env.llm.email_followup_data["program_texts"] = {"ai_line": other}
    result = await env.service._draft_followup(lead)
    line = other if written else LINES["de"]
    assert result["body"] == f"{LETTERS['de']}\n\n{line}"


async def test_an_email_keeps_the_line_for_later_edits(env):
    use_owner(env)
    env.llm.email_draft_data = email_draft_payload(
        body=LETTERS["de"], program_texts={"ai_line": LINES["de"]}
    )
    lead = Lead(id=None, source="hn", job_id="1", contact_email="jobs@acme.test")
    env.db.add_lead(lead)
    result = await env.service._draft_email({"description": LETTERS["de"]}, {}, lead)
    assert result["cover_letter"] == f"{LETTERS['de']}\n\n{LINES['de']}"
    assert lead.meta["letter_ai_line"] == LINES["de"]


# ----------------------------------------------------------------------------
# Sin el aviso de IA, o sin una respuesta, la carta no se envía sola
# ----------------------------------------------------------------------------
NO_LINE = "La carta no lleva el aviso de que usas IA"
NO_ANSWER = "Preguntas del cliente que quedaron sin respuesta: 1"


def clean_payload(language: str = "de", **overrides) -> dict:
    data = {**draft_payload(cover_letter=LETTERS[language]), "answers": []}
    return {**data, **overrides}


async def ingest(env, source: str, data: dict, **fields) -> Lead:
    env.llm.draft_data = data
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    raw = job_raw(job_type="fixed", budget="$500", description=LETTERS["de"], **fields)
    return await env.service.ingest_job(raw, source=source, apply_filters=False)


@pytest.fixture
def live(tmp_path, monkeypatch):
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    use_owner(env)
    env.prepared = []

    async def prepare(lead_id, *args, **kwargs):
        env.prepared.append(lead_id)
        return env.db.get_lead(lead_id)

    env.real_prepare = env.service.prepare
    monkeypatch.setattr(env.service, "prepare", prepare)
    return env


@pytest.mark.parametrize("written", [True, False])
async def test_a_bid_without_the_line_is_not_sent_alone(live, written):
    texts = {"program_texts": {"ai_line": LINES["de"]}} if written else {}
    lead = await ingest(live, "upwork", clean_payload(**texts))
    assert bool(live.prepared) is written
    assert ("ai_line_missing" in lead.meta) is not written
    assert (NO_LINE in "\n".join(live.notifier.messages)) is not written
    if written:
        return
    with pytest.raises(ServiceError, match="sin el aviso de que usas IA"):
        await live.real_prepare(lead.id, None, automatic=True)


@pytest.mark.parametrize("written", [True, False])
async def test_an_email_without_the_line_is_not_sent_alone(live, written):
    live.llm.email_draft_data = email_draft_payload(body=LETTERS["de"])
    if written:
        live.llm.email_draft_data["program_texts"] = {"ai_line": LINES["de"]}
    live.llm.score_data = score_payload(autonomy=28, fit=20)
    raw = job_raw(id="hn-1", description=f"{LETTERS['de']} jobs@acme.test")
    lead = await live.service.ingest_job(raw, source="hn", apply_filters=False)
    assert lead.contact_email == "jobs@acme.test"
    assert bool(live.prepared) is written
    assert (NO_LINE in "\n".join(live.notifier.messages)) is not written


@pytest.mark.parametrize("language", ["es", "en"])
@pytest.mark.parametrize(
    ("key", "prepare_text", "confirm_text"),
    [
        (
            "ai_line_missing",
            ("sin el aviso de que usas IA", "no line saying that you use AI"),
            ("sin el aviso de que usas IA", "no line saying that you use AI"),
        ),
        (
            "answers_dropped",
            ("falta la respuesta", "the answer to a question"),
            ("Falta la respuesta", "The answer to a question"),
        ),
    ],
)
async def test_the_reason_is_told_in_the_language_of_the_owner(
    env, language, key, prepare_text, confirm_text
):
    env.settings.ui_language = language
    index = ["es", "en"].index(language)
    # También con contacto quitado: el motivo nuevo dice más.
    lead = Lead(id=None, source="hn", job_id="1", status="preview_ready")
    lead.cover_letter = LETTERS["de"]
    lead.meta = {key: 1, "contact_removed": [{"kind": "email", "fragment": "x"}]}
    lead = env.db.add_lead(lead)
    assert env.service._auto_send_hold(lead) == key
    assert prepare_text[index] in env.service._prepare_hold_message(key, lead)
    held = await env.service.confirm(lead.id, None, automatic=True)
    assert held.status == "preview_ready"
    assert confirm_text[index] in env.notifier.messages[-1]


OWN_WORDS = "PS: Diesen Text habe ich mit künstlicher Intelligenz entworfen."
OWN_PORTUGUESE = (
    "P.S. Uso ferramentas de IA no meu fluxo de trabalho, inclusive para redigir esta "
    "nota. Reviso tudo pessoalmente antes de enviar."
)
BUILT_CHATBOTS = "Ich habe schon drei KI-Chatbots für Kunden gebaut."
PUT_BACK = (
    "Volví a poner la línea que dice que usas IA. Para usar otra, escríbela al final "
    "de la carta."
)
OWN_WAY = "Si ya lo escribiste con tus palabras, puedes enviarla"


async def change(env, lead: Lead, text: str, conversation: bool) -> Lead:
    """Cambia la carta con «Editar» o con una propuesta de la conversación."""
    service = env.service
    if not conversation:
        return await service.apply_edit(lead.id, text)
    lead = env.db.get_lead(lead.id)
    thread = service._load_thread(lead)
    thread["pending_proposal"] = {"cover_letter": text}
    service._save_thread(lead, thread)
    return await service.apply_proposal(lead.id)


@pytest.mark.parametrize("conversation", [False, True])
async def test_the_configured_line_stays_after_later_edits(live, conversation):
    lead = await ingest(live, "upwork", clean_payload())
    still = await change(live, lead, LETTERS["de"], conversation)
    assert live.service._auto_send_hold(still) == "ai_line_missing"
    assert NO_LINE in live.notifier.messages[-1]
    assert OWN_WAY in live.notifier.messages[-1]
    for body in (LETTERS["de"], LETTERS["de"].replace("Texte", "Daten")):
        text = f"{body}\n\n{DEFAULT_AI_LINE}"
        for _ in range(2):
            edited = await change(live, lead, text, conversation)
            assert edited.cover_letter == text
            assert live.service._auto_send_hold(edited) is None
            assert "IA" not in live.notifier.messages[-1]


async def test_a_letter_of_the_previous_version_keeps_its_line(live):
    lead = await ingest(live, "upwork", clean_payload())
    text = f"{LETTERS['de']}\n\n{DEFAULT_AI_LINE}"
    lead.cover_letter = text
    lead.meta.pop("ai_line_missing")
    live.db.update_lead(lead)
    saved = await live.service.apply_edit(lead.id, text)
    assert saved.cover_letter == text
    assert live.service._auto_send_hold(saved) is None


@pytest.mark.parametrize("conversation", [False, True])
@pytest.mark.parametrize(
    ("language", "line"),
    [("de", OWN_WORDS), ("de", BUILT_CHATBOTS), ("pt", OWN_PORTUGUESE)],
)
async def test_what_the_owner_writes_stays_once(live, language, line, conversation):
    """El programa no adivina si una línea propia es el aviso."""
    lead = await ingest(live, "upwork", clean_payload(language))
    text = f"{LETTERS[language]}\n\n{line}"
    for _ in range(2):
        edited = await change(live, lead, text, conversation)
        assert edited.cover_letter == text
        assert live.service._auto_send_hold(edited) == "ai_line_missing"
        assert OWN_WAY in live.notifier.messages[-1]
    both = await change(live, lead, f"{text}\n\n{DEFAULT_AI_LINE}", conversation)
    assert both.cover_letter == f"{text}\n\n{DEFAULT_AI_LINE}"
    assert live.service._auto_send_hold(both) is None
    removed = await change(live, lead, LETTERS[language], conversation)
    assert removed.cover_letter == LETTERS[language]
    assert live.service._auto_send_hold(removed) == "ai_line_missing"


@pytest.mark.parametrize("conversation", [False, True])
async def test_the_line_of_the_model_while_the_owner_leaves_it(live, conversation):
    line = LINES["de"]
    lead = await ingest(live, "upwork", clean_payload(program_texts={"ai_line": line}))
    whole = f"{LETTERS['de']}\n\n{line}"
    assert lead.cover_letter == whole
    # Borrarla sin más: vuelve, como en español e inglés, y se dice.
    back = await change(live, lead, LETTERS["de"], conversation)
    assert back.cover_letter == whole
    assert PUT_BACK in live.notifier.messages[-1]
    # Con otro párrafo detrás queda donde está, una sola vez.
    text = f"{whole}\n\n{BUILT_CHATBOTS}"
    moved = await change(live, lead, text, conversation)
    assert moved.cover_letter == text
    assert live.service._auto_send_hold(moved) is None
    # Cambiada por el dueño ya no es la del programa.
    own = f"{LETTERS['de']}\n\n{OWN_WORDS}"
    changed = await change(live, lead, own, conversation)
    assert changed.cover_letter == own
    assert live.service._auto_send_hold(changed) == "ai_line_missing"


async def test_spanish_and_english_put_the_line_back_without_a_message(live):
    lead = await ingest(live, "upwork", clean_payload(cover_letter=TUNING_ENGLISH[0]))
    edited = await live.service.apply_edit(lead.id, TUNING_ENGLISH[0])
    assert edited.cover_letter == f"{TUNING_ENGLISH[0]}\n\n{DEFAULT_AI_LINE}"
    assert live.notifier.messages[-1] == "Borrador actualizado."


SIGN_OFFS = {
    "de": "Viele Grüße\nAna",
    "pt": "Atenciosamente,\nAna",
    "ja": "よろしくお願いいたします。\nAna",
}


@pytest.mark.parametrize("conversation", [False, True])
@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("language", SIGN_OFFS)
async def test_the_line_before_the_sign_off_is_not_doubled(
    live, language, written, conversation
):
    texts = {"program_texts": {"ai_line": LINES[language]}} if written else {}
    lead = await ingest(live, "upwork", clean_payload(language, **texts))
    body, sign_off = LETTERS[language], SIGN_OFFS[language]
    text = f"{body}\n\n{DEFAULT_AI_LINE}\n\n{sign_off}"
    for _ in range(3):
        edited = await change(live, lead, text, conversation)
        assert edited.cover_letter == text
        assert live.service._auto_send_hold(edited) is None
        assert live.service._letter_in_spanish(edited) is None


@pytest.mark.parametrize("conversation", [False, True])
@pytest.mark.parametrize("written", [False, True])
@pytest.mark.parametrize("language", SIGN_OFFS)
@pytest.mark.parametrize(
    ("greeting", "body", "line"),
    [
        ("Hi Ana,", TUNING_ENGLISH[0], DEFAULT_AI_LINE),
        ("Hola, Ana:", TUNING_SPANISH[0], DEFAULT_AI_LINE_ES),
    ],
)
async def test_a_letter_replaced_by_a_fixed_language_gets_its_line(
    live, language, written, conversation, greeting, body, line
):
    texts = {"program_texts": {"ai_line": LINES[language]}} if written else {}
    lead = await ingest(live, "upwork", clean_payload(language, **texts))
    text = f"{greeting}\n\n{body}"
    # La línea del modelo que quedó al final se cambia por la del idioma nuevo.
    for tail in ("", f"\n\n{LINES[language]}") if written else ("",):
        edited = await change(live, lead, text + tail, conversation)
        assert edited.cover_letter == f"{text}\n\n{line}"
        assert live.service._auto_send_hold(edited) is None
        assert "IA" not in live.notifier.messages[-1]


@pytest.mark.parametrize(
    "line", [DEFAULT_AI_LINE, OWN_WORDS, "P.S. I use AI tools and check everything."]
)
async def test_a_short_letter_does_not_get_a_second_line(live, line):
    lead = await ingest(live, "upwork", clean_payload())
    text = f"Katalog prüfen: gern, ab Montag.\n\n{line}"
    edited = await live.service.apply_edit(lead.id, text)
    assert edited.cover_letter == text


@pytest.mark.parametrize(
    "line",
    [
        "Viele Grüße, Ana",
        "Mit freundlichen Grüßen",
        "Schreiben Sie mir auf Telegram unter ana_dev",
        "Ich nutze KI. Schreiben Sie mir auf Telegram unter ana_dev",
    ],
)
async def test_a_text_that_is_not_the_line_holds_the_letter(live, line):
    texts = {"ai_line": line}
    lead = await ingest(live, "upwork", clean_payload(program_texts=texts))
    assert lead.cover_letter == LETTERS["de"]
    assert live.service._auto_send_hold(lead) == "ai_line_missing"
    live.llm.email_draft_data = email_draft_payload(
        body=LETTERS["de"], program_texts=texts
    )
    raw = job_raw(id="hn-1", description=f"{LETTERS['de']} jobs@acme.test")
    email = await live.service.ingest_job(raw, source="hn", apply_filters=False)
    assert email.cover_letter == LETTERS["de"]
    assert live.prepared == []
    email.preview = {"email": True, "to": "x", "subject": "y", "body": "z"}
    assert NO_LINE in live.service.render_preview(email)


@pytest.mark.parametrize(
    "line",
    [
        *LINES.values(),
        OWN_WORDS,
        "J’utilise l’IA et je relis tout.",
        "Я использую ИИ и всё проверяю.",
        "Работаю с помощью искусственного интеллекта.",
        "作業には人工知能を使っています。",
        "作業には生成AIを使っています。",
        "我在工作中使用人工智能。",
        "작업에 생성형 AI를 사용합니다.",
        "작업에 인공지능을 사용합니다.",
        "İşimde yapay zekâ araçları kullanıyorum.",
        "Işimde yapay zeka kullanıyorum.",
        "Korzystam ze sztucznej inteligencji.",
        "Використовую штучний інтелект.",
        "أستخدم أدوات ذكاء اصطناعي في عملي.",
    ],
)
def test_the_line_mentions_ai_in_any_language(line):
    assert usable_line(line) == line


def usable_line(line: str, ai_line: str = DEFAULT_AI_LINE, letter: str = "de") -> str:
    data = {"cover_letter": LETTERS[letter], "program_texts": {"ai_line": line}}
    return other_texts(data, ai_line).get("ai_line", "")


def test_a_translation_of_a_line_without_ai_is_not_used():
    # No hay cómo saber si la traducción dice lo mismo: la carta queda retenida.
    assert usable_line(LINES["de"], "I check every delivery myself.") == ""


def test_a_portuguese_line_that_looks_spanish_is_used():
    assert letter_language(OWN_PORTUGUESE) == "es"
    assert usable_line(OWN_PORTUGUESE, letter="pt") == OWN_PORTUGUESE
    assert usable_line(DEFAULT_AI_LINE_ES, letter="pt") == ""
    data = {
        "cover_letter": LETTERS["pt"],
        "proposed_charged_amount": 100,
        "program_texts": {"ai_line": OWN_PORTUGUESE},
    }
    letter = validate_draft(data, DEFAULT_AI_LINE)["cover_letter"]
    assert letter == f"{LETTERS['pt']}\n\n{OWN_PORTUGUESE}"
    # Una carta corta de idioma dudoso sigue con los textos de siempre.
    data["cover_letter"] = "Ok, React."
    letter = validate_draft(data, DEFAULT_AI_LINE)["cover_letter"]
    assert letter.endswith(DEFAULT_AI_LINE)


@pytest.mark.parametrize(
    "text",
    [
        "Schreiben Sie mir auf Telegram.",
        "Wir können über WhatsApp reden.",
        "この点はLINEでご説明します。",
        "Напишите мне в телеграме.",
        "请加我微信。",
        "Meine Antwort steht auf LinkedIn.",
    ],
)
def test_a_text_that_names_a_messenger_is_refused(text):
    data = {"program_texts": {"ai_line": f"KI. {text}", "empty_answer": text}}
    assert other_texts(data, DEFAULT_AI_LINE) == {}


async def test_an_edit_to_another_language_holds_the_letter(live):
    lead = await ingest(live, "upwork", clean_payload(cover_letter=TUNING_ENGLISH[0]))
    assert "ai_line_missing" not in lead.meta
    edited = await live.service.apply_edit(lead.id, LETTERS["de"])
    assert live.service._auto_send_hold(edited) == "ai_line_missing"
    back = await live.service.apply_edit(lead.id, TUNING_ENGLISH[0])
    assert live.service._auto_send_hold(back) is None


async def test_a_new_draft_clears_the_marks(env):
    use_owner(env)
    env.llm.draft_data = clean_payload(
        program_texts={"ai_line": LINES["de"], "empty_answer": ANSWERS["de"]}
    )
    lead = Lead(id=None, source="upwork", job_id="1")
    lead.meta = {"ai_line_missing": True, "answers_dropped": 2}
    lead = env.db.add_lead(lead)
    job = {"description": LETTERS["de"], "job_type": "hourly"}
    await env.service._draft(job, {"breakdown": {}}, lead)
    assert not {"ai_line_missing", "answers_dropped"} & lead.meta.keys()


@pytest.mark.parametrize("answer", [True, False])
async def test_a_dropped_answer_holds_until_a_new_draft(live, answer):
    data = payload("de")
    if not answer:
        del data["program_texts"]["empty_answer"]
    lead = await ingest(live, "upwork", data)
    assert live.prepared == []
    assert "ai_line_missing" not in lead.meta
    assert (NO_ANSWER in "\n".join(live.notifier.messages)) is not answer
    hold = "contact_removed" if answer else "answers_dropped"
    assert live.service._auto_send_hold(lead) == hold
    # Editar la carta no trae la respuesta que falta.
    edited = await live.service.apply_edit(lead.id, lead.cover_letter)
    assert live.service._auto_send_hold(edited) == (None if answer else hold)


async def test_the_marks_survive_the_daily_cleanup(env):
    kept = {
        "ai_line_missing": True,
        "answers_dropped": 1,
        "letter_ai_line": LINES["de"],
    }
    entry = {"body": "x", "ai_line_missing": True}
    lead = Lead(id=None, source="upwork", job_id="1", meta={**kept, "follow_up": entry})
    lead = env.db.add_lead(lead)
    env.db.purge_derived(datetime.now(UTC) + timedelta(hours=1))
    meta = env.db.get_lead(lead.id).meta
    assert {key: meta[key] for key in kept} == kept
    assert meta["follow_up"] == entry


def test_an_empty_line_in_the_configuration_misses_nothing():
    assert not lacks_ai_line(LETTERS["de"], " ")


@pytest.mark.parametrize("written", [True, False])
async def test_a_followup_without_the_line_only_warns(env, written):
    use_owner(env)
    lead = Lead(id=None, source="hn", job_id="1", cover_letter=LETTERS["de"])
    env.llm.email_followup_data = {"subject": "Katalog", "body": LETTERS["de"]}
    if written:
        env.llm.email_followup_data["program_texts"] = {"ai_line": LINES["de"]}
    draft = await env.service._draft_followup(lead)
    assert ("ai_line_missing" in draft) is not written
    lead.meta["follow_up"] = draft
    shown = env.service.render_followup(lead)
    assert ("Este correo no lleva el aviso de que usas IA" in shown) is not written


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize(
    ("method", "schema", "extra"),
    [
        ("draft", DRAFT_SCHEMA, ()),
        ("draft_email", EMAIL_DRAFT_SCHEMA, ()),
        ("draft_email_followup", EMAIL_FOLLOWUP_SCHEMA, ({},)),
    ],
)
def test_the_schema_has_the_texts_only_if_asked(
    env, monkeypatch, asked, method, schema, extra
):
    seen = []
    client = LlmClient(env.settings)
    monkeypatch.setattr(client, "complete", lambda _p, s, **_k: seen.append(s) or {})
    reasons = {"fit": "x"} | ({"program_texts": "x"} if asked else {})
    before = json.dumps(schema)
    options = {"posting_rules": True} if method == "draft" else {}
    getattr(client, method)("perfil", {}, reasons, *extra, **options)
    assert json.dumps(schema) == before
    if not asked:
        assert seen == [schema]
        return
    added = seen[0]["properties"].pop("program_texts")
    assert set(added["properties"]) == {"ai_line", "empty_answer"}
    assert seen == [schema]
