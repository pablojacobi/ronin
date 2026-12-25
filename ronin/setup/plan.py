"""De las respuestas a los archivos: qué se escribe, y cómo sin pisar nada."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import yaml
from cryptography.fernet import Fernet

from ..config import (
    BUNDLED_RUBRIC_PATH,
    CONFIG_VERSION,
    DEFAULT_SEARCH_PORTAL,
    DEFAULT_STEP_MODELS,
)
from ..i18n import Language, command, tr
from .questions import (
    CLAUDE,
    LOCAL,
    PRESETS,
    PROFILE,
    RONIN,
    RUBRIC,
    SEARCHES,
    AnswerError,
    Answers,
    portal_choices,
)

DATA_KEY = "data.key"
PLAN_FILES = (RONIN, SEARCHES, RUBRIC, PROFILE, DATA_KEY)
FILE_MODE = 0o600
DIR_MODE = 0o700
# Lo que responde un sistema de archivos sin enlaces duros.
NO_LINKS = frozenset(
    {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.EXDEV, errno.ENOSYS}
)


def _dump(header: str, data: dict) -> str:
    body = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=88)
    return f"# {header}\n{body}"


def _llm(answers: Answers) -> dict:
    name = answers["llm.provider"]
    if name == CLAUDE:
        model = answers["llm.claude_model"]
        section = {"provider": name, **({"model": model} if model else {})}
        section["providers"] = {name: {"type": "claude_cli"}}
        section["fallback"] = [
            {"provider": name, "model": DEFAULT_STEP_MODELS["score"]}
        ]
        return section
    preset = PRESETS[name]
    provider = {
        "type": "openai",
        "base_url": answers.get("llm.base_url", preset.base_url),
    }
    if name != LOCAL:
        provider["api_key_env"] = answers.get("llm.api_key_env", preset.api_key_env)
    else:
        # Un modelo local tarda más que los 120 s por defecto.
        provider["timeout_seconds"] = 600
    return {
        "provider": name,
        "model": answers["llm.model"],
        "providers": {name: provider},
    }


def _ronin_yaml(answers: Answers, language: Language) -> str:
    owner = {
        key: answers[f"owner.{key}"]
        for key in ("role", "core_stack", "other_stack", "letter_language", "languages")
    }
    if answers["owner.max_hours_per_week"] is not None:
        owner["max_hours_per_week"] = answers["owner.max_hours_per_week"]
    return _dump(
        tr(
            language,
            f"Escrito por `{command('setup')}`. Todas las claves: "
            "config/ronin.example.yaml",
            f"Written by `{command('setup')}`. Every key: config/ronin.example.yaml",
        ),
        {
            "config_version": CONFIG_VERSION,
            "mode": "dry_run",
            "ui_language": answers["ui_language"],
            "timezone": answers["timezone"],
            "owner": owner,
            "llm": _llm(answers),
            "proposal": {"auto_send": False, "auto_send_checks": True},
        },
    )


def _searches_yaml(answers: Answers, language: Language) -> str:
    choices = portal_choices()
    data: dict = {"searches": []}
    sources: dict = {}
    for name in answers["portals"]:
        choice = choices[name]
        if choice.searches is not None:
            starter = choice.searches(answers)
            owned = {} if name == DEFAULT_SEARCH_PORTAL else {"portal": name}
            if starter.get("defaults"):
                data["defaults"] = {**data.get("defaults", {}), **starter["defaults"]}
            data["searches"] += [{**owned, **item} for item in starter["searches"]]
        else:
            config = choice.config(answers) if choice.config is not None else {}
            sources[name] = {"enabled": True, **config}
    return _dump(
        tr(
            language,
            f"Escrito por `{command('setup')}`. Más opciones: "
            f"config/searches.yaml del repositorio y `{command('portals')}`",
            f"Written by `{command('setup')}`. More options: "
            f"config/searches.yaml in the repository and `{command('portals')}`",
        ),
        {**data, "sources": sources},
    )


def _plain(value: Decimal) -> str:
    """Sin exponente: YAML leería 1e-05 como texto."""
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _scale_amounts(
    text: str, hourly_min: Decimal, floor: Decimal, fixed_min: Decimal
) -> str:
    """Lleva los montos de la rúbrica, hechos para sus tarifas, a las del dueño.

    Los tramos de tarifa y los topes por pago medio siguen a la mínima, así que
    conservan su orden; el proyecto pequeño, que se mide en horas, sigue al piso,
    sin bajar del presupuesto mínimo: el filtro descarta antes los menores.
    """
    data = yaml.safe_load(text)
    try:
        shipped_min = Decimal(data["filters"]["hourly_rate_min"])
        shipped_floor = Decimal(data["pricing"]["floor_hourly"])
        small = Decimal(data["pricing"]["small_fixed_budget_max"])
        amounts = len(data["scoring"]["rate"]["bands"])
        amounts += len(data["scoring"]["client"]["low_rate"]["caps"])
    except KeyError as exc:
        raise RuntimeError(f"default_rubric.yaml: {exc}") from None

    def scaled(match: re.Match[str]) -> str:
        amount = Decimal(match[2]) * hourly_min / shipped_min
        return f"{match[1]}{_plain(amount)}{match[3]}"

    text, count = re.subn(
        r"(?m)^( +- \{(?:min|below): )([\d.]+)(, (?:points|cap): )", scaled, text
    )
    if count != amounts:
        raise RuntimeError("default_rubric.yaml: scoring.rate, scoring.client.low_rate")
    small = max(Decimal(1), Decimal(round(small * floor / shipped_floor)), fixed_min)
    text, count = re.subn(
        r"(?m)^(  small_fixed_budget_max:) .*$",
        rf"\g<1> {_plain(small)}",
        text,
    )
    if count != 1:
        raise RuntimeError("default_rubric.yaml: small_fixed_budget_max")
    return text


def _rubric_yaml(answers: Answers, language: Language) -> str:
    """La rúbrica incluida, con sus comentarios y las tarifas del dueño."""
    text = BUNDLED_RUBRIC_PATH.read_text(encoding="utf-8")
    hourly_min, floor, fixed_min = (
        Decimal(str(answers[f"rates.{key}"]))
        for key in ("hourly_min", "hourly_floor", "fixed_min")
    )
    text = _scale_amounts(text, hourly_min, floor, fixed_min)
    for key, value in (
        ("hourly_rate_min", hourly_min),
        ("fixed_rate_min", hourly_min),
        ("fixed_budget_min", fixed_min),
        ("floor_hourly", floor),
    ):
        text, count = re.subn(rf"(?m)^(  {key}:) .*$", rf"\g<1> {_plain(value)}", text)
        if count != 1:
            raise RuntimeError(f"default_rubric.yaml: {key}")
    # El carril exige búsquedas propias, que el setup no escribe.
    text, count = re.subn(r"(?m)^(reputation:\n  enabled:) true$", r"\1 false", text)
    if count != 1:
        raise RuntimeError("default_rubric.yaml: reputation.enabled")
    return text


def _profile_md(answers: Answers, language: Language) -> str:
    rows = (
        (tr(language, "Nombre", "Name"), answers["profile.name"]),
        (tr(language, "Ubicación", "Location"), answers["profile.location"]),
        (tr(language, "Rol", "Role"), answers["owner.role"]),
        (tr(language, "Idiomas", "Languages"), ", ".join(answers["owner.languages"])),
        (tr(language, "Stack", "Stack"), ", ".join(answers["owner.core_stack"])),
        (
            tr(language, "También", "Also"),
            ", ".join(answers["owner.other_stack"]),
        ),
    )
    lines = [tr(language, "# Perfil del dueño", "# Owner's profile"), ""]
    lines += [f"- {label}: {value}" for label, value in rows if value]
    lines += ["", tr(language, "## Hechos", "## Facts"), ""]
    lines += [f"- {fact}" for fact in answers["profile.facts"]]
    return "\n".join(lines) + "\n"


BUILDERS = {
    RONIN: _ronin_yaml,
    SEARCHES: _searches_yaml,
    RUBRIC: _rubric_yaml,
    PROFILE: _profile_md,
    DATA_KEY: lambda answers, language: Fernet.generate_key().decode() + "\n",
}


def build_files(
    answers: Answers, names: list[str], language: Language
) -> dict[str, str]:
    """El plan: nombre y contenido de cada archivo que falta."""
    return {name: BUILDERS[name](answers, language) for name in names}


def missing_files(config_dir: Path) -> list[str]:
    return [name for name in PLAN_FILES if not os.path.lexists(config_dir / name)]


def private_dir(path: Path) -> None:
    """Crea el directorio en 700. Uno que ya tenía archivos queda como está."""
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    if not any(path.iterdir()):
        path.chmod(DIR_MODE)


@contextmanager
def config_lock(config_dir: Path) -> Iterator[None]:
    """Un solo setup a la vez. El candado es del directorio y se suelta al salir."""
    fd = os.open(config_dir, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AnswerError(
                f"otro `{command('setup')}` está en marcha en {config_dir}; no se "
                "escribió nada",
                f"another `{command('setup')}` is running in {config_dir}; nothing "
                "was written",
            ) from None
        yield
    finally:
        os.close(fd)


@contextmanager
def _temporary(path: Path, content: bytes) -> Iterator[str]:
    """El contenido completo en un temporal junto al destino, en modo 600."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), FILE_MODE)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        yield name
    finally:
        Path(name).unlink(missing_ok=True)


def _create(path: Path, content: bytes) -> None:
    """Crea el destino directamente; falla si existe y no lo deja a medias."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def write_new(path: Path, content: str) -> bool:
    """Escribe el archivo entero o nada. False si ya existía: no se toca."""
    data = content.encode()
    with _temporary(path, data) as name:
        try:
            # link falla si el destino existe, aunque lo hayan creado recién.
            try:
                os.link(name, path)
            except OSError as exc:
                if exc.errno not in NO_LINKS:
                    raise
                _create(path, data)
        except FileExistsError:
            return False
    return True


def append_lines(path: Path, content: str) -> None:
    """Agrega al final, de una vez; lo que ya estaba queda byte a byte."""
    # Si es un enlace se reemplaza el archivo real, no el enlace.
    path = path.resolve()
    before = path.read_bytes()
    if before and not before.endswith(b"\n"):
        before += b"\n"
    with _temporary(path, before + content.encode()) as name:
        os.replace(name, path)
