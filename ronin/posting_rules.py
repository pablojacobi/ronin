"""Verifica la clasificación de apertura que devuelve el modelo al redactar.

El texto del anuncio sigue siendo no confiable: el modelo solo lo clasifica y el
programa decide. Aquí solo se acepta una inserción automática cuando es un token
seguro, aparece en el anuncio y su oración no habla de humanos, bots ni IA.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .rubric import split_sentences

__all__ = [
    "CoreExperienceRule",
    "OpeningRule",
    "RequestedDetail",
    "clean_text",
    "resolve_core_experience",
    "resolve_opening",
    "resolve_requested_details",
    "starts_with_phrase",
    "strip_leading_phrase",
]

_SEPARATORS = ",;:!?."
_PHRASE_EDGE = " \t\r\n\"'“”‘’«»`*"
_MAX_SENTENCE = 4000
_MAX_REQUESTED_DETAILS = 10
_MAX_QUOTE = 200
_MAX_EVIDENCE = 400
_MAX_CORE_SKILL = 80
_DETAIL_KINDS = frozenset(
    {
        "experience",
        "cost",
        "timeline",
        "start_date",
        "availability",
        "portfolio",
        "other",
    }
)
_QUOTE_TRANSLATION = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "«": '"',
        "»": '"',
    }
)

_AI_SEGMENTS = frozenset(
    {
        "ai",
        "noai",
        "human",
        "humans",
        "humano",
        "humanos",
        "bot",
        "bots",
        "robot",
        "robots",
        "robotic",
        "chatgpt",
        "gpt",
        "llm",
        "automation",
        "automated",
    }
)

_INSULT_SEGMENTS = frozenset(
    {
        "fuck",
        "fucking",
        "shit",
        "bitch",
        "bastard",
        "asshole",
        "idiot",
        "moron",
        "stupid",
        "dumbass",
        "cunt",
        "dick",
        "pussy",
        "puta",
        "mierda",
        "idiota",
        "imbecil",
        "pendejo",
    }
)

_HUMAN_AI_RE = re.compile(
    r"\b(?:ai|a\.i\.?|artificial\s+intelligence|bots?|robots?|robotic|"
    r"humans?|humano|humanos|persons?|people|auto[- ]?bidders?|"
    r"auto[- ]?appl(?:y|ies)|automation|automated|assistant|chatgpt|gpts?|"
    r"llms?|claude|gemini|copilot|language\s+models?|"
    # Español, portugués, francés, alemán e italiano, sin tildes: ver _mentions.
    r"ias?|kis?|i\.\s?a\.?|k\.\s?i\.?|inteligencias?\s+artificia(?:l|les|is)|"
    r"intelligences?\s+artificielles?|intelligenz[ae]\s+artificial[ei]|"
    r"(?:kunstlich|kuenstlich)\w*\s+intelligenz\w*|"
    r"human[ao]s?|humain(?:e?s?|ement)|uman[oaie]|(?:un)?mensch\w*|"
    r"personas?|persone|personnes?|person(?:en)?|pessoas?|gente|gens|leute|"
    r"chatbots?|robos?|roboter\w*|robotic[ao]s?|robotiques?|"
    r"automatiza\w*|automacao|automacoes|automatis\w+|automazion[ei]|automatizzat\w*|"
    r"asistentes?|assistentes?|assistenti|assistante?s?|assistent(?:in|en)?|"
    r"modelos?\s+de\s+(?:lenguaje|linguagem)|modeles?\s+de\s+langage|"
    r"modell[oi]\s+linguistic[oi]|sprachmodell\w*)\b",
    re.I,
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


@dataclass(frozen=True)
class OpeningRule:
    """Resultado: insertar la palabra o retenerla para el dueño."""

    kind: str
    phrase: str | None = None
    hold_kind: str | None = None


@dataclass(frozen=True)
class RequestedDetail:
    """Dato pedido por el anuncio que la carta final no responde."""

    kind: str
    quote: str


@dataclass(frozen=True)
class CoreExperienceRule:
    """Experiencia central que el perfil no cubre, o que no se pudo comprobar."""

    unchecked: bool = False
    skill: str | None = None
    quote: str | None = None


def clean_text(text: str) -> str:
    """Quita controles y formatos Unicode y deja el texto en una sola línea."""
    cleaned = "".join(
        char
        for char in str(text or "")
        if not (unicodedata.category(char).startswith("C") and not char.isspace())
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize(text: str) -> str:
    translated = clean_text(text).translate(_QUOTE_TRANSLATION)
    return translated.casefold()


def resolve_requested_details(
    request: object,
    posting_text: str | None,
    cover_letter: str | None,
    trusted_model: bool,
) -> list[RequestedDetail]:
    """Devuelve los datos pedidos que la carta no responde verificablemente."""
    if not isinstance(request, list):
        return []
    posting = _normalize(str(posting_text or ""))
    letter = _normalize(str(cover_letter or ""))
    missing: list[RequestedDetail] = []
    seen: set[tuple[str, str]] = set()
    for item in request[:_MAX_REQUESTED_DETAILS]:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in _DETAIL_KINDS:
            continue
        quote = item.get("quote")
        if not isinstance(quote, str):
            continue
        quote = clean_text(quote)
        if not quote or len(quote) > _MAX_QUOTE:
            continue
        normalized_quote = _normalize(quote)
        if not normalized_quote or normalized_quote not in posting:
            continue
        answered = item.get("answered")
        if not isinstance(answered, bool):
            continue
        evidence = item.get("evidence")
        if evidence is not None and not isinstance(evidence, str):
            continue
        verified = False
        if answered and trusted_model and kind != "other" and isinstance(evidence, str):
            evidence = clean_text(evidence)
            if evidence and len(evidence) <= _MAX_EVIDENCE:
                normalized_evidence = _normalize(evidence)
                verified = bool(normalized_evidence) and normalized_evidence in letter
        if verified:
            continue
        key = (kind, normalized_quote)
        if key in seen:
            continue
        seen.add(key)
        missing.append(RequestedDetail(kind=kind, quote=quote))
    return missing


def resolve_core_experience(
    request: object, posting_text: str | None
) -> CoreExperienceRule | None:
    """Decide si el borrador marca una carencia de experiencia central.

    El modelo solo clasifica. Aquí se limpia y se verifica contra el anuncio:
    la cita solo se muestra si aparece en el texto. Devuelve None cuando no hay
    carencia (o cuando no hay campo que retener).
    """
    if not isinstance(request, dict):
        return CoreExperienceRule(unchecked=True)
    missing = request.get("missing")
    if not isinstance(missing, bool):
        return CoreExperienceRule(unchecked=True)
    if not missing:
        return None
    skill: str | None = None
    raw_skill = request.get("skill")
    if isinstance(raw_skill, str):
        cleaned = clean_text(raw_skill)
        if cleaned:
            skill = cleaned[:_MAX_CORE_SKILL]
    quote: str | None = None
    raw_quote = request.get("quote")
    if isinstance(raw_quote, str):
        cleaned = clean_text(raw_quote)
        if cleaned and len(cleaned) <= _MAX_QUOTE:
            normalized = _normalize(cleaned)
            if normalized and normalized in _normalize(str(posting_text or "")):
                quote = cleaned
    return CoreExperienceRule(skill=skill, quote=quote)


def starts_with_phrase(text: str, phrase: str) -> bool:
    """Indica si el texto empieza con la frase como palabra completa."""
    if not text or not phrase or len(text) < len(phrase):
        return False
    if text[: len(phrase)].casefold() != phrase.casefold():
        return False
    rest = text[len(phrase) :]
    return not rest or not rest[0].isalnum()


def strip_leading_phrase(text: str, phrase: str) -> str:
    """Quita la frase solo si termina su cláusula; si no, deja la carta entera."""
    if not starts_with_phrase(text, phrase):
        return text
    rest = text[len(phrase) :]
    stripped = rest.lstrip(" \t")
    if not stripped:
        return ""
    if stripped[0] in "\r\n" or stripped[0] in _SEPARATORS:
        return stripped.lstrip(" \t\r\n,;:!?.-–—")
    if stripped[0] in "—–" or re.match(r"[-–—][ \t]", stripped):
        return stripped.lstrip(" \t\r\n,;:!?.-–—")
    return text


def _iter_sentences(text: str):
    for piece in split_sentences(str(text or "")):
        for line in piece.splitlines():
            clean = line.strip()
            if clean:
                yield clean[:_MAX_SENTENCE]


def _segments(phrase: str) -> list[str]:
    return [part for part in re.split(r"[^a-z]+", phrase.casefold()) if part]


def _mentions_human_or_ai(phrase: str) -> bool:
    lowered = phrase.casefold()
    for needle in (
        "human",
        "robot",
        "notabot",
        "noai",
        "chatgpt",
        "claude",
        "gemini",
        "copilot",
        "gpt",
        "llm",
    ):
        if needle in lowered:
            return True
    normalized = re.sub(r"[^a-z]", "", lowered)
    for marker in ("notabot", "noai", "nobot", "botfree"):
        if marker in normalized:
            return True
    if lowered.endswith("bot"):
        return True
    return any(part in _AI_SEGMENTS for part in _segments(phrase))


def _is_insult(phrase: str) -> bool:
    return any(part in _INSULT_SEGMENTS for part in _segments(phrase))


def _is_certain_token(phrase: str) -> bool:
    if not 2 <= len(phrase) <= 30:
        return False
    if _TOKEN_RE.fullmatch(phrase) is None:
        return False

    from .rubric import find_contact

    return find_contact(phrase) is None


def _word_re(word: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(word)}(?!\w)")


def _mentions(text: str) -> bool:
    """Busca en el texto tal cual y sin tildes: la segunda pasada solo agrega."""
    if _HUMAN_AI_RE.search(text):
        return True
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return _HUMAN_AI_RE.search(plain) is not None


def _word_context(posting: str, word: str) -> tuple[bool, bool]:
    """Devuelve (aparece, hay mención humana/IA en su oración o vecinas)."""
    pattern = _word_re(word)
    sentences = list(_iter_sentences(posting))
    appears = False
    risky = False
    for index, sentence in enumerate(sentences):
        if not pattern.search(sentence):
            continue
        appears = True
        if _mentions(pattern.sub(" ", sentence)):
            risky = True
        for neighbour in (index - 1, index + 1):
            if 0 <= neighbour < len(sentences) and _mentions(sentences[neighbour]):
                risky = True
    return appears, risky


def _hold_phrase(word: str | None, posting: str) -> str | None:
    if not isinstance(word, str) or not word:
        return None
    if len(word) > 60 or word not in posting:
        return None
    for char in word:
        if char in "\u2028\u2029" or unicodedata.category(char).startswith("C"):
            return None
    return word


def _hold_kind(word: str | None, posting: str) -> str:
    if isinstance(word, str) and word:
        _appears, risky = _word_context(posting, word)
        if risky:
            return "ai_check"
    return "unsafe"


def _insert_is_verified(word: str, posting: str, trusted_model: bool) -> bool:
    if not trusted_model or not _is_certain_token(word):
        return False
    if _mentions_human_or_ai(word) or _mentions(word) or _is_insult(word):
        return False
    appears, risky = _word_context(posting, word)
    return appears and not risky


def resolve_opening(
    request: object,
    posting_text: str | None,
    trusted_model: bool,
) -> OpeningRule | None:
    """Convierte la clasificación del modelo en la regla que aplica el programa."""
    if not isinstance(request, dict):
        return OpeningRule(kind="hold", phrase=None, hold_kind="unsafe")
    posting = str(posting_text or "")
    kind = request.get("kind")
    word = request.get("word")
    if word is not None and not isinstance(word, str):
        return OpeningRule(kind="hold", phrase=None, hold_kind="unsafe")
    if kind == "none":
        return None
    if kind not in {"insert", "hold"}:
        return OpeningRule(kind="hold", phrase=None, hold_kind="unsafe")
    if kind == "hold":
        return OpeningRule(
            kind="hold",
            phrase=_hold_phrase(word, posting),
            hold_kind=_hold_kind(word, posting),
        )
    if word is not None and _insert_is_verified(word, posting, trusted_model):
        return OpeningRule(kind="insert", phrase=word)
    return OpeningRule(
        kind="hold",
        phrase=_hold_phrase(word, posting),
        hold_kind=_hold_kind(word, posting),
    )
