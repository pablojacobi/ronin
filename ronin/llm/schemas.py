"""Esquemas JSON de cada paso."""

from __future__ import annotations

from typing import Any

SCORE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "criteria": {"type": "object"},
        "bonus": {"type": "object"},
        "estimated_hours": {"type": ["number", "null"]},
        "risks": {"type": "string"},
        "autonomy_notes": {"type": "string"},
        "discard_reason": {"type": ["string", "null"]},
    },
    "required": ["criteria"],
}

OPENING_REQUEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["none", "insert", "hold"]},
        "word": {"type": ["string", "null"]},
    },
    "required": ["kind", "word"],
}

REQUESTED_DETAILS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": [
                    "experience",
                    "cost",
                    "timeline",
                    "start_date",
                    "availability",
                    "portfolio",
                    "other",
                ],
            },
            "quote": {"type": "string"},
            "answered": {"type": "boolean"},
            "evidence": {"type": ["string", "null"]},
        },
        "required": ["kind", "quote", "answered", "evidence"],
    },
}

CORE_EXPERIENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "missing": {"type": "boolean"},
        "skill": {"type": ["string", "null"]},
        "quote": {"type": ["string", "null"]},
    },
    "required": ["missing", "skill", "quote"],
}

_POSTING_RULE_FIELDS = frozenset(
    {"opening_request", "requested_details", "core_experience"}
)

DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cover_letter": {"type": "string"},
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                },
                "required": ["question", "answer"],
            },
        },
        "proposed_charged_amount": {"type": "number"},
        "amount_reason": {"type": "string"},
        "estimated_duration": {
            "type": ["string", "null"],
            "enum": [
                "less_than_1_month",
                "1_to_3_months",
                "3_to_6_months",
                "more_than_6_months",
                None,
            ],
        },
        "milestones": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "amount": {"type": "number"},
                    "due_date": {"type": "string"},
                },
                "required": ["description", "amount"],
            },
        },
        "opening_request": OPENING_REQUEST_SCHEMA,
        "requested_details": REQUESTED_DETAILS_SCHEMA,
        "core_experience": CORE_EXPERIENCE_SCHEMA,
    },
    "required": [
        "cover_letter",
        "proposed_charged_amount",
        "opening_request",
        "requested_details",
        "core_experience",
    ],
}


ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "proposal": {
            "type": "object",
            "properties": {
                "cover_letter": {"type": "string"},
                "charged_amount": {"type": "number"},
                "milestones": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "amount": {"type": "number"},
                            "due_date": {"type": "string"},
                        },
                        "required": ["description", "amount"],
                    },
                },
            },
        },
        "research_queries": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 2,
        },
    },
    "required": ["answer"],
}

RESEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "findings": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["findings"],
}

EMAIL_DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "body": {"type": "string"},
    },
    "required": ["subject", "body"],
}

EMAIL_FOLLOWUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "body": {"type": "string"},
    },
    "required": ["subject", "body"],
}

REPLY_DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"reply": {"type": "string"}},
    "required": ["reply"],
}

PROGRAM_TEXTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ai_line": {"type": "string"},
        "empty_answer": {"type": "string"},
    },
}


def with_program_texts(
    schema: dict[str, Any], score_reasons: dict[str, str]
) -> dict[str, Any]:
    """El esquema con los textos del programa, solo si el pedido los menciona.

    Sin la propiedad, un proveedor con salida estructurada los descarta.
    """
    if "program_texts" not in score_reasons:
        return schema
    properties = {**schema["properties"], "program_texts": PROGRAM_TEXTS_SCHEMA}
    return {**schema, "properties": properties}
