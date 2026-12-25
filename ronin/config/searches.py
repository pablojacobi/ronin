"""Búsquedas guardadas y fuentes de searches.yaml."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ..errors import ConfigError
from .files import _load_yaml

DEFAULT_SEARCH_PORTAL = "upwork"
"""Portal de una búsqueda sin `portal:`, como en los archivos que ya existen."""
SEARCH_ACTIONS = ("search", "smart_search")
SEARCH_LANES = ("reputation",)
SMART_SEARCH_MODES = ("best_match", "most_recent")
SMART_SEARCH_KEYS = frozenset(
    {
        "mode",
        "days_posted",
        "from_date",
        "to_date",
        "cursor",
        "limit",
        "duration",
        "location",
        "previous_clients_only",
        "rate_max",
        "rate_min",
        "timezone",
        "verified_payment_only",
    }
)
MAX_SEARCH_PAGES = 3
MAX_SEARCH_LIMIT = 10


def load_search_defaults(path: Path) -> dict:
    data = _load_yaml(path)
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigError(
            "searches.yaml 'defaults' debe ser un objeto",
            "searches.yaml 'defaults' must be an object",
        )
    return dict(defaults)


def _search_label(item: dict, index: int) -> str:
    name = item.get("name")
    return str(name) if name not in (None, "") else f"#{index + 1}"


def search_portal(item: Mapping[str, Any]) -> str:
    """El portal de una búsqueda guardada."""
    return item.get("portal") or DEFAULT_SEARCH_PORTAL


def searches_of(searches: Iterable[Mapping[str, Any]], name: str) -> list[dict]:
    """Las búsquedas guardadas de un portal, sin la clave `portal`."""
    return [
        {key: value for key, value in item.items() if key != "portal"}
        for item in searches
        if search_portal(item) == name
    ]


def _validate_search(item: dict, index: int, defaults: dict | None = None) -> None:
    label = _search_label(item, index)
    portal = item.get("portal")
    if portal is not None and not isinstance(portal, str):
        raise ConfigError(
            f"búsqueda «{label}»: portal debe ser un nombre",
            f'search "{label}": portal must be a name',
        )
    if search_portal(item) != DEFAULT_SEARCH_PORTAL:
        # Las claves de otro portal las revisa su `validate_config()`.
        return
    action = item.get("action", "search")
    effective = {**(defaults or {}), **item}
    if action == "smart_search":
        effective = {k: v for k, v in effective.items() if k in SMART_SEARCH_KEYS}
    if action not in SEARCH_ACTIONS:
        raise ConfigError(
            f"búsqueda «{label}»: action desconocida {action!r}; "
            "usa search o smart_search",
            f'search "{label}": unknown action {action!r}; use search or smart_search',
        )
    lane = item.get("lane")
    if lane is not None and lane not in SEARCH_LANES:
        raise ConfigError(
            f"búsqueda «{label}»: lane desconocida {lane!r}; usa reputation",
            f'search "{label}": unknown lane {lane!r}; use reputation',
        )
    if item.get("title") is not None and item.get("query") is not None:
        raise ConfigError(
            f"búsqueda «{label}»: no combines title con query",
            f'search "{label}": do not combine title with query',
        )
    if effective.get("sort") == "relevance":
        for key in ("title", "skills", "category", "subcategory"):
            if effective.get(key) is not None:
                raise ConfigError(
                    f"búsqueda «{label}»: no combines {key} con sort: relevance",
                    f'search "{label}": do not combine {key} with sort: relevance',
                )
    if effective.get("days_posted") is not None:
        for key in ("from_date", "to_date"):
            if effective.get(key) is not None:
                raise ConfigError(
                    f"búsqueda «{label}»: no combines days_posted con {key}",
                    f'search "{label}": do not combine days_posted with {key}',
                )
    skills = item.get("skills")
    if isinstance(skills, list) and len(skills) > 5:
        raise ConfigError(
            f"búsqueda «{label}»: skills admite como máximo 5 elementos",
            f'search "{label}": skills accepts at most 5 items',
        )
    if action == "smart_search":
        for key in ("query", "title", "skills"):
            if item.get(key) is not None:
                raise ConfigError(
                    f"búsqueda «{label}»: smart_search no admite {key}",
                    f'search "{label}": smart_search does not accept {key}',
                )
        mode = item.get("mode", "best_match")
        if mode not in SMART_SEARCH_MODES:
            raise ConfigError(
                f"búsqueda «{label}»: mode desconocido {mode!r}; "
                "usa best_match o most_recent",
                f'search "{label}": unknown mode {mode!r}; use best_match or '
                "most_recent",
            )
        days_posted = item.get("days_posted")
        if days_posted is not None and (
            isinstance(days_posted, bool)
            or not isinstance(days_posted, int)
            or days_posted < 1
        ):
            raise ConfigError(
                f"búsqueda «{label}»: days_posted debe ser un entero mayor o igual a 1",
                f'search "{label}": days_posted must be an integer greater than or '
                "equal to 1",
            )
    pages = item.get("pages")
    if pages is not None and (
        isinstance(pages, bool)
        or not isinstance(pages, int)
        or not 1 <= pages <= MAX_SEARCH_PAGES
    ):
        raise ConfigError(
            f"búsqueda «{label}»: pages debe ser un entero entre 1 y "
            f"{MAX_SEARCH_PAGES}",
            f'search "{label}": pages must be an integer between 1 and '
            f"{MAX_SEARCH_PAGES}",
        )


def load_searches(path: Path) -> list[dict]:
    data = _load_yaml(path)
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        defaults = {}
    searches = data.get("searches") or []
    if not isinstance(searches, list):
        raise ConfigError(
            "searches.yaml debe tener una lista 'searches'",
            "searches.yaml must have a 'searches' list",
        )
    for index, item in enumerate(searches):
        if not isinstance(item, dict):
            raise ConfigError(
                f"searches.yaml: la búsqueda {index + 1} debe ser un objeto YAML",
                f"searches.yaml: search {index + 1} must be a YAML object",
            )
    loaded = [dict(item) for item in searches]
    for index, item in enumerate(loaded):
        _validate_search(item, index, defaults)
    return loaded


def load_raw_sources(path: Path) -> dict[str, Any]:
    """`sources` tal como está escrito, también los bloques que no sirven."""
    sources = _load_yaml(path).get("sources") or {}
    if not isinstance(sources, dict):
        raise ConfigError(
            "searches.yaml 'sources' debe ser un objeto",
            "searches.yaml 'sources' must be an object",
        )
    return {str(name): cfg for name, cfg in sources.items()}


def load_sources(path: Path) -> dict[str, dict]:
    return {
        name: dict(cfg)
        for name, cfg in load_raw_sources(path).items()
        if isinstance(cfg, dict)
    }
