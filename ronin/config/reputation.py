"""El bloque reputation de rubric.yaml."""

from __future__ import annotations

from ..errors import ConfigError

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
        raise ConfigError(
            f"reputation.{key} debe ser un entero",
            f"reputation.{key} must be an integer",
        )
    if value < minimum or (maximum is not None and value > maximum):
        limit = (
            f"entre {minimum} y {maximum}" if maximum is not None else f">= {minimum}"
        )
        limit_en = limit.replace("entre", "between").replace(" y ", " and ")
        raise ConfigError(
            f"reputation.{key} debe ser {limit}", f"reputation.{key} must be {limit_en}"
        )


def _reputation_amount(raw: dict, key: str, *, allow_zero: bool) -> None:
    value = raw.get(key)
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(
            f"reputation.{key} debe ser un número", f"reputation.{key} must be a number"
        )
    if value < 0 or (value == 0 and not allow_zero):
        comparison = ">= 0" if allow_zero else "> 0"
        raise ConfigError(
            f"reputation.{key} debe ser {comparison}",
            f"reputation.{key} must be {comparison}",
        )


def _load_reputation(raw: object, data: dict | None = None) -> dict:
    config = dict(REPUTATION_DEFAULTS)
    if raw is None:
        return config
    if not isinstance(raw, dict):
        raise ConfigError(
            "reputation debe ser un objeto YAML", "reputation must be a YAML object"
        )
    for key in ("enabled", "auto_send"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ConfigError(
                    f"reputation.{key} debe ser true o false",
                    f"reputation.{key} must be true or false",
                )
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
        if raw.get(key) is not None:
            config[key] = int(raw[key])
    for key in ("budget_min", "budget_max"):
        _reputation_amount(raw, key, allow_zero=False)
        if raw.get(key) is not None:
            config[key] = float(raw[key])
    _reputation_amount(raw, "hours_max", allow_zero=False)
    if raw.get("hours_max") is not None:
        config["hours_max"] = float(raw["hours_max"])
    if config["budget_min"] > config["budget_max"]:
        raise ConfigError(
            "reputation.budget_min no puede ser mayor que budget_max",
            "reputation.budget_min cannot be greater than budget_max",
        )
    fixed_budget_min = ((data or {}).get("filters") or {}).get("fixed_budget_min")
    if (
        config["enabled"]
        and fixed_budget_min is not None
        and config["budget_min"] < float(fixed_budget_min)
    ):
        raise ConfigError(
            "reputation.budget_min no puede ser menor que filters.fixed_budget_min",
            "reputation.budget_min cannot be less than filters.fixed_budget_min",
        )
    return config
