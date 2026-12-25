"""Cada texto de interfaz existe en los dos idiomas y el español no cambia."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.ui_catalog import STORED, Pair, loose_texts, pairs, spanish

# Textos que llevan un solo idioma a propósito.
ONE_LANGUAGE = {
    # Lo traduce ronin/rules/contact_text.py al armar el aviso.
    '{} contiene {}: "{}"',
    # Solo aparece si alguien pide a la demo un job que no trae.
    "The demo only knows its synthetic jobs.",
}
# Textos que se escriben igual en español y en inglés.
SAME = {"{}: {}", "{} ({})", "portal {}: {}", "  {}", "Email:", "no", "Stack"}
# Textos que muestran un valor en un solo idioma a propósito.
OTHER_VALUES = {
    # El inglés ya dice «off-platform» y no nombra el sitio.
    "La versión anterior incluyó un dato de contacto ({}): «{}». No lo repitas y no "
    "propongas contacto {}.",
    # El arreglo que va en el mismo aviso trae los otros dos en ambos idiomas.
    "falta la clave del proveedor {}: define {} en el entorno o en {} (modo 600)",
}
# Un prefijo que se lee igual en los dos idiomas.
LOOSE = {"'email followup: {}'"}
_SPANISH = re.compile(
    r"[áéíóúñ¿¡]|\b(?:el|los|las|del|una|para|con|falta|envío|puedo|está)\b",
    re.IGNORECASE,
)
_FIELD = re.compile(r"(?<!\{)\{(\w+)\}(?!\})")


def missing_language(found: list[Pair]) -> list[str]:
    return [
        f"{pair.where}: {pair.es!r}"
        for pair in found
        if not (pair.en or "").strip() and pair.es not in ONE_LANGUAGE
    ]


def same_text(found: list[Pair]) -> list[str]:
    return [
        f"{pair.where}: {pair.es!r}"
        for pair in found
        if pair.es == pair.en and pair.es not in SAME
    ]


def dropped_values(found: list[Pair]) -> list[str]:
    """Cuenta los valores: el nombre puede cambiar (`exc` y `english(exc)`)."""
    return [
        f"{pair.where}: {sorted(pair.es_values)} {sorted(pair.en_values)}"
        for pair in found
        if pair.en not in (None, "{}")
        and len(pair.es_values) != len(pair.en_values)
        and pair.es not in OTHER_VALUES
    ]


def loose(found: list[str]) -> list[str]:
    return [item for item in found if item.split(": ", 1)[1] not in LOOSE]


def test_no_text_repeats_the_same_language_twice() -> None:
    assert same_text(pairs()) == []


def test_both_languages_show_the_same_values() -> None:
    assert dropped_values(pairs()) == []


def test_no_text_reaches_the_owner_in_a_single_language() -> None:
    assert loose(loose_texts()) == []


def test_every_text_has_both_languages() -> None:
    found = pairs()
    assert len(found) > 700
    assert missing_language(found) == []


def test_english_texts_are_not_in_spanish() -> None:
    assert [
        f"{pair.where}: {pair.en!r}"
        for pair in pairs()
        if _SPANISH.search(pair.en or "")
    ] == []


def test_every_named_value_is_given_in_both_languages() -> None:
    assert [
        pair.where
        for pair in pairs()
        if pair.values
        and "" not in pair.values
        and set(_FIELD.findall(f"{pair.es} {pair.en}")) - pair.values
    ] == []


def test_the_spanish_texts_are_the_stored_ones() -> None:
    """Si el cambio es a propósito: `uv run python -m tests.ui_catalog`."""
    stored = json.loads(STORED.read_text(encoding="utf-8"))
    assert sorted(set(stored) - set(spanish())) == []


@pytest.mark.parametrize(
    "code",
    [
        'tr(settings, "Falta algo")',
        'raise ConfigError("falta algo")',
        'raise ConfigError("falta algo", "")',
        'raise Nested(f"falta {name}")',
        'self._t("Falta algo", en="")',
    ],
)
def test_a_text_without_english_is_caught(tmp_path: Path, code: str) -> None:
    assert len(missing_language(pairs(_repo(tmp_path, code)))) == 1


@pytest.mark.parametrize("code", ['_t("Hola", "Hola")', '_t(f"va {x}", f"va {x}")'])
def test_the_same_text_twice_is_caught(tmp_path: Path, code: str) -> None:
    assert len(same_text(pairs(_repo(tmp_path, code)))) == 1


@pytest.mark.parametrize(
    "code",
    [
        '_t("Hola {name}", "Hi", name=name)',
        '_t(f"Hola {name}", "Hi")',
        '_t(f"{n} de {total}", f"{n} of many")',
        'raise ConfigError(f"falta {name}", "missing")',
    ],
)
def test_a_dropped_value_is_caught(tmp_path: Path, code: str) -> None:
    assert len(dropped_values(pairs(_repo(tmp_path, code)))) == 1


@pytest.mark.parametrize(
    "code",
    [
        'notifier.send("Listo")',
        'self.notifier.send(f"Listo {name}")',
        'notifier.send("Listo" if ok else note)',
        'self._notify_for_lead(lead, "Listo")',
        'lead.last_error = "envío interrumpido"',
        'buttons = [[("Enviar", f"prepare:{lead.id}")]]',
        'InlineKeyboardButton("Enviar", callback_data="noop")',
    ],
)
def test_a_text_outside_the_pairs_is_caught(tmp_path: Path, code: str) -> None:
    assert len(loose(loose_texts(_repo(tmp_path, code)))) == 1


def _repo(root: Path, code: str) -> Path:
    folder = root / "ronin"
    folder.mkdir()
    (folder / "errors.py").write_text(
        "class ConfigError(BilingualError): ...\nclass Nested(ConfigError): ...\n",
        encoding="utf-8",
    )
    (folder / "some.py").write_text(code + "\n", encoding="utf-8")
    return root
