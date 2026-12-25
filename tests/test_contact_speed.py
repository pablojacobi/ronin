"""Un aviso o una carta larga no detiene la revisión: el tiempo crece con el texto."""

from __future__ import annotations

from collections.abc import Callable
from time import process_time

import pytest

from ronin.contacts import find_application_email
from ronin.rubric import find_contact, remove_blocked_sentences
from ronin.rules.contact import _contact_hits
from ronin.rules.links import posting_permitted_links, strip_unlisted_links
from ronin.rules.sentences import split_sentences

PATTERNS = [
    "12 500 000 filas ",
    "12 500 000 filas\n",
    "12\u00a0500\u00a0000 x. ",
    "12 500 000. ",
    "+12 500 000\n",
    "9 1234 5678 USD ",
    "99999\u2013",
    "2019\u20132021 ",
    "12 ",
    "12\n",
    "12\u2013",
    "1-",
    "(12) ",
    "+1 ",
    "-",
    "_",
    " ",
    "\n",
    "a. ",
    "a-a.",
    "a.a-",
    "a@",
    "a@b.",
    "a@b.c ",
    "@a ",
    "www.a.com ",
    "https://a.b/",
    "tel:1 ",
    "[](",
    "a at ",
    "12/34 ",
    "12:",
    "1,",
    "1_",
    "+1/2 3 ",
    "1\u200b",
    "\u200b",
    "12\u00b7",
    "12\u2012",
    "1 \u2212 ",
    "1,250,000 ",
    "202/555/0143 ",
    "202\u2212555\u22120143\n",
    "tel 9/1234/5678\n",
]


def _permitted(text: str) -> object:
    return posting_permitted_links({"description": text})


def _seconds(work: Callable[[str], object], text: str) -> float:
    start = process_time()
    work(text)
    return process_time() - start


@pytest.mark.parametrize(
    "work",
    [
        find_contact,
        lambda text: list(_contact_hits(text)),
        remove_blocked_sentences,
        split_sentences,
        _permitted,
        lambda text: strip_unlisted_links(text, ["https://a.b/"]),
        find_application_email,
    ],
    ids=["find", "hits", "remove", "split", "permitted", "strip", "email"],
)
@pytest.mark.parametrize("pattern", PATTERNS, ids=ascii)
def test_twice_the_text_never_takes_four_times_longer(work, pattern: str) -> None:
    text = pattern * (8_000 // len(pattern))

    def grows_with_the_text() -> bool:
        # El margen es para los que tardan tan poco que solo se mide ruido.
        return _seconds(work, text * 2) <= 3 * _seconds(work, text) + 0.03

    assert any(grows_with_the_text() for _ in range(4))


def test_lines_that_join_into_new_phones_take_linear_time() -> None:
    def seconds(lines: int) -> float:
        rows = ["x 202 555"] * lines + ["x 202 555 0143 x"] + ["0143 x"] * lines
        return _seconds(remove_blocked_sentences, "\n".join(rows))

    assert any(seconds(800) <= 3 * seconds(400) + 0.03 for _ in range(4))
