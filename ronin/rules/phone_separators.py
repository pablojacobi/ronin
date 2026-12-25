"""Teléfonos escritos con separadores que también usan las cifras corrientes."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator
from itertools import pairwise

Span = tuple[int, int]

# Lo que no se ve entre dos cifras: espacios y uniones de ancho cero.
INVISIBLE = "\u200b\u200c\u200d\u2060\ufeff"
# El guion de cifras, el signo menos y el punto medio.
MIDDLE_MARKS = "\u2012\u2212\u00b7"

_UNSEEN_RE = re.compile(f"[{INVISIBLE}]+")
_UNUSUAL_RE = re.compile(rf"\d[^\d\r\n]*[{INVISIBLE}{MIDDLE_MARKS}]")
# El menos y el punto medio también son de una cuenta: «1200 − 300 − 450».
_OPERATOR_RE = re.compile("[\u2212\u00b7]")
_LOOSE_OPERATOR_RE = re.compile(r"(?<![\d)])[\u2212\u00b7]|[\u2212\u00b7](?![\d(])")

_YEAR_RE = re.compile(r"(?:19|20)\d\d")
# Las medidas de una pantalla y los tamaños de memoria que no terminan en 0.
_SIZES = frozenset({"768", "1366", "1536", "1792"} | {str(2**n) for n in range(4, 24)})


def _is_plain(group: str) -> bool:
    """Una cifra corriente: redonda, un año o una medida."""
    if group[0] == "0":
        return group == "000"
    return group[-1] == "0" or group in _SIZES or _YEAR_RE.fullmatch(group) is not None


def _plain_groups(groups: list[str]) -> int:
    return sum(map(_is_plain, groups))


class PlainText:
    """El texto con separadores corrientes, y de dónde salió cada tramo.

    Lo invisible se quita, que puede partir un grupo de cifras. Con `split`, entre dos
    cifras pasa a guion, que también puede separar los grupos; y el guion de cifras,
    que si no vale como semirraya, también.
    """

    def __init__(self, text: str, *, split: bool = False) -> None:
        self._source = text
        marks = {"\u2212": "-", "\u00b7": "-", "\u2012": "-" if split else "\u2013"}
        # Desde qué sitio se corre el texto, y cuánto.
        self._cuts = [0]
        self._shifts = [0]
        parts, last, shift = [], 0, 0
        for match in _UNSEEN_RE.finditer(text):
            start, end = match.span()
            around = text[start - 1 : start] + text[end : end + 1]
            filler = "-" if split and len(around) == 2 and around.isdecimal() else ""
            parts += [text[last:start], filler]
            self._cuts.append(start - shift + len(filler))
            shift += end - start - len(filler)
            self._shifts.append(shift)
            last = end
        self.text = ("".join(parts) + text[last:]).translate(str.maketrans(marks))

    def _place(self, index: int) -> int:
        return index + self._shifts[bisect_right(self._cuts, index) - 1]

    def source_span(self, span: Span) -> Span:
        return self._place(span[0]), self._place(span[1] - 1) + 1

    def new_phones(self, found: Iterable[Span]) -> Iterator[Span]:
        """Los tramos que traen una de esas marcas y no son una cuenta."""
        for span in found:
            start, end = self.source_span(span)
            source = self._source[start:end]
            if not _UNUSUAL_RE.search(source):
                continue
            groups = _DIGITS_RE.findall(self.text, *span)
            if source[0] == "+":
                is_sum = _plain_groups(groups) == len(groups) or (
                    _OPERATOR_RE.search(source) is not None
                    and _plain_groups(groups[1:]) >= 2
                )
            else:
                is_sum = (
                    sum(map(len, groups)) < 8
                    or _plain_groups(groups) >= 2
                    or _LOOSE_OPERATOR_RE.search(source) is not None
                    or "=" in self._source[max(0, start - 2) : start]
                    or "=" in self._source[end : end + 2]
                )
            if not is_sum:
                yield start, end


# Cifras unidas por «/», «:», «,» o «_» pegados, y por los separadores de siempre.
_CHAIN_RE = re.compile(
    r"""
    (?<!\d)(?:\+[ ]?\(?|\()?\d++
    (?:(?:\)[ ]?|[/:,_]\(?|[^\S\r\n\u2028\u2029]\(?|[.\u2013\u2014-])\d++)++
    """,
    re.VERBOSE,
)
_DOUBTFUL_RE = re.compile(r"\d\)?([/:,_])\(?(?=\d)")
# Una fracción, una ruta, un puerto, un nombre o una versión que sigue.
_GOES_ON_RE = re.compile(r"\w|[/:_,.@\\\u2013\u2014-]\w|\s*=")
_DIGITS_RE = re.compile(r"\d+")
_LIST_GAP_RE = re.compile(r"[\s,;.*\u2022-]+")
_PART_RE = re.compile(r"\S+")
# «+56 (0) 9 1234 5678/79».
_MOST_PARTS = 6
_COMMA_AMOUNT_RE = re.compile(r"(?<![\d,])\d{1,3}(?:,\d{3})+(?![\d,])")
_CLOCK_RE = re.compile(r"(?<!\d)(?:[01]?\d|2[0-4]):[0-5]\d(?!\d)")
_DATE_RE = re.compile(
    r"(?<!\d)(?:\d{1,2}([/_:,.-])\d{1,2}\1(?:19|20)?\d\d"
    r"|(?:19|20)\d\d([/_:,.-])\d{1,2}\2\d{1,2})(?!\d)"
)
_UNIT_RE = re.compile(
    r"\s?(?:%|(?:ms|s|seg|min|h|hz|khz|mhz|ghz|px|pt|kb|mb|gb|tb|rps|qps|tps|fps|dpi)\b)",
    re.IGNORECASE,
)

_MONEY_BEFORE_RE = re.compile(
    r"(?:\b(?:usd|eur|clp|ars|mxn|pen|cop)|dólares|dolares|[$€£¥])\Z", re.IGNORECASE
)
_MONEY_AFTER_RE = re.compile(
    r"\s*(?:%|(?:k|m|mil|millones|usd|eur|clp|ars|mxn|pen|cop|dólares|dolares)\b)",
    re.IGNORECASE,
)

# Los que empiezan por 0, que se reconocen sin nada delante.
_FRENCH_RE = re.compile(r"0[1-9](?:/\d\d){4}")
_LEADING_ZERO_RE = re.compile(r"0\d{3} \d{3} \d{3}")
# Un prefijo de país pegado a su «+», y no «1 + 24/12/2026».
_COUNTRY_RE = re.compile(
    r"\+\(?(?:1|7|2[07]|3[0-469]|4[013-9]|5[1-8]|6[0-6]|8[1246]|9[0-58]"
    r"|(?:2[1-689]|3[578]|42|50|59|6[789]|8[0578]|9[679])\d)(?!\d)"
)
# Lo que se cuenta, «+20 345/1200 items», y no lo que sigue a un teléfono.
_COUNTED_RE = re.compile(
    r"\s+(?!(?:is|es|and|or|if|to|by|at|on|in|any|for|from|via|with|my|when|whenever"
    r"|anytime|tomorrow|today|now|y|o|u|e|si|a|al|de|en|por|para|con|mi|cuando"
    r"|mañana|hoy|ya|ou|et|est|und|ist)\b)[^\W\d_]",
    re.IGNORECASE,
)
# Lo que se cuenta aunque haya una palabra de teléfono: «Telegram 1500/2345 mensajes».
_COUNTED_THING_RE = re.compile(
    r"\s+(?:messages?|msgs?|mensajes?|mensagens|requests?|solicitudes|peticiones"
    r"|respuestas|responses|replies|chats?|conversations|conversaciones|users?|usuarios"
    r"|clients|clientes|customers|orders|pedidos|leads|rows|filas|items|tests|pruebas)\b",
    re.IGNORECASE,
)
# Anchos de pantalla corrientes: «Móvil 375/812/1440».
_SCREEN_RE = re.compile(
    r"3(?:20|60|75|90|93)|4(?:12|14|28|30|80)|6[04]0|768|8(?:12|20|34|44|96)"
    r"|1(?:024|080|280|366|440|536|600|920)|2560"
)


def _is_figure(fragment: str, groups: list[str]) -> bool:
    """Una fecha, una hora, un monto con comas o una lista de cifras corrientes."""
    return (
        _COMMA_AMOUNT_RE.search(fragment) is not None
        or _CLOCK_RE.search(fragment) is not None
        or _DATE_RE.search(fragment) is not None
        or _plain_groups(groups) >= 2
    )


def _is_international(text: str, span: Span, groups: list[str], digits: int) -> bool:
    """«+56 9 1234/5678» y «+49 171/1234567»."""
    return (
        digits >= 10
        and _COUNTRY_RE.match(text, *span) is not None
        and _COMMA_AMOUNT_RE.search(text, span[0] + 1, span[1]) is None
        and _DATE_RE.search(text, span[0] + 1, span[1]) is None
        and max(map(len, groups)) <= 8
        and _plain_groups(groups[1:]) < 2
        and _COUNTED_RE.match(text, span[1]) is None
    )


def _has_leading_zero(fragment: str, groups: list[str]) -> bool:
    if _FRENCH_RE.fullmatch(fragment):
        return len({int(b) - int(a) for a, b in pairwise(groups)}) > 1
    return _LEADING_ZERO_RE.fullmatch(" ".join(groups)) is not None and not _is_figure(
        fragment, groups
    )


def _is_named(fragment: str, groups: list[str]) -> bool:
    """Si vale con una palabra de teléfono delante: «Tel. 030/1234567»."""
    return (
        max(map(len, groups)) <= 8
        # «98/95/100/92» son puntajes.
        and any(int(group) > 100 or group[0] == "0" for group in groups)
        and "." not in fragment
        and not _is_figure(fragment, groups)
        and not any(map(_YEAR_RE.fullmatch, groups))
        and not _are_screens(groups)
    )


def _are_screens(groups: list[str]) -> bool:
    """Tres anchos o más, de menor a mayor."""
    return (
        len(groups) >= 3
        and all(map(_SCREEN_RE.fullmatch, groups))
        and all(int(a) < int(b) for a, b in pairwise(groups))
    )


def is_money(text: str, start: int, end: int) -> bool:
    """Si a un lado del tramo hay una moneda, un «mil» o un porcentaje."""
    while start and text[start - 1].isspace():
        start -= 1
    if _MONEY_BEFORE_RE.search(text[max(0, start - 8) : start]):
        return True
    return _MONEY_AFTER_RE.match(text, end) is not None


def _continues(text: str, previous: Span | None, span: Span) -> bool:
    """Si el tramo sigue a otro teléfono en una lista, repartido igual."""
    return (
        previous is not None
        and span[0] - previous[1] <= 8
        and _LIST_GAP_RE.fullmatch(text, previous[1], span[0]) is not None
        and _shape(text, previous) == _shape(text, span)
    )


def _shape(text: str, span: Span) -> list[int]:
    return [len(group) for group in _DIGITS_RE.findall(text, *span)]


def _is_doubtful_phone(
    text: str,
    span: Span,
    digits: int,
    named: Callable[[int], bool],
    previous: Span | None,
) -> bool:
    start, end = span
    fragment = text[start:end]
    if _GOES_ON_RE.match(text, end) or _UNIT_RE.match(text, end):
        return False
    before = text[max(0, start - 2) : start]
    if before and (before[-1].isalnum() or before[-1] in "#/_@=\\"):
        return False
    groups = _DIGITS_RE.findall(fragment)
    # Pegado a una palabra, «Tel:9/1234/5678», solo vale si es de teléfono.
    glued = len(before) == 2 and before[1] in ".,:-" and before[0].isalnum()
    shaped = not glued and (
        _is_international(text, span, groups, digits)
        or (before.rstrip()[-1:] != "=" and _has_leading_zero(fragment, groups))
    )
    if not shaped and not (
        (named(start) or _continues(text, previous, span))
        and _is_named(fragment, groups)
        and _COUNTED_THING_RE.match(text, end) is None
    ):
        return False
    return not is_money(text, start, end)


def doubtful_phones(
    text: str, known: Iterable[Span], named: Callable[[int], bool]
) -> Iterator[Span]:
    """Los teléfonos con «/», «:», «,» o «_» que no pueden ser otra cosa.

    `known` son los que ya se hallaron; `named` dice si a un sitio lo precede una
    palabra de teléfono.
    """
    hits = sorted(known)
    seen = 0
    previous: Span | None = None
    for chain in _CHAIN_RE.finditer(text):
        if not _DOUBTFUL_RE.search(text, *chain.span()):
            continue
        parts = list(_PART_RE.finditer(text, *chain.span()))
        counts = [sum(map(str.isdecimal, part[0])) for part in parts]
        first = 0
        while first < len(parts):
            # El más largo primero: lo que sigue puede ser suyo.
            total, options = 0, []
            for last in range(first, min(first + _MOST_PARTS, len(parts))):
                total += counts[last]
                if total > 15:
                    break
                options.append((last, total))
            start = parts[first].start()
            if text[start] == "(" and ")" not in parts[first][0]:
                start += 1
            for last, total in reversed(options):
                span = (start, parts[last].end())
                if (
                    total >= 7
                    and _DOUBTFUL_RE.search(text, *span)
                    and _is_doubtful_phone(text, span, total, named, previous)
                ):
                    while seen < len(hits) and hits[seen][1] <= span[0]:
                        seen += 1
                    until = bisect_left(hits, (span[1],), seen)
                    if _adds_to(text, span, hits[seen:until]):
                        yield span
                    previous = span
                    first = last
                    break
            first += 1


def _adds_to(text: str, span: Span, hits: Iterable[Span]) -> bool:
    """Si no hay otro teléfono dentro del tramo, o uno de estos separadores lo cortó."""
    whole = False
    for start, end in hits:
        if start < span[0] or end > span[1]:
            continue
        if _DOUBTFUL_RE.match(text, end - 1) or _DOUBTFUL_RE.match(text, start - 2):
            return True
        whole = True
    return not whole
