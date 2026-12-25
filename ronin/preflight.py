"""Preflight de `ronin check`: sin red, sin Upwork, Telegram ni modelo."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_DATA_DIR,
    STEP_NAMES,
    ConfigError,
    LlmProvider,
    LlmTarget,
    Rubric,
    Settings,
    llm_api_key,
    load_portfolio,
    load_profile,
    load_raw_sources,
    load_search_defaults,
    load_searches,
    load_sources,
    saved_language,
    searches_of,
)
from .crypto import Crypto
from .db import check_db_link
from .errors import BilingualText, english
from .i18n import both, command
from .logging_setup import configure_logging
from .portals.base import Capability, Portal
from .portals.registry import (
    PortalRegistry,
    builtin_registry,
    check_llm_keys,
    check_search_portals,
    config_problems,
    load_registry,
    load_secrets,
    source_problems,
    switched_on,
)
from .pricing import amount_text
from .private_files import private_dir
from .prompting import check_prompts
from .reading import ReadError, is_there, looped_link, require_open
from .redact import readable_secrets, redact
from .rules.filters import FIXED_BUDGET_MIN
from .zone import is_zone

CONFIG_FILES = (
    "telegram.env",
    "claude.env",
    "data.key",
    "ronin.yaml",
    "profile.md",
    "rubric.yaml",
    "searches.yaml",
)
# El ejemplo de antes, en español: hay copias suyas. Basta la palabra.
_OLD_PLACEHOLDERS = ("NOMBRE", "CIUDAD", "NIVEL", "HECHO 1", "HECHO 2")
# El ejemplo actual. Una palabra corriente (NAME, ROLE, N) puede estar en un perfil
# real: solo cuenta en el lugar que ocupa en su línea del ejemplo.
_PLACEHOLDERS = {
    **{name: rf"\b{name}\b" for name in _OLD_PLACEHOLDERS},
    "NAME": r"^- Name:[ \t]*NAME[ \t]*$",
    "CITY": r"^- Location(?: and time zone)?:[ \t]*CITY[ \t]*(?:[,(]|$)",
    "COUNTRY": r"^- Location(?: and time zone)?:.*\bCOUNTRY\b",
    "IANA ZONE": r"\(IANA ZONE\)",
    "LANGUAGE": r"^- Languages:.*\bLANGUAGE\b",
    "LEVEL": r"^- Languages:.*\bLEVEL\b",
    "ROLE": r"^- Role:[ \t]*ROLE[ \t]*$",
    "N": r"^- Years of experience:[ \t]*N[ \t]*$",
    "SERVICES YOU OFFER": r"\bSERVICES YOU OFFER\b",
    "TOOLS you master": r"\bTOOLS you master\b",
    "MODE": r"^- Way of working:[ \t]*MODE[ \t]*(?:\(|$)",
    "DELIVERABLE 1": r"\bDELIVERABLE 1\b",
    "DELIVERABLE 2": r"\bDELIVERABLE 2\b",
    "FACT 1": r"\bFACT 1\b",
    "FACT 2": r"\bFACT 2\b",
    "N USD/h": r"\bN USD/h\b",
}
BINARY_TIMEOUT_SECONDS = 10


def profile_placeholders(text: str) -> list[str]:
    """Los marcadores del ejemplo que quedan, completos: NIVELES no es NIVEL."""
    return [
        name
        for name, pattern in _PLACEHOLDERS.items()
        if re.search(pattern, text, re.MULTILINE)
    ]


class Message(BilingualText):
    """Texto en los dos idiomas que dice además qué hacer."""

    fix_es: str
    fix_en: str

    def __new__(
        cls, es: str, en: str = "", fix_es: str = "", fix_en: str = ""
    ) -> Message:
        self = super().__new__(cls, es, en)
        self.fix_es = fix_es
        self.fix_en = fix_en or fix_es
        return self


GENERIC_FIX = (
    f"corrige lo que dice el mensaje y vuelve a correr `{command('check')}`",
    f"fix what the message says and run `{command('check')}` again",
)
SETUP_FIX = (f"corre `{command('setup')}`", f"run `{command('setup')}`")


# Sin ronin.yaml no se sabe el idioma del dueño: este texto va siempre en los dos.
NOT_SET_UP = both(
    f"Ronin todavía no está configurado: corre `{command('setup')}`",
    f"Ronin is not set up yet: run `{command('setup')}`",
)
_SETUP_YAML = ("ronin.yaml", "profile.md", "rubric.yaml", "searches.yaml")


def is_set_up(config_dir: Path, data_dir: Path) -> bool:
    """False antes del primer `ronin setup`.

    A una instalación con datos, con alguno de esos archivos o con un enlace roto le
    falta algo puntual, y los controles dicen qué.
    """
    paths = [*(config_dir / name for name in _SETUP_YAML), data_dir / "ronin.sqlite3"]
    return any(is_there(path, os.lstat) for path in paths) or any(
        is_broken_link(config_dir / name) for name in CONFIG_FILES
    )


@dataclass(slots=True, frozen=True)
class Check:
    name: str
    status: str
    """ok, warning, error o skipped."""
    text: str

    def message(self, language: str) -> str:
        if language == "en" and isinstance(self.text, Message):
            return self.text.en
        return str(self.text)

    def fix(self, language: str) -> str:
        fix = ""
        if isinstance(self.text, Message):
            fix = self.text.fix_en if language == "en" else self.text.fix_es
        if not fix and self.status in ("error", "warning"):
            fix = GENERIC_FIX[language == "en"]
        return fix


def resolve_paths() -> tuple[Path, Path]:
    config_dir = Path(
        os.environ.get("RONIN_CONFIG_DIR") or DEFAULT_CONFIG_DIR
    ).expanduser()
    data_dir = Path(os.environ.get("RONIN_DATA_DIR") or DEFAULT_DATA_DIR).expanduser()
    return config_dir, data_dir


def _is_readable(path: Path) -> bool:
    try:
        with path.open("rb"):
            return True
    except OSError:
        return False


def _unreadable(path: Path, mode: str = "600") -> Message:
    problem = ReadError(path)
    if (link := looped_link(path)) is not None:
        fix = (
            f"borra {link} o haz que apunte al archivo real",
            f"delete {link} or make it point to the real file",
        )
    else:
        fix = (
            f"deja {path} con modo {mode} y como dueño al usuario que corre Ronin",
            f"set {path} to mode {mode}, owned by the user that runs Ronin",
        )
    return Message(str(problem), problem.en, *fix)


def is_broken_link(path: Path) -> bool:
    return is_there(path, os.lstat) and not is_there(path)


def broken_link(path: Path) -> Message:
    return Message(
        f"{path} es un enlace a un archivo que no existe: {path.readlink()}",
        f"{path} is a link to a file that does not exist: {path.readlink()}",
        "crea ese archivo o borra el enlace",
        "create that file or delete the link",
    )


def _missing_file_fix(name: str) -> tuple[str, str]:
    """Los archivos con secretos también se pueden escribir a mano."""
    variables = {
        "telegram.env": "TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID",
        "claude.env": "CLAUDE_CODE_OAUTH_TOKEN",
    }.get(name)
    if variables is None:
        return SETUP_FIX
    return (
        f"{SETUP_FIX[0]}, o crea el archivo con modo 600 y estas variables: "
        f"{variables}",
        f"{SETUP_FIX[1]}, or create the file with mode 600 and these variables: "
        f"{variables}",
    )


def _is_closed(folder: Path) -> bool:
    try:
        require_open(folder)
    except ReadError:
        return True
    return False


_ALL_BUT_CLAUDE = tuple(name for name in CONFIG_FILES if name != "claude.env")


def _check_config_files(config_dir: Path, skip: tuple[str, ...] = ()) -> list[str]:
    if _is_closed(config_dir):
        return [_unreadable(config_dir, "700")]
    problems: list[str] = []
    for name in CONFIG_FILES:
        if name in skip:
            continue
        path = config_dir / name
        if is_broken_link(path):
            problems.append(broken_link(path))
        elif not is_there(path):
            if name == "data.key":
                problems.append(
                    Message(
                        f"falta {path}; corre `{command('init-key')}` una vez",
                        f"{path} is missing; run `{command('init-key')}` once",
                        f"corre `{command('setup')}`, o `{command('init-key')}` "
                        "si solo falta esa",
                        f"run `{command('setup')}`, or `{command('init-key')}` "
                        "if only the key is missing",
                    )
                )
            else:
                problems.append(
                    Message(
                        f"falta el archivo de configuración {path}",
                        f"configuration file {path} is missing",
                        *_missing_file_fix(name),
                    )
                )
        elif not _is_readable(path):
            problems.append(_unreadable(path))
        elif name == "data.key" and not _is_key(path):
            problems.append(
                Message(
                    f"{path} no tiene una clave válida",
                    f"{path} does not hold a valid key",
                    "restaura la copia de esa clave; si todavía no hay datos cifrados, "
                    f"borra el archivo y corre `{command('setup')}`",
                    "restore your copy of that key; if there is no encrypted data yet, "
                    f"delete the file and run `{command('setup')}`",
                )
            )
    return problems


def _is_key(path: Path) -> bool:
    try:
        Crypto(path)
    except ValueError:
        return False
    return True


def _check_data_dir(data_dir: Path) -> list[str]:
    if _is_closed(data_dir):
        return [_unreadable(data_dir, "700")]
    try:
        private_dir(data_dir)
        fd, name = tempfile.mkstemp(dir=data_dir, prefix=".ronin-check-")
        os.close(fd)
        os.unlink(name)
    except OSError as exc:
        return [
            Message(
                f"el directorio de datos {data_dir} no es escribible: {exc}",
                f"data directory {data_dir} is not writable: {exc}",
                "da permiso de escritura al usuario que corre Ronin o cambia "
                "RONIN_DATA_DIR",
                "give write access to the user that runs Ronin or change "
                "RONIN_DATA_DIR",
            )
        ]
    try:
        check_db_link(Settings(data_dir, data_dir).db_path)
    except ConfigError as exc:
        return [Message(str(exc), exc.en, *GENERIC_FIX)]
    return []


def _small_fixed_warning(rubric: Rubric) -> Message | None:
    """El tramo de presupuesto pequeño no sirve si el filtro ya descarta todo eso."""
    smallest = float(rubric.filters.get("fixed_budget_min", FIXED_BUDGET_MIN))
    small = float(rubric.pricing["small_fixed_budget_max"])
    if small >= smallest:
        return None
    small_text, smallest_text = amount_text(small), amount_text(smallest)
    return Message(
        f"pricing.small_fixed_budget_max ({small_text}) es menor que "
        f"filters.fixed_budget_min ({smallest_text}): ningún presupuesto fijo cuenta "
        "como pequeño, porque el filtro los descarta antes",
        f"pricing.small_fixed_budget_max ({small_text}) is less than "
        f"filters.fixed_budget_min ({smallest_text}): no fixed budget counts as "
        "small, because the filter discards them first",
        f"en rubric.yaml, sube small_fixed_budget_max a {smallest_text} o más, o baja "
        "fixed_budget_min",
        f"in rubric.yaml, raise small_fixed_budget_max to {smallest_text} or more, or "
        "lower fixed_budget_min",
    )


def _check_smtp(config_dir: Path) -> list[str]:
    path = config_dir / "smtp.env"
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        return [_unreadable(path)]
    if mode != 0o600:
        return [
            Message(
                f"{path} debe tener modo 600 (tiene {mode:o})",
                f"{path} must have mode 600 (it has {mode:o})",
                f"corre `chmod 600 {path}`",
                f"run `chmod 600 {path}`",
            )
        ]
    return []


def _check_profile(profile_path: Path) -> list[str]:
    if not _is_readable(profile_path):
        return []
    try:
        text = load_profile(profile_path, required=True)
    except ConfigError as exc:
        return [
            Message(
                str(exc),
                f"{profile_path} is empty or is not in UTF-8",
                "escribe ahí, en UTF-8, hechos reales y verificables: las cartas solo "
                "usan eso",
                "write real, verifiable facts there, in UTF-8: proposals use nothing "
                "else",
            )
        ]
    found = profile_placeholders(text)
    if found:
        markers = ", ".join(found)
        return [
            Message(
                f"{profile_path} todavía tiene marcadores de ejemplo: {markers}",
                f"{profile_path} still has example placeholders: {markers}",
                "reemplaza esos marcadores por tus datos",
                "replace those placeholders with your own data",
            )
        ]
    return []


BINARY_FIX = (
    "instala el CLI o corrige la ruta: CLAUDE_BINARY en Docker, `binary` del proveedor "
    "en ronin.yaml en el host; o elige otro proveedor en `llm`",
    "install the CLI or fix its path: CLAUDE_BINARY in Docker, the provider's `binary` "
    "in ronin.yaml on the host; or choose another provider in `llm`",
)


def unmounted_binary(binary: str) -> Message | None:
    """El caso de Docker sin CLAUDE_BINARY: compose monta /dev/null en su lugar."""
    path = Path(binary)
    if not path.is_absolute() or not path.exists() or path.is_file():
        return None
    return Message(
        f"el proveedor claude_cli está configurado, pero {binary} no es un programa: "
        "falta CLAUDE_BINARY",
        f"the claude_cli provider is configured, but {binary} is not a program: "
        "CLAUDE_BINARY is missing",
        "define CLAUDE_BINARY en .env con la ruta absoluta del CLI y recrea el "
        "contenedor, o elige otro proveedor en `llm` de ronin.yaml",
        "set CLAUDE_BINARY in .env to the CLI's absolute path and recreate the "
        "container, or choose another provider in `llm` in ronin.yaml",
    )


def _check_binary(binary: str) -> list[str]:
    if not binary:
        return [
            Message(
                "no hay binario del LLM configurado (revisa CLAUDE_BINARY)",
                "no LLM binary is configured",
                *BINARY_FIX,
            )
        ]
    if (unmounted := unmounted_binary(binary)) is not None:
        return [unmounted]
    try:
        result = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=BINARY_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        es = f"no se encontró el binario del LLM {binary}"
        en = f"LLM binary {binary} was not found"
    except subprocess.TimeoutExpired:
        es = (
            f"el binario del LLM {binary} no respondió a --version "
            f"en {BINARY_TIMEOUT_SECONDS} s"
        )
        en = (
            f"LLM binary {binary} did not answer --version "
            f"in {BINARY_TIMEOUT_SECONDS} s"
        )
    except OSError as exc:
        es = f"no se pudo ejecutar el binario del LLM {binary}: {exc}"
        en = f"LLM binary {binary} could not be run: {exc}"
    else:
        if result.returncode == 0:
            return []
        es = (
            f"el binario del LLM {binary} falló --version "
            f"con código {result.returncode}"
        )
        en = f"LLM binary {binary} failed --version with code {result.returncode}"
    return [Message(es, en, *BINARY_FIX)]


def providers_in_use(settings: Settings) -> dict[LlmProvider, bool]:
    """Proveedores que algún paso puede llamar; True si es el primero de un paso."""
    plan = settings.llm_plan()
    used: dict[LlmProvider, bool] = {}
    for name in STEP_NAMES:
        step = plan.steps[name]
        targets = step.targets
        # El principal atiende las fuentes que el paso no cubre: no es un respaldo.
        if step.uncovered:
            used[step.uncovered.provider] = True
        if name == "research":
            if not targets[0].provider.web_tools:
                continue
            targets = targets[:1]
        for index, target in enumerate(targets):
            used[target.provider] = used.get(target.provider, False) or index == 0
    return used


def unmounted_cli(settings: Settings) -> Message | None:
    """El CLI que falta y sin el cual algún paso no puede ni empezar."""
    for provider, primary in providers_in_use(settings).items():
        if primary and provider.type == "claude_cli":
            problem = unmounted_binary(provider.binary)
            if problem is not None:
                return problem
    return None


def _check_api_key(config_dir: Path, provider: LlmProvider) -> list[str]:
    variable = provider.api_key_env
    if not variable:
        return []
    try:
        found = llm_api_key(config_dir, variable)
    except ConfigError:
        return [_unreadable(config_dir / "llm.env")]
    if found:
        return []
    return [
        Message(
            f"falta la clave del proveedor {provider.name}: define {variable} en el "
            f"entorno o en {config_dir / 'llm.env'} (modo 600)",
            f"the key of provider {provider.name} is missing",
            f"{SETUP_FIX[0]}, o escribe {variable}=<clave> en "
            f"{config_dir / 'llm.env'} con modo 600",
            f"{SETUP_FIX[1]}, or write {variable}=<key> in "
            f"{config_dir / 'llm.env'} with mode 600",
        )
    ]


def _check_providers(
    settings: Settings, used: dict[LlmProvider, bool]
) -> tuple[list[str], list[str]]:
    """Problemas de los proveedores de cada paso y avisos de los de respaldo."""
    checked: dict[str, list[str]] = {}
    problems: list[str] = []
    warnings: list[str] = []
    for provider, primary in sorted(used.items(), key=lambda item: not item[1]):
        if provider.type == "claude_cli":
            if provider.binary in checked:
                continue
            found = checked[provider.binary] = _check_binary(provider.binary)
        else:
            found = _check_api_key(settings.config_dir, provider)
        (problems if primary else warnings).extend(found)
    return problems, warnings


def _step_check(settings: Settings, name: str) -> Check:
    step = settings.llm_plan().steps[name]
    target = step.targets[0]
    provider = target.provider
    if name == "research" and not provider.web_tools:
        text = Message(
            f"{name}: no disponible (el proveedor {provider.name} no tiene "
            "herramientas web)",
            f"{name}: not available (provider {provider.name} has no web tools)",
        )
        return Check(f"llm.{name}", "skipped", text)
    es, en = _target_text(target, step.effort)
    if step.uncovered:
        sources = ", ".join(provider.sources)
        rest_es, rest_en = _target_text(step.uncovered, step.effort)
        es += f"; fuentes fuera de {sources}: {rest_es}"
        en += f"; sources other than {sources}: {rest_en}"
    return Check(f"llm.{name}", "ok", Message(f"{name}: {es}", f"{name}: {en}"))


def _target_text(target: LlmTarget, effort: str) -> tuple[str, str]:
    """El modelo con su proveedor, en español y en inglés."""
    provider = target.provider
    es, en = [], []
    if provider.name != "claude" or provider.type != "claude_cli":
        es.append(f"proveedor {provider.name}")
        en.append(f"provider {provider.name}")
    if provider.type == "claude_cli":
        es.append(f"effort {effort}")
        en.append(f"effort {effort}")
    return f"{target.model} ({', '.join(es)})", f"{target.model} ({', '.join(en)})"


def _submit_secrets(
    config_dir: Path, portal: type[Portal], config: dict
) -> list[Message]:
    """Lo que falta en `<portal>.env` cuando el envío por ese portal está prendido."""
    info = portal.info
    key = info.submit.enabled_key
    if Capability.SUBMIT not in info.capabilities or config.get(key) is not True:
        return []
    saved = load_secrets(info, config_dir)
    missing = ", ".join(name for name in info.secrets if name not in saved)
    if not missing:
        return []
    env_file = config_dir / f"{info.name}.env"
    return [
        Message(
            f"portal {info.name}: {key} está en true, pero falta {missing} en "
            f"{env_file}; no puede enviar",
            f"portal {info.name}: {key} is true, but {missing} is missing in "
            f"{env_file}; it cannot send",
            f"escribe {missing} en {env_file} como NOMBRE=valor, con modo 600, o pon "
            f"sources.{info.name}.{key} en false en searches.yaml",
            f"write {missing} in {env_file} as NAME=value, with mode 600, or set "
            f"sources.{info.name}.{key} to false in searches.yaml",
        )
    ]


def _unchecked_sends(
    portal: type[Portal], config: dict, settings: Settings | None
) -> list[Message]:
    """El portal envía solo sin las comprobaciones que Upwork hace siempre."""
    info = portal.info
    if (
        settings is None
        or not (settings.is_live and settings.auto_send)
        or settings.auto_send_checks
        or Capability.SUBMIT not in info.capabilities
        or config.get(info.submit.enabled_key) is not True
        or (info.client_signals and info.posting_rules)
    ):
        return []
    return [
        Message(
            f"portal {info.name}: envía solo sin comprobar al cliente, cuántas "
            "propuestas hay ni la experiencia central",
            f"portal {info.name}: it sends by itself without checking the client, "
            "how many proposals there are or the main experience",
            "pon proposal.auto_send_checks: true en ronin.yaml para comprobarlo antes",
            "set proposal.auto_send_checks: true in ronin.yaml to check that first",
        )
    ]


def _check_portals(
    config_dir: Path,
    registry: PortalRegistry,
    searches: list[dict],
    settings: Settings | None = None,
) -> tuple[list[Message], list[Message]]:
    """Los errores y las advertencias de los portales."""
    path = config_dir / "searches.yaml"
    sources = load_sources(path)
    problems = [
        Message(
            f"portal {name} no cargado: {failure}",
            f"portal {name} not loaded: {failure.en}",
            f"corrige o reinstala el paquete del portal, o pon sources.{name}.enabled "
            "en false en searches.yaml",
            f"fix or reinstall the portal's package, or set sources.{name}.enabled "
            "to false in searches.yaml",
        )
        for name, failure in registry.failures.items()
    ]
    warnings: list[Message] = []
    for item in source_problems(load_raw_sources(path), registry):
        (warnings if item.warning else problems).append(
            Message(
                item.es,
                item.en,
                f"corrige sources.{item.name} en searches.yaml",
                f"fix sources.{item.name} in searches.yaml",
            )
        )
    for portal in registry:
        name = portal.info.name
        config = dict(sources.get(name, {}))
        saved = Capability.SAVED_SEARCHES in portal.info.capabilities
        if saved:
            config["searches"] = searches_of(searches, name)
            config["defaults"] = load_search_defaults(path)
            if switched_on(sources, name) and not config["searches"]:
                warnings.append(
                    Message(
                        f"portal {name}: no busca nada, porque no tiene búsquedas",
                        f"portal {name}: it searches nothing, as it has no searches",
                        f"agrega una en searches, con portal: {name}, en searches.yaml",
                        f"add one under searches, with portal: {name}, in "
                        "searches.yaml",
                    )
                )
        if registry.in_use(name, sources, searches):
            problems.extend(
                Message(
                    f"portal {name}: {problem}",
                    f"portal {name}: {english(problem)}",
                    f"corrige sources.{name} en searches.yaml",
                    f"fix sources.{name} in searches.yaml",
                )
                for problem in config_problems(portal, config)
            )
            problems.extend(_submit_secrets(config_dir, portal, config))
            warnings.extend(_unchecked_sends(portal, config, settings))
    if settings is not None:
        try:
            check_llm_keys(settings, registry)
        except ConfigError as exc:
            problems.append(_config_error(exc))
    return problems, warnings


def _timezone_check(settings: Settings) -> Check:
    zone = settings.timezone
    if not is_zone(zone):
        text = Message(
            f"timezone inválida en ronin.yaml: {zone!r}; usa un nombre IANA "
            "como Etc/UTC",
            f"invalid timezone in ronin.yaml: {zone!r}",
            "pon en timezone un nombre IANA, como Etc/UTC",
            "set timezone to an IANA name, such as Etc/UTC",
        )
        return Check("timezone", "error", text)
    es = f"zona horaria: {zone} ({settings.timezone_origin})"
    en = f"timezone: {zone}"
    if settings.timezone_origin == "ronin.yaml":
        return Check("timezone", "ok", Message(es, en))
    text = Message(
        es + "; ronin.yaml no la fija: agrega timezone si no es la tuya",
        en + "; ronin.yaml does not set it: add timezone if it is not yours",
    )
    return Check("timezone", "ok", text)


def _telegram_check(settings: Settings) -> Check:
    missing = [
        name
        for name, value in (
            ("TELEGRAM_BOT_TOKEN", settings.telegram_bot_token),
            ("TELEGRAM_CHAT_ID", settings.telegram_chat_id),
        )
        if not value
    ]
    if not missing:
        return Check(
            "telegram", "ok", Message("telegram: configurado", "telegram: set")
        )
    names = ", ".join(missing)
    path = settings.config_dir / "telegram.env"
    text = Message(
        f"faltan valores de Telegram: {names}; `{command('run')}` no arranca sin ellos",
        f"Telegram values are missing: {names}; `{command('run')}` will not start",
        f"{SETUP_FIX[0]}, o escríbelos en {path}, uno por línea como NOMBRE=valor",
        f"{SETUP_FIX[1]}, or write them in {path}, one per line as NAME=value",
    )
    return Check("telegram", "error", text)


def _auto_send_check(settings: Settings) -> Check:
    if not settings.auto_send_declared and settings.config_version < 2:
        text = Message(
            "ronin.yaml no define proposal.auto_send: en modo live las propuestas "
            "prioritarias se envían solas",
            "ronin.yaml does not set proposal.auto_send: in live mode, priority "
            "proposals are sent without asking",
            "agrega proposal.auto_send a ronin.yaml: false para confirmar cada envío, "
            "true para dejarlo como está",
            "add proposal.auto_send to ronin.yaml: false to confirm every send, true "
            "to keep it as it is",
        )
        return Check("auto_send", "warning", text)
    text = (
        Message("envío automático: activado", "automatic sending: on")
        if settings.auto_send
        else Message("envío automático: desactivado", "automatic sending: off")
    )
    return Check("auto_send", "ok", text)


def _session_check(portal: type[Portal], data_dir: Path) -> Check:
    name = portal.info.name
    saved, es, en = portal.session_status(data_dir / f"{name}-oauth.json")
    if saved:
        return Check(name, "ok", Message(es, en))
    login = command(f"login {name}")
    text = Message(
        es,
        en,
        f"corre `{login}` en una máquina con navegador",
        f"run `{login}` on a machine with a browser",
    )
    return Check(name, "warning", text)


def _config_error(exc: ConfigError) -> Message:
    return Message(
        f"configuración inválida: {exc}",
        f"invalid configuration: {english(exc)}",
        *GENERIC_FIX,
    )


def _read_error(exc: Exception) -> Message:
    # El texto de la excepción puede traer contenido del archivo: solo va su tipo.
    kind = type(exc).__name__
    return Message(
        f"configuración inválida: no se pudo leer ({kind})",
        f"invalid configuration: it could not be read ({kind})",
        "revisa que los archivos de configuración sean legibles, estén en UTF-8 y "
        "sigan la estructura de los ejemplos de config/",
        "check that the configuration files are readable, in UTF-8 and follow the "
        "structure of the examples in config/",
    )


def _group(name: str, problems: Iterable[str], ok: Message) -> list[Check]:
    """Un error por problema, o una sola línea si no hay ninguno."""
    return [Check(name, "error", item) for item in problems] or [Check(name, "ok", ok)]


def _collect(config_dir: Path, data_dir: Path) -> tuple[list[Check], Settings | None]:
    settings: Settings | None = None
    settings_error: Message | None = None
    used: dict[LlmProvider, bool] = {}
    try:
        settings = Settings.load(config_dir)
        used = providers_in_use(settings)
    except ConfigError as exc:
        settings_error = _config_error(exc)
    except Exception as exc:  # noqa: BLE001
        settings_error = _read_error(exc)
    zone = settings.timezone if settings is not None else None
    try:
        configure_logging(data_dir, zone if zone and is_zone(zone) else None)
    except OSError:
        pass

    # claude.env solo hace falta si el CLI es el primero de algún paso; si solo es
    # respaldo, lo que le falte es un aviso. Con ronin.yaml inválido no se sabe.
    cli = [primary for item, primary in used.items() if item.type == "claude_cli"]
    optional_env = not any(cli)
    checks = _group(
        "config_files",
        _check_config_files(config_dir, skip=("claude.env",) if optional_env else ()),
        Message(
            "archivos de configuración: completos", "configuration files: complete"
        ),
    )
    env_warnings = []
    if optional_env and cli:
        env_warnings = _check_config_files(config_dir, skip=_ALL_BUT_CLAUDE)
    if settings_error is not None:
        checks.append(Check("ronin_yaml", "error", settings_error))
    if settings is not None:
        checks.append(_timezone_check(settings))
        if is_there(config_dir / "telegram.env") or settings.telegram_bot_token:
            checks.append(_telegram_check(settings))
        checks.append(_auto_send_check(settings))
    checks += _group(
        "data_dir",
        _check_data_dir(data_dir),
        Message("directorio de datos: escribible", "data directory: writable"),
    )
    # Con la carpeta o el perfil cerrados no se sabe qué hay: lo dice config_files.
    closed = _is_closed(config_dir)
    if not closed and _is_readable(config_dir / "profile.md"):
        checks += _group(
            "profile",
            _check_profile(config_dir / "profile.md"),
            Message("perfil: sin marcadores de ejemplo", "profile: no placeholders"),
        )
    if not closed and is_there(config_dir / "smtp.env"):
        checks += _group(
            "email",
            _check_smtp(config_dir),
            Message("email: configurado", "email: configured"),
        )
    elif not closed:
        text = Message("email: no configurado", "email: not configured")
        checks.append(Check("email", "skipped", text))

    registry = builtin_registry()
    in_use: set[str] = set()
    try:
        rubric = Rubric.load(config_dir / "rubric.yaml")
        rubric_problems = []
        if not rubric.criteria:
            rubric_problems.append(
                Message(
                    "falta scoring.criteria en rubric.yaml",
                    "scoring.criteria is missing in rubric.yaml",
                    "copia ese bloque de config/rubric.yaml del repositorio",
                    "copy that block from the repository's config/rubric.yaml",
                )
            )
        if settings is not None:
            check_prompts(settings.owner, rubric.raw)
        load_search_defaults(config_dir / "searches.yaml")
        searches = load_searches(config_dir / "searches.yaml")
        load_portfolio(config_dir / "portfolio.yaml")
        sources = load_sources(config_dir / "searches.yaml")
        registry = load_registry(sources)
        in_use = {
            portal.info.name
            for portal in registry
            if registry.in_use(portal.info.name, sources, searches)
        }
        check_search_portals(searches, registry, sources)
        portal_problems, portal_warnings = _check_portals(
            config_dir, registry, searches, settings
        )
    except ConfigError as exc:
        checks.append(Check("rules", "error", _config_error(exc)))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("rules", "error", _read_error(exc)))
    else:
        checks += _group(
            "rules", rubric_problems, Message("rúbrica: válida", "rubric: valid")
        )
        if (warning := _small_fixed_warning(rubric)) is not None:
            checks.append(Check("rules", "warning", warning))
        checks += _group(
            "portals", portal_problems, Message("portales: válidos", "portals: valid")
        )
        checks += [Check("portals", "warning", item) for item in portal_warnings]

    if settings is not None:
        problems, warnings = _check_providers(settings, used)
        if (
            not problems
            and not optional_env
            and _check_config_files(config_dir, skip=_ALL_BUT_CLAUDE)
        ):
            # El problema ya está en config_files; aquí solo no se dice que está listo.
            text = Message(
                "proveedor de LLM: falta resolver claude.env",
                "LLM provider: claude.env needs fixing first",
            )
            checks.append(Check("llm", "skipped", text))
        else:
            checks += _group(
                "llm",
                problems,
                Message("proveedor de LLM: listo", "LLM provider: ready"),
            )
        checks += [
            Check("llm.fallback", "warning", item)
            for item in [*env_warnings, *warnings]
        ]
        checks += [_step_check(settings, name) for name in STEP_NAMES]
    else:
        binary = os.environ.get("RONIN_CLAUDE_BINARY") or "claude"
        checks += [Check("llm", "error", item) for item in _check_binary(binary)]
    checks += [
        _session_check(portal, data_dir)
        for portal in ([] if _is_closed(data_dir) else registry)
        if Capability.LOGIN in portal.info.capabilities and portal.info.name in in_use
    ]
    return checks, settings


def run_check(*, as_json: bool = False) -> int:
    config_dir, data_dir = resolve_paths()
    if not is_set_up(config_dir, data_dir):
        if as_json:
            fix = both(*SETUP_FIX)
            check = {"name": "config_files", "status": "error"}
            check |= {"message": NOT_SET_UP, "fix": fix}
            report = {"ok": False, "checks": [check]}
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(NOT_SET_UP, file=sys.stderr)
        return 1
    try:
        checks, settings = _collect(config_dir, data_dir)
    except Exception as exc:  # noqa: BLE001
        # Lo que ningún control previó: `--json` igual imprime su objeto.
        checks, settings = [Check("check", "error", _read_error(exc))], None
    language = settings.ui_language if settings else saved_language(config_dir)
    in_english = language == "en"
    told = "\n".join(str(item.text) for item in checks)
    secrets, unread = readable_secrets(config_dir, told)
    checks += [Check("secrets", "error", _unreadable(item.path)) for item in unread]
    ok = all(item.status != "error" for item in checks)

    if as_json:
        report = {
            "ok": ok,
            "checks": [
                {
                    "name": item.name,
                    "status": item.status,
                    "message": redact(item.message(language), secrets),
                    "fix": redact(item.fix(language), secrets),
                }
                for item in checks
            ],
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    arrow = "  how to fix: " if in_english else "  qué hacer: "
    for item in checks:
        line = item.message(language)
        if item.status == "warning":
            label = "warning" if in_english else "aviso"
            if item.name == "llm.fallback":
                label += " (fallback)" if in_english else " (respaldo)"
            line = f"{label}: {line}"
        if fix := item.fix(language):
            line += f"\n{arrow}{fix}"
        stream = sys.stderr if item.status == "error" else sys.stdout
        print(redact(line, secrets), file=stream)
    if ok and settings is not None:
        detail = (
            f"config {config_dir}, data {data_dir}, mode {settings.mode}"
            if in_english
            else f"config {config_dir}, datos {data_dir}, modo {settings.mode}"
        )
        print(f"check OK: {detail}")
    return 0 if ok else 1


__all__ = [
    "NOT_SET_UP",
    "is_set_up",
    "providers_in_use",
    "resolve_paths",
    "run_check",
    "unmounted_cli",
]
