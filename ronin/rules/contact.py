"""Detección de datos de contacto en un texto."""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterator
from functools import cache, cached_property, partial
from itertools import accumulate, pairwise

from ..config import contact_channel
from .errors import DraftContactError
from .links import (
    _LINK_PUNCT,
    MAILTO_RE,
    NO_SITE,
    URL_RE,
    Site,
    _contains_contact_channel,
    _domains,
    _offending_domain_matches,
    _offending_url_matches,
)
from .phone_separators import PlainText, doubtful_phones, is_money

EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


# Un espacio dentro de una línea.
_BLANK = r"[^\S\r\n\u2028\u2029]"


def _phone_re(dashes: str, *, shaped: bool) -> re.Pattern[str]:
    inline = rf"(?:{_BLANK}*[{dashes}]{_BLANK}*|{_BLANK}+|\.)"
    shapes = rf"""
            # Un móvil de Chile, «9 1234 xxxx», con lo que lo siga en su línea; no el
            # «9. » de una lista.
          | 9(?:{inline}\d{{4}}){{2}}(?:{inline}\d{{2,4}}){{0,2}}
            # Norteamérica con su prefijo: «1-202-555-xxxx».
          | 1(?:
                [{dashes}]\d{{3}}[\ .{dashes}]\d{{3}}[\ .{dashes}]
              | \.\d{{3}}\.\d{{3}}\.
            )\d{{4}}
    """
    return re.compile(
        rf"""
        (?<![A-Za-z0-9_])
        (?:
            \+\d{{1,3}}(?:[\s.{dashes}]*\(?\d{{1,4}}\)?){{1,5}}
          | \(\d{{2,4}}\)[\s.{dashes}]*\d{{2,4}}[\s.{dashes}]*\d{{2,4}}
          {shapes if shaped else ""}
          | \d{{2,4}}(?:[\s.{dashes}]+\d{{2,4}}){{2,4}}
          | \d{{9,15}}
        )
        (?![A-Za-z0-9_])
        """,
        re.VERBOSE,
    )


# Se busca de todas las maneras, para que lo que una junta de más no deje pasar un
# teléfono que otra encuentra. La raya y la semirraya separan sus partes, pero también
# frases; y un número suelto antes, «USD 9 1234 xxxx 2024», puede no ser suyo.
_PHONE_RES = [
    _phone_re("-", shaped=True),
    _phone_re("-", shaped=False),
    # Solo el móvil, y los escritos en dos mitades: «91234 xxxx» y «98765 xxxxx».
    re.compile(
        rf"""
        (?<![A-Za-z0-9_])
        (?:
            9(?:(?:{_BLANK}*[\u2013\u2014-]{_BLANK}*|{_BLANK}+|\.)\d{{4}}){{2}}
          | 9\d{{4}}(?:{_BLANK}|[\u2013\u2014-])\d{{4}}
          | [6-9]\d{{4}}(?:{_BLANK}|[\u2013\u2014-])\d{{5}}
        )
        (?![A-Za-z0-9_])
        """,
        re.VERBOSE,
    ),
]
_DASHED_PHONE_RES = [
    _phone_re("\u2013\u2014-", shaped=True),
    _phone_re("\u2013\u2014-", shaped=False),
]
_DASH_RE = re.compile("[\u2013\u2014]")
# El guion tipográfico y el que no se corta.
_HYPHENS = {0x2010: "-", 0x2011: "-"}
_YEAR = r"(?:19[5-9]\d|20[0-4]\d)"
_YEAR_RANGE_RE = re.compile(rf"{_YEAR}\s*[\u2013\u2014]\s*{_YEAR}(?!\d)")
_YEARS = rf"(?<!\d){_YEAR}\s*[\u2013\u2014]\s*{_YEAR}(?!\d)"
_YEARS_RE = re.compile(rf"{_YEARS}(?:\s*[\u2013\u2014]\s*{_YEAR}(?!\d))*")
# Con otra cifra al lado, que puede ser un teléfono.
_GLUED_YEARS_RE = re.compile(rf"{_YEARS}[\s.]+[(+]?\d|\d[\s.]+{_YEARS}")
# Dos montos unidos por una raya: «10.000–15.000», «1500 – 12 500 000».
_AMOUNT = r"(?:\+?\d{1,3}(?:\.\d{3})+|\d{1,3}(?:\s\d{3})+|\d+)"
_AMOUNT_RANGE_RE = re.compile(rf"{_AMOUNT}\s*[\u2013\u2014]\s*{_AMOUNT}")
TEL_RE = re.compile(r"(?<![\w])tel:[^\s<>()]+", re.IGNORECASE)
HANDLE_RE = re.compile(r"(?<![\w.])@[A-Za-z][A-Za-z0-9_]{1,}")

# Un monto redondo de hasta ocho cifras agrupado con espacios: «12 500 000».
_SPACED_AMOUNT_RE = re.compile(r"[1-9][0-9]?[ \u00a0\u202f][0-9]{3}[ \u00a0\u202f]000")
_NEXT_WORD_RE = re.compile(r"[ \u00a0\u202f][^\W\d_]")


# Se compara sin tildes ni mayúsculas.
def _phone_word_re(prefix: str) -> re.Pattern[str]:
    return re.compile(
        rf"""
        [\u260e\u260f\U0001f4de\U0001f4f1\U0001f4f2\U0001f919]
        | (?<![^\W_])
        (?:
            tel | telf | tlf | tfno | telef\w* | telep\w*
          | {prefix}phone\w* | {prefix}fone\w*
          | call\w* | whats\w* | wsp | wpp | wa | telegram | viber | signal | sms | fax
          | movil\w* | mobil\w* | mob | cel | cell | cells | cellular\w* | celular\w*
          | cellulare | handy\w* | portable | gsm | ph | dial\w* | ring | text\s+me
          | reach | contact\w* | contatt\w* | contat\w* | kontakt\w*
          | llam\w* | marca\w* | marque\w* | appel\w* | joign\w* | joindre
          | ruf\w* | anruf\w* | erreich\w* | chiam\w* | ligar | ligue\w* | liga
          | number | num | nr | numer\w* | nummer | {prefix}nummer
        )
        (?![^\W_])
        """,
        re.VERBOSE,
    )


_PHONE_WORD_RE = _phone_word_re(r"\w*")
# Para saber si hay alguna, sin releer una fila de «_» desde cada uno.
_ANY_PHONE_WORD_RE = _phone_word_re(r"(?<!\w)\w*")
_ABBREVIATED_RE = re.compile(r"\b[^\W\d_]{1,4}\Z")
_MINUTES_RE = re.compile(r"\s*:\d")
_NOT_DIGIT_RE = re.compile(r"\D+")

_LINE_RE = re.compile(r"[^\r\n\u2028\u2029]+")
# Prefijo de país aparte o todo seguido; no «+15 000 000», «+100 500 000» ni dos
# montos en fila: «+2800 - 15.060», «+14 000 2.793».
_SURE_PLUS_RE = re.compile(
    r"""
    (?!\+\d{1,3}(?:[\s.\u2013\u2014-]\d{3}){1,2}\Z)
    (?!.*(?:
        \b000[\s.\u2013\u2014-] | \s[.\u2013\u2014-] | [.\u2013\u2014-]\s
      | \s.*\d\.\d | \d\.\d.*\s
    ))
    \+(?:\d{9,15}\Z|\d{1,3}[\s.(\u2013\u2014-](?:\D*\d){6})
    """,
    re.VERBOSE,
)
_WIDE_SPACE_RE = re.compile(r"\s{3,}")
# Lo que cabe entre la palabra y el número: «call me at», «llámame al», «tel.:».
_SHORT_WORDS_RE = re.compile(r"(?:[\W_]+[a-z]{1,3}){0,2}[\W_]*")
# Las que casi siempre anuncian un teléfono, y no una cuenta: «reached», «Mobile 3/4».
_CLEAR_PHONE_WORD_RE = re.compile(
    r"""
    [\u260e\u260f\U0001f4de\U0001f4f1\U0001f4f2\U0001f919]
    | \b(?:
        tel | telf | tlf | tfno | telefon[a-z]* | telephone | phone | fono | fax
      | whats[a-z]* | wsp | wpp | wa | telegram | viber | sms | movil | mob
      | (?:mobile|cell)(?=\s+num) | cel | celular | cellulare | handy | gsm | ph | call
      | llama(?:me|nos|r)? | ruf | appele[rz] | chiam[a-z]* | ligue | text\s+me
    )\b
    """,
    re.VERBOSE,
)
# Las que enlazan esa palabra con su número: «WhatsApp number is», «llámame al». Otra
# cualquiera habla de algo más: «WhatsApp API: 1500/2345».
_TO_NUMBER_RE = re.compile(
    r"""
    (?:[\W_]++(?:
        (?:the\s+)?number | numero | nummer | num | nro | nr | no | n
      | (?:de\s+)?contacto | (?:de\s+)?contato | is | es | e | est | ist
      | me | us | my | our | mi | mio | meu | mon | moi | mir | mich | uns | nos
      | at | on | to | al | a | en | el | au | le | sur | ao | o | il | an | unter
      | now | ya | hoy
    )(?![^\W_])){0,5}
    [\W_]*+
    """,
    re.VERBOSE,
)


def _short_fragment(text: str, limit: int = 40) -> str:
    clean = " ".join(str(text).split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _looks_like_year(value: str) -> bool:
    return len(value) == 4 and 1900 <= int(value) <= 2099


def _looks_like_date(parts: list[str]) -> bool:
    if len(parts) == 2 and all(_looks_like_year(part) for part in parts):
        return True
    if len(parts) < 3:
        return False
    if (
        _looks_like_year(parts[0])
        and 1 <= int(parts[1]) <= 12
        and 1 <= int(parts[2]) <= 31
    ):
        return True
    if _looks_like_year(parts[-1]) or len(parts[-1]) <= 2:
        first, second = int(parts[0]), int(parts[1])
        if (1 <= first <= 31 and 1 <= second <= 12) or (
            1 <= first <= 12 and 1 <= second <= 31
        ):
            return True
    return False


def _is_round_range(parts: list[str]) -> bool:
    """«65000–75000»: dos montos redondos en orden, no las mitades de un teléfono."""
    return (
        [len(part) for part in parts] == [5, 5]
        and all(part.endswith("00") for part in parts)
        and parts[0] < parts[1]
    )


def _fold(text: str) -> str:
    """Minúsculas y sin tildes, para comparar palabras."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


class _Sentences:
    """Las oraciones de un texto, que se recorre una vez para todos sus montos."""

    def __init__(self, text: str) -> None:
        self._text = text

    @cached_property
    def _breaks(self) -> tuple[list[int], list[int], list[int]]:
        """Dónde empieza y termina cada cierre, y cuáles no son de una abreviatura."""
        from .sentences import sentence_breaks

        breaks = sentence_breaks(self._text)
        # «Tel.» o «int.» abrevian: no cierran una oración.
        full = [
            index
            for index, (start, _) in enumerate(breaks)
            if not _ABBREVIATED_RE.search(self._text[max(0, start - 5) : start])
        ]
        return [start for start, _ in breaks], [end for _, end in breaks], full

    @cached_property
    def _phone_words(self) -> list[int]:
        """Cuántas oraciones con una palabra de teléfono hay hasta cada cierre."""
        ends = self._breaks[1]
        pieces = pairwise([0, *ends, len(self._text)])
        found = (
            bool(_ANY_PHONE_WORD_RE.search(_fold(self._text[slice(*piece)])))
            for piece in pieces
        )
        return [0, *accumulate(found)]

    def _around(self, end: int) -> tuple[int, int]:
        """El primer trozo entre cierres y el que sigue al último."""
        starts, ends, full = self._breaks
        after = bisect_left(starts, end)
        before = bisect_left(full, after)
        first = full[before - 2] + 1 if before >= 2 else 0
        return first, min(after + 2, len(ends) + 1)

    def nearby(self, end: int) -> str:
        """La oración que llega a `end` con la anterior y la siguiente."""
        first, last = self._around(end)
        cuts = [0, *self._breaks[1], len(self._text)]
        return self._text[cuts[first] : cuts[last]]

    def phone_word_near(self, end: int) -> bool:
        first, last = self._around(end)
        return self._phone_words[last] > self._phone_words[first]


def _after_figure(text: str, start: int) -> bool:
    """Si lo de antes es un signo o una cifra que el monto continuaría."""
    index = start
    while index and text[index - 1].isspace():
        index -= 1
    if index and text[index - 1] in "+(":
        return True
    while index and (text[index - 1].isspace() or text[index - 1] in ".,/)-"):
        index -= 1
    return index > 0 and text[index - 1].isdecimal()


def _is_spaced_amount(
    text: str, start: int, end: int, sentences: _Sentences | None = None
) -> bool:
    """Exención estrecha: dejar pasar un teléfono real es peor que retener un monto."""
    if not _SPACED_AMOUNT_RE.fullmatch(text, start, end):
        return False
    if not _NEXT_WORD_RE.match(text, end):
        return False
    if _after_figure(text, start):
        return False
    return not (sentences or _Sentences(text)).phone_word_near(end)


def _is_phone_match(
    text: str,
    match: re.Match[str],
    *,
    spaced_amounts: bool = True,
    sentences: _Sentences | None = None,
) -> bool:
    fragment = match.group(0)
    digits = _NOT_DIGIT_RE.sub("", fragment)
    if not 7 <= len(digits) <= 15:
        return False
    start, end = match.span()
    if start > 1 and text[start - 1] in "./-" and text[start - 2].isdigit():
        return False
    if (
        end < len(text)
        and text[end] in "./-"
        and end + 1 < len(text)
        and text[end + 1].isdigit()
    ):
        return False
    if is_money(text, start, end):
        return False
    # Una hora, «2026 12 24 10:30»; nunca detrás de un prefijo de país.
    if fragment[0] != "+" and _MINUTES_RE.match(text, end):
        return False
    raw = fragment.strip()
    parts = re.findall(r"\d+", raw)
    if _looks_like_date(parts) or _is_round_range(parts):
        return False
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
        return False
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", raw):
        return False
    if "." in raw and len(parts) >= 3 and all(len(part) <= 2 for part in parts):
        return False
    if spaced_amounts and _is_spaced_amount(text, start, end, sentences):
        return False
    return not (raw.isdigit() and re.fullmatch(r"[1-9]0{5,}", raw))


def _surely_phone(text: str, match: re.Match[str]) -> bool:
    """Un teléfono de una línea que no se confunde con una fila de montos."""
    fragment = match.group(0)
    if fragment[0] == "(":
        return True
    if fragment[0] == "+":
        # Más de dos espacios valen como dos, y la búsqueda no los relee.
        return _SURE_PLUS_RE.match(_WIDE_SPACE_RE.sub("  ", fragment)) is not None
    if fragment.isdecimal():
        return not fragment.endswith("000")
    return _follows_phone_word(text, match.start(), _PHONE_WORD_RE, _SHORT_WORDS_RE)


def _follows_phone_word(
    text: str, start: int, words: re.Pattern[str], between: re.Pattern[str]
) -> bool:
    before = _fold(text[max(0, start - 60) : start])
    return any(between.fullmatch(before, word.end()) for word in words.finditer(before))


def _dashed_matches(
    pattern: re.Pattern[str], text: str, start: int, end: int
) -> Iterator[re.Match[str]]:
    while match := pattern.search(text, start, end):
        start = match.end()
        # «2019–2021 – 2023» son años; un teléfono que venga después se busca aparte.
        if years := _YEAR_RANGE_RE.match(text, *match.span()):
            start = years.end()
        elif not _AMOUNT_RANGE_RE.fullmatch(match.group(0)):
            yield match


def _phone_matches(text: str, start: int, end: int) -> list[re.Match[str]]:
    matches: list[re.Match[str]] = []
    for pattern in _PHONE_RES:
        matches += pattern.finditer(text, start, end)
    if _DASH_RE.search(text, start, end):
        for pattern in _DASHED_PHONE_RES:
            matches += _dashed_matches(pattern, text, start, end)
    # Cada tramo una vez, y antes el que empieza primero y llega más lejos.
    spans = {(match.start(), -match.end()): match for match in matches}
    return [spans[span] for span in sorted(spans)]


def _phones(
    text: str, *, spaced_amounts: bool = True, alone: bool = False
) -> Iterator[tuple[int, int]]:
    """Los tramos con un teléfono; pueden repetirse o pisarse.

    Con `alone`, solo los que lo seguirían siendo sin los demás: una fila de cifras
    puede contar nada más que por el teléfono que tiene cerca.
    """
    matches = _dashed_phones(text, spaced_amounts, alone=alone)
    found = [match.span() for match in matches]
    yield from found
    plain = PlainText(text)
    if plain.text != text:
        for view in (plain, PlainText(text, split=True)):
            matches = _dashed_phones(view.text, spaced_amounts, every_line=True)
            found = [match.span() for match in matches]
            yield from view.new_phones(found)
            yield from map(view.source_span, _slashed_phones(view.text, found))
    else:
        yield from _slashed_phones(text, found)


def _slashed_phones(
    text: str, found: list[tuple[int, int]]
) -> Iterator[tuple[int, int]]:
    if _CLEAR_PHONE_WORD_RE.search(_fold(text)):
        # Un mismo sitio se consulta con cada tramo que empieza en él.
        named = cache(
            partial(
                _follows_phone_word,
                text,
                words=_CLEAR_PHONE_WORD_RE,
                between=_TO_NUMBER_RE,
            )
        )
    else:
        named = _never
    return doubtful_phones(text.translate(_HYPHENS), found, named)


def _never(_start: int) -> bool:
    return False


def _dashed_phones(
    text: str, spaced_amounts: bool, *, every_line: bool = False, alone: bool = False
) -> Iterator[re.Match[str]]:
    """De cada uno vale el tramo, su texto puede traer otro guion."""
    written = partial(
        _written_phones,
        spaced_amounts=spaced_amounts,
        every_line=every_line,
        alone=alone,
    )
    yield from written(text)
    # De las dos maneras, para que juntar de más tampoco aquí deje pasar uno.
    if (hyphened := text.translate(_HYPHENS)) != text:
        yield from written(hyphened)
    # Y sin los rangos de años, que se unen al teléfono de al lado.
    if _GLUED_YEARS_RE.search(hyphened):
        masked = _YEARS_RE.sub(lambda years: "|" * len(years[0]), hyphened)
        yield from written(masked)


def _written_phones(
    text: str, spaced_amounts: bool, every_line: bool, alone: bool
) -> Iterator[re.Match[str]]:
    joined = False
    found = every_line
    sentences = _Sentences(text)
    for match in _phone_matches(text, 0, len(text)):
        joined = joined or _LINE_RE.fullmatch(match.group(0)) is None
        if _is_phone_match(
            text, match, spaced_amounts=spaced_amounts, sentences=sentences
        ):
            found = True
            yield match
    if not joined or (alone and found and not every_line):
        return
    # Un tramo que junta varias líneas puede esconder los teléfonos de cada una.
    lines = [
        match
        for line in _LINE_RE.finditer(text)
        # Con menos cifras no hay teléfono.
        if len(line[0]) >= 7
        for match in _phone_matches(text, *line.span())
        if _is_phone_match(
            text, match, spaced_amounts=spaced_amounts, sentences=sentences
        )
    ]
    # Sin un teléfono seguro, varias líneas de cifras pueden ser una tabla de montos.
    if alone and not every_line:
        # Las que siguen al último seguro se miran otra vez sin él.
        while lines and not _surely_phone(text, lines[-1]):
            lines.pop()
        yield from lines
    elif found or any(_surely_phone(text, match) for match in lines):
        yield from lines


def _find_phone(text: str) -> tuple[int, int] | None:
    return next(_phones(text), None)


def _contact_channels(text: str) -> Iterator[re.Match[str]]:
    yield from MAILTO_RE.finditer(text)
    yield from TEL_RE.finditer(text)
    for match in URL_RE.finditer(text):
        if _contains_contact_channel(match.group(0)):
            yield match
    for match in _domains(text):
        if contact_channel(match.group(1)):
            yield match


def _contact_hit(
    kind: str, label: str, span: tuple[int, int], text: str
) -> tuple[str, str, str, int, int]:
    start, end = span
    found = text[start:end]
    fragment = found.rstrip(_LINK_PUNCT) or found
    return kind, label, fragment, start, start + len(fragment)


def _contact_hits(
    text: str,
    allowed_links: list[str] | None = None,
    posting_links: list[str] | None = None,
    site: Site = NO_SITE,
    *,
    spaced_amounts: bool = True,
    alone: bool = False,
) -> Iterator[tuple[str, str, str, int, int]]:
    """Todos los datos de contacto, por tipo; un tramo puede salir en varios."""
    for match in EMAIL_RE.finditer(text):
        yield _contact_hit("email", "un correo electrónico", match.span(), text)
    for span in _phones(text, spaced_amounts=spaced_amounts, alone=alone):
        yield _contact_hit("phone", "un teléfono", span, text)
    for match in _contact_channels(text):
        yield _contact_hit(
            "channel", f"un canal de contacto {site.outside}", match.span(), text
        )
    for match in _offending_url_matches(text, allowed_links, posting_links, site):
        yield _contact_hit("url", f"un enlace {site.outside}", match.span(), text)
    for match in _offending_domain_matches(text, allowed_links, posting_links, site):
        yield _contact_hit("domain", f"un dominio {site.outside}", match.span(), text)
    for match in HANDLE_RE.finditer(text):
        yield _contact_hit("handle", "un handle de contacto", match.span(), text)


def _find_contact(
    text: str,
    allowed_links: list[str] | None = None,
    posting_links: list[str] | None = None,
    site: Site = NO_SITE,
    *,
    spaced_amounts: bool = True,
) -> tuple[str, str, str, int, int] | None:
    hits = _contact_hits(
        text, allowed_links, posting_links, site, spaced_amounts=spaced_amounts
    )
    return next(hits, None)


def find_contact(
    text: str,
    allowed_links: list[str] | None = None,
    *,
    posting_links: list[str] | None = None,
    site: Site = NO_SITE,
) -> str | None:
    """Devuelve qué contacto externo contiene el texto, o None."""
    hit = _find_contact(text, allowed_links, posting_links, site)
    if hit is None:
        return None
    _kind, label, fragment, _start, _end = hit
    return f'{label}: "{_short_fragment(fragment)}"'


def _check_contact(
    text: str,
    where: str,
    allowed_links: list[str] | None = None,
    posting_links: list[str] | None = None,
    site: Site = NO_SITE,
) -> None:
    hit = _find_contact(text, allowed_links, posting_links, site)
    if hit is None:
        return
    kind, label, fragment, _start, _end = hit
    short = _short_fragment(fragment)
    raise DraftContactError(
        f'{where} contiene {label}: "{short}"',
        kind=kind,
        fragment=fragment,
    )
