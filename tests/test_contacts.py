from __future__ import annotations

import pytest

from ronin.contacts import find_application_email


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Escribe a jobs@example.com para postular.", "jobs@example.com"),
        ("Contacto: hiring [at] example [dot] com", "hiring@example.com"),
        ("Escríbeme a hiring (at) example.com", "hiring@example.com"),
        ("Send it to hiring at example dot com today", "hiring@example.com"),
        ("Sin datos de contacto aquí.", None),
        ("", None),
        ("Menciona at y dot pero nada más.", None),
    ],
)
def test_find_application_email(text: str, expected: str | None) -> None:
    assert find_application_email(text) == expected
