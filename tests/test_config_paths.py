"""Validaciones de ronin.yaml, rubric.yaml, searches.yaml y portfolio.yaml."""

from __future__ import annotations

import copy

import pytest
import yaml

from ronin.config import (
    ConfigError,
    Rubric,
    Settings,
    load_portfolio,
    load_searches,
)
from tests.conftest import REPO

BASE = yaml.safe_load((REPO / "config" / "rubric.yaml").read_text(encoding="utf-8"))


def write(tmp_path, name: str, data: object):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def load_rubric(tmp_path, mutate) -> Rubric:
    data = copy.deepcopy(BASE)
    mutate(data)
    return Rubric.load(write(tmp_path, "rubric.yaml", data))


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"ui_language": "fr"}, "ui_language debe ser es o en"),
        ({"client_replies": [1]}, "client_replies debe ser un objeto"),
        ({"client_replies": {"poll_minutes": 0}}, "poll_minutes"),
        ({"client_replies": {"poll_minutes": True}}, "poll_minutes"),
        ({"client_replies": {"poll_minutes": 1.5}}, "poll_minutes"),
        ({"client_replies": {"max_rooms_per_tick": True}}, "max_rooms_per_tick"),
    ],
)
def test_settings_rejects_bad_values(tmp_path, raw, message) -> None:
    write(tmp_path, "ronin.yaml", raw)

    with pytest.raises(ConfigError, match=message):
        Settings.load(config_dir=tmp_path, data_dir=tmp_path / "data")


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ([1], "reputation debe ser un objeto"),
        ({"enabled": "yes"}, "reputation.enabled debe ser true o false"),
        ({"autonomy_min": 31}, "reputation.autonomy_min debe ser entre 0 y 30"),
        ({"per_week": 0}, "reputation.per_week debe ser >= 1"),
        ({"budget_min": "50"}, "reputation.budget_min debe ser un número"),
        ({"budget_max": 0}, "reputation.budget_max debe ser > 0"),
        ({"hours_max": True}, "reputation.hours_max debe ser un número"),
        ({"hours_max": -1}, "reputation.hours_max debe ser > 0"),
    ],
)
def test_rubric_rejects_bad_reputation(tmp_path, block, message) -> None:
    with pytest.raises(ConfigError, match=message):
        load_rubric(tmp_path, lambda d: d.update(reputation=block))


def test_partial_reputation_keeps_the_other_defaults(tmp_path) -> None:
    rubric = load_rubric(tmp_path, lambda d: d.update(reputation={"budget_max": 900}))

    assert rubric.reputation["budget_max"] == 900.0
    assert rubric.reputation["budget_min"] == 50
    assert rubric.reputation["enabled"] is False


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda d: d["scoring"]["rate"].update(bands=[{"points": 1}]),
            r"scoring\.rate\.bands\[0\]\.min inválido",
        ),
        (lambda d: d.update(filters=[1]), "filters debe ser un objeto"),
        (
            lambda d: d["scoring"]["competition"].update(age=5),
            r"scoring\.competition\.age inválido",
        ),
        (
            lambda d: d["scoring"]["client"].update(signals=5),
            r"scoring\.client\.signals inválido",
        ),
    ],
)
def test_rubric_rejects_bad_scoring(tmp_path, mutate, message) -> None:
    with pytest.raises(ConfigError, match=message):
        load_rubric(tmp_path, mutate)


@pytest.mark.parametrize("limit", [float("nan"), float("inf")])
@pytest.mark.parametrize(
    ("section", "field", "message"),
    [
        (("rate",), "min", r"scoring\.rate\.bands\[0\]\.min inválido"),
        (
            ("competition", "age"),
            "max",
            r"scoring\.competition\.age\.bands\[0\]\.max inválido",
        ),
    ],
    ids=["rate-min", "age-max"],
)
def test_rubric_rejects_non_finite_band_limits(
    tmp_path, section, field, message, limit
) -> None:
    def mutate(data: dict) -> None:
        block = data["scoring"]
        for name in section:
            block = block[name]
        block["bands"][0][field] = limit

    with pytest.raises(ConfigError, match=message):
        load_rubric(tmp_path, mutate)


def test_low_rate_can_be_turned_off_with_null(tmp_path) -> None:
    rubric = load_rubric(
        tmp_path, lambda d: d["scoring"]["client"].update(low_rate=None)
    )

    assert rubric.raw["scoring"]["client"]["low_rate"] is None


@pytest.mark.parametrize(
    ("floors", "expected"),
    [
        ("alto", {"client": 18, "fit": 15, "autonomy": 20}),
        ({"client": "x", "fit": 12}, {"client": 18, "fit": 12, "autonomy": 20}),
        ({"client": True, "fit": 12}, {"client": 18, "fit": 12, "autonomy": 20}),
    ],
)
def test_auto_send_floors_ignore_non_numbers(tmp_path, floors, expected) -> None:
    rubric = load_rubric(
        tmp_path,
        lambda d: d["scoring"]["decisions"].update(auto_send_floors=floors),
    )

    assert rubric.auto_send_floors == expected


def test_searches_allow_relevance_sort_and_ignore_bad_defaults(tmp_path) -> None:
    path = write(
        tmp_path,
        "searches.yaml",
        {"defaults": [1], "searches": [{"query": "python", "sort": "relevance"}]},
    )

    assert load_searches(path) == [{"query": "python", "sort": "relevance"}]


def test_portfolio_returns_the_registered_projects(tmp_path) -> None:
    projects = {"123": "API", "456": "Bot"}

    assert load_portfolio(write(tmp_path, "portfolio.yaml", projects)) == projects


@pytest.mark.parametrize(
    ("projects", "message"),
    [
        ({str(i): "x" for i in range(9)}, "hasta ocho"),
        ({123: "API"}, "IDs numéricos"),
        ({"abc": "API"}, "IDs numéricos"),
        ({"123": "x" * 43}, "1 a 42"),
        ({"123": "  "}, "1 a 42"),
        ({"123": 5}, "1 a 42"),
    ],
)
def test_portfolio_rejects_bad_entries(tmp_path, projects, message) -> None:
    path = write(tmp_path, "portfolio.yaml", projects)

    with pytest.raises(ConfigError, match=message):
        load_portfolio(path)
