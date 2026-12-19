"""Configuración de Ronin: rutas, entorno, YAML y perfil del dueño."""

from __future__ import annotations

import copy
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .emailer import SmtpConfig

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "ronin"
DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "ronin"
MIN_SEARCH_INTERVAL_MINUTES = 15
DEFAULT_ACTIVE_HOURS = ["07:00", "23:30"]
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
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
DEFAULT_AI_LINE = (
    "P.S. I use AI tools in my workflow, including to draft this note. "
    "I review everything myself, and it's part of how I deliver fast."
)


class ConfigError(RuntimeError):
    pass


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
        raise ConfigError("llm_fallback debe ser una lista de proveedores")
    providers: list[FallbackProvider] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"llm_fallback[{index}] debe ser un objeto YAML")
        values: dict[str, str] = {}
        for key in ("name", "base_url", "model", "api_key_env"):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(
                    f"llm_fallback[{index}].{key} debe ser un texto no vacío"
                )
            values[key] = value.strip()
        raw_sources = item.get("sources")
        if not isinstance(raw_sources, list) or not all(
            isinstance(source, str) and source.strip() for source in raw_sources
        ):
            raise ConfigError(
                f"llm_fallback[{index}].sources debe ser una lista de fuentes"
            )
        timeout = item.get("timeout_seconds")
        if timeout is not None:
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or timeout <= 0
            ):
                raise ConfigError(
                    f"llm_fallback[{index}].timeout_seconds debe ser un número positivo"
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
        raise ConfigError("steps debe ser un objeto YAML")
    unknown = [str(key) for key in raw_steps if key not in STEP_NAMES]
    if unknown:
        raise ConfigError(
            f"pasos desconocidos en steps: {', '.join(unknown)}; "
            f"usa {', '.join(STEP_NAMES)}"
        )
    legacy = str(legacy_model).strip() if legacy_model else ""
    steps: dict[str, StepConfig] = {}
    for name in STEP_NAMES:
        value = raw_steps.get(name)
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(f"steps.{name} debe ser un objeto YAML")
        raw_model = value.get("model")
        if raw_model is not None and (
            not isinstance(raw_model, str) or not raw_model.strip()
        ):
            raise ConfigError(f"steps.{name}.model debe ser un texto no vacío")
        raw_effort = value.get("effort")
        if raw_effort is not None and raw_effort not in EFFORT_LEVELS:
            raise ConfigError(
                f"steps.{name}.effort inválido: {raw_effort!r}; "
                f"usa {', '.join(EFFORT_LEVELS)}"
            )
        model = (
            str(raw_model).strip()
            if raw_model
            else (legacy or DEFAULT_STEP_MODELS[name])
        )
        effort = raw_effort or DEFAULT_STEP_EFFORTS[name]
        steps[name] = StepConfig(model=model, effort=effort)
    return steps


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        values[key] = value.strip().strip("'\"")
    return values


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML inválido en {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} debe contener un objeto YAML")
    return data


@dataclass(slots=True)
class Settings:
    config_dir: Path
    data_dir: Path
    mode: str = "dry_run"
    model: str = "claude-opus-5-5"
    fallback_model: str = "claude-sonnet-5-5"
    timezone: str = "America/Santiago"
    schedule: list[str] = field(default_factory=lambda: ["09:00", "14:00", "19:00"])
    search_interval_minutes: int | None = None
    invitations_max_new_per_tick: int = 5
    client_replies_enabled: bool = True
    client_replies_poll_minutes: int = 30
    client_replies_max_rooms_per_tick: int = 10
    active_hours: list[str] = field(default_factory=lambda: ["07:00", "23:30"])
    ai_line: str = DEFAULT_AI_LINE
    email_allowed_links: list[str] = field(default_factory=list)
    email_follow_up_days: int = 4
    email_follow_up_window_days: int = 3
    prepare_priority: bool = False
    # En Settings() a mano queda apagado. Settings.load lo prende si el YAML no lo dice.
    auto_send: bool = False
    telegram_bot_token: str | None = None
    telegram_chat_id: int | None = None
    claude_oauth_token: str | None = None
    upwork_org_uid: str | None = None
    claude_binary: str = "claude"
    llm_timeout_seconds: int = 120
    research_timeout_seconds: int = 240
    steps: dict[str, StepConfig] = field(default_factory=_default_steps)
    llm_fallback: list[FallbackProvider] = field(default_factory=list)
    demo: bool = False
    ui_language: str = "es"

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
    def freelancer_env_path(self) -> Path:
        return self.config_dir / "freelancer.env"

    def load_freelancer_token(self) -> str | None:
        env = _read_env_file(self.freelancer_env_path)
        token = (env.get("FREELANCER_TOKEN") or "").strip()
        return token or None

    @property
    def email_configured(self) -> bool:
        return self.smtp_env_path.exists()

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

        env: dict[str, str] = {}
        env.update(_read_env_file(config_dir / "telegram.env"))
        env.update(_read_env_file(config_dir / "claude.env"))
        for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
            env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]

        raw = _load_yaml(config_dir / "ronin.yaml")
        mode = str(raw.get("mode", "dry_run"))
        if mode not in {"dry_run", "live"}:
            raise ConfigError("mode debe ser dry_run o live")
        ui_language = str(raw.get("ui_language") or "es").strip().lower()
        if ui_language not in {"es", "en"}:
            raise ConfigError("ui_language debe ser es o en")
        schedule = raw.get("schedule") or ["09:00", "14:00", "19:00"]
        if not isinstance(schedule, list) or not all(
            isinstance(item, str) for item in schedule
        ):
            raise ConfigError("schedule debe ser una lista de horas HH:MM")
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
                        f"{MIN_SEARCH_INTERVAL_MINUTES}"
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
            raise ConfigError("invitations_max_new_per_tick debe ser un entero >= 1")
        else:
            invitations_cap = raw_invites_cap
        raw_replies = raw.get("client_replies") or {}
        if not isinstance(raw_replies, dict):
            raise ConfigError("client_replies debe ser un objeto YAML")
        replies_enabled = raw_replies.get("enabled", True) is not False
        raw_poll = raw_replies.get("poll_minutes", 30)
        if isinstance(raw_poll, bool) or not isinstance(raw_poll, int) or raw_poll < 1:
            raise ConfigError("client_replies.poll_minutes debe ser un entero >= 1")
        raw_rooms = raw_replies.get("max_rooms_per_tick", 10)
        if (
            isinstance(raw_rooms, bool)
            or not isinstance(raw_rooms, int)
            or raw_rooms < 1
        ):
            raise ConfigError(
                "client_replies.max_rooms_per_tick debe ser un entero >= 1"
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
                "active_hours debe ser una lista [inicio, fin] con horas HH:MM"
            )
        proposal = raw.get("proposal") or {}
        ai_line = str(proposal.get("ai_line") or DEFAULT_AI_LINE)
        email = raw.get("email") or {}
        if not isinstance(email, dict):
            raise ConfigError("email debe ser un objeto YAML")
        raw_links = email.get("allowed_links") or []
        if not isinstance(raw_links, list) or not all(
            isinstance(link, str) and link.strip() for link in raw_links
        ):
            raise ConfigError("email.allowed_links debe ser una lista de URLs")
        allowed_links = [link.strip() for link in raw_links]
        for link in allowed_links:
            if not link.lower().startswith(("http://", "https://")):
                raise ConfigError(
                    f"email.allowed_links: {link!r} debe empezar con http:// o https://"
                )
        raw_follow_up_days = email.get("follow_up_days", 4)
        if (
            isinstance(raw_follow_up_days, bool)
            or not isinstance(raw_follow_up_days, int)
            or raw_follow_up_days < 1
        ):
            raise ConfigError("email.follow_up_days debe ser un entero >= 1")
        raw_follow_up_window = email.get("follow_up_window_days", 3)
        if (
            isinstance(raw_follow_up_window, bool)
            or not isinstance(raw_follow_up_window, int)
            or raw_follow_up_window < 0
        ):
            raise ConfigError("email.follow_up_window_days debe ser un entero >= 0")
        upwork = raw.get("upwork") or {}
        chat_id = env.get("TELEGRAM_CHAT_ID")
        try:
            chat_id_int = int(chat_id) if chat_id else None
        except ValueError as exc:
            raise ConfigError("TELEGRAM_CHAT_ID debe ser numérico") from exc

        return cls(
            config_dir=config_dir,
            data_dir=data_dir,
            mode=mode,
            model=str(raw.get("model") or "claude-opus-5-5"),
            fallback_model=str(raw.get("fallback_model") or "claude-sonnet-5-5"),
            timezone=str(raw.get("timezone") or "America/Santiago"),
            schedule=list(schedule),
            search_interval_minutes=search_interval,
            invitations_max_new_per_tick=invitations_cap,
            client_replies_enabled=replies_enabled,
            client_replies_poll_minutes=raw_poll,
            client_replies_max_rooms_per_tick=raw_rooms,
            active_hours=list(active_hours),
            ai_line=ai_line,
            email_allowed_links=allowed_links,
            email_follow_up_days=raw_follow_up_days,
            email_follow_up_window_days=raw_follow_up_window,
            prepare_priority=proposal.get("prepare_priority") is True,
            auto_send=proposal.get("auto_send", True) is True,
            telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=chat_id_int,
            claude_oauth_token=env.get("CLAUDE_CODE_OAUTH_TOKEN"),
            upwork_org_uid=upwork.get("org_uid") or None,
            claude_binary=str(
                os.environ.get("RONIN_CLAUDE_BINARY")
                or raw.get("claude_binary")
                or "claude"
            ),
            llm_timeout_seconds=int(raw.get("llm_timeout_seconds") or 120),
            research_timeout_seconds=int(raw.get("research_timeout_seconds") or 240),
            steps=_load_steps(raw.get("steps"), raw.get("model")),
            llm_fallback=_load_fallback(raw.get("llm_fallback")),
            demo=demo,
            ui_language=ui_language,
        )


REPUTATION_DEFAULTS = {
    "enabled": False,
    "auto_send": False,
    "until_hired": 5,
    "budget_min": 50,
    "budget_max": 300,
    "hours_max": 10,
    "proposals_max": 10,
    "autonomy_min": 24,
    "fit_min": 15,
    "client_min_hires": 1,
    "per_week": 3,
    "connects_per_month": 40,
    "cards_per_day": 3,
}


def _reputation_int(
    raw: dict, key: str, minimum: int, maximum: int | None = None
) -> None:
    value = raw.get(key)
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"reputation.{key} debe ser un entero")
    if value < minimum or (maximum is not None and value > maximum):
        limit = (
            f"entre {minimum} y {maximum}" if maximum is not None else f">= {minimum}"
        )
        raise ConfigError(f"reputation.{key} debe ser {limit}")


def _reputation_amount(raw: dict, key: str, *, allow_zero: bool) -> None:
    value = raw.get(key)
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"reputation.{key} debe ser un número")
    if value < 0 or (value == 0 and not allow_zero):
        comparison = ">= 0" if allow_zero else "> 0"
        raise ConfigError(f"reputation.{key} debe ser {comparison}")


def _load_reputation(raw: object, data: dict | None = None) -> dict:
    config = dict(REPUTATION_DEFAULTS)
    if raw is None:
        return config
    if not isinstance(raw, dict):
        raise ConfigError("reputation debe ser un objeto YAML")
    for key in ("enabled", "auto_send"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ConfigError(f"reputation.{key} debe ser true o false")
            config[key] = raw[key]
    criteria = ((data or {}).get("scoring") or {}).get("criteria") or {}
    autonomy_max = int(((criteria.get("autonomy") or {}).get("max")) or 30)
    fit_max = int(((criteria.get("fit") or {}).get("max")) or 20)
    int_fields = {
        "until_hired": (1, None),
        "proposals_max": (0, None),
        "client_min_hires": (0, None),
        "per_week": (1, None),
        "connects_per_month": (0, None),
        "cards_per_day": (1, None),
        "autonomy_min": (0, autonomy_max),
        "fit_min": (0, fit_max),
    }
    for key, (minimum, maximum) in int_fields.items():
        _reputation_int(raw, key, minimum, maximum)
        if key in raw:
            config[key] = int(raw[key])
    for key in ("budget_min", "budget_max"):
        _reputation_amount(raw, key, allow_zero=False)
        if key in raw:
            config[key] = float(raw[key])
    _reputation_amount(raw, "hours_max", allow_zero=False)
    if "hours_max" in raw:
        config["hours_max"] = float(raw["hours_max"])
    if config["budget_min"] > config["budget_max"]:
        raise ConfigError("reputation.budget_min no puede ser mayor que budget_max")
    fixed_budget_min = ((data or {}).get("filters") or {}).get("fixed_budget_min")
    if (
        config["enabled"]
        and fixed_budget_min is not None
        and config["budget_min"] < float(fixed_budget_min)
    ):
        raise ConfigError(
            "reputation.budget_min no puede ser menor que filters.fixed_budget_min"
        )
    return config


BUNDLED_RUBRIC_PATH = Path(__file__).with_name("default_rubric.yaml")
SCORING_CODE_BLOCKS = ("rate", "client", "competition")


def _merge_missing(target: dict, defaults: dict) -> None:
    for key, value in defaults.items():
        if key not in target:
            target[key] = copy.deepcopy(value)
        elif isinstance(target[key], dict) and isinstance(value, dict):
            _merge_missing(target[key], value)


def _bundled_scoring() -> dict:
    data = _load_yaml(BUNDLED_RUBRIC_PATH)
    scoring = data.get("scoring")
    return scoring if isinstance(scoring, dict) else {}


def _has_criteria(criteria: object) -> bool:
    return (
        isinstance(criteria, dict)
        and bool(criteria)
        and all(
            isinstance(v, dict) and type(v.get("max")) is int and v["max"] > 0
            for v in criteria.values()
        )
    )


def _validate_bands(section: dict, label: str, path: Path) -> None:
    bands = section.get("bands")
    if not isinstance(bands, list) or not bands:
        raise ConfigError(f"{label}.bands debe ser una lista no vacía en {path}")
    for index, band in enumerate(bands):
        if not isinstance(band, dict):
            raise ConfigError(
                f"{label}.bands[{index}] debe ser un objeto YAML en {path}"
            )
        points = band.get("points")
        if type(points) not in (int, float) or not math.isfinite(points):
            raise ConfigError(
                f"{label}.bands[{index}].points debe ser un número en {path}"
            )

        field = "min" if label == "scoring.rate" else "max"
        limit = band.get(field)
        if (
            field == "max"
            and field in band
            and limit is None
            and index == len(bands) - 1
        ):
            continue
        if type(limit) not in (int, float) or not math.isfinite(limit):
            raise ConfigError(f"{label}.bands[{index}].{field} inválido en {path}")


def _validate_scoring_bands(scoring: dict, path: Path) -> None:
    rate = scoring.get("rate")
    if isinstance(rate, dict):
        _validate_bands(rate, "scoring.rate", path)
    competition = scoring.get("competition")
    if isinstance(competition, dict):
        for name in ("proposals", "age", "connects"):
            section = competition.get(name)
            if not isinstance(section, dict):
                raise ConfigError(f"scoring.competition.{name} inválido en {path}")
            _validate_bands(section, f"scoring.competition.{name}", path)


def _backfill_scoring(scoring: dict, path: Path) -> None:
    defaults = _bundled_scoring()
    for name in SCORING_CODE_BLOCKS:
        value = scoring.get(name)
        default = defaults.get(name)
        if value is None:
            if not isinstance(default, dict):
                raise ConfigError(
                    f"falta scoring.{name} en {path} y no está en la rúbrica base"
                )
            scoring[name] = copy.deepcopy(default)
        elif not isinstance(value, dict):
            raise ConfigError(f"scoring.{name} debe ser un objeto YAML en {path}")
        elif isinstance(default, dict):
            if (
                name == "client"
                and isinstance(value.get("signals"), dict)
                and value["signals"]
            ):
                default = {
                    key: item for key, item in default.items() if key != "signals"
                }
            _merge_missing(value, default)
    for name in ("signals", "feedback"):
        if not isinstance(scoring["client"].get(name), dict):
            raise ConfigError(f"scoring.client.{name} inválido en {path}")
    if not _has_criteria(scoring.get("criteria")):
        raise ConfigError(
            f"scoring.criteria está vacío en {path}; revisa la rúbrica antes de iniciar"
        )
    _validate_scoring_bands(scoring, path)


@dataclass(slots=True)
class Rubric:
    raw: dict

    @classmethod
    def load(cls, path: Path) -> Rubric:
        data = _load_yaml(path)
        if not data:
            raise ConfigError(f"falta la rúbrica en {path}")
        pricing = data.get("pricing")
        if not isinstance(pricing, dict):
            raise ConfigError(f"falta el bloque 'pricing' en {path}")
        for key in ("floor_hourly", "small_job_hours_max", "small_fixed_budget_max"):
            value = pricing.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value <= 0
            ):
                raise ConfigError(f"pricing.{key} debe ser un número positivo")
        scoring = data.get("scoring")
        if scoring is not None:
            if not isinstance(scoring, dict):
                raise ConfigError(f"scoring debe ser un objeto YAML en {path}")
            _backfill_scoring(scoring, path)
        _load_reputation(data.get("reputation"), data)
        return cls(raw=data)

    @property
    def pricing(self) -> dict:
        return dict(self.raw["pricing"])

    @property
    def filters(self) -> dict:
        return self.raw.get("filters", {})

    @property
    def criteria(self) -> dict[str, int]:
        items = (self.raw.get("scoring") or {}).get("criteria") or {}
        return {str(k): int(v["max"]) for k, v in items.items()}

    @property
    def bonus(self) -> dict[str, int]:
        items = (self.raw.get("scoring") or {}).get("bonus") or {}
        return {str(k): int(v["points"]) for k, v in items.items()}

    @property
    def decisions(self) -> dict[str, int]:
        items = (self.raw.get("scoring") or {}).get("decisions") or {}
        return {
            str(k): int(v)
            for k, v in items.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }

    @property
    def auto_send_floors(self) -> dict[str, int]:
        items = (self.raw.get("scoring") or {}).get("decisions") or {}
        floors = items.get("auto_send_floors")
        defaults = {"client": 18, "fit": 15, "autonomy": 20}
        if not isinstance(floors, dict):
            return defaults
        merged = dict(defaults)
        for key, value in floors.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                merged[str(key)] = int(value)
        return merged

    @property
    def limits(self) -> dict[str, int]:
        items = self.raw.get("limits") or {}
        return {str(k): int(v) for k, v in items.items()}

    @property
    def reputation(self) -> dict:
        return _load_reputation(self.raw.get("reputation"), self.raw)


def load_search_defaults(path: Path) -> dict:
    data = _load_yaml(path)
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigError("searches.yaml 'defaults' debe ser un objeto")
    return dict(defaults)


def _search_label(item: dict, index: int) -> str:
    name = item.get("name")
    return str(name) if name not in (None, "") else f"#{index + 1}"


def _validate_search(item: dict, index: int, defaults: dict | None = None) -> None:
    label = _search_label(item, index)
    action = item.get("action", "search")
    effective = {**(defaults or {}), **item}
    if action == "smart_search":
        effective = {k: v for k, v in effective.items() if k in SMART_SEARCH_KEYS}
    if action not in SEARCH_ACTIONS:
        raise ConfigError(
            f"búsqueda «{label}»: action desconocida {action!r}; "
            "usa search o smart_search"
        )
    lane = item.get("lane")
    if lane is not None and lane not in SEARCH_LANES:
        raise ConfigError(
            f"búsqueda «{label}»: lane desconocida {lane!r}; usa reputation"
        )
    if item.get("title") is not None and item.get("query") is not None:
        raise ConfigError(f"búsqueda «{label}»: no combines title con query")
    if effective.get("sort") == "relevance":
        for key in ("title", "skills", "category", "subcategory"):
            if effective.get(key) is not None:
                raise ConfigError(
                    f"búsqueda «{label}»: no combines {key} con sort: relevance"
                )
    if effective.get("days_posted") is not None:
        for key in ("from_date", "to_date"):
            if effective.get(key) is not None:
                raise ConfigError(
                    f"búsqueda «{label}»: no combines days_posted con {key}"
                )
    skills = item.get("skills")
    if isinstance(skills, list) and len(skills) > 5:
        raise ConfigError(f"búsqueda «{label}»: skills admite como máximo 5 elementos")
    if action == "smart_search":
        for key in ("query", "title", "skills"):
            if item.get(key) is not None:
                raise ConfigError(f"búsqueda «{label}»: smart_search no admite {key}")
        mode = item.get("mode", "best_match")
        if mode not in SMART_SEARCH_MODES:
            raise ConfigError(
                f"búsqueda «{label}»: mode desconocido {mode!r}; "
                "usa best_match o most_recent"
            )
        days_posted = item.get("days_posted")
        if days_posted is not None and (
            isinstance(days_posted, bool)
            or not isinstance(days_posted, int)
            or days_posted < 1
        ):
            raise ConfigError(
                f"búsqueda «{label}»: days_posted debe ser un entero mayor o igual a 1"
            )
    pages = item.get("pages")
    if pages is not None and (
        isinstance(pages, bool)
        or not isinstance(pages, int)
        or not 1 <= pages <= MAX_SEARCH_PAGES
    ):
        raise ConfigError(
            f"búsqueda «{label}»: pages debe ser un entero entre 1 y {MAX_SEARCH_PAGES}"
        )


def load_searches(path: Path) -> list[dict]:
    data = _load_yaml(path)
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        defaults = {}
    searches = data.get("searches") or []
    if not isinstance(searches, list):
        raise ConfigError("searches.yaml debe tener una lista 'searches'")
    loaded = [dict(item) for item in searches]
    for index, item in enumerate(loaded):
        _validate_search(item, index, defaults)
    return loaded


def load_sources(path: Path) -> dict[str, dict]:
    data = _load_yaml(path)
    sources = data.get("sources") or {}
    if not isinstance(sources, dict):
        raise ConfigError("searches.yaml 'sources' debe ser un objeto")
    return {
        str(name): dict(cfg) for name, cfg in sources.items() if isinstance(cfg, dict)
    }


def load_portfolio(path: Path) -> dict[str, str]:
    """Only the owner can register project IDs, never a job or draft."""
    projects = _load_yaml(path)
    if len(projects) > 8:
        raise ConfigError("portfolio.yaml admite hasta ocho proyectos")
    for uid, label in projects.items():
        if not isinstance(uid, str) or not re.fullmatch(r"[0-9]{1,24}", uid):
            raise ConfigError("portfolio.yaml requiere IDs numéricos entre comillas")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 42:
            raise ConfigError("portfolio.yaml requiere títulos de 1 a 42 caracteres")
    return projects


def load_profile(path: Path) -> str:
    if not path.exists():
        raise ConfigError(f"falta {path}; copia config/profile.example.md y completalo")
    return path.read_text(encoding="utf-8").strip()
