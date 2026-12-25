"""La configuración general: ronin.yaml y los .env."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import compat
from ..emailer import SmtpConfig
from ..errors import ConfigError
from ..owner import Owner, load_owner
from ..reading import is_there
from ..rules.letter_language import DEFAULT_AI_LINE
from ..zone import FALLBACK_ZONE, local_zone
from .files import _load_yaml, _read_env_file
from .llm import (
    DEFAULT_STEP_EFFORTS,
    LLM_REPLACED_KEYS,
    FallbackProvider,
    LlmPlan,
    LlmProvider,
    LlmStep,
    LlmTarget,
    StepConfig,
    _default_steps,
    _load_fallback,
    _load_llm,
    _load_steps,
)
from .profile import _parse_allowed_links

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "ronin"
DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "ronin"
MIN_SEARCH_INTERVAL_MINUTES = 15
CONFIG_VERSION = 2
"""Versión de ronin.yaml que escribe `ronin setup`."""
DEFAULT_ACTIVE_HOURS = ["07:00", "23:30"]
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _legacy_llm_plan(settings: Settings) -> LlmPlan:
    """Traduce model, fallback_model, steps, claude_binary y llm_fallback."""
    claude = LlmProvider(
        name="claude", type="claude_cli", binary=settings.claude_binary
    )
    retry = LlmTarget(claude, settings.fallback_model)
    others = tuple(
        LlmTarget(
            LlmProvider(
                name=item.name,
                type="openai",
                base_url=item.base_url,
                api_key_env=item.api_key_env,
                timeout_seconds=item.timeout_seconds,
                sources=tuple(item.sources),
                temperature=0.1,
            ),
            item.model,
        )
        for item in settings.llm_fallback
    )
    steps = {
        name: LlmStep(
            (
                LlmTarget(claude, step.model),
                retry,
                *(() if name == "research" else others),
            ),
            step.effort,
        )
        for name, step in settings.steps.items()
    }
    default = LlmStep(
        (LlmTarget(claude, settings.model), retry, *others),
        DEFAULT_STEP_EFFORTS["answer"],
    )
    return LlmPlan(main=claude, steps=steps, default=default)


def _seconds(raw: dict, key: str, default: int) -> int:
    try:
        return int(raw.get(key) or default)
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(
            f"{key} debe ser un número de segundos",
            f"{key} must be a number of seconds",
        ) from None


def _load_config_version(raw: dict) -> int:
    version = raw.get("config_version")
    if version is None:
        return 1
    if type(version) is not int or version < 1:
        raise ConfigError(
            "config_version debe ser un entero >= 1",
            "config_version must be an integer >= 1",
        )
    if version > CONFIG_VERSION:
        raise ConfigError(
            f"config_version {version} es de una versión más nueva de Ronin (esta "
            f"admite hasta {CONFIG_VERSION}): actualiza Ronin",
            f"config_version {version} is from a newer version of Ronin (this "
            "one accepts "
            f"up to {CONFIG_VERSION}): update Ronin",
        )
    return version


@dataclass(slots=True)
class Settings:
    config_dir: Path
    data_dir: Path
    mode: str = "dry_run"
    model: str = "claude-opus-5-5"
    fallback_model: str = "claude-sonnet-5-5"
    timezone: str = FALLBACK_ZONE
    # De dónde salió la zona; lo muestra `ronin check`.
    timezone_origin: str = "por defecto"
    schedule: list[str] = field(default_factory=lambda: ["09:00", "14:00", "19:00"])
    search_interval_minutes: int | None = None
    invitations_max_new_per_tick: int = 5
    client_replies_enabled: bool = True
    client_replies_poll_minutes: int = 30
    client_replies_max_rooms_per_tick: int = 10
    active_hours: list[str] = field(default_factory=lambda: ["07:00", "23:30"])
    ai_line: str = DEFAULT_AI_LINE
    email_allowed_links: list[str] = field(default_factory=list)
    proposal_allowed_links: list[str] = field(default_factory=list)
    email_follow_up_days: int = 4
    email_follow_up_window_days: int = 3
    prepare_priority: bool = False
    # En Settings() a mano queda apagado. Settings.load lo prende si el YAML no lo dice.
    auto_send: bool = False
    # Comprobaciones de Upwork también en los otros portales que envían.
    auto_send_checks: bool = False
    telegram_bot_token: str | None = None
    telegram_chat_id: int | None = None
    config_version: int = 1
    auto_send_declared: bool = True
    claude_oauth_token: str | None = None
    upwork_org_uid: str | None = None
    claude_binary: str = "claude"
    llm_timeout_seconds: int = 120
    research_timeout_seconds: int = 240
    steps: dict[str, StepConfig] = field(default_factory=_default_steps)
    llm_fallback: list[FallbackProvider] = field(default_factory=list)
    # Lo llena load. Con llm None se traducen los campos de arriba.
    llm: LlmPlan | None = None
    demo: bool = False
    ui_language: str = "es"
    # None: configuración anterior a `owner:` (ronin/compat.py).
    owner: Owner | None = None

    def llm_plan(self) -> LlmPlan:
        return self.llm or _legacy_llm_plan(self)

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ronin.sqlite3"

    @property
    def data_key_path(self) -> Path:
        return self.config_dir / "data.key"

    @property
    def oauth_path(self) -> Path:
        return self.data_dir / "upwork-oauth.json"

    @property
    def profile_path(self) -> Path:
        return self.config_dir / "profile.md"

    @property
    def smtp_env_path(self) -> Path:
        return self.config_dir / "smtp.env"

    @property
    def email_configured(self) -> bool:
        return is_there(self.smtp_env_path)

    def load_smtp(self) -> SmtpConfig | None:
        env = _read_env_file(self.smtp_env_path)
        host = env.get("SMTP_HOST")
        sender = env.get("SMTP_FROM")
        if not host or not sender:
            return None
        try:
            port = int(env.get("SMTP_PORT") or 587)
        except ValueError:
            port = 587
        return SmtpConfig(
            host=host,
            port=port,
            user=env.get("SMTP_USER") or None,
            password=env.get("SMTP_PASSWORD") or None,
            sender=sender,
        )

    @classmethod
    def load(
        cls,
        config_dir: Path | None = None,
        data_dir: Path | None = None,
        *,
        demo: bool = False,
    ) -> Settings:
        config_dir = Path(
            config_dir or os.environ.get("RONIN_CONFIG_DIR") or DEFAULT_CONFIG_DIR
        ).expanduser()
        data_dir = Path(
            data_dir or os.environ.get("RONIN_DATA_DIR") or DEFAULT_DATA_DIR
        ).expanduser()

        # Primero: con la carpeta cerrada, este es el que explica los permisos.
        raw = _load_yaml(config_dir / "ronin.yaml")
        env: dict[str, str] = {}
        env.update(_read_env_file(config_dir / "telegram.env"))
        env.update(_read_env_file(config_dir / "claude.env"))
        for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
            env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]

        config_version = _load_config_version(raw)
        mode = str(raw.get("mode", "dry_run"))
        if mode not in {"dry_run", "live"}:
            raise ConfigError(
                "mode debe ser dry_run o live", "mode must be dry_run or live"
            )
        ui_language = str(raw.get("ui_language") or "es").strip().lower()
        if ui_language not in {"es", "en"}:
            raise ConfigError(
                "ui_language debe ser es o en", "ui_language must be es or en"
            )
        schedule = raw.get("schedule") or ["09:00", "14:00", "19:00"]
        if not isinstance(schedule, list) or not all(
            isinstance(item, str) for item in schedule
        ):
            raise ConfigError(
                "schedule debe ser una lista de horas HH:MM",
                "schedule must be a list of HH:MM times",
            )
        if "search_interval_minutes" not in raw:
            search_interval = 45
        else:
            raw_interval = raw["search_interval_minutes"]
            if raw_interval is None:
                search_interval = None
            else:
                if (
                    isinstance(raw_interval, bool)
                    or not isinstance(raw_interval, int)
                    or raw_interval < MIN_SEARCH_INTERVAL_MINUTES
                ):
                    raise ConfigError(
                        "search_interval_minutes debe ser un entero >= "
                        f"{MIN_SEARCH_INTERVAL_MINUTES}",
                        "search_interval_minutes must be an integer >= "
                        f"{MIN_SEARCH_INTERVAL_MINUTES}",
                    )
                search_interval = raw_interval
        raw_invites_cap = raw.get("invitations_max_new_per_tick")
        if raw_invites_cap is None:
            invitations_cap = 5
        elif (
            isinstance(raw_invites_cap, bool)
            or not isinstance(raw_invites_cap, int)
            or raw_invites_cap < 1
        ):
            raise ConfigError(
                "invitations_max_new_per_tick debe ser un entero >= 1",
                "invitations_max_new_per_tick must be an integer >= 1",
            )
        else:
            invitations_cap = raw_invites_cap
        raw_replies = raw.get("client_replies") or {}
        if not isinstance(raw_replies, dict):
            raise ConfigError(
                "client_replies debe ser un objeto YAML",
                "client_replies must be a YAML object",
            )
        replies_enabled = raw_replies.get("enabled", True) is not False
        raw_poll = raw_replies.get("poll_minutes", 30)
        if isinstance(raw_poll, bool) or not isinstance(raw_poll, int) or raw_poll < 1:
            raise ConfigError(
                "client_replies.poll_minutes debe ser un entero >= 1",
                "client_replies.poll_minutes must be an integer >= 1",
            )
        raw_rooms = raw_replies.get("max_rooms_per_tick", 10)
        if (
            isinstance(raw_rooms, bool)
            or not isinstance(raw_rooms, int)
            or raw_rooms < 1
        ):
            raise ConfigError(
                "client_replies.max_rooms_per_tick debe ser un entero >= 1",
                "client_replies.max_rooms_per_tick must be an integer >= 1",
            )
        active_hours = raw.get("active_hours") or list(DEFAULT_ACTIVE_HOURS)
        if (
            not isinstance(active_hours, list)
            or len(active_hours) != 2
            or not all(
                isinstance(item, str) and _HHMM_RE.match(item) for item in active_hours
            )
        ):
            raise ConfigError(
                "active_hours debe ser una lista [inicio, fin] con horas HH:MM",
                "active_hours must be a list [start, end] of HH:MM times",
            )
        proposal = raw.get("proposal") or {}
        if not isinstance(proposal, dict):
            raise ConfigError(
                "proposal debe ser un objeto YAML", "proposal must be a YAML object"
            )
        auto_send_checks = proposal.get("auto_send_checks")
        if auto_send_checks is not None and not isinstance(auto_send_checks, bool):
            raise ConfigError(
                "proposal.auto_send_checks debe ser true o false",
                "proposal.auto_send_checks must be true or false",
            )
        ai_line = str(proposal.get("ai_line") or DEFAULT_AI_LINE)
        proposal_allowed_links = _parse_allowed_links(proposal, "proposal")
        email = raw.get("email") or {}
        if not isinstance(email, dict):
            raise ConfigError(
                "email debe ser un objeto YAML", "email must be a YAML object"
            )
        allowed_links = _parse_allowed_links(
            email, "email", reject_contact_channels=False
        )
        raw_follow_up_days = email.get("follow_up_days", 4)
        if (
            isinstance(raw_follow_up_days, bool)
            or not isinstance(raw_follow_up_days, int)
            or raw_follow_up_days < 1
        ):
            raise ConfigError(
                "email.follow_up_days debe ser un entero >= 1",
                "email.follow_up_days must be an integer >= 1",
            )
        raw_follow_up_window = email.get("follow_up_window_days", 3)
        if (
            isinstance(raw_follow_up_window, bool)
            or not isinstance(raw_follow_up_window, int)
            or raw_follow_up_window < 0
        ):
            raise ConfigError(
                "email.follow_up_window_days debe ser un entero >= 0",
                "email.follow_up_window_days must be an integer >= 0",
            )
        upwork = raw.get("upwork") or {}
        if not isinstance(upwork, dict):
            raise ConfigError(
                "upwork debe ser un objeto YAML", "upwork must be a YAML object"
            )
        chat_id = env.get("TELEGRAM_CHAT_ID")
        try:
            chat_id_int = int(chat_id) if chat_id else None
        except ValueError as exc:
            raise ConfigError(
                "TELEGRAM_CHAT_ID debe ser numérico",
                "TELEGRAM_CHAT_ID must be a number",
            ) from exc

        claude_binary = str(
            os.environ.get("RONIN_CLAUDE_BINARY")
            or raw.get("claude_binary")
            or "claude"
        )
        llm = None
        if raw.get("llm") is not None:
            replaced = [key for key in LLM_REPLACED_KEYS if raw.get(key) is not None]
            if replaced:
                raise ConfigError(
                    f"con la sección llm quita {', '.join(replaced)}: van en "
                    "llm.model, llm.steps y llm.fallback",
                    f"with the llm section, remove {', '.join(replaced)}: they go in "
                    "llm.model, llm.steps and llm.fallback",
                )
            llm = _load_llm(
                raw["llm"], binary=str(raw.get("claude_binary") or "claude")
            )
            # El servicio mira llm_fallback para dejar un lead en new si nadie puntúa.
            llm_fallback = [
                FallbackProvider(
                    name=target.provider.name,
                    base_url=target.provider.base_url,
                    model=target.model,
                    api_key_env=target.provider.api_key_env,
                    sources=list(target.provider.sources),
                )
                for target in llm.default.targets[1:]
                if target.provider != llm.main
            ]
        else:
            llm_fallback = _load_fallback(raw.get("llm_fallback"))

        owner = load_owner(raw)
        if raw.get("timezone"):
            timezone, timezone_origin = str(raw["timezone"]), "ronin.yaml"
        elif owner is None:
            timezone, timezone_origin = compat.TIMEZONE, compat.TIMEZONE_ORIGIN
        else:
            timezone, timezone_origin = local_zone()

        settings = cls(
            config_dir=config_dir,
            data_dir=data_dir,
            config_version=config_version,
            mode=mode,
            model=str(raw.get("model") or "claude-opus-5-5"),
            fallback_model=str(raw.get("fallback_model") or "claude-sonnet-5-5"),
            timezone=timezone,
            timezone_origin=timezone_origin,
            schedule=list(schedule),
            search_interval_minutes=search_interval,
            invitations_max_new_per_tick=invitations_cap,
            client_replies_enabled=replies_enabled,
            client_replies_poll_minutes=raw_poll,
            client_replies_max_rooms_per_tick=raw_rooms,
            active_hours=list(active_hours),
            ai_line=ai_line,
            email_allowed_links=allowed_links,
            proposal_allowed_links=proposal_allowed_links,
            email_follow_up_days=raw_follow_up_days,
            email_follow_up_window_days=raw_follow_up_window,
            prepare_priority=proposal.get("prepare_priority") is True,
            # Sin la clave, la versión 1 envía solo y la 2 no.
            auto_send=proposal.get("auto_send", config_version < 2) is True,
            auto_send_declared="auto_send" in proposal,
            auto_send_checks=auto_send_checks is True,
            telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=chat_id_int,
            claude_oauth_token=env.get("CLAUDE_CODE_OAUTH_TOKEN"),
            upwork_org_uid=upwork.get("org_uid") or None,
            claude_binary=claude_binary,
            llm_timeout_seconds=_seconds(raw, "llm_timeout_seconds", 120),
            research_timeout_seconds=_seconds(raw, "research_timeout_seconds", 240),
            steps=_load_steps(raw.get("steps"), raw.get("model")),
            llm_fallback=llm_fallback,
            demo=demo,
            ui_language=ui_language,
            owner=owner,
        )
        settings.llm = llm or _legacy_llm_plan(settings)
        return settings
