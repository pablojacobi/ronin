"""Modelos de lenguaje: pasos, proveedores y plan."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..errors import ConfigError
from .files import _read_env_file

STEP_NAMES = ("score", "draft", "answer", "research")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_STEP_MODELS = {
    "score": "claude-sonnet-5-5",
    "research": "claude-sonnet-5-5",
    "draft": "claude-opus-5-5",
    "answer": "claude-opus-5-5",
}
DEFAULT_STEP_EFFORTS = {
    "score": "medium",
    "research": "medium",
    "draft": "high",
    "answer": "high",
}


@dataclass(slots=True, frozen=True)
class StepConfig:
    model: str
    effort: str


CORE_SECRETS = frozenset(
    {
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "DATA_KEY",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "SMTP_FROM",
    }
)
"""Variables propias de Ronin, además de las que declara cada portal."""


def is_own_secret(variable: str) -> bool:
    """True si es de Ronin o de un portal incluido: nunca va a un proveedor de LLM."""
    # El registro importa este módulo.
    from ..portals.registry import builtin_registry

    return variable in CORE_SECRETS or any(
        variable in portal.info.secrets for portal in builtin_registry()
    )


def own_secret_error(label: str, variable: str, label_en: str = "") -> ConfigError:
    return ConfigError(
        f"{label}.api_key_env no puede ser {variable}: es un secreto de Ronin y se "
        "enviaría a ese proveedor; usa una variable propia del proveedor",
        f"{label_en or label}.api_key_env cannot be {variable}: it is a Ronin "
        "secret and would be "
        "sent to that provider; use a variable of the provider's own",
    )


@dataclass(slots=True, frozen=True)
class FallbackProvider:
    name: str
    base_url: str
    model: str
    api_key_env: str
    sources: list[str]
    timeout_seconds: float | None = None


def _load_fallback(raw: object) -> list[FallbackProvider]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(
            "llm_fallback debe ser una lista de proveedores",
            "llm_fallback must be a list of providers",
        )
    providers: list[FallbackProvider] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(
                f"llm_fallback[{index}] debe ser un objeto YAML",
                f"llm_fallback[{index}] must be a YAML object",
            )
        values: dict[str, str] = {}
        for key in ("name", "base_url", "model", "api_key_env"):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(
                    f"llm_fallback[{index}].{key} debe ser un texto no vacío",
                    f"llm_fallback[{index}].{key} must be a non-empty text",
                )
            values[key] = value.strip()
        if is_own_secret(values["api_key_env"]):
            raise own_secret_error(f"llm_fallback[{index}]", values["api_key_env"])
        raw_sources = item.get("sources")
        if not isinstance(raw_sources, list) or not all(
            isinstance(source, str) and source.strip() for source in raw_sources
        ):
            raise ConfigError(
                f"llm_fallback[{index}].sources debe ser una lista de fuentes",
                f"llm_fallback[{index}].sources must be a list of sources",
            )
        timeout = item.get("timeout_seconds")
        if timeout is not None:
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or timeout <= 0
            ):
                raise ConfigError(
                    f"llm_fallback[{index}].timeout_seconds debe ser un número "
                    "positivo",
                    f"llm_fallback[{index}].timeout_seconds must be a positive number",
                )
            timeout = float(timeout)
        providers.append(
            FallbackProvider(
                name=values["name"],
                base_url=values["base_url"].rstrip("/"),
                model=values["model"],
                api_key_env=values["api_key_env"],
                sources=[source.strip() for source in raw_sources],
                timeout_seconds=timeout,
            )
        )
    return providers


def _default_steps() -> dict[str, StepConfig]:
    return {
        name: StepConfig(
            model=DEFAULT_STEP_MODELS[name],
            effort=DEFAULT_STEP_EFFORTS[name],
        )
        for name in STEP_NAMES
    }


def _load_steps(raw_steps: object, legacy_model: object) -> dict[str, StepConfig]:
    if raw_steps is None:
        raw_steps = {}
    if not isinstance(raw_steps, dict):
        raise ConfigError(
            "steps debe ser un objeto YAML", "steps must be a YAML object"
        )
    unknown = [str(key) for key in raw_steps if key not in STEP_NAMES]
    if unknown:
        raise ConfigError(
            f"pasos desconocidos en steps: {', '.join(unknown)}; "
            f"usa {', '.join(STEP_NAMES)}",
            f"unknown steps in steps: {', '.join(unknown)}; use "
            f"{', '.join(STEP_NAMES)}",
        )
    legacy = str(legacy_model).strip() if legacy_model else ""
    steps: dict[str, StepConfig] = {}
    for name in STEP_NAMES:
        value = raw_steps.get(name)
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(
                f"steps.{name} debe ser un objeto YAML",
                f"steps.{name} must be a YAML object",
            )
        raw_model = value.get("model")
        if raw_model is not None and (
            not isinstance(raw_model, str) or not raw_model.strip()
        ):
            raise ConfigError(
                f"steps.{name}.model debe ser un texto no vacío",
                f"steps.{name}.model must be a non-empty text",
            )
        raw_effort = value.get("effort")
        if raw_effort is not None and raw_effort not in EFFORT_LEVELS:
            raise ConfigError(
                f"steps.{name}.effort inválido: {raw_effort!r}; "
                f"usa {', '.join(EFFORT_LEVELS)}",
                f"steps.{name}.effort is not valid: {raw_effort!r}; use "
                f"{', '.join(EFFORT_LEVELS)}",
            )
        model = (
            str(raw_model).strip()
            if raw_model
            else (legacy or DEFAULT_STEP_MODELS[name])
        )
        effort = raw_effort or DEFAULT_STEP_EFFORTS[name]
        steps[name] = StepConfig(model=model, effort=effort)
    return steps


LLM_PROVIDER_TYPES = ("claude_cli", "openai")
LLM_PROVIDER_KEYS = {
    "claude_cli": ("type", "binary", "timeout_seconds", "sources"),
    "openai": (
        "type",
        "base_url",
        "api_key_env",
        "temperature",
        "timeout_seconds",
        "sources",
    ),
}
LLM_KEYS = ("provider", "model", "providers", "steps", "fallback")
# Claves de ronin.yaml que la sección llm reemplaza.
LLM_REPLACED_KEYS = ("model", "fallback_model", "steps", "llm_fallback")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


@dataclass(slots=True, frozen=True)
class LlmProvider:
    name: str
    type: str
    binary: str = ""
    base_url: str = ""
    api_key_env: str = ""
    timeout_seconds: float | None = None
    sources: tuple[str, ...] = ()
    # Con None no se envía y el endpoint usa la suya.
    temperature: float | None = None

    @property
    def web_tools(self) -> bool:
        return self.type == "claude_cli"


@dataclass(slots=True, frozen=True)
class LlmTarget:
    provider: LlmProvider
    model: str


@dataclass(slots=True, frozen=True)
class LlmStep:
    # El primero es el del paso; el resto son los respaldos, en orden.
    targets: tuple[LlmTarget, ...]
    effort: str
    # El principal, en vez del primero, para una fuente que este no tiene declarada.
    uncovered: LlmTarget | None = None


@dataclass(slots=True, frozen=True)
class LlmPlan:
    # El proveedor principal recibe cualquier fuente; los demás, solo sus sources.
    main: LlmProvider
    steps: dict[str, LlmStep]
    # Para una llamada sin paso.
    default: LlmStep

    def step(self, name: str | None) -> LlmStep:
        return self.default if name is None else self.steps[name]


def llm_api_key(config_dir: Path, variable: str) -> str:
    """La variable de entorno gana; si no está, se lee de llm.env."""
    value = os.environ.get(variable, "").strip()
    if value:
        return value
    return _read_env_file(config_dir / "llm.env").get(variable, "").strip()


def _llm_mapping(value: object, label: str, keys: tuple[str, ...] = ()) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(
            f"{label} debe ser un objeto YAML", f"{label} must be a YAML object"
        )
    unknown = [str(key) for key in value if keys and key not in keys]
    if unknown:
        raise ConfigError(
            f"claves desconocidas en {label}: {', '.join(unknown)}; "
            f"usa {', '.join(keys)}",
            f"unknown keys in {label}: {', '.join(unknown)}; use {', '.join(keys)}",
        )
    return value


def _llm_text(item: dict, key: str, label: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"{label}.{key} debe ser un texto no vacío",
            f"{label}.{key} must be a non-empty text",
        )
    return value.strip()


def _llm_optional_text(item: dict, key: str, label: str) -> str:
    return _llm_text(item, key, label) if item.get(key) is not None else ""


def _is_local_host(host: str) -> bool:
    if "." not in host and ":" not in host:
        return True
    if host == "host.docker.internal" or host.endswith((".localhost", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def _llm_base_url(item: dict, label: str) -> tuple[str, str]:
    url = _llm_text(item, "base_url", label).rstrip("/")
    # El valor no se repite en el mensaje: puede traer una clave.
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        has_credentials = "@" in parts.netloc
    except ValueError:
        parts, host, has_credentials = None, "", False
    if parts is None or parts.scheme not in {"http", "https"} or not host:
        raise ConfigError(
            f"{label}.base_url debe ser una URL http:// o https://",
            f"{label}.base_url must be an http:// or https:// URL",
        )
    if has_credentials:
        raise ConfigError(
            f"{label}.base_url no debe llevar credenciales; usa api_key_env",
            f"{label}.base_url must not carry credentials; use api_key_env",
        )
    # Se mira el texto: un "?" o "#" sin nada detrás también rompe la ruta.
    if "?" in url or "#" in url:
        raise ConfigError(
            f"{label}.base_url no admite query (?) ni fragmento (#)",
            f"{label}.base_url does not accept a query (?) or a fragment (#)",
        )
    return url, host


def _load_llm_provider(name: str, raw: object, *, binary: str) -> LlmProvider:
    label = f"llm.providers.{name}"
    item = _llm_mapping(raw, label)
    kind = item.get("type")
    if kind not in LLM_PROVIDER_TYPES:
        raise ConfigError(
            f"{label}.type debe ser {' o '.join(LLM_PROVIDER_TYPES)}",
            f"{label}.type must be {' or '.join(LLM_PROVIDER_TYPES)}",
        )
    if "api_key" in item:
        raise ConfigError(
            f"{label}.api_key no se admite: la clave no va en el YAML; "
            "usa api_key_env y guárdala en llm.env",
            f"{label}.api_key is not accepted: the key does not go in the YAML; use "
            "api_key_env and keep it in llm.env",
        )
    _llm_mapping(item, label, LLM_PROVIDER_KEYS[kind])

    timeout = item.get("timeout_seconds")
    if timeout is not None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            raise ConfigError(
                f"{label}.timeout_seconds debe ser un número positivo",
                f"{label}.timeout_seconds must be a positive number",
            )
        timeout = float(timeout)

    sources = item.get("sources")
    if sources is None:
        sources = []
    elif not isinstance(sources, list) or not all(
        isinstance(source, str) and source.strip() for source in sources
    ):
        raise ConfigError(
            f"{label}.sources debe ser una lista de fuentes",
            f"{label}.sources must be a list of sources",
        )

    values: dict = {
        "name": name,
        "type": kind,
        "timeout_seconds": timeout,
        "sources": tuple(source.strip() for source in sources),
    }
    if kind == "claude_cli":
        own = _llm_optional_text(item, "binary", label)
        values["binary"] = os.environ.get("RONIN_CLAUDE_BINARY") or own or binary
        return LlmProvider(**values)

    values["base_url"], host = _llm_base_url(item, label)
    key_env = _llm_optional_text(item, "api_key_env", label)
    if key_env and not _ENV_NAME_RE.match(key_env):
        raise ConfigError(
            f"{label}.api_key_env debe ser el nombre de una variable en mayúsculas "
            "(por ejemplo OPENAI_API_KEY), no la clave",
            f"{label}.api_key_env must be the name of an uppercase variable (for "
            "example "
            "OPENAI_API_KEY), not the key",
        )
    if is_own_secret(key_env):
        raise own_secret_error(label, key_env)
    if not key_env and not _is_local_host(host):
        raise ConfigError(
            f"{label}.api_key_env es obligatorio salvo en un endpoint local",
            f"{label}.api_key_env is required except for a local endpoint",
        )
    plain = urlsplit(values["base_url"]).scheme == "http"
    if key_env and plain and not _is_local_host(host):
        raise ConfigError(
            f"{label}.base_url debe usar https:// fuera de un endpoint local: "
            "por http:// la clave viaja sin cifrar",
            f"{label}.base_url must use https:// except for a local endpoint: over "
            "http:// the key travels unencrypted",
        )
    temperature = item.get("temperature")
    if temperature is not None:
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not 0 <= temperature <= 2
        ):
            raise ConfigError(
                f"{label}.temperature debe ser un número entre 0 y 2",
                f"{label}.temperature must be a number between 0 and 2",
            )
        values["temperature"] = float(temperature)
    values["api_key_env"] = key_env
    return LlmProvider(**values)


def _llm_reference(
    item: dict, label: str, providers: dict[str, LlmProvider]
) -> LlmProvider:
    name = _llm_text(item, "provider", label)
    if name not in providers:
        raise ConfigError(
            f"{label}.provider: {name!r} no está en llm.providers "
            f"({', '.join(providers)})",
            f"{label}.provider: {name!r} is not in llm.providers "
            f"({', '.join(providers)})",
        )
    return providers[name]


def _require_sources(provider: LlmProvider, main: LlmProvider) -> None:
    if provider != main and not provider.sources:
        raise ConfigError(
            f"llm.providers.{provider.name}.sources debe ser una lista de fuentes: "
            f"{provider.name} no es el proveedor principal ({main.name}) y solo "
            "recibe texto de las fuentes que listes",
            f"llm.providers.{provider.name}.sources must be a list of sources: "
            f"{provider.name} is not the main provider ({main.name}) and only receives "
            "text from the sources you list",
        )


def _load_llm(raw: object, *, binary: str) -> LlmPlan:
    section = _llm_mapping(raw, "llm", LLM_KEYS)
    raw_providers = section.get("providers")
    if not isinstance(raw_providers, dict) or not raw_providers:
        raise ConfigError(
            "llm.providers debe declarar al menos un proveedor",
            "llm.providers must declare at least one provider",
        )
    providers = {
        str(name): _load_llm_provider(str(name), value, binary=binary)
        for name, value in raw_providers.items()
    }
    main = _llm_reference(section, "llm", providers)
    main_model = _llm_optional_text(section, "model", "llm")

    raw_fallback = section.get("fallback")
    if raw_fallback is None:
        raw_fallback = []
    if not isinstance(raw_fallback, list):
        raise ConfigError(
            "llm.fallback debe ser una lista de {provider, model}",
            "llm.fallback must be a list of {provider, model}",
        )
    fallback: list[LlmTarget] = []
    for index, value in enumerate(raw_fallback):
        label = f"llm.fallback[{index}]"
        item = _llm_mapping(value, label, ("provider", "model"))
        provider = _llm_reference(item, label, providers)
        _require_sources(provider, main)
        fallback.append(LlmTarget(provider, _llm_text(item, "model", label)))

    raw_steps = section.get("steps")
    raw_steps = _llm_mapping(
        {} if raw_steps is None else raw_steps, "llm.steps", STEP_NAMES
    )
    steps: dict[str, LlmStep] = {}
    for name in STEP_NAMES:
        label = f"llm.steps.{name}"
        value = raw_steps.get(name)
        item = _llm_mapping(
            {} if value is None else value, label, ("provider", "model", "effort")
        )
        provider = main
        if item.get("provider") is not None:
            provider = _llm_reference(item, label, providers)
        # La consulta de investigación no es texto de un portal y no tiene respaldo.
        research = name == "research"
        if not research:
            _require_sources(provider, main)
        effort = item.get("effort")
        if effort is None:
            effort = DEFAULT_STEP_EFFORTS[name]
        elif effort not in EFFORT_LEVELS:
            raise ConfigError(
                f"{label}.effort inválido: {effort!r}; usa {', '.join(EFFORT_LEVELS)}",
                f"{label}.effort is not valid: {effort!r}; use "
                f"{', '.join(EFFORT_LEVELS)}",
            )
        model = _llm_optional_text(item, "model", label)
        if not model and provider == main:
            model = main_model
        if not model and provider.type == "claude_cli":
            model = DEFAULT_STEP_MODELS[name]
        if not model and not (research and not provider.web_tools):
            raise ConfigError(
                f"{label}.model es obligatorio con el proveedor {provider.name} "
                "(o declara llm.model si es el principal)",
                f"{label}.model is required with provider {provider.name} (or set "
                "llm.model if it is the main one)",
            )
        uncovered = None
        if provider != main and not research:
            other = main_model
            if not other and main.type == "claude_cli":
                other = DEFAULT_STEP_MODELS[name]
            if not other:
                raise ConfigError(
                    f"llm.model es obligatorio: {label} usa el proveedor "
                    f"{provider.name} y las fuentes fuera de sus sources van al "
                    f"principal ({main.name})",
                    f"llm.model is required: {label} uses provider "
                    f"{provider.name}, and "
                    f"sources not in its list go to the main one ({main.name})",
                )
            uncovered = LlmTarget(main, other)
        chain = (LlmTarget(provider, model),)
        steps[name] = LlmStep(
            chain if research else (*chain, *fallback), effort, uncovered
        )

    default_model = main_model or (
        DEFAULT_STEP_MODELS["answer"]
        if main.type == "claude_cli"
        else steps["answer"].targets[0].model
    )
    default = LlmStep(
        (LlmTarget(main, default_model), *fallback), DEFAULT_STEP_EFFORTS["answer"]
    )
    return LlmPlan(main=main, steps=steps, default=default)
