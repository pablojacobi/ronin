"""Un perfil con marcadores del ejemplo, el actual o el de antes, no sirve."""

from pathlib import Path

import pytest

from ronin.preflight import _check_profile, profile_placeholders
from ronin.setup.questions import QUESTIONS, AnswerError

QUESTION = {item.key: item for item in QUESTIONS}

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "profile.example.md"

OLD_EXAMPLE = """- Nombre: NOMBRE
- Ubicación y zona horaria: CIUDAD, PAÍS (ZONA IANA)
- Idiomas: IDIOMA nativo, IDIOMA NIVEL
- Experiencia destacada (hechos concretos, sin inventar): HECHO 1; HECHO 2
- Tarifa objetivo: N USD/h
"""

REAL = """- Name: Dana Smith
- Location and time zone: Lima, Peru (America/Lima)
- Languages: Spanish native, English C1
- Role: ROLE-based access control (RBAC) consultant
- Years of experience: 8
- Speciality: security audits for the NAME registry and CITY of London
- Tools and methods: TOOLS, ROLE and MODE are tables of the schema I maintain
- Way of working: remote; N-tier applications
- Typical deliverables: reports, scripts
- Selected experience: built a LANGUAGE server, LEVEL 3 support
- Target rate: 60 USD/h
"""


def _check(tmp_path: Path, text: str) -> list[str]:
    path = tmp_path / "profile.md"
    path.write_text(text, encoding="utf-8")
    return _check_profile(path)


@pytest.mark.parametrize(
    "text", [EXAMPLE.read_text(encoding="utf-8"), OLD_EXAMPLE], ids=["new", "old"]
)
def test_an_untouched_example_is_refused(tmp_path, text) -> None:
    assert _check(tmp_path, text)


@pytest.mark.parametrize(
    ("line", "left"),
    [
        ("- Name: NAME", "NAME"),
        ("- Location and time zone: CITY, Peru (America/Lima)", "CITY"),
        ("- Location and time zone: Lima, COUNTRY (America/Lima)", "COUNTRY"),
        ("- Location and time zone: Lima, Peru (IANA ZONE)", "IANA ZONE"),
        ("- Languages: LANGUAGE native, English C1", "LANGUAGE"),
        ("- Languages: Spanish native, English LEVEL", "LEVEL"),
        ("- Role: ROLE", "ROLE"),
        ("- Years of experience: N", "N"),
        ("- Speciality: SERVICES YOU OFFER (for example x)", "SERVICES YOU OFFER"),
        ("- Tools and methods: TOOLS you master", "TOOLS you master"),
        ("- Way of working: MODE (for example remote)", "MODE"),
        ("- Typical deliverables: DELIVERABLE 1, scripts", "DELIVERABLE 1"),
        ("- Typical deliverables: reports, DELIVERABLE 2", "DELIVERABLE 2"),
        ("- Selected experience: FACT 1; built a CLI", "FACT 1"),
        ("- Selected experience: built a CLI; FACT 2", "FACT 2"),
        ("- Target rate: N USD/h", "N USD/h"),
    ],
)
def test_a_half_edited_example_is_refused(tmp_path, line, left) -> None:
    text = f"{REAL}{line}\n"
    assert profile_placeholders(text) == [left]
    assert _check(tmp_path, text)


def test_a_real_profile_with_those_words_is_accepted(tmp_path) -> None:
    assert _check(tmp_path, REAL) == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("profile.name", "NAME"),
        ("profile.location", "CITY, COUNTRY"),
        ("owner.role", "ROLE"),
        ("profile.facts", ["FACT 1"]),
    ],
)
def test_setup_refuses_the_new_placeholders(key, value) -> None:
    with pytest.raises(AnswerError):
        QUESTION[key].parse(value)


def test_setup_accepts_a_role_with_that_word() -> None:
    assert QUESTION["owner.role"].parse("ROLE-based access consultant")
