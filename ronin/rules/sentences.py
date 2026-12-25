"""Partición en oraciones y retiro de las que traen contacto."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from functools import partial
from itertools import groupby
from operator import itemgetter

from .contact import _contact_hits, _find_phone, _short_fragment
from .links import NO_SITE, Site

# «。» y sus pares cierran la oración aunque no los siga un espacio.
_WIDE_PUNCT = "。！？｡"
_SENTENCE_PUNCT = re.compile(
    rf"[.!?।؟۔]+[\"'”’)\]]*|[{_WIDE_PUNCT}]+[\"'”’)\]」』）】]*"
)
_ABBREVIATIONS = frozenset(
    {
        "e.g",
        "i.e",
        "etc",
        "vs",
        "mr",
        "mrs",
        "ms",
        "dr",
        "st",
        "jr",
        "sr",
        "inc",
        "ltd",
        "approx",
        "fig",
        "no",
        "vol",
        "al",
        "a.m",
        "p.m",
    }
)
# Vueltas seguidas en busca de teléfonos antes de quitar el bloque entero.
_MAX_PHONE_ROUNDS = 12
# Las primeras, de a una entre cifras seguidas: lo que queda puede leerse distinto.
_CAREFUL_ROUNDS = 4
_LETTER_RE = re.compile(r"[^\W\d_]")
_ENDS_IN_FIGURE_RE = re.compile(r"\d\W*\Z")
_STARTS_WITH_FIGURE_RE = re.compile(r"\W*\d")
_BULLET_RE = re.compile(r"\s*(?:[-*•]|\d+[.)])\s+")


def _is_sentence_break(text: str, match: re.Match[str]) -> bool:
    end = match.end()
    if match[0][0] in _WIDE_PUNCT:
        return end < len(text)
    if end >= len(text) or not text[end].isspace():
        return False
    index = end
    while index < len(text) and text[index].isspace():
        index += 1
    if index >= len(text):
        return False
    before = text[max(0, match.start() - 80) : match.start()].rstrip()
    token = re.split(r"\s+", before)[-1] if before else ""
    token = token.strip("\"'“”‘’()[]¿¡")
    token = token.rstrip(".")
    lowered = token.lower()
    if lowered in _ABBREVIATIONS:
        return False
    if re.fullmatch(r"v\d+", lowered):
        return False
    return not (len(token) == 1 and token.isalpha() and token.isupper())


def sentence_breaks(text: str) -> list[tuple[int, int]]:
    """El comienzo y el final de cada cierre de oración."""
    return [
        match.span()
        for match in _SENTENCE_PUNCT.finditer(text)
        if _is_sentence_break(text, match)
    ]


def split_sentences(text: str) -> list[str]:
    """Parte en oraciones sin romper dominios, versiones, montos ni URLs."""
    sentences: list[str] = []
    start = 0
    for _, end in sentence_breaks(text):
        sentences.append(text[start:end].strip())
        start = end
    tail = text[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def _tidy_removed_text(text: str) -> str:
    text = "\n".join(line.strip(" ") for line in text.split("\n"))
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"(?m)^[ \t]*(?:[-*•]|\d+[.)])[ \t]*$", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _sentence_span(
    text: str, breaks: list[tuple[int, int]], start: int, end: int
) -> tuple[int, int]:
    """La oración de un tramo en sus líneas, o las líneas enteras con su salto."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    before = bisect_right(breaks, start, key=itemgetter(1))
    left = max(line_start, breaks[before - 1][1]) if before else line_start
    bullet = _BULLET_RE.match(text, line_start)
    if bullet and left <= line_start and bullet.end() <= start:
        left = bullet.end()
    after = bisect_left(breaks, end, key=itemgetter(0))
    right = min(line_end, breaks[after][1]) if after < len(breaks) else line_end
    if left == line_start and right == line_end < len(text):
        right += 1
    return left, right


def _any_between(places: list[int], start: int, end: int) -> bool:
    index = bisect_left(places, start)
    return index < len(places) and places[index] < end


def _joining_lines(text: str, start: int, end: int) -> tuple[int, int]:
    """Las líneas de un teléfono y las vecinas que, sin ellas, formarían otro."""
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end) + 1 or len(text)
    index = left
    while index:
        above = text.rfind("\n", 0, index - 1) + 1
        line = text[above:index]
        if _ENDS_IN_FIGURE_RE.search(line):
            left = above
        elif line.strip():
            break
        index = above
    index = right
    while index < len(text):
        below = text.find("\n", index) + 1 or len(text)
        line = text[index:below]
        if _STARTS_WITH_FIGURE_RE.match(line):
            right = below
        elif line.strip():
            break
        index = below
    return left, right


def _without_spans(text: str, spans: list[tuple[int, int]]) -> str:
    joined: list[list[int]] = []
    for left, right in spans:
        if joined and joined[-1][1] == left:
            joined[-1][1] = right
        else:
            joined.append([left, right])
    parts, last = [], 0
    for left, right in joined:
        # Varias oraciones que ocupaban la línea entera también se llevan su salto.
        starts_line = left == 0 or text[left - 1] == "\n"
        if starts_line and text[right - 1] != "\n" and text[right : right + 1] == "\n":
            right += 1
        parts.append(text[last:left])
        last = right
    return _tidy_removed_text("".join(parts) + text[last:])


def remove_blocked_sentences(
    text: str,
    allowed_links: list[str] | None = None,
    *,
    posting_links: list[str] | None = None,
    site: Site = NO_SITE,
) -> tuple[str, list[dict[str, str]]]:
    """Quita las oraciones con contacto y devuelve qué se quitó."""
    current = text
    # Quitar una oración puede borrar la palabra que delataba al teléfono.
    spaced_amounts = _find_phone(text) is None
    removed: list[dict[str, str]] = []

    def hits() -> Iterator[tuple[str, str, str, int, int]]:
        return _contact_hits(
            current,
            allowed_links,
            posting_links,
            site,
            spaced_amounts=spaced_amounts,
            alone=True,
        )

    # Una vuelta por tipo: quitar de a una oración releería el texto cada vez. El tramo
    # hallado no es vacío, así que cada vuelta acorta el texto.
    phone_rounds = 0
    while kind := next(groupby(hits(), itemgetter(0)), None):
        phone_rounds += kind[0] == "phone"
        # Cada retiro puede juntar dos líneas en otro teléfono: a la larga, van todas.
        in_block = kind[0] == "phone" and phone_rounds > _MAX_PHONE_ROUNDS
        careful = kind[0] == "phone" and phone_rounds <= _CAREFUL_ROUNDS
        letters = [m.start() for m in _LETTER_RE.finditer(current)] if careful else []
        letter_between = partial(_any_between, letters)
        breaks = sentence_breaks(current)
        spans: list[tuple[int, int]] = []
        for name, label, fragment, start, end in kind[1]:
            place = bisect_right(spans, start, key=itemgetter(0))
            if place and spans[place - 1][1] >= end:
                continue
            if careful and (
                (place and not letter_between(spans[place - 1][1], start))
                or (place < len(spans) and not letter_between(end, spans[place][0]))
            ):
                break
            if in_block:
                left, right = _joining_lines(current, start, end)
                name, label = "lines", "un bloque de líneas que forma teléfonos"
            else:
                left, right = _sentence_span(current, breaks, start, end)
            place = bisect_left(spans, (left, right))
            # Lo que toca una oración ya quitada se vuelve a mirar sin ella.
            if (place and spans[place - 1][1] > left) or (
                place < len(spans) and spans[place][0] < right
            ):
                if careful:
                    break
                continue
            spans.insert(place, (left, right))
            removed.append(
                {"kind": name, "label": label, "fragment": _short_fragment(fragment)}
            )
        current = _without_spans(current, spans)
    return current.strip(), removed
