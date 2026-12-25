"""Lectura de YAML y .env, e idioma guardado."""

from __future__ import annotations

from pathlib import Path

import yaml

from ..errors import ConfigError
from ..i18n import DEFAULT_UI_LANGUAGE, UI_LANGUAGES
from ..reading import read_text

MAX_YAML_DEPTH = 50
MAX_YAML_INT = 10**24


def _read_env_file(path: Path) -> dict[str, str]:
    try:
        text = read_text(path)
    except FileNotFoundError:
        return {}
    return _env_values(text)


def _env_values(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        values[key] = value.strip().strip("'\"")
    return values


def _yaml_problem(exc: yaml.YAMLError) -> tuple[str, str]:
    """Dónde falla, sin el fragmento del archivo: puede traer un secreto."""
    mark = getattr(exc, "problem_mark", None)
    if mark is None:
        kind = type(exc).__name__
        return kind, kind
    line, column = mark.line + 1, mark.column + 1
    return f"línea {line}, columna {column}", f"line {line}, column {column}"


def _check_tree(value: object, path: Path, label: str = "", depth: int = 0) -> None:
    """Un alias que se contiene a sí mismo es un árbol sin fin: lo corta el nivel."""
    if depth > MAX_YAML_DEPTH:
        raise ConfigError(
            f"YAML inválido en {path}: más de {MAX_YAML_DEPTH} niveles, o un alias "
            "que se contiene a sí mismo",
            f"invalid YAML in {path}: more than {MAX_YAML_DEPTH} levels, or an "
            "alias that "
            "contains itself",
        )
    if type(value) is int and abs(value) > MAX_YAML_INT:
        raise ConfigError(
            f"{label or 'una clave'}: número demasiado grande en {path}",
            f"{label or 'a key'}: number too large in {path}",
        )
    if isinstance(value, dict):
        for key, item in value.items():
            _check_tree(key, path, "", depth + 1)
            child = f"{label}.{key}" if label else str(key)
            _check_tree(item, path, child, depth + 1)
    elif isinstance(value, (list, tuple, set)):
        for index, item in enumerate(value):
            _check_tree(item, path, f"{label}[{index}]", depth + 1)


def read_yaml(path: Path) -> object:
    """El contenido del archivo, None si no existe; cualquier fallo es ConfigError."""
    try:
        text = read_text(path)
    except FileNotFoundError:
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(
            f"YAML inválido en {path}: {_yaml_problem(exc)[0]}",
            f"invalid YAML in {path}: {_yaml_problem(exc)[1]}",
        ) from None
    except RecursionError:
        raise ConfigError(
            f"YAML inválido en {path}: demasiados niveles",
            f"invalid YAML in {path}: too many levels",
        ) from None
    except Exception:  # noqa: BLE001
        # PyYAML deja pasar los suyos: una fecha 2024-13-45 es un ValueError. El texto
        # puede traer contenido del archivo, así que no se repite.
        raise ConfigError(
            f"YAML inválido en {path}: una fecha o un número no existe; si es un "
            "texto, escríbelo entre comillas",
            f"invalid YAML in {path}: a date or a number does not exist; if it "
            "is a text, "
            "put it in quotes",
        ) from None
    _check_tree(data, path)
    return data


def saved_language(config_dir: Path) -> str:
    """El idioma de ronin.yaml cuando no se pudo cargar entero; si no, español."""
    return known_language(config_dir) or DEFAULT_UI_LANGUAGE


def known_language(config_dir: Path) -> str | None:
    """El idioma de ronin.yaml. None si falta, está roto o el idioma no existe."""
    path = config_dir / "ronin.yaml"
    try:
        if not path.exists():
            return None
        saved = _load_yaml(path).get("ui_language", DEFAULT_UI_LANGUAGE)
    except (ConfigError, OSError, ValueError):
        return None
    return saved if isinstance(saved, str) and saved in UI_LANGUAGES else None


def _load_yaml(path: Path) -> dict:
    data = read_yaml(path) or {}
    if not isinstance(data, dict):
        raise ConfigError(
            f"{path} debe contener un objeto YAML", f"{path} must contain a YAML object"
        )
    return data
