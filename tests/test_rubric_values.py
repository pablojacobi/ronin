"""Un valor de la rúbrica que haría fallar cada puntaje se rechaza al cargar."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from ronin.cli import build_service
from ronin.config import ConfigError, Rubric, Settings
from ronin.rules.scoring import parse_score

BASE = yaml.safe_load(
    (Path(__file__).resolve().parents[1] / "config/rubric.yaml").read_text(
        encoding="utf-8"
    )
)
NOW = datetime(2026, 12, 24, tzinfo=UTC)
ANSWER = {
    "criteria": {
        "autonomy": {"points": 20, "reason": "ok"},
        "fit": {"points": 15, "reason": "ok"},
    },
    "bonus": {},
}
GOOD = {
    "feedback_count": 10,
    "feedback_score": 4.9,
    "contracts_total": 10,
    "jobs_with_hires": 5,
    "hire_rate_percent": 60,
    "spend_total": "$9,000.00",
    "hours_total": 200,
}
JOBS = [
    ({}, "upwork"),
    ({}, "otra"),
    ({"client_record": GOOD}, "upwork"),
    ({"client_record": {**GOOD, "feedback_score": 2.0}}, "upwork"),
    ({"job_type": "hourly", "hourly_max": 60, "published_at": NOW}, "freelancer"),
]


def _set(path: str, value: object) -> dict:
    data = copy.deepcopy(BASE)
    *parents, last = path.split("/")
    node = data
    for name in parents:
        node = node[name]
    node[last] = value
    return data


def _load(tmp_path: Path, data: dict) -> Rubric:
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return Rubric.load(path)


def _use(rubric: Rubric) -> None:
    json.dumps(rubric.raw)
    for job, source in JOBS:
        parse_score(ANSWER, rubric, job, client_signals=source == "upwork", now=NOW)
    assert rubric.auto_send_floors


NAN, INF = float("nan"), float("inf")
BROKEN = [
    ("scoring/criteria/impact", {"max": 5}),
    ("scoring/max_total", "cien"),
    ("scoring/max_total", None),
    ("scoring/max_total", [100]),
    ("scoring/max_total", INF),
    ("scoring/decisions", [1]),
    ("scoring/decisions", "card"),
    ("scoring/decisions/card_min", NAN),
    ("scoring/decisions/auto_send_floors/fit", INF),
    ("scoring/bonus", ["recurring"]),
    ("scoring/bonus", "recurring"),
    ("scoring/bonus/recurring", 5),
    ("scoring/bonus/extra", {}),
    ("scoring/bonus/extra", {"points": "cinco"}),
    ("scoring/bonus/extra", {"points": None}),
    ("scoring/rate/neutral", None),
    ("scoring/rate/neutral", "medio"),
    ("scoring/client/external", None),
    ("scoring/client/no_history", "poco"),
    ("scoring/client/bad", [1]),
    ("scoring/client/bad/cap", INF),
    ("scoring/client/feedback/weight", NAN),
    ("scoring/client/feedback/weight", 10**400),
    ("scoring/client/feedback/full_count", 10**400),
    ("scoring/client/feedback/min_score", 10**400),
    ("scoring/client/feedback/full_score", 10**400),
    ("scoring/client/bad/min_count", 10**400),
    ("scoring/client/bad/max_score", 10**400),
    ("scoring/client/low_rate/min_hours", 10**400),
    ("scoring/client/signals/hire_rate/full", 10**400),
    ("scoring/client/signals/hire_rate/weight", INF),
    ("scoring/client/signals/hire_rate/field", ["hire_rate_percent"]),
    ("scoring/competition/proposals/missing", None),
    ("scoring/competition/age/missing", "x"),
    ("scoring/competition/connects/missing", NAN),
    ("actualizada", datetime(2026, 12, 1).date()),
    ("notas", [{"dia": datetime(2026, 12, 1).date()}]),
    ("notas", {datetime(2026, 12, 1).date(): "x"}),
]


@pytest.mark.parametrize(("path", "value"), BROKEN)
def test_value_that_breaks_scoring_is_rejected_at_load(tmp_path, path, value):
    data = _set(path, value)
    # El mismo valor, sin pasar por la carga, rompe el uso: no se rechaza de más.
    with pytest.raises(Exception):  # noqa: B017
        _use(Rubric(raw=data))
    with pytest.raises(ConfigError) as error:
        _load(tmp_path, data)
    assert path.replace("/", ".") in str(error.value)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("scoring/max_total", "100"),
        ("scoring/max_total", 99.5),
        ("scoring/decisions", None),
        ("scoring/decisions", []),
        ("scoring/decisions/card_min", None),
        ("scoring/decisions/card_min", "60"),
        ("scoring/decisions/auto_send_floors", None),
        ("scoring/bonus", None),
        ("scoring/bonus/extra", {"points": "5"}),
        ("scoring/bonus/extra", {"points": 2.5}),
        ("scoring/rate/neutral", "4"),
        ("scoring/client/bad", None),
        ("scoring/client/feedback/weight", None),
        ("scoring/client/feedback/weight", "mucho"),
        ("scoring/client/signals/hire_rate", 5),
        ("scoring/client/signals/hire_rate/field", None),
        ("scoring/competition/age/missing", True),
        ("notas", {1: ["texto", 2.5, None, True]}),
    ],
)
def test_value_that_scores_today_keeps_loading(tmp_path, path, value):
    _use(_load(tmp_path, _set(path, value)))


@pytest.mark.parametrize("owner", ["", "owner: {role: Dev}\n"])
@pytest.mark.parametrize("value", [["recurring"], "recurring"])
def test_service_stops_with_a_clear_error_when_bonus_is_not_a_mapping(
    tmp_path, owner, value
):
    data = _set("scoring/bonus", value)
    (tmp_path / "rubric.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    (tmp_path / "ronin.yaml").write_text(owner, encoding="utf-8")
    settings = Settings.load(tmp_path, tmp_path / "data")
    with pytest.raises(ConfigError, match=r"scoring\.bonus debe ser"):
        build_service(settings)


def test_missing_max_total_and_decisions_keep_loading(tmp_path):
    data = copy.deepcopy(BASE)
    del data["scoring"]["max_total"], data["scoring"]["decisions"]
    _use(_load(tmp_path, data))
