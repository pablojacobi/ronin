"""Validación de borradores de propuesta y de correo."""

from __future__ import annotations

from typing import Any

from ..terms import TermsError, validate_milestones
from .contact import _check_contact
from .errors import DraftLengthError, RubricError
from .letter_language import (
    ai_line_for,
    count_words,
    other_texts,
    strip_ai_line,
    with_ai_line,
)
from .links import NO_SITE, Site, _mask_allowed_links, strip_unlisted_links

ESTIMATED_DURATIONS = frozenset(
    {"less_than_1_month", "1_to_3_months", "3_to_6_months", "more_than_6_months"}
)


def validate_draft(
    data: dict,
    ai_line: str,
    *,
    job_type: str | None = None,
    max_body: int = 1800,
    max_words: int | None = None,
    max_total: int = 5000,
    allowed_links: list[str] | None = None,
    posting_links: list[str] | None = None,
    opening_phrase: str | None = None,
    site: Site = NO_SITE,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RubricError(
            "el borrador no es un objeto JSON", "the draft is not a JSON object"
        )
    cover = data.get("cover_letter")
    if not isinstance(cover, str) or not cover.strip():
        raise RubricError("falta cover_letter", "cover_letter is missing")
    cover = cover.strip()
    if opening_phrase:
        from ..posting_rules import strip_leading_phrase

        cover = strip_leading_phrase(cover, opening_phrase).strip()
        if not cover:
            raise RubricError("falta cover_letter", "cover_letter is missing")
    if len(cover) > max_body:
        raise RubricError(
            f"cover_letter de {len(cover)} caracteres supera {max_body}",
            f"cover_letter of {len(cover)} characters exceeds {max_body}",
        )
    if max_words is not None and count_words(cover) > max_words:
        raise DraftLengthError(
            f"cover_letter supera {max_words} palabras",
            f"cover_letter exceeds {max_words} words",
        )
    _check_contact(cover, "el borrador", allowed_links, posting_links, site)

    answers: list[dict[str, str]] = []
    raw_answers = data.get("answers") or []
    if not isinstance(raw_answers, list):
        raise RubricError("answers debe ser una lista", "answers must be a list")
    for item in raw_answers:
        if not isinstance(item, dict):
            raise RubricError(
                "cada respuesta debe ser un objeto", "each answer must be an object"
            )
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if not question or not answer:
            raise RubricError(
                "respuesta sin pregunta o sin texto",
                "an answer has no question or no text",
            )
        _check_contact(answer, "una respuesta", allowed_links, posting_links, site)
        answers.append({"question": question, "answer": answer})

    try:
        amount = float(data.get("proposed_charged_amount"))
    except (TypeError, ValueError) as exc:
        raise RubricError(
            "proposed_charged_amount inválido", "proposed_charged_amount is not valid"
        ) from exc
    if amount <= 0:
        raise RubricError(
            "proposed_charged_amount debe ser positivo",
            "proposed_charged_amount must be positive",
        )

    duration = data.get("estimated_duration")
    if duration in ("", None):
        duration = None
    if duration is not None and duration not in ESTIMATED_DURATIONS:
        raise RubricError(
            "estimated_duration inválido", "estimated_duration is not valid"
        )
    if job_type == "fixed" and duration is None:
        raise RubricError(
            "estimated_duration es obligatorio para precio fijo",
            "estimated_duration is required for a fixed price",
        )

    milestones: list[dict] = []
    raw_milestones = data.get("milestones")
    if isinstance(raw_milestones, list) and raw_milestones:
        try:
            milestones = validate_milestones(raw_milestones, amount)
        except TermsError:
            milestones = []
        for index, milestone in enumerate(milestones, start=1):
            _check_contact(
                str(milestone.get("description") or ""),
                f"el hito {index}",
                allowed_links,
                posting_links,
                site,
            )

    written = other_texts(data, ai_line).get("ai_line", "")
    cover = strip_ai_line(cover, ai_line, written)
    if opening_phrase:
        cover = strip_leading_phrase(cover, opening_phrase).strip()
    if not cover:
        raise RubricError("falta cover_letter", "cover_letter is missing")
    marker = ai_line_for(cover, ai_line, written)
    full = with_ai_line(cover, marker)
    if opening_phrase:
        full = f"{opening_phrase}\n\n{full}"
    if len(full) >= max_total:
        raise RubricError(
            f"la carta final supera {max_total} caracteres",
            f"the final letter exceeds {max_total} characters",
        )
    if marker and full.count(marker) != 1:
        raise RubricError(
            "la línea de IA debe aparecer exactamente una vez",
            "the AI line must appear exactly once",
        )
    return {
        "cover_letter": full,
        "answers": answers,
        "charged_amount": amount,
        "amount_reason": str(data.get("amount_reason") or "").strip(),
        "estimated_duration": duration,
        "milestones": milestones,
    }


def validate_email_draft(
    data: dict,
    ai_line: str,
    *,
    allowed_links: list[str] | None = None,
    owner_email: str | None = None,
    max_body: int = 1500,
    max_total: int = 5000,
    site: Site = NO_SITE,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RubricError(
            "el borrador no es un objeto JSON", "the draft is not a JSON object"
        )
    links = list(allowed_links or [])
    subject, subject_changed = strip_unlisted_links(
        str(data.get("subject") or "").strip(), links, owner_email
    )
    body, body_changed = strip_unlisted_links(
        str(data.get("body") or "").strip(), links, owner_email
    )
    if not subject:
        raise RubricError("falta subject", "subject is missing")
    if not body:
        raise RubricError("falta body", "body is missing")
    if len(body) > max_body:
        raise RubricError(
            f"body de {len(body)} caracteres supera {max_body}",
            f"body of {len(body)} characters exceeds {max_body}",
        )
    _check_contact(
        _mask_allowed_links(subject, links, owner_email), "el asunto", site=site
    )
    _check_contact(
        _mask_allowed_links(body, links, owner_email), "el cuerpo", site=site
    )

    written = other_texts(data, ai_line).get("ai_line", "")
    body = strip_ai_line(body, ai_line, written)
    marker = ai_line_for(body, ai_line, written)
    full = with_ai_line(body, marker)
    if len(full) >= max_total:
        raise RubricError(
            f"el correo final supera {max_total} caracteres",
            f"the final email exceeds {max_total} characters",
        )
    if marker and full.count(marker) != 1:
        raise RubricError(
            "la línea de IA debe aparecer exactamente una vez",
            "the AI line must appear exactly once",
        )
    return {
        "subject": subject,
        "body": full,
        "removed_links": subject_changed or body_changed,
    }
