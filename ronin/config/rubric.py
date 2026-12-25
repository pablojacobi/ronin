"""La rúbrica: rubric.yaml y su validación."""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass
from pathlib import Path

from ..errors import ConfigError
from .files import _load_yaml
from .reputation import _load_reputation

BUNDLED_RUBRIC_PATH = Path(__file__).parent.with_name("default_rubric.yaml")
_BONUS_KEY_RE = re.compile(r"[A-Za-z0-9_]+\Z")
SCORING_CODE_BLOCKS = ("rate", "client", "competition")
# autonomy y fit los pide el prompt de score; el resto lo calcula el código.
SCORING_CRITERIA = ("autonomy", "fit", *SCORING_CODE_BLOCKS)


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


def _is_finite(value: object) -> bool:
    """Un número que cabe en un float; un entero como 10**400 no cabe."""
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _validate_bands(section: dict, label: str, path: Path) -> None:
    bands = section.get("bands")
    if not isinstance(bands, list) or not bands:
        raise ConfigError(
            f"{label}.bands debe ser una lista no vacía en {path}",
            f"{label}.bands must be a non-empty list in {path}",
        )
    for index, band in enumerate(bands):
        if not isinstance(band, dict):
            raise ConfigError(
                f"{label}.bands[{index}] debe ser un objeto YAML en {path}",
                f"{label}.bands[{index}] must be a YAML object in {path}",
            )
        points = band.get("points")
        if not _is_finite(points):
            raise ConfigError(
                f"{label}.bands[{index}].points debe ser un número en {path}",
                f"{label}.bands[{index}].points must be a number in {path}",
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
        if not _is_finite(limit):
            raise ConfigError(
                f"{label}.bands[{index}].{field} inválido en {path}",
                f"{label}.bands[{index}].{field} is not valid in {path}",
            )


def _validate_low_rate(client: dict, path: Path) -> None:
    block = client.get("low_rate")
    if block is None:
        return
    if not isinstance(block, dict):
        raise ConfigError(
            f"scoring.client.low_rate debe ser un objeto YAML en {path}",
            f"scoring.client.low_rate must be a YAML object in {path}",
        )
    minimum = block.get("min_hours")
    if not _is_finite(minimum) or minimum < 0:
        raise ConfigError(
            f"scoring.client.low_rate.min_hours debe ser un número no negativo "
            f"en {path}",
            "scoring.client.low_rate.min_hours must be a non-negative number in "
            f"{path}",
        )
    caps = block.get("caps")
    if not isinstance(caps, list):
        raise ConfigError(
            f"scoring.client.low_rate.caps debe ser una lista en {path}",
            f"scoring.client.low_rate.caps must be a list in {path}",
        )
    for index, item in enumerate(caps):
        if not isinstance(item, dict):
            raise ConfigError(
                f"scoring.client.low_rate.caps[{index}] debe ser un objeto YAML "
                f"en {path}",
                f"scoring.client.low_rate.caps[{index}] must be a YAML object in "
                f"{path}",
            )
        for key in ("below", "cap"):
            value = item.get(key)
            if not _is_finite(value):
                raise ConfigError(
                    f"scoring.client.low_rate.caps[{index}].{key} debe ser un "
                    f"número en {path}",
                    f"scoring.client.low_rate.caps[{index}].{key} must be a number in "
                    f"{path}",
                )


def _validate_feedback_scale(feedback: dict, path: Path) -> None:
    scale = {}
    for key, default in (("min_score", 4.0), ("full_score", 4.8)):
        value = feedback.get(key)
        _validate_size(value, f"scoring.client.feedback.{key}", path)
        try:
            scale[key] = default if isinstance(value, bool) else float(value)
        except (TypeError, ValueError):
            scale[key] = default
    if scale["min_score"] >= scale["full_score"]:
        raise ConfigError(
            f"scoring.client.feedback.min_score ({scale['min_score']:g}) debe ser "
            f"menor que full_score ({scale['full_score']:g}) en {path}",
            f"scoring.client.feedback.min_score ({scale['min_score']:g}) must be less "
            f"than full_score ({scale['full_score']:g}) in {path}",
        )


# Lo que hard_filters convierte por cada job.
FILTER_NUMBERS = {
    "connects_max": int,
    "proposals_max": int,
    "posted_within_hours": float,
    "hourly_rate_min": float,
    "fixed_budget_min": float,
    "fixed_rate_min": float,
}


def _validate_filters(filters: object, path: Path) -> None:
    if filters is None:
        return
    if not isinstance(filters, dict):
        raise ConfigError(
            f"filters debe ser un objeto YAML en {path}",
            f"filters must be a YAML object in {path}",
        )
    for key, convert in FILTER_NUMBERS.items():
        if key not in filters:
            continue
        try:
            convert(filters[key])
        except (TypeError, ValueError, OverflowError):
            raise ConfigError(
                f"filters.{key} debe ser un número en {path}",
                f"filters.{key} must be a number in {path}",
            ) from None
    if "auto_send_proposals_below" not in filters:
        return
    value = filters["auto_send_proposals_below"]
    if type(value) is not int or value < 0:
        raise ConfigError(
            f"filters.auto_send_proposals_below debe ser un entero no negativo "
            f"en {path}",
            "filters.auto_send_proposals_below must be a non-negative integer "
            f"in {path}",
        )


def _validate_limits(limits: object, path: Path) -> None:
    if not limits:
        return
    if not isinstance(limits, dict):
        raise ConfigError(
            f"limits debe ser un objeto YAML en {path}",
            f"limits must be a YAML object in {path}",
        )
    for key, value in limits.items():
        _validate_int(value, f"limits.{key}", path)


def _validate_scoring_bands(scoring: dict, path: Path) -> None:
    _validate_bands(scoring["rate"], "scoring.rate", path)
    competition = scoring["competition"]
    for name in ("proposals", "age", "connects"):
        section = competition.get(name)
        if not isinstance(section, dict):
            raise ConfigError(
                f"scoring.competition.{name} inválido en {path}",
                f"scoring.competition.{name} is not valid in {path}",
            )
        _validate_bands(section, f"scoring.competition.{name}", path)


def _validate_int(value: object, label: str, path: Path) -> None:
    """Acepta lo mismo que int(), que es como el puntaje lee estos valores."""
    try:
        int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(
            f"{label} debe ser un número en {path}",
            f"{label} must be a number in {path}",
        ) from exc


def _validate_weight(value: object, label: str, path: Path) -> None:
    """El puntaje ignora un texto o un nulo, pero no puede sumar inf ni nan."""
    try:
        finite = math.isfinite(float(value))
    except (TypeError, ValueError):
        return
    except OverflowError:
        finite = False
    if not finite:
        raise ConfigError(
            f"{label} debe ser un número finito en {path}",
            f"{label} must be a finite number in {path}",
        )


def _validate_size(value: object, label: str, path: Path) -> None:
    """El puntaje pasa el valor a float: un entero demasiado grande lo rompe."""
    if type(value) is int and not _is_finite(value):
        raise ConfigError(
            f"{label} es demasiado grande en {path}", f"{label} is too large in {path}"
        )


def _validate_client(client: dict, path: Path) -> None:
    for name in ("external", "no_history"):
        _validate_int(client.get(name), f"scoring.client.{name}", path)
    for key, spec in client["signals"].items():
        if not isinstance(spec, dict):
            continue
        label = f"scoring.client.signals.{key}"
        if isinstance(spec.get("field"), (dict, list, set)):
            raise ConfigError(
                f"{label}.field debe ser un texto en {path}",
                f"{label}.field must be a text in {path}",
            )
        _validate_weight(spec.get("weight"), f"{label}.weight", path)
        _validate_size(spec.get("full"), f"{label}.full", path)
    _validate_weight(
        client["feedback"].get("weight"), "scoring.client.feedback.weight", path
    )
    bad = client.get("bad") or {}
    if not isinstance(bad, dict):
        raise ConfigError(
            f"scoring.client.bad debe ser un objeto YAML en {path}",
            f"scoring.client.bad must be a YAML object in {path}",
        )
    _validate_weight(bad.get("cap"), "scoring.client.bad.cap", path)
    for key in ("min_count", "max_score"):
        _validate_size(bad.get(key), f"scoring.client.bad.{key}", path)
    _validate_size(
        client["feedback"].get("full_count"), "scoring.client.feedback.full_count", path
    )


def _validate_decisions(scoring: dict, path: Path) -> None:
    decisions = scoring.get("decisions") or {}
    if not isinstance(decisions, dict):
        raise ConfigError(
            f"scoring.decisions debe ser un objeto YAML en {path}",
            f"scoring.decisions must be a YAML object in {path}",
        )
    floors = decisions.get("auto_send_floors")
    for label, items in (
        ("scoring.decisions", decisions),
        ("scoring.decisions.auto_send_floors", floors),
    ):
        if not isinstance(items, dict):
            continue
        for key, value in items.items():
            if isinstance(value, float):
                _validate_int(value, f"{label}.{key}", path)


def _validate_json(value: object, label: str, path: Path) -> None:
    """La rúbrica viaja como JSON en el prompt: una fecha de YAML no cabe."""
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{label}.{key}" if label else str(key)
            if key is not None and not isinstance(key, (str, int, float)):
                raise ConfigError(
                    f"{child}: la clave debe ser un texto en {path}",
                    f"{child}: the key must be a text in {path}",
                )
            _validate_json(item, child, path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json(item, f"{label}[{index}]", path)
    elif value is not None and not isinstance(value, (str, int, float)):
        raise ConfigError(
            f"{label} debe ser un texto o un número en {path}; "
            "escribe las fechas entre comillas",
            f"{label} must be a text or a number in {path}; put dates in quotes",
        )


def _validate_bonus(scoring: dict, path: Path) -> None:
    """Un bono sin `when` solo necesita puntos que el puntaje pueda leer."""
    bonus = scoring.get("bonus") or {}
    if not isinstance(bonus, dict):
        raise ConfigError(
            f"scoring.bonus debe ser un objeto YAML en {path}",
            f"scoring.bonus must be a YAML object in {path}",
        )
    for key, item in bonus.items():
        label = f"scoring.bonus.{key}"
        if not isinstance(item, dict):
            raise ConfigError(
                f"{label} debe ser un objeto YAML en {path}",
                f"{label} must be a YAML object in {path}",
            )
        _validate_int(item.get("points"), f"{label}.points", path)
        if "when" not in item:
            continue
        if not isinstance(key, str) or not _BONUS_KEY_RE.match(key):
            raise ConfigError(
                f"{label}: el nombre lleva solo letras sin tilde, números y _ en "
                f"{path}",
                f"{label}: the name can only have unaccented letters, digits and _ in "
                f"{path}",
            )
        if not isinstance(item["when"], str) or not item["when"].strip():
            raise ConfigError(
                f"{label}.when debe ser un texto no vacío en {path}",
                f"{label}.when must be a non-empty text in {path}",
            )
        if type(item.get("points")) is not int or item["points"] <= 0:
            raise ConfigError(
                f"{label}.points debe ser un entero positivo en {path}",
                f"{label}.points must be a positive integer in {path}",
            )


def _backfill_scoring(scoring: dict, path: Path) -> None:
    defaults = _bundled_scoring()
    for name in SCORING_CODE_BLOCKS:
        value = scoring.get(name)
        default = defaults.get(name)
        if value is None:
            if not isinstance(default, dict):
                raise ConfigError(
                    f"falta scoring.{name} en {path} y no está en la rúbrica base",
                    f"scoring.{name} is missing in {path} and is not in the base "
                    "rubric",
                )
            scoring[name] = copy.deepcopy(default)
        elif not isinstance(value, dict):
            raise ConfigError(
                f"scoring.{name} debe ser un objeto YAML en {path}",
                f"scoring.{name} must be a YAML object in {path}",
            )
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
            raise ConfigError(
                f"scoring.client.{name} inválido en {path}",
                f"scoring.client.{name} is not valid in {path}",
            )
    _validate_feedback_scale(scoring["client"]["feedback"], path)
    _validate_low_rate(scoring["client"], path)
    if not _has_criteria(scoring.get("criteria")):
        raise ConfigError(
            f"scoring.criteria está vacío en {path}; revisa la rúbrica antes de "
            "iniciar",
            f"scoring.criteria is empty in {path}; check the rubric before starting",
        )
    for key in scoring["criteria"]:
        if key not in SCORING_CRITERIA:
            raise ConfigError(
                f"scoring.criteria.{key} no existe: usa {', '.join(SCORING_CRITERIA)} "
                f"en {path}",
                f"scoring.criteria.{key} does not exist: use "
                f"{', '.join(SCORING_CRITERIA)} in {path}",
            )
    _validate_scoring_bands(scoring, path)
    _validate_int(scoring["rate"].get("neutral"), "scoring.rate.neutral", path)
    for name in ("proposals", "age", "connects"):
        _validate_int(
            scoring["competition"][name].get("missing"),
            f"scoring.competition.{name}.missing",
            path,
        )
    _validate_client(scoring["client"], path)
    _validate_int(scoring.get("max_total", 100), "scoring.max_total", path)
    _validate_decisions(scoring, path)
    _validate_bonus(scoring, path)


@dataclass(slots=True)
class Rubric:
    raw: dict

    @classmethod
    def load(cls, path: Path) -> Rubric:
        data = _load_yaml(path)
        if not data:
            raise ConfigError(
                f"falta la rúbrica en {path}", f"the rubric is missing in {path}"
            )
        pricing = data.get("pricing")
        if not isinstance(pricing, dict):
            raise ConfigError(
                f"falta el bloque 'pricing' en {path}",
                f"the 'pricing' block is missing in {path}",
            )
        for key in ("floor_hourly", "small_job_hours_max", "small_fixed_budget_max"):
            value = pricing.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value <= 0
            ):
                raise ConfigError(
                    f"pricing.{key} debe ser un número positivo",
                    f"pricing.{key} must be a positive number",
                )
        _validate_filters(data.get("filters"), path)
        _validate_limits(data.get("limits"), path)
        scoring = data.get("scoring")
        if scoring is not None:
            if not isinstance(scoring, dict):
                raise ConfigError(
                    f"scoring debe ser un objeto YAML en {path}",
                    f"scoring must be a YAML object in {path}",
                )
            _backfill_scoring(scoring, path)
        _validate_json(data, "", path)
        _load_reputation(data.get("reputation"), data)
        return cls(raw=data)

    @property
    def pricing(self) -> dict:
        return dict(self.raw["pricing"])

    @property
    def filters(self) -> dict:
        return self.raw.get("filters") or {}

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
