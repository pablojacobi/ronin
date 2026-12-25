"""Teléfonos en líneas seguidas o pegados a un enlace."""

from __future__ import annotations

import re
from itertools import permutations

import pytest

from ronin.rubric import find_contact, remove_blocked_sentences
from ronin.service.portal_send import _without_contact

PHONES = [
    "+56 9 1234 5678",
    "(02) 2345 6789",
    "987654321",
    "+1 (415) 555-2671",
    "912 345 678",
    "+56912345678",
]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\n\n", "\u2028"])
def test_every_phone_of_consecutive_lines_is_hidden(newline) -> None:
    for phones in permutations(PHONES, 3):
        shown = _without_contact(newline.join(phones), ())
        assert not re.search(r"\d", shown), (phones, shown)


@pytest.mark.parametrize(
    "text",
    [
        "+56 9 1234 5678\n(02) 2345 6789",
        "+56 9 1234 5678\n500 USD",
        "+56 9 1234 5678\n2026-12-24",
        "+56912345678\n9876 5432",
        "+15 000 000\n(02) 2345 6789",
        "Phones:\n55 1234 5678\n55 8765 4321",
        "Llámame al 55 1234 5678\n55 8765 4321",
        "Call me at 55 1234 5678\n55 8765 4321",
        "+10 2000 30\n(02) 2345 6789",
        "+12 500 000\n987654321",
    ],
)
def test_a_phone_is_found_whatever_the_next_line_says(text: str) -> None:
    assert "un teléfono" in (find_contact(text) or "")


def test_cleaning_a_letter_removes_every_phone_line() -> None:
    text = "Hola.\n+56 9 1234 5678\n(02) 2345 6789\n987654321\nPuedo empezar hoy."
    cleaned, removed = remove_blocked_sentences(text)
    assert cleaned == "Hola.\nPuedo empezar hoy."
    assert {item["kind"] for item in removed} == {"phone"}


@pytest.mark.parametrize(
    "text",
    [
        "1000 1500 1800\n2000 2200",
        "01 1000 1500\n02 1800 2000",
        "Number of users per phase:\n10 1250 1875\n20 2340 3125",
        "+15 000 000\n20 000 000",
        "+100 500 000\n120 500 000",
        "+3.500.000\n6.826k",
        "+12 500 000\n125000000",
        "+2800 - 15.060.898\n3.350 filas",
        "+14 000 2.793\n10.000.000 filas",
    ],
)
def test_rows_of_amounts_still_pass(text: str) -> None:
    assert find_contact(text) is None
    assert _without_contact(text, ()) == text


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("github.com/me/r(02) 2345 6789.foo.com ", "[oculto][oculto] "),
        ("(02) 2345 6789.foo.com fin", "[oculto].foo.com fin"),
        ("(02) 2345 6789.3foo.com fin", "[oculto] fin"),
        ("x.com/r02 2345 6789 fin", "[oculto] fin"),
        ("x.com/r02.2345 6789 fin", "[oculto] fin"),
        ("@ab12 3456 7890 fin", "[oculto] fin"),
        ("+351 912 345 678https://a.test/c fin", "[oculto][oculto] fin"),
        ("www.cliente.com/r20 1200 1500 USD", "[oculto] 1200 1500 USD"),
        ("www.cliente.com pide 12 500 000 filas", "[oculto] pide 12 500 000 filas"),
    ],
)
def test_a_link_never_takes_only_part_of_a_phone(text: str, shown: str) -> None:
    assert _without_contact(text, ()) == shown


def test_a_table_is_kept_when_the_phone_beside_it_goes() -> None:
    text = (
        "Hi, I can start Monday. Call me at 202-555-0143.\n\n"
        "Monthly orders:\n1200 1350 1475\n1500 1620 1710\n\nThanks"
    )
    cleaned, removed = remove_blocked_sentences(text)
    assert cleaned == (
        "Hi, I can start Monday.\n\n"
        "Monthly orders:\n1200 1350 1475\n1500 1620 1710\n\nThanks"
    )
    assert [item["fragment"] for item in removed] == ["202-555-0143"]


def test_lines_that_keep_joining_go_as_one_block() -> None:
    chain = ["x 202 555"] * 200 + ["x 202 555 0143 x"] + ["0143 x"] * 200
    text = "\n".join(["Hola.", *chain, "Gracias."])
    cleaned, removed = remove_blocked_sentences(text)
    assert cleaned == "Hola.\nGracias."
    assert len(removed) < 30
    assert removed[-1]["label"] == "un bloque de líneas que forma teléfonos"
