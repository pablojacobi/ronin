"""El inglés de los textos que arma `contact.py`, que salen en español."""

from __future__ import annotations

import re

_KINDS = {
    "un correo electrónico": "an email address",
    "un teléfono": "a phone number",
    "un canal de contacto": "an off-platform contact channel",
    "un enlace": "an off-platform link",
    "un dominio": "an off-platform domain",
    "un handle de contacto": "a contact handle",
}
_WHERE = {
    "el borrador": "the draft",
    "una respuesta": "an answer",
    "el asunto": "the subject",
    "el cuerpo": "the body",
    "el hito": "milestone",
}
_HIT_RE = re.compile(
    rf"\A(?:(?P<where>{'|'.join(_WHERE)})(?P<number> \d+)? contiene )?"
    rf'(?P<kind>{"|".join(_KINDS)})(?: [^":]*)?(?=: ")'
)


def contact_in_english(text: str) -> str:
    """`el borrador contiene un teléfono: "…"` en inglés; lo citado no cambia."""

    def translated(match: re.Match[str]) -> str:
        where = match["where"]
        prefix = f"{_WHERE[where]}{match['number'] or ''} contains " if where else ""
        return prefix + _KINDS[match["kind"]]

    return _HIT_RE.sub(translated, text)
