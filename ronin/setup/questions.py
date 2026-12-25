"""Preguntas de `ronin setup`: son datos, los mismos para la consola y el YAML."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..config import (
    _ENV_NAME_RE,
    ConfigError,
    _is_local_host,
    _llm_base_url,
    is_own_secret,
)
from ..errors import english
from ..i18n import UI_LANGUAGES, command
from ..owner import POSTING_LANGUAGE, load_owner
from ..portals.base import Capability, Portal
from ..portals.registry import CORE_ENV_FILES, builtin_registry, installed_names
from ..portals.wwr import WWR_ALL_FEED
from ..preflight import profile_placeholders
from ..redact import looks_like_secret
from ..zone import UNDETECTED, is_zone, local_zone

Answers = dict[str, Any]
REQUIRED = object()
"""Una pregunta sin valor por defecto."""

RONIN = "ronin.yaml"
SEARCHES = "searches.yaml"
RUBRIC = "rubric.yaml"
PROFILE = "profile.md"

CLAUDE = "claude"
API = "api"
LOCAL = "local"
MAX_LINE = 1000
MAX_NUMBER = 10**9
PYTHON_RE = re.compile(
    r"python|django|flask|fastapi|pandas|numpy|pytorch|jupyter", re.IGNORECASE
)
THOUSANDS_RE = re.compile(r"\s*[1-9]\d{0,2}(\.\d{3})+\s*")


class AnswerError(ValueError):
    """Una respuesta que no sirve, con el texto en los dos idiomas."""

    def __init__(self, es: str, en: str) -> None:
        super().__init__(es)
        self.es = es
        self.en = en


@dataclass(slots=True, frozen=True)
class Preset:
    """Un proveedor de LLM con lo que un recién llegado no tiene por qué saber."""

    es: str
    en: str
    base_url: str = ""
    api_key_env: str = ""
    keys: str = ""
    """Página donde se crea la clave."""
    models: str = ""
    """Página con los nombres de los modelos."""


PRESETS = {
    CLAUDE: Preset(
        "tu suscripción de Claude, por su CLI",
        "your Claude subscription, through its CLI",
        keys="https://code.claude.com/docs/en/authentication",
        models="https://code.claude.com/docs/en/model-config",
    ),
    "anthropic": Preset(
        "API de Anthropic, con clave (se paga aparte de la suscripción)",
        "Anthropic API, with a key (billed apart from the subscription)",
        "https://api.anthropic.com/v1",
        "ANTHROPIC_API_KEY",
        "https://platform.claude.com/settings/keys",
        "https://platform.claude.com/docs/en/about-claude/models/overview",
    ),
    "openai": Preset(
        "API de OpenAI, con clave",
        "OpenAI API, with a key",
        "https://api.openai.com/v1",
        "OPENAI_API_KEY",
        "https://platform.openai.com/api-keys",
        "https://developers.openai.com/api/docs/models",
    ),
    "openrouter": Preset(
        "modelos de varias empresas con una sola clave",
        "models from several companies with a single key",
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        "https://openrouter.ai/settings/keys",
        "https://openrouter.ai/models",
    ),
    "gemini": Preset(
        "API de Gemini, con clave",
        "Gemini API, with a key",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "GEMINI_API_KEY",
        "https://aistudio.google.com/apikey",
        "https://ai.google.dev/gemini-api/docs/models",
    ),
    LOCAL: Preset(
        "un modelo en tu máquina, como Ollama, sin clave",
        "a model on your machine, such as Ollama, without a key",
        "http://localhost:11434/v1",
        models="https://ollama.com/library",
    ),
    API: Preset(
        "otra API compatible con OpenAI, con clave",
        "another OpenAI-compatible API, with a key",
        api_key_env="LLM_API_KEY",
    ),
}


@dataclass(slots=True, frozen=True)
class PortalChoice:
    name: str
    label: str
    help: str = ""
    config: Callable[[Answers], dict] | None = None
    """Su bloque en `sources` de searches.yaml."""
    searches: Callable[[Answers], dict] | None = None
    """Claves propias del nivel superior de searches.yaml."""


@dataclass(slots=True, frozen=True)
class Question:
    key: str
    """Ruta con puntos en el archivo de respuestas."""
    es: str
    en: str
    parse: Callable[[Any], Any]
    files: tuple[str, ...] = (RONIN,)
    """Archivos que usan la respuesta: si ya existen todos, no se pregunta."""
    default: Any = REQUIRED
    """Un valor o una función de las respuestas anteriores."""
    when: Callable[[Answers], bool] = lambda answers: True
    lines: bool = False
    """Una respuesta por línea, hasta una línea vacía."""
    options: Callable[[Answers], list[tuple[str, str]]] | None = None
    """Lo que se puede elegir, en los dos idiomas, para mostrarlo antes."""

    def default_for(self, answers: Answers) -> Any:
        return self.default(answers) if callable(self.default) else self.default


def _portal_config(keys: Mapping[str, str]) -> Callable[[Answers], dict]:
    """Llena solo las claves que el portal declara."""

    def config(answers: Answers) -> dict:
        values = {
            "queries": list(answers["search.keywords"]),
            "min_hourly_usd": answers["rates.hourly_min"],
            "min_fixed_usd": answers["rates.fixed_min"],
            # Sin esta clave, We Work Remotely solo lee categorías de software.
            "feeds": [WWR_ALL_FEED],
        }
        return {key: value for key, value in values.items() if key in keys}

    return config


def _portal_choice(portal: type[Portal]) -> PortalChoice:
    info = portal.info
    help_text = info.config_help
    if Capability.LOGIN in info.capabilities:
        login = f"login: {command(f'login {info.name}')}"
        help_text = f"{help_text}; {login}" if help_text else login
    if Capability.SAVED_SEARCHES in info.capabilities:
        return PortalChoice(
            info.name,
            info.label,
            help_text,
            searches=lambda answers: portal.starter_searches(
                answers["search.keywords"]
            ),
        )
    return PortalChoice(
        info.name, info.label, help_text, _portal_config(info.config_keys)
    )


def portal_choices() -> dict[str, PortalChoice]:
    choices = [_portal_choice(portal) for portal in builtin_registry()]
    known = {choice.name for choice in choices} | CORE_ENV_FILES
    choices += [
        # Un portal instalado no se importa hasta habilitarlo: solo va su nombre.
        PortalChoice(name, name)
        for name in installed_names()
        if name not in known
    ]
    return {choice.name: choice for choice in choices}


def only_python_board(answers: Answers) -> bool:
    """Eligió la bolsa de python.org y nada de lo que respondió es de Python."""
    said = (
        *answers["search.keywords"],
        *answers.get("owner.core_stack", ()),
        *answers.get("owner.other_stack", ()),
        answers.get("owner.role", ""),
    )
    return "pythonorg" in answers["portals"] and not PYTHON_RE.search(" ".join(said))


def portal_lines(*, en: bool = False) -> list[str]:
    lines = []
    for choice in portal_choices().values():
        help_text = english(choice.help) if en else choice.help
        lines.append(
            f"{choice.name}: {choice.label}" + (f" ({help_text})" if help_text else "")
        )
    return lines


def _text(value: Any, *, limit: int = MAX_LINE) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise AnswerError(
            'debe ser un texto; ponlo entre comillas si lleva ": " o si es una fecha, '
            "un sí o un no",
            'it must be a text; put it in quotes if it has ": " or if it is a date, '
            "a yes or a no",
        )
    text = " ".join(str(value).split())
    if not text:
        raise AnswerError("no puede quedar vacío", "it cannot be empty")
    if looks_like_secret(text):
        raise AnswerError(
            "parece un token o una clave; los secretos se piden aparte",
            "it looks like a token or a key; secrets are asked for separately",
        )
    if len(text) > limit or not text.isprintable():
        raise AnswerError(
            f"usa hasta {limit} caracteres imprimibles",
            f"use up to {limit} printable characters",
        )
    return text


def _items(value: Any) -> list[str]:
    """Una lista de YAML, o textos separados por comas."""
    if isinstance(value, str):
        value = [item for item in value.split(",") if item.strip()]
    if not isinstance(value, list):
        raise AnswerError("debe ser una lista", "it must be a list")
    return list(dict.fromkeys(_text(item, limit=200) for item in value))


def _some_items(value: Any) -> list[str]:
    items = _items(value)
    if not items:
        raise AnswerError("indica al menos uno", "give at least one")
    return items


def _one_of(options: tuple[str, ...]) -> Callable[[Any], str]:
    def parse(value: Any) -> str:
        text = _text(value).lower()
        if text not in options:
            names = ", ".join(options)
            raise AnswerError(f"usa uno de: {names}", f"use one of: {names}")
        return text

    return parse


def _zone(value: Any) -> str:
    text = _text(value)
    if not is_zone(text):
        raise AnswerError(
            "no es una zona horaria IANA, como Etc/UTC",
            "it is not an IANA timezone, such as Etc/UTC",
        )
    return text


def _number(value: Any) -> int | float:
    if isinstance(value, str) and ("," in value or THOUSANDS_RE.fullmatch(value)):
        # "1.000" es mil para unos y uno para otros: no se adivina.
        raise AnswerError(
            "escribe el número sin separador de miles y con punto para los "
            "decimales: 1000 o 32.5",
            "write the number without a thousands separator and with a point for "
            "decimals: 1000 or 32.5",
        )
    try:
        number = float("nan" if isinstance(value, bool) else value)
    except (TypeError, ValueError, OverflowError):
        number = math.nan
    if not (math.isfinite(number) and number > 0):
        raise AnswerError(
            "debe ser un número mayor que 0", "it must be a number above 0"
        )
    if number > MAX_NUMBER:
        raise AnswerError("es demasiado grande", "it is too large")
    return int(number) if number.is_integer() else number


def _hours(value: Any) -> int | float:
    number = _number(value)
    _owner({"max_hours_per_week": number}, "it must be at most 168")
    return number


def _owner(section: dict, en: str) -> None:
    """Valida con las reglas de `owner:`."""
    try:
        load_owner({"owner": section})
    except ConfigError as exc:
        raise AnswerError(str(exc), en) from None


LANGUAGE_HINT = "write the language's name, or one of the codes de, en, es, fr, it, pt"


def _languages(value: Any) -> list[str]:
    items = _some_items(value)
    _owner({"languages": items}, LANGUAGE_HINT)
    return items


def _letter_language(value: Any) -> str:
    text = _text(value, limit=200)
    _owner({"letter_language": text}, LANGUAGE_HINT)
    return text


def _env_name(value: Any) -> str:
    text = _text(value)
    if not _ENV_NAME_RE.match(text):
        # No se repite el valor: puede ser la clave misma.
        raise AnswerError(
            "es el nombre de una variable en mayúsculas, como OPENAI_API_KEY; "
            "la clave no va aquí",
            "it is the name of an uppercase variable, such as OPENAI_API_KEY; "
            "the key does not go here",
        )
    if is_own_secret(text):
        raise AnswerError(
            f"{text} es un secreto de Ronin y se enviaría a ese proveedor; usa otro "
            "nombre",
            f"{text} is one of Ronin's own secrets and would be sent to that "
            "provider; use another name",
        )
    return text


def _base_url(value: Any) -> str:
    try:
        url, host = _llm_base_url({"base_url": _text(value)}, "llm")
    except ConfigError:
        raise AnswerError(
            "debe ser una URL http:// o https:// sin credenciales, query (?) ni "
            "fragmento (#)",
            "it must be an http:// or https:// URL without credentials, query (?) "
            "or fragment (#)",
        ) from None
    if url.lower().startswith("http://") and not _is_local_host(host):
        raise AnswerError(
            "debe usar https:// fuera de un endpoint local",
            "it must use https:// outside a local endpoint",
        )
    return url


def _portals(value: Any) -> list[str]:
    names = [item.lower() for item in _some_items(value)]
    choices = portal_choices()
    unknown = [name for name in names if name not in choices]
    if unknown:
        shown, options = ", ".join(unknown), ", ".join(choices)
        raise AnswerError(
            f"no hay portales con el nombre {shown}; elige entre: {options}",
            f"there are no portals named {shown}; choose from: {options}",
        )
    return names


def _facts(value: Any) -> list[str]:
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list):
        raise AnswerError("debe ser una lista", "it must be a list")
    facts = []
    for number, item in enumerate(value, start=1):
        try:
            facts.append(_fact(item))
        except AnswerError as exc:
            raise AnswerError(
                f"hecho {number}: {exc.es}", f"fact {number}: {exc.en}"
            ) from None
    if not facts:
        raise AnswerError("indica al menos uno", "give at least one")
    return facts


def _for_profile(parse: Callable[[Any], Any], line: str = "") -> Callable[[Any], Any]:
    """Lo que va a profile.md pasa la misma regla que aplica `ronin check`."""

    def checked(value: Any) -> Any:
        answer = parse(value)
        text = "\n".join(answer) if isinstance(answer, list) else answer
        found = profile_placeholders(f"- {line}: {text}" if line else text)
        if found:
            markers = ", ".join(found)
            raise AnswerError(
                f"todavía tiene marcadores del ejemplo: {markers}",
                f"it still has example placeholders: {markers}",
            )
        return answer

    return checked


_fact = _for_profile(_text)


def _optional(parse: Callable[[Any], Any]) -> Callable[[Any], Any]:
    return lambda value: None if value in (None, "") else parse(value)


def _preset(answers: Answers) -> Preset:
    return PRESETS[answers["llm.provider"]]


def _model_page(answers: Answers) -> list[tuple[str, str]]:
    page = _preset(answers).models
    return [(f"Modelos: {page}", f"Models: {page}")] if page else []


def _zone_found(answers: Answers) -> list[tuple[str, str]]:
    zone, origin = local_zone()
    if origin == UNDETECTED:
        return [
            (
                "No se pudo detectar la de esta máquina: escribe la tuya, como "
                "America/Bogota",
                "This machine's could not be detected: type yours, such as "
                "America/Bogota",
            )
        ]
    return [
        (
            f"Detectada en esta máquina: {zone}. Enter la confirma",
            f"Detected on this machine: {zone}. Enter confirms it",
        )
    ]


def _uses(*providers: str) -> Callable[[Answers], bool]:
    return lambda answers: answers.get("llm.provider") in providers


QUESTIONS: tuple[Question, ...] = (
    Question(
        "ui_language",
        "Idioma del bot / Bot language (es, en)",
        "Idioma del bot / Bot language (es, en)",
        _one_of(tuple(sorted(UI_LANGUAGES, reverse=True))),
        default="es",
    ),
    Question(
        "timezone",
        "Tu zona horaria (nombre IANA)",
        "Your timezone (IANA name)",
        _zone,
        default=lambda answers: local_zone()[0],
        options=_zone_found,
    ),
    Question(
        "llm.provider",
        "Quién puntúa y redacta (escribe el nombre de la izquierda)",
        "Who scores and writes (type the name on the left)",
        _one_of(tuple(PRESETS)),
        options=lambda answers: [
            (f"{name}: {preset.es}", f"{name}: {preset.en}")
            for name, preset in PRESETS.items()
        ],
    ),
    Question(
        "llm.base_url",
        "URL base de la API",
        "Base URL of the API",
        _base_url,
        default=lambda answers: _preset(answers).base_url or REQUIRED,
        when=_uses(API, LOCAL),
    ),
    Question(
        "llm.api_key_env",
        "Nombre de la variable que tendrá la clave (la clave no va aquí)",
        "Name of the variable that will hold the key (the key does not go here)",
        _env_name,
        default=lambda answers: _preset(answers).api_key_env,
        when=_uses(API),
    ),
    Question(
        "llm.model",
        "Modelo, con el nombre que usa el proveedor",
        "Model, by the name the provider uses",
        _text,
        when=lambda answers: answers.get("llm.provider") not in (None, CLAUDE),
        options=_model_page,
    ),
    Question(
        "llm.claude_model",
        "Modelo para todos los pasos (vacío: el recomendado para cada paso)",
        "Model for every step (empty: the recommended one for each step)",
        _optional(_text),
        default=None,
        when=_uses(CLAUDE),
        options=_model_page,
    ),
    Question(
        "owner.role",
        "Tu rol profesional, como te presentas",
        "Your professional role, as you introduce yourself",
        _for_profile(lambda value: _text(value, limit=200), "Role"),
        files=(RONIN, PROFILE),
    ),
    Question(
        "owner.core_stack",
        "Lo que mejor haces: herramientas o temas, separados por comas",
        "What you do best: tools or topics, separated by commas",
        _for_profile(_some_items),
        files=(RONIN, PROFILE),
    ),
    Question(
        "owner.other_stack",
        "Lo que también aceptas, separado por comas (opcional)",
        "What you also accept, separated by commas (optional)",
        _for_profile(_items),
        files=(RONIN, PROFILE),
        default=[],
    ),
    Question(
        "owner.languages",
        "Idiomas en que puedes trabajar, separados por comas; el preferido, primero",
        "Languages you can work in, separated by commas; the preferred one first",
        _for_profile(_languages),
        files=(RONIN, PROFILE),
    ),
    Question(
        "owner.max_hours_per_week",
        "Máximo de horas por semana para un trabajo (vacío: sin tope)",
        "Maximum hours per week for a job (empty: no limit)",
        _optional(_hours),
        default=None,
    ),
    Question(
        "owner.letter_language",
        f"Idioma de las cartas: {POSTING_LANGUAGE} (el de cada aviso) o uno fijo",
        f"Language of the letters: {POSTING_LANGUAGE} (each posting's) or a fixed one",
        _letter_language,
        default=POSTING_LANGUAGE,
    ),
    Question(
        "rates.hourly_min",
        "USD por hora: por debajo de esto un aviso se descarta",
        "USD per hour: postings below this are discarded",
        _number,
        files=(RUBRIC, SEARCHES),
    ),
    Question(
        "rates.hourly_floor",
        "USD por hora: lo mínimo que propones cobrar",
        "USD per hour: the least you offer to charge",
        _number,
        files=(RUBRIC,),
        default=lambda answers: answers.get("rates.hourly_min", REQUIRED),
    ),
    Question(
        "rates.fixed_min",
        "USD: presupuesto mínimo de un proyecto a precio fijo",
        "USD: minimum budget of a fixed-price project",
        _number,
        files=(RUBRIC, SEARCHES),
    ),
    Question(
        "portals",
        "Portales que quieres usar, separados por comas",
        "Portals you want to use, separated by commas",
        _portals,
        files=(SEARCHES,),
        options=lambda answers: list(
            zip(portal_lines(), portal_lines(en=True), strict=True)
        ),
    ),
    Question(
        "search.keywords",
        "Palabras que quieres buscar, separadas por comas",
        "Words you want to search for, separated by commas",
        _some_items,
        files=(SEARCHES,),
        default=lambda answers: answers.get("owner.core_stack", REQUIRED),
    ),
    Question(
        "profile.name",
        "Tu nombre, para firmar",
        "Your name, to sign with",
        _for_profile(_text, "Name"),
        files=(PROFILE,),
    ),
    Question(
        "profile.location",
        "Ciudad y país (opcional)",
        "City and country (optional)",
        _optional(_for_profile(_text, "Location")),
        files=(PROFILE,),
        default=None,
    ),
    Question(
        "profile.facts",
        "Hechos reales y verificables sobre tu trabajo, uno por línea. Las propuestas "
        "solo pueden afirmar lo que esté aquí",
        "Real, verifiable facts about your work, one per line. Proposals can only "
        "claim what is here",
        _facts,
        files=(PROFILE,),
        lines=True,
    ),
)
