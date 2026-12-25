"""Formatos de teléfono que se reconocen solo por su forma."""

from __future__ import annotations

import pytest

from ronin.rubric import find_contact
from ronin.service.portal_send import _ERROR_TEXT_CHARS, _shortened, _without_contact


@pytest.mark.parametrize(
    "phone",
    [
        "9 1234 5678",
        "9-1234-5678",
        "9.1234.5678",
        "9 - 1234 - 5678",
        "9 1234\u20135678",
        "1-202-555-0143",
        "1-202 555 0143",
        "1.202.555.0143",
        "1\u2013202\u2013555\u20130143",
        "+56 9 1234\u20135678",
        "+56 9 1234\u20145678",
        "+56 9 1234 \u2013 5678",
        "+56\u20139\u20131234\u20135678",
        "+56 912 345\u2013678",
        "+1 (202) 555\u20130143",
        "(02) 2345\u20136789",
        "202\u2013555\u20130143",
        "55 1234\u20135678",
        "+56\u20119\u20111234\u20115678",
        "+56 9 1234\u20105678",
        "9\u20101234\u20115678",
        "(02) 2345\u20116789",
        "202\u2011555\u20110143",
        "1\u2011202\u2011555\u20110143",
        "91234 5678",
        "91234\u00a05678",
        "91234-5678",
        "91234\u20115678",
        "91234\u20135678",
        "98765 43210",
        "61234-56789",
        "98765\u201443210",
        "98765 12300",
    ],
)
def test_the_phone_is_hidden_whole(phone: str) -> None:
    for text in (phone, f"Hola {phone}."):
        assert "un teléfono" in (find_contact(text) or "")
        assert _without_contact(text, ()) == text.replace(phone, "[oculto]")


@pytest.mark.parametrize(
    "text",
    [
        "Llámame al 9 1234 5678 24 horas",
        "Fase 1\n9 1234 5678\n500 USD",
        "+56 9 1234 5678 \u2013 20 USD",
        "55 1234 5678 \u2013 20 USD",
        "912 345 678 \u2014 10 000 000 000",
        "USD 9 1234 5678 2024",
        "USD\n9 1234 5678 2024",
        "9 1234 5678 500 USD",
        "2019\u20132021 \u2013 202\u20131234\u20130143",
        "2019\u20132021 \u2013 +56 9 1234\u20135678",
        # Con el guion tipográfico como guion, el «5» se lo llevaría.
        "5\u2011202 1234 0143",
        "91234 5678 y 98765 43210",
    ],
)
def test_what_follows_the_phone_does_not_let_it_pass(text: str) -> None:
    assert "un teléfono" in (find_contact(text) or "")
    assert "1234" not in _without_contact(text, ())


@pytest.mark.parametrize(
    "text",
    [
        "Entre 10.000\u201315.000 filas",
        "De 1500 \u2013 12 500 000 filas",
        "10 000\u201315 000 filas por día",
        "2024\u201312\u201324, 10\u201315 h, 2019\u20132021",
        "Fase 1 \u2014 500 USD \u2014 2 semanas",
        "9. 1000 1500",
        "9\n1000 1500",
        "9 500 000 filas",
        "1.500.000 - 4950 filas",
        "9 1234 5678 USD",
        "2019 \u2013 2021 \u2013 2023",
        "2020\u20132024 \u2014 12 proyectos",
        "2019\u20132021, 2022\u20132024",
        "2019 \u2014 2021\n2022 \u2014 2024",
        "65000\u201375000 filas",
        "65000 75000",
        "91234\n5678",
        "91234  5678",
        "51234 56789",
        "2026 12 24 10:30",
    ],
)
def test_amounts_ranges_and_dates_pass(text: str) -> None:
    assert find_contact(text) is None
    assert _without_contact(text, ()) == text


def test_a_link_never_takes_only_part_of_a_dashed_phone() -> None:
    assert _without_contact("x.com/r9 1234\u20135678 fin", ()) == "[oculto] fin"


@pytest.mark.parametrize(
    "phone", ["9 1234 5678", "1-202-555-0143", "+56 9 1234\u20135678"]
)
def test_the_same_shape_on_consecutive_lines_is_hidden(phone: str) -> None:
    assert _without_contact(f"{phone}\n{phone}", ()) == "[oculto]\n[oculto]"


@pytest.mark.parametrize(
    "text",
    [
        "2019-2021" + "-2023",
        "1949\u20132021 \u2013 2023",
        "2019\u20132050 \u2013 2023",
        "75000\u201365000",
    ],
)
def test_only_year_and_amount_ranges_are_let_through(text: str) -> None:
    assert "un teléfono" in (find_contact(text) or "")


def test_a_country_code_before_a_colon_and_a_number_is_hidden() -> None:
    text = "<+56 9 1234\n5678:202 555 0143."
    assert _without_contact(text, ()) == "<[oculto]:[oculto]."


def test_the_fragment_is_shown_as_it_was_written() -> None:
    assert find_contact("9\u20111234\u20115678") == (
        'un teléfono: "9\u20111234\u20115678"'
    )


def test_two_phones_in_a_row_are_both_hidden() -> None:
    assert _without_contact("1-202 555 0143 202-555-0143", ()) == "[oculto]"


@pytest.mark.parametrize("dash", "-\u2010\u2011\u2013\u2014")
def test_the_start_of_a_phone_cut_at_the_end_goes_too(dash: str) -> None:
    start = f"+56 {dash} 9 {dash} 12"
    text = "a" * (_ERROR_TEXT_CHARS - len(start) - 1) + f" {start}34{dash}5678"
    assert not set(_shortened(text)[0]) - {"a", " "}


@pytest.mark.parametrize(
    "phone", ["202 555 0143", "612 345 678", "202-555-0143", "202\u2011555\u20110143"]
)
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Acme 2019\u20132021", "2022\u20132024 Beta"),
        ("2014\u20132017.", "2016\u20132017\u20132018"),
        ("2019 \u2014 2021", "2023"),
    ],
)
@pytest.mark.parametrize("space", [" ", "\n"])
def test_a_phone_between_year_ranges_is_found(phone, before, after, space) -> None:
    assert find_contact(f"{before}{space}{phone}{space}{after}") is not None


@pytest.mark.parametrize(
    "text",
    [
        "2019 \u2013 2021 \u2013 2023",
        "2020\u20132024 \u2014 12 proyectos",
        "entre 2019\u20132021 2023 y 2024",
        "2015\u20132017\n2018\u20132020\n2021\u20132024",
        "2019\u20132021 2 500 USD 2022\u20132024",
    ],
)
def test_year_ranges_with_other_figures_pass(text) -> None:
    assert find_contact(text) is None
