from __future__ import annotations

HEADER = "Términos de Upwork (Dispute Assistance), obligatorios antes de enviar:"
FOOTER = "¿Los entiendes? «Entiendo y confirmo» los acepta y envía la propuesta."
HEADER_EN = "Upwork terms (Dispute Assistance), required before sending:"
FOOTER_EN = (
    "Do you understand them? “I understand and confirm” accepts them and sends the "
    "proposal."
)

_INSTRUCTION_MARKERS = ("show the", "paragraph", "then ask")


def _is_instruction(paragraph: str) -> bool:
    lowered = paragraph.lower()
    return all(marker in lowered for marker in _INSTRUCTION_MARKERS)


def format_ask_user(raw: object, language: str = "es") -> str:
    text = str(raw)
    paragraphs = text.split("\n\n")
    index = 0
    while index < len(paragraphs) and _is_instruction(paragraphs[index]):
        index += 1
    if index == 0:
        return text
    terms = [paragraph for paragraph in paragraphs[index:] if paragraph.strip()]
    if not terms:
        return text
    header, footer = (HEADER_EN, FOOTER_EN) if language == "en" else (HEADER, FOOTER)
    return "\n\n".join([header, *terms, footer])
