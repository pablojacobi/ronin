"""Registro de portales: los incluidos y los instalados como entry points."""

from __future__ import annotations

import copy
import inspect
import logging
import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..config import (
    ConfigError,
    Settings,
    _read_env_file,
    own_secret_error,
    search_portal,
)
from ..db import Database
from ..errors import BilingualError, BilingualText
from ..http import Http
from .base import (
    CONFIG_KINDS,
    Capability,
    Portal,
    PortalContext,
    PortalInfo,
    PortalStore,
    SubmitInfo,
)
from .contractsfinder import ContractsFinder
from .freelancer import Freelancer
from .himalayas import Himalayas
from .hn import HackerNews
from .jobicy import Jobicy
from .pythonorg import PythonOrg
from .upwork.portal import Upwork
from .workingnomads import WorkingNomads
from .wwr import WeWorkRemotely

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "ronin.portals"

BUILTIN_PORTALS: tuple[type[Portal], ...] = (
    HackerNews,
    WeWorkRemotely,
    Himalayas,
    Jobicy,
    PythonOrg,
    WorkingNomads,
    Freelancer,
    Upwork,
    ContractsFinder,
)
"""Portales incluidos, en el orden de sus comandos en la ayuda del bot."""

_COMMAND_RE = re.compile(r"[a-z0-9_]{1,32}")

CORE_COMMANDS = frozenset(
    {
        "start",
        "help",
        "buscar",
        "estado",
        "pausa",
        "reanudar",
        "nota",
        "resultado",
        "reporte",
        "demo",
    }
)
CORE_SOURCES = frozenset({"pasted"})
"""Valores de `leads.source` que el núcleo atiende sin un portal del registro."""
CORE_SENDER = "upwork"
"""El portal cuyo envío, con su cliente, sigue en `service/prepare.py` y
`service/confirm.py`. Desaparece cuando ese envío pase a su portal."""
CORE_ENV_FILES = frozenset({"claude", "llm", "smtp", "telegram"})
"""Un portal con uno de estos nombres leería los secretos del núcleo."""
CORE_META_KEYS = frozenset(
    {
        "ai_line_missing",
        "amount_reason",
        "answers_dropped",
        "autonomy_notes",
        "bonus",
        "breakdown",
        "client_replies_failures",
        "client_replies_polled_at",
        "client_reply_at",
        "client_reply_id",
        "client_reply_identity_logged",
        "client_reply_missing_time_logged",
        "client_reply_seen_at",
        "client_reply_seen_ids",
        "competition_band",
        "contact_removed",
        "core_experience",
        "digested_on",
        "draft_fallback_provider",
        "email_link_warning",
        "email_subject",
        "estimated_duration",
        "estimated_hours",
        "follow_up",
        "hours_band",
        "invitation_uid",
        "invitation_waiting",
        "invite_card_pending",
        "invite_card_sent",
        "invited",
        "job",
        "job_kind",
        "lane",
        "lane_carded_at",
        "letter_ai_line",
        "opening_rule",
        "payment_verified",
        "portal_data_hold",
        "portfolio_id",
        "proposal_id",
        "requested_details",
        "risks",
        "room_id",
        "room_url",
        "score_retry",
        "send_checked_at",
        "send_doubt_told",
        "search_name",
        "viewed_by_client",
    }
)
"""Claves de `lead.meta` que son del núcleo. Un portal no puede escribirlas."""
CORE_CONFIG_KEYS: Mapping[str, str] = {
    "enabled": "bool",
    "max_new_per_run": "number",
    "max_age_hours": "number",
}
"""Claves de la sección de un portal en `searches.yaml` que lee el núcleo, con su
tipo."""
CORE_PREVIEW_KEYS = frozenset(
    {
        "amount",
        "ask_user",
        "body",
        "can_apply",
        "charged_amount",
        "connects_balance",
        "connects_cost",
        "description",
        "dry_run",
        "email",
        "expires_at",
        "final_text",
        "id",
        "manual",
        "milestones",
        "next_step",
        "pasted",
        "payment",
        "period_days",
        "preview_id",
        "status",
        "subject",
        "to",
        "url",
    }
)
"""Claves de `lead.preview` que lee el núcleo. El nombre del portal también va ahí."""

LEGACY_KEYS: Mapping[str, Mapping[str, str]] = {
    "freelancer": {"bidder_id": "freelancer_bidder_id"}
}
"""Claves que un portal guardaba sin su prefijo. Solo se leen."""
UNPREFIXED_STORES = frozenset({"upwork"})
"""Portales que siguen guardando sin prefijo, como en las instalaciones que ya
existen."""


class PortalRegistryError(BilingualError, ValueError):
    """Un portal no se puede registrar."""


def _check_name(name: object) -> str:
    if not isinstance(name, str) or not _COMMAND_RE.fullmatch(name):
        shown = repr(name)[:60]
        raise PortalRegistryError(
            f"nombre de portal inválido: {shown}; usa de 1 a 32 letras minúsculas "
            "sin tilde, números o guion bajo",
            f"invalid portal name: {shown}; use 1 to 32 lowercase ASCII letters, "
            "digits or underscores",
        )
    if name in CORE_COMMANDS:
        raise PortalRegistryError(
            f"el portal {name} choca con el comando /{name} del bot",
            f"portal {name} collides with the bot command /{name}",
        )
    if name in CORE_SOURCES | CORE_ENV_FILES | CORE_PREVIEW_KEYS:
        raise PortalRegistryError(
            f"el nombre de portal {name} está reservado",
            f"portal name {name} is reserved",
        )
    return name


_INFO_TYPES: dict[str, type] = {
    "label": str,
    "homepage": str,
    "hosts": tuple,
    "attribution": str,
    "capabilities": frozenset,
    "config_help": str,
    "config_keys": Mapping,
    "secrets": tuple,
    "submit": SubmitInfo,
    "card_only": bool,
    "posting_rules": bool,
    "max_words": int,
    "client_signals": bool,
    "proposal_extras": bool,
    "daily_searches": int,
    "auto_prepare": bool,
    "letter_hosts": tuple,
    "research_blocked_hosts": tuple,
}
"""Tipo de cada campo de `PortalInfo` menos `name`. Las colecciones son de textos."""


def _check_info_types(info: PortalInfo) -> None:
    for name, expected in _INFO_TYPES.items():
        value = getattr(info, name)
        if not isinstance(value, expected):
            raise PortalRegistryError(
                f"info.{name} debe ser {expected.__name__}",
                f"info.{name} must be {expected.__name__}",
            )
        if expected in (tuple, frozenset, Mapping) and not all(
            isinstance(item, str) for item in value
        ):
            raise PortalRegistryError(
                f"info.{name} solo puede tener textos",
                f"info.{name} can only hold strings",
            )
    for key, kind in info.config_keys.items():
        if kind not in CONFIG_KINDS:
            kinds = ", ".join(CONFIG_KINDS)
            raise PortalRegistryError(
                f"info.config_keys[{key!r}] debe ser uno de: {kinds}",
                f"info.config_keys[{key!r}] must be one of: {kinds}",
            )
    for field in fields(SubmitInfo):
        expected = type(field.default)
        value = getattr(info.submit, field.name)
        if expected is float:
            if type(value) not in (int, float) or not 0 < value < math.inf:
                raise PortalRegistryError(
                    f"info.submit.{field.name} debe ser un número positivo",
                    f"info.submit.{field.name} must be a positive number",
                )
        elif type(value) is not expected:
            raise PortalRegistryError(
                f"info.submit.{field.name} debe ser {expected.__name__}",
                f"info.submit.{field.name} must be {expected.__name__}",
            )


def _check_submit_keys(submit: SubmitInfo) -> None:
    """Las claves que nombra el portal no pueden ser del núcleo ni repetirse."""
    taken = {"", *CORE_CONFIG_KEYS}
    receipts = {"", "period_days", "bid_count", *CORE_META_KEYS}
    for field, reserved in (
        ("enabled_key", taken),
        ("per_day_key", taken | {submit.enabled_key}),
        ("per_month_key", taken | {submit.enabled_key, submit.per_day_key}),
        ("receipt_key", receipts),
    ):
        value = getattr(submit, field)
        if value in reserved:
            raise PortalRegistryError(
                f"info.submit.{field} no puede ser «{value}»: está vacía, repetida o "
                "es del núcleo",
                f'info.submit.{field} cannot be "{value}": it is empty, repeated or '
                "belongs to the core",
            )


def _plain_info(portal: object) -> PortalInfo:
    """El `info` del portal, con sus datos ya leídos.

    Si lo calcula al leerlo, se lee aquí una sola vez y el portal se queda con la
    copia: un fallo al leerlo es de ese portal, y no de quien más tarde los recorra.
    """
    not_a_portal = PortalRegistryError(
        "no es una clase Portal con su PortalInfo",
        "not a Portal class with a PortalInfo",
    )
    if not isinstance(portal, type) or not issubclass(portal, Portal):
        raise not_a_portal
    try:
        info = getattr(portal, "info", None)
        if not isinstance(info, PortalInfo):
            raise not_a_portal
        submit = info.submit
        fixed = inspect.getattr_static(portal, "info") is info
        if fixed and type(info) is PortalInfo and type(submit) is SubmitInfo:
            return info
        if isinstance(submit, SubmitInfo):
            submit = _copied(SubmitInfo, submit)
        info = _copied(PortalInfo, info, submit=submit)
        portal.info = info
        # Una propiedad de la metaclase puede seguir ganándole a la copia.
        fixed = portal.info is info
    except PortalRegistryError:
        raise
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        # Su texto puede traer secretos: solo va el tipo.
        kind = type(exc).__name__
        raise PortalRegistryError(
            f"info falló al leerlo ({kind})", f"reading info failed ({kind})"
        ) from None
    if not fixed:
        raise PortalRegistryError(
            "info debe ser un atributo de la clase", "info must be a class attribute"
        )
    return info


def _copied(kind: type, item: Any, **changes: Any) -> Any:
    names = (field.name for field in fields(kind) if field.name not in changes)
    return kind(**{name: getattr(item, name) for name in names}, **changes)


class PortalRegistry:
    def __init__(self, portals: Iterable[type[Portal]] = ()) -> None:
        self._portals: dict[str, type[Portal]] = {}
        self.failures: dict[str, PortalRegistryError] = {}
        """Portales habilitados que no se pudieron cargar, por nombre."""
        for portal in portals:
            self.register(portal)

    def __iter__(self) -> Iterator[type[Portal]]:
        return iter(self._portals.values())

    def register(self, portal: type[Portal]) -> None:
        info = _plain_info(portal)
        name = _check_name(info.name)
        _check_info_types(info)
        _check_submit_keys(info.submit)
        if name in self._portals:
            raise PortalRegistryError(
                f"hay más de un portal con el nombre {name}",
                f"more than one portal is named {name}",
            )
        self._portals[name] = portal

    def get(self, name: str) -> type[Portal] | None:
        """El portal que se puede usar con ese nombre, si hay exactamente uno."""
        return None if name in self.failures else self._portals.get(name)

    def info(self, name: str) -> PortalInfo | None:
        portal = self._portals.get(name)
        return portal.info if portal is not None else None

    def label(self, name: str) -> str:
        return self.traits(name).label

    def traits(self, source: str) -> PortalInfo:
        """Los rasgos de una fuente; los neutros si no es de un portal cargado."""
        return self.info(source) or PortalInfo(name=source, label=source)

    def names_with(self, capability: Capability) -> list[str]:
        """Portales con esa capacidad que se pueden usar."""
        return [
            name
            for name, portal in self._portals.items()
            if name not in self.failures and capability in portal.info.capabilities
        ]

    def for_url(self, url: str) -> str | None:
        """El portal que puede leer el aviso de ese enlace."""
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            return None
        for name in self.names_with(Capability.FETCH_JOB):
            for own in self._portals[name].info.hosts:
                if host == own or host.endswith("." + own):
                    return name
        return None

    def in_use(
        self,
        name: str,
        sources: Mapping[str, Any],
        searches: Iterable[Mapping[str, Any]],
    ) -> bool:
        """True si el dueño lo tiene habilitado o le escribió una búsqueda.

        Un `enabled: false` escrito lo apaga aunque tenga búsquedas.
        """
        portal = self.get(name)
        if portal is None or switched_off(sources, name):
            return False
        if Capability.SAVED_SEARCHES in portal.info.capabilities:
            return any(search_portal(item) == name for item in searches)
        return switched_on(sources, name)

    def letter_hosts(self) -> tuple[str, ...]:
        """Los `letter_hosts` de todos, para una carta que va por fuera de un portal."""
        return tuple(host for item in self for host in item.info.letter_hosts)

    def research_blocked_hosts(self) -> tuple[str, ...]:
        """Dominios que la búsqueda web del modelo no puede abrir."""
        return tuple(host for item in self for host in item.info.research_blocked_hosts)

    def search_names(self) -> list[str]:
        """Portales con búsqueda, en el orden de los comandos del bot."""
        return [
            name
            for name, portal in self._portals.items()
            if Capability.SEARCH in portal.info.capabilities
        ]

    def submitter(self, source: str) -> type[Portal] | None:
        """El portal por el que se envía un lead de esa fuente, si hay uno."""
        portal = self.get(source)
        if portal is None or Capability.SUBMIT not in portal.info.capabilities:
            return None
        return portal

    def applies_outside(self, source: str) -> bool:
        """True si se postula por correo o a mano, sin enviar por un portal.

        También va por aquí un lead cuyo portal ya no está cargado o no declara
        SUBMIT.
        """
        return (
            source not in CORE_SOURCES
            and source != CORE_SENDER
            and self.submitter(source) is None
        )


_ENABLED_TEXTS = {
    **dict.fromkeys(("true", "yes", "y", "on", "1"), True),
    **dict.fromkeys(("false", "no", "n", "off", "0"), False),
}


def _enabled(config: Any) -> bool | None:
    """`enabled` de un bloque de `sources`, o None si no lo dice.

    Acepta también los textos true/false, yes/no, y/n y on/off, y 1/0 como entero o
    texto. Otro valor es un ValueError: el portal queda apagado y se le dice al dueño.
    """
    value = config.get("enabled") if isinstance(config, Mapping) else None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        value = str(value)
    known = (
        _ENABLED_TEXTS.get(value.strip().lower()) if isinstance(value, str) else None
    )
    if known is None:
        raise ValueError("enabled")
    return known


def switched_on(sources: Mapping[str, Any], name: str) -> bool:
    """True si `sources` lo enciende."""
    try:
        return _enabled(sources.get(name)) is True
    except ValueError:
        return False


def switched_off(sources: Mapping[str, Any], name: str) -> bool:
    """True si `sources` lo apaga; sin la clave `enabled` no dice nada."""
    try:
        return _enabled(sources.get(name)) is False
    except ValueError:
        return True


def builtin_registry() -> PortalRegistry:
    return PortalRegistry(BUILTIN_PORTALS)


def _load_entry_point(registry: PortalRegistry, entry_point: EntryPoint) -> None:
    portal = entry_point.load()
    info = _plain_info(portal)
    if info.name != entry_point.name:
        shown = repr(info.name)[:60]
        raise PortalRegistryError(
            f"el entry point {entry_point.name} trae un portal llamado {shown}",
            f"entry point {entry_point.name} provides a portal named {shown}",
        )
    registry.register(portal)


def load_registry(sources: Mapping[str, Mapping[str, Any]]) -> PortalRegistry:
    """Portales incluidos más los instalados que `searches.yaml` habilita.

    Un portal que no carga queda en `failures` y no detiene a los demás. Si dos
    comparten nombre no gana ninguno: no se busca con ese nombre hasta quitar uno.
    """
    registry = builtin_registry()
    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        name = entry_point.name
        if not switched_on(sources, name):
            continue
        try:
            _check_name(name)
            if registry.info(name) is not None:
                raise PortalRegistryError(
                    f"hay más de un portal con el nombre {name}",
                    f"more than one portal is named {name}",
                )
            _load_entry_point(registry, entry_point)
        except PortalRegistryError as exc:
            registry.failures[name] = exc
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            # El texto de la excepción puede traer secretos: solo va su tipo.
            kind = type(exc).__name__
            registry.failures[name] = PortalRegistryError(
                f"no se pudo importar ({kind})", f"could not be imported ({kind})"
            )
        if name in registry.failures:
            logger.warning("portal %s no cargado: %s", name, registry.failures[name])
    return registry


def load_secrets(info: PortalInfo, config_dir: Path) -> dict[str, str]:
    """Variables que el portal declaró y que tienen valor en `<name>.env`."""
    if not info.secrets:
        return {}
    values = _read_env_file(config_dir / f"{info.name}.env")
    return {
        key: value for key in info.secrets if (value := values.get(key, "").strip())
    }


def check_llm_keys(settings: Settings, registry: PortalRegistry) -> None:
    """La clave de un proveedor de LLM no puede ser el secreto de un portal.

    La config ya lo revisó con los incluidos; aquí entran los instalados.
    """
    secrets = {name for portal in registry for name in portal.info.secrets}
    for step in settings.llm_plan().steps.values():
        for target in step.targets:
            if target.provider.api_key_env in secrets:
                raise own_secret_error(
                    f"proveedor {target.provider.name}",
                    target.provider.api_key_env,
                    f"provider {target.provider.name}",
                )


def installed_names() -> list[str]:
    """Portales instalados como entry points, sin importarlos."""
    return sorted({item.name for item in entry_points(group=ENTRY_POINT_GROUP)})


def check_search_portals(
    searches: Iterable[Mapping[str, Any]],
    registry: PortalRegistry,
    sources: Mapping[str, Any],
) -> None:
    """Falla si una búsqueda nombra un portal que no tiene búsquedas guardadas.

    Uno que no se pudo cargar no cuenta, porque ya se avisa y los demás siguen.
    Tampoco uno instalado que el dueño apagó: no se carga, pero no es un error.
    """
    known = registry.names_with(Capability.SAVED_SEARCHES)
    for index, item in enumerate(searches):
        name = search_portal(item)
        if switched_off(sources, name):
            continue
        if name not in known and name not in registry.failures:
            label = item.get("name") or f"#{index + 1}"
            raise ConfigError(
                f"búsqueda «{label}»: portal desconocido {name!r}; "
                f"usa uno de: {', '.join(known)}",
                f'search "{label}": unknown portal {name!r}; '
                f"use one of: {', '.join(known)}",
            )


@dataclass(frozen=True)
class SourceProblem:
    """Un bloque de `sources` que no sirve como está escrito."""

    name: str
    es: str
    en: str
    warning: bool = False
    """El portal funciona igual: solo se ignora algo."""


_KIND_TEXTS = {
    "bool": ("true o false", "true or false"),
    "number": ("un número", "a number"),
    "text": ("un texto", "a text"),
    "texts": ("una lista de textos", "a list of texts"),
    "map": ("un objeto", "an object"),
}


def _is_kind(value: Any, kind: str) -> bool:
    if isinstance(value, bool):
        return kind == "bool"
    if not isinstance(value, CONFIG_KINDS[kind]):
        return False
    return kind != "texts" or all(isinstance(item, str) for item in value)


def _config_keys(info: PortalInfo) -> dict[str, str]:
    keys = {**info.config_keys, **CORE_CONFIG_KEYS}
    if Capability.SUBMIT in info.capabilities:
        keys[info.submit.enabled_key] = "bool"
        keys[info.submit.per_day_key] = "number"
        keys[info.submit.per_month_key] = "number"
    return keys


def switch_problem(name: str, config: Any) -> SourceProblem | None:
    """El problema de un `enabled` que no se entiende: deja el portal apagado."""
    try:
        _enabled(config)
    except ValueError:
        key = f"sources.{name}.enabled"
        return SourceProblem(
            name,
            f"{key} debe ser true/false, yes/no, y/n, on/off o 1/0",
            f"{key} must be true/false, yes/no, y/n, on/off or 1/0",
        )
    return None


def source_problems(
    sources: Mapping[str, Any], registry: PortalRegistry
) -> list[SourceProblem]:
    """Lo que está mal escrito en `sources`, sin importar portales ni usar red.

    Los textos llevan nombres de claves, nunca sus valores.
    """
    problems: list[SourceProblem] = []
    names = ", ".join(item.info.name for item in registry)
    for name, config in sources.items():
        if config is None:
            continue
        if not isinstance(config, Mapping):
            problems.append(
                SourceProblem(
                    name,
                    f"sources.{name} debe ser un objeto con enabled: true",
                    f"sources.{name} must be an object with enabled: true",
                )
            )
            continue
        if (problem := switch_problem(name, config)) is not None:
            problems.append(problem)
            continue
        if not _enabled(config) or name in registry.failures:
            continue
        info = registry.info(name)
        if info is None:
            problems.append(
                SourceProblem(
                    name,
                    f"no hay un portal llamado {name}; los que hay: {names}",
                    f"there is no portal named {name}; available: {names}",
                )
            )
            continue
        keys = _config_keys(info)
        for key, value in config.items():
            if key == "enabled":
                continue
            kind = keys.get(key)
            if kind is None:
                if info.config_keys:
                    problems.append(
                        SourceProblem(
                            name,
                            f"portal {name}: no usa la clave {key}",
                            f"portal {name}: key {key} is not used",
                            warning=True,
                        )
                    )
            elif value is not None and not _is_kind(value, kind):
                es, en = _KIND_TEXTS[kind]
                problems.append(
                    SourceProblem(
                        name,
                        f"portal {name}: {key} debe ser {es}",
                        f"portal {name}: {key} must be {en}",
                    )
                )
    return problems


def config_problems(portal: type[Portal], config: Mapping[str, Any]) -> list[str]:
    try:
        return list(portal.validate_config(config))
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        kind = type(exc).__name__
        return [
            BilingualText(
                f"validate_config() falló ({kind})",
                f"validate_config() failed ({kind})",
            )
        ]


def missing_requirements(
    portal: type[Portal], config: Mapping[str, Any], config_dir: Path
) -> list[str]:
    """Qué le falta a un portal para usarse, sin red."""
    secrets = load_secrets(portal.info, config_dir)
    missing = [
        f"{key} ({portal.info.name}.env)"
        for key in portal.info.secrets
        if key not in secrets
    ]
    return missing + config_problems(portal, config)


def portal_context(
    info: PortalInfo,
    *,
    config: Mapping[str, Any],
    config_dir: Path,
    http: Http,
    clock: Callable[[], datetime],
    db: Database,
    session_dir: Path | None = None,
    paced: bool = False,
    interval_minutes: int | None = None,
    ticks_per_day: int = 1,
    client: Any = None,
    language: str = "es",
) -> PortalContext:
    return PortalContext(
        config=copy.deepcopy(config),
        secrets=load_secrets(info, config_dir),
        http=http,
        clock=clock,
        store=PortalStore(
            info.name,
            get=db.get_kv,
            set=db.set_kv,
            legacy=LEGACY_KEYS.get(info.name),
            prefix="" if info.name in UNPREFIXED_STORES else None,
        ),
        session_path=(
            session_dir / f"{info.name}-oauth.json" if session_dir is not None else None
        ),
        paced=paced,
        interval_minutes=interval_minutes,
        ticks_per_day=ticks_per_day,
        client=client,
        language=language,
    )
