from __future__ import annotations

from pathlib import Path

from ronin.models import Lead
from ronin.upwork_terms import format_ask_user
from tests.conftest import build_env

FIXTURES = Path(__file__).parent / "fixtures"
HEADER = "Términos de Upwork (Dispute Assistance), obligatorios antes de enviar:"
FOOTER = "¿Los entiendes? «Entiendo y confirmo» los acepta y envía la propuesta."


def _lead_241_text() -> str:
    return (FIXTURES / "upwork_ask_user_lead241.txt").read_text(encoding="utf-8")


def test_format_ask_user_lead_241_drops_instruction_and_keeps_terms() -> None:
    raw = _lead_241_text()
    rendered = format_ask_user(raw)

    assert rendered == "\n\n".join([HEADER, *raw.split("\n\n")[1:], FOOTER])
    assert rendered.startswith(HEADER + "\n\n")
    assert rendered.endswith("\n\n" + FOOTER)
    assert "Show the three paragraphs" not in rendered
    assert "Do you understand?" not in rendered

    paragraphs = raw.split("\n\n")
    terms = paragraphs[1:]
    assert len(terms) == 3
    for term in terms:
        assert term in rendered


def test_format_ask_user_unknown_shape_falls_back_to_raw() -> None:
    raw = "Only one paragraph with no assistant instruction."
    assert format_ask_user(raw) == raw


def test_format_ask_user_instruction_only_falls_back_to_raw() -> None:
    raw = 'Show the paragraphs below as separate paragraphs, then ask "OK?"'
    assert format_ask_user(raw) == raw


def test_format_ask_user_non_str_uses_str() -> None:
    assert format_ask_user(None) == "None"


def test_preview_without_ask_user_is_unchanged(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    lead = Lead(
        id=None,
        source="upwork",
        job_id="job-1",
        title="Landing page",
        cover_letter="Hola",
        preview={"connects_cost": 8, "connects_balance": 100},
    )
    text = env.service.render_preview(lead)
    assert "Términos de Upwork" not in text
    assert text.endswith("Hola")


def test_preview_with_ask_user_renders_clean_terms(tmp_path: Path) -> None:
    env = build_env(tmp_path)
    raw = _lead_241_text()
    lead = Lead(
        id=None,
        source="upwork",
        job_id="job-241",
        title="API fixed price",
        cover_letter="Hola",
        preview={"ask_user": raw},
    )
    text = env.service.render_preview(lead)
    assert "Show the three paragraphs" not in text
    assert HEADER in text
    assert FOOTER in text
    assert text.endswith(FOOTER)
