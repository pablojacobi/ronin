"""Teléfonos con separadores que un lector junta igual, y cifras que no lo son."""

from __future__ import annotations

import pytest

from ronin.rubric import find_contact
from ronin.rules.phone_separators import doubtful_phones
from ronin.service.portal_send import _ERROR_TEXT_CHARS, _shortened, _without_contact

MARKS = ["\u2212", "\u2012", "\u00b7"]
INVISIBLE = ["\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"]
DOUBTFUL = ["/", ":", "_", ","]
SEPARATORS = MARKS + INVISIBLE + DOUBTFUL
SHAPES = ["9 1234 5678", "202 555 0143", "55 1234 5678"]


def _assert_hidden(text: str, shown: str) -> None:
    assert find_contact(text) is not None
    assert _without_contact(text, ()) == shown


def _written(phone: str, separator: str) -> list[str]:
    """Con el separador en todos los espacios, o solo en el último."""
    return [phone.replace(" ", separator), separator.join(phone.rsplit(" ", 1))]


@pytest.mark.parametrize("separator", SEPARATORS, ids=ascii)
def test_a_country_prefix_is_hidden_with_any_separator(separator: str) -> None:
    for written in _written("+56 9 1234 5678", separator):
        _assert_hidden(f"Escríbeme: {written}.", "Escríbeme: [oculto].")


@pytest.mark.parametrize("separator", MARKS + INVISIBLE, ids=ascii)
@pytest.mark.parametrize("phone", SHAPES)
def test_a_phone_is_hidden_with_any_unusual_mark(phone: str, separator: str) -> None:
    for written in _written(phone, separator):
        _assert_hidden(f"Escríbeme: {written}.", "Escríbeme: [oculto].")


@pytest.mark.parametrize("separator", DOUBTFUL)
@pytest.mark.parametrize("phone", SHAPES)
def test_a_national_phone_needs_a_word_before(phone: str, separator: str) -> None:
    for written in _written(phone, separator):
        _assert_hidden(f"Llámame al {written}.", "Llámame al [oculto].")
        assert find_contact(f"Quedaron {written}.") is None


@pytest.mark.parametrize("separator", SEPARATORS, ids=ascii)
def test_every_phone_of_consecutive_lines_is_hidden(separator: str) -> None:
    lines = [f"202{separator}555{separator}014{last}" for last in range(1, 5)]
    shown = _without_contact("Tel. " + "\n".join(lines), ())
    assert not any(character.isdecimal() for character in shown)


@pytest.mark.parametrize("separator", MARKS + INVISIBLE + ["/", ":", "_"], ids=ascii)
def test_nine_digits_count_after_a_phone_word(separator: str) -> None:
    _assert_hidden(f"Tel. {separator.join(['612', '345', '678'])}", "Tel. [oculto]")


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("+49 171/1234567", "[oculto]"),
        ("+56 9 1234/5678 es mi número", "[oculto] es mi número"),
        ("06/12/34/56/78", "[oculto]"),
        ("0412/345/678", "[oculto]"),
        ("Tel. 030/1234567", "Tel. [oculto]"),
        ("Tel. +20 345/1234", "Tel. [oculto]"),
        ("Phone number: 612/345/678", "Phone number: [oculto]"),
        ("Mobile number: 612/345/678", "Mobile number: [oculto]"),
        ("Tel. 612/345/678, 612/345/679", "Tel. [oculto], [oculto]"),
        ("(415) 555\u22122671", "[oculto]"),
        ("9 12\u200b34 56\u200b78", "[oculto]"),
        (
            "202-555-0143 o +56 9 1234 5678, luego tel. 303/555/0144",
            "[oculto] o [oculto], luego tel. [oculto]",
        ),
        ("+56 9 1234 5678/79", "[oculto]"),
        ("+56 9 1234\n5678:202 555 0143.", "[oculto]:[oculto]."),
        ("Llama al (202/555/0143) ya", "Llama al ([oculto]) ya"),
        ("Tel. 612 345 678 1/2", "Tel. [oculto] 1/2"),
        ("Tel 030/1234567", "Tel [oculto]"),
        ("+56 9 1234/5678", "[oculto]"),
        ("WhatsApp number: 1234/5678", "WhatsApp number: [oculto]"),
        ("WhatsApp number is 1234/5678", "WhatsApp number is [oculto]"),
        ("WhatsApp nº 1234/5678", "WhatsApp nº [oculto]"),
        ("Phone no. 1234/5678", "Phone no. [oculto]"),
        ("Teléfono de contacto: 1234/5678", "Teléfono de contacto: [oculto]"),
        ("Mi teléfono es el 1234/5678", "Mi teléfono es el [oculto]"),
        ("call me at 202/555/0143", "call me at [oculto]"),
        ("Phone: 414/375/1440", "Phone: [oculto]"),
    ],
)
def test_other_ways_to_write_a_phone(text: str, shown: str) -> None:
    _assert_hidden(text, shown)


@pytest.mark.parametrize(
    "text",
    [
        "Trabajo 24/7, de 9:30-17:00 o 09:00/13:00/14:00/18:00",
        "Work 24/12/2026 10:30:45 or 2026/12/24 10:30",
        "Pasé de 1,250,000/2,500,000 a 1,100,000 filas, +1,250,000/2,500,000",
        "Growth of +100/200/300 and +15 \u00b7 20 \u00b7 1200",
        "Ratios 3/4, 16:9, 1:100, 10/20/30/40",
        "Puertos 8080:8080, 5432:5432, 6379:6379 y 3000/5432/6379",
        "HTTP 401/403/404 and 500/502/503",
        "Mobile 640/768/1024 and desktop 1366/768/1920",
        "Mobile 404/500/503 and desktop 3.12/3.13/3.14",
        "Latencias: 120/340/9800 ms",
        "00:01:23,456 --> 00:01:25,789",
        "1200 \u2212 300 \u2212 450 = 450",
        "1920\u00b71080\u00b760",
        "Horas:\n10\u00b720\u00b7300\n12\u00b744\u00b7310",
        "backup_20261224_103045.sql, /2026/12/24/1234, id 1234_5678_9012",
        "127.0.0.1:8080, 192.0.2.10/24, 1_000_000_000",
        "Factura 001/2026/12345, (2024) 1234/5678, año 2019\u22122021",
        "x = 0412/345/678",
        "0412/345/678 = 0.002",
        "#0412/345/678, 0412/345/678/7, 0412/345/678 ms, USD 0412/345/678",
        "WhatsApp: 1,250,000/2,000,000 mensajes",
        "01/02/03/04/05",
        "+10/20/30/40",
        "+12,345,678 filas",
        "Tested at 375/812/1440 and 390/844/1280.",
        "Breakpoints: 375/414/1280",
        "responsive en 375/414/1366",
        "ports 443/8443/3001",
        "Tests: 312/415/1023 pass",
        "SAT 720/745/1465",
        "values 101,202,3003",
        "issues 312,415,1023",
        "Jira 123/456/7890",
        "Milestone 1 + 24/12/2026 review",
        "Deadline + 24/12/2026",
        "Fase 1 +24/12/2026",
        "+12,345/23,456 rows",
        "+1,250/2,345 orders",
        "+20 345/1200 items",
        "+351 1235/1545 rows",
        "+135/246/3579",
        "(12) 1234/5678",
        "Mobile: 98/95/100/92 Lighthouse",
        "WhatsApp 98/95/100/92",
        "Mobile: 375/414/1280",
        "WhatsApp API: 1500/2345 requests",
        "WhatsApp API: 1500/2345",
        "WhatsApp bot: 1500/2345 messages answered",
        "Telegram bot: 1500/2345 messages",
        "Bot de Telegram 1500/2345 mensajes",
        "phone app: 375/812/1440",
        "phone app: 312/415/1023",
        "I can call foo(123,456,7890) from Python",
        "Móvil 375/812/1440 y tablet 768/1024",
        "on phone: 375/812/1440, tablet: 768/1024",
    ],
)
def test_ordinary_figures_still_pass(text: str) -> None:
    assert find_contact(text) is None
    assert _without_contact(text, ()) == text


@pytest.mark.parametrize("mark", MARKS + INVISIBLE, ids=ascii)
def test_a_cut_text_does_not_end_in_half_a_phone(mark: str) -> None:
    phone = f"202{mark} 555{mark} 0143"
    text = "a " * ((_ERROR_TEXT_CHARS - 8) // 2) + phone
    assert not set(_shortened(text)[0]) - {"a", " "}


def test_a_hit_that_only_touches_the_phone_does_not_hide_it() -> None:
    text = "912 0412/345/678"
    assert list(doubtful_phones(text, [(0, 7)], lambda _: False)) == [(4, 16)]
