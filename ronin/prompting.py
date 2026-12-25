"""Prompts: plantillas de ronin/prompts llenadas con `owner:`, perfil y rúbrica."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from . import compat
from .errors import ConfigError
from .i18n import DEFAULT_UI_LANGUAGE
from .owner import POSTING_LANGUAGE, Owner

PROMPTS_DIR = Path(__file__).with_name("prompts")
SCORE_PROMPT = "score.md"
_MARKER_RE = re.compile(r"\{\{(\w+)\}\}")
_BLOCK_TAG_RE = re.compile(r"<(?=\s*/?\s*entrada)", re.IGNORECASE)


def _literal(text: str) -> str:
    """Un valor de configuración en una línea, sin signos con función en el prompt."""
    text = "".join(char if char.isprintable() else " " for char in text)
    text = re.sub(r"\{{2,}", "{", re.sub(r"\}{2,}", "}", text))
    return " ".join(text.translate(str.maketrans('<>"', "‹›'")).split())


def _join(items: tuple[str, ...], last: str) -> str:
    items = tuple(_literal(item) for item in items)
    if len(items) < 2:
        return "".join(items)
    return f"{', '.join(items[:-1])} {last} {items[-1]}"


def _scoring(rubric: dict) -> dict:
    return rubric.get("scoring") or {}


def discard_reasons(owner: Owner, rubric: dict) -> list[str]:
    """Los de la rúbrica más los que salen de `owner:` y de pricing."""
    reasons = _scoring(rubric).get("discard_reasons") or []
    if not isinstance(reasons, list) or not all(
        isinstance(item, str) and item.strip() for item in reasons
    ):
        raise ConfigError(
            "scoring.discard_reasons debe ser una lista de textos",
            "scoring.discard_reasons must be a list of texts",
        )
    superseded = {compat.RATE_REASON}
    pricing = rubric["pricing"]
    own = [
        f"tarifa efectiva menor a {pricing['floor_hourly']:g} USD/h con más de "
        f"~{pricing['small_job_hours_max']:g} h de trabajo "
        "o más de una semana de plazo"
    ]
    if owner.max_hours_per_week is not None:
        superseded.add(compat.HOURS_REASON)
        own.append(f"pide más de {owner.max_hours_per_week:g} h/semana")
    if owner.languages:
        superseded.add(compat.LANGUAGES_REASON)
        own.append(f"requiere un idioma distinto de {_join(owner.languages, 'o')}")
    return [item for item in reasons if item not in superseded] + own


def rubric_for_prompt(owner: Owner | None, rubric: dict) -> dict:
    """La rúbrica que lee el modelo, con los mismos descartes que el texto."""
    if owner is None:
        return rubric
    result = copy.deepcopy(rubric)
    result["scoring"] = {
        **_scoring(result),
        "discard_reasons": discard_reasons(owner, rubric),
    }
    return result


def needs_profile_to_score(owner: Owner | None) -> bool:
    return owner is not None and not owner.core_stack


def _bonus_values(rubric: dict) -> dict[str, str]:
    lines: list[str] = []
    conditions: list[str] = []
    for key, item in (_scoring(rubric).get("bonus") or {}).items():
        if not isinstance(item, dict) or type(item.get("points")) is not int:
            raise ConfigError(
                f"scoring.bonus.{key}.points debe ser un entero",
                f"scoring.bonus.{key}.points must be an integer",
            )
        when = item.get("when")
        if when is None and key not in compat.BONUS_WITHOUT_WHEN:
            raise ConfigError(
                f"falta scoring.bonus.{key}.when: el texto que dice cuándo se da",
                f"scoring.bonus.{key}.when is missing: the text that says when "
                "it applies",
            )
        name = _literal(str(key))
        lines.append(
            f'    "{name}": {{"points": 0 o {item["points"]}, "reason": "texto breve"}}'
        )
        if when is not None:
            conditions.append(f'{name} si se cumple "{_literal(when)}"')
    rule = ""
    if conditions:
        rule = (
            "\n- bonus: todos los puntos si se cumple la condición y 0 si no: "
            f"{'; '.join(conditions)}."
        )
    shape = "{\n" + ",\n".join(lines) + "\n  }" if lines else "{}"
    return {"bonus": shape, "bonus_rule": rule}


def _bonus_has_when(rubric: dict) -> bool:
    bonus = _scoring(rubric).get("bonus") or {}
    return any(isinstance(v, dict) and "when" in v for v in bonus.values())


def _fit_rule(owner: Owner, maximum: int) -> str:
    if owner.core_stack:
        core = (
            f"{maximum} para la especialidad del dueño ({_join(owner.core_stack, 'y')})"
        )
    else:
        core = (
            f"{maximum} para trabajo que calza con la especialidad y la "
            "experiencia del perfil del dueño"
        )
    half = f"{maximum / 2:g}"
    if owner.other_stack:
        return (
            f"{core}; {half} para {_join(owner.other_stack, 'o')} si el entregable "
            "se puede verificar; 0 para el resto."
        )
    return (
        f"{core}; {half} para otra especialidad si el entregable se puede verificar; "
        "0 para trabajo difícil de verificar."
    )


def _owner_values(owner: Owner) -> dict[str, str]:
    note = reply = ""
    if owner.letter_language == POSTING_LANGUAGE:
        letter = "en el idioma de la publicación"
        if owner.languages:
            note = (
                f" Si ese idioma no es {_join(owner.languages, 'o')}, "
                f"escribe en {_literal(owner.languages[0])}."
            )
    else:
        letter = f"en {_literal(owner.letter_language)}"
    if owner.languages:
        reply = (
            f"; si no es {_join(owner.languages, 'o')}, "
            f"responde en {_literal(owner.languages[0])}"
        )
    return {
        "role": (
            f'un freelancer con el rol "{_literal(owner.role)}"'
            if owner.role
            else "un freelancer"
        ),
        "letter_language": letter,
        "letter_note": note,
        "milestone_example": f"descripción del tramo {letter}",
        "subject_language": letter,
        "email_language": f"{letter}.{note}",
        "followup_language": f"{letter}.{note}",
        "reply_languages": reply,
        "larger_job": (
            "separa la revisión inicial de la ejecución. No\n  asegures un resultado "
            "sin revisar antes el material del cliente ni regales trabajo."
        ),
        "avoid_lists": "listas de\n  herramientas o servicios",
        "first_milestone": "entregar una muestra revisable",
        "timeline_condition": "depende de revisar el material del cliente",
        "application_note": """\
"application" o
  "your application" en un anuncio puede significar lo que se va a entregar o un
  trámite del cliente, no la postulación; "Your application must include a cover
  page" en un encargo de preparar formularios es "none".""",
        "filler_intro": "I am a passionate professional",
    }


def _owner_score_values(owner: Owner, rubric: dict) -> dict[str, str]:
    criteria = _scoring(rubric).get("criteria") or {}
    maxima = {
        name: int((criteria.get(name) or {}).get("max") or default)
        for name, default in (("autonomy", 30), ("fit", 20))
    }
    reasons = "; ".join(
        f'"{_literal(item)}"' for item in discard_reasons(owner, rubric)
    )
    return {
        "score_profile": (
            ", su perfil verificado" if needs_profile_to_score(owner) else ""
        ),
        "autonomy_max": str(maxima["autonomy"]),
        "autonomy_high": str(round(maxima["autonomy"] * 0.8)),
        "testable": "comprobables",
        "tested": "fácil de comprobar",
        "fit_max": str(maxima["fit"]),
        "fit_rule": _fit_rule(owner, maxima["fit"]),
        "discard_reasons": f"cae en alguno de estos motivos: {reasons}",
        **_bonus_values(rubric),
    }


def _site_values(site: str | None, posting_source: str | None) -> dict[str, str]:
    """El portal del job. None conserva el texto fijo; vacío no nombra ninguno."""
    site = compat.SITE if site is None else _literal(site)
    source = compat.POSTING_SOURCE if posting_source is None else posting_source
    return {
        "of_site": f"de {site}" if site else "del portal",
        "posting_source": (
            _literal(source) if source else "un portal con reglas de publicación"
        ),
    }


def _language_values(language: str) -> dict[str, str]:
    """El idioma de lo que lee el dueño. En español el prompt no agrega nada."""
    if language != "en":
        return {"ui_language": "español", "score_language": "", "draft_language": ""}
    return {
        "ui_language": "inglés",
        "score_language": (
            '\n- Escribe en inglés los textos que lee el dueño: cada "reason", '
            '"risks",\n'
            '  "autonomy_notes" y "discard_reason".'
        ),
        "draft_language": (
            '\n- Escribe en inglés los textos que lee el dueño: "amount_reason" y\n'
            "  core_experience.skill, si lo incluyes. La carta no cambia de "
            "idioma por esto."
        ),
    }


def _values(
    name: str,
    owner: Owner | None,
    rubric: dict | None,
    site: str | None = None,
    posting_source: str | None = None,
    language: str = DEFAULT_UI_LANGUAGE,
) -> dict[str, str]:
    values = dict(compat.PROMPT_VALUES) if owner is None else _owner_values(owner)
    values.update(_site_values(site, posting_source))
    values.update(_language_values(language))
    if name == SCORE_PROMPT:
        rubric = rubric or {}
        if owner is not None:
            values.update(_owner_score_values(owner, rubric))
        else:
            values.update(compat.SCORE_VALUES)
            # `when` es posterior al texto fijo: si aparece, manda la rúbrica.
            if _bonus_has_when(rubric):
                values.update(_bonus_values(rubric))
    return values


def render(
    name: str,
    data: dict,
    *,
    owner: Owner | None = None,
    rubric: dict | None = None,
    site: str | None = None,
    posting_source: str | None = None,
    language: str = DEFAULT_UI_LANGUAGE,
) -> str:
    """Llena la plantilla en una sola pasada: un valor nunca se vuelve a interpretar."""
    template = (PROMPTS_DIR / name).read_text(encoding="utf-8")
    values = _values(name, owner, rubric, site, posting_source, language)
    # "\\u003c" es "<" en JSON: el dato no cambia y no puede cerrar el bloque.
    values["input"] = _BLOCK_TAG_RE.sub(
        r"\\u003c", json.dumps(data, ensure_ascii=False)
    )

    def fill(match: re.Match[str]) -> str:
        if match[1] not in values:
            raise ConfigError(
                f"marcador desconocido en {name}: {match[0]}",
                f"unknown marker in {name}: {match[0]}",
            )
        return values[match[1]]

    return _MARKER_RE.sub(fill, template)


def check_prompts(owner: Owner | None, rubric: dict) -> None:
    """Arma todos los prompts para que un error aparezca al cargar, no al puntuar."""
    for path in sorted(PROMPTS_DIR.glob("*.md")):
        render(path.name, {}, owner=owner, rubric=rubric)
