"""Valores nulos en reputation y escala de feedback del cliente."""

from pathlib import Path

import pytest
import yaml

from ronin.config import REPUTATION_DEFAULTS, ConfigError, Rubric
from ronin.rules.scoring import _client_criterion

REPO = Path(__file__).resolve().parents[1]
RUBRIC_PATHS = [REPO / "config/rubric.yaml", REPO / "ronin/default_rubric.yaml"]


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _base() -> dict:
    return yaml.safe_load(RUBRIC_PATHS[0].read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "key", sorted(set(REPUTATION_DEFAULTS) - {"enabled", "auto_send"})
)
def test_null_reputation_value_uses_default(tmp_path, key):
    data = _base()
    data["reputation"] = {key: None}
    rubric = Rubric.load(_write(tmp_path, data))
    assert rubric.reputation[key] == REPUTATION_DEFAULTS[key]


@pytest.mark.parametrize("key", ["enabled", "auto_send"])
def test_null_reputation_boolean_is_rejected(tmp_path, key):
    data = _base()
    data["reputation"] = {key: None}
    with pytest.raises(ConfigError, match=f"reputation.{key}"):
        Rubric.load(_write(tmp_path, data))


@pytest.mark.parametrize(
    "scale",
    [
        {"min_score": 4.8, "full_score": 4.8},
        {"min_score": 4.9, "full_score": 4.5},
        {"min_score": 4.8, "full_score": None},
        {"min_score": None, "full_score": 4.0},
        {"min_score": 5},
        {"full_score": 3.5},
        {"min_score": "4.8", "full_score": 4.8},
    ],
)
def test_empty_or_inverted_feedback_scale_is_rejected(tmp_path, scale):
    data = _base()
    data["scoring"]["client"]["feedback"] = scale
    with pytest.raises(ConfigError, match=r"scoring\.client\.feedback\.min_score"):
        Rubric.load(_write(tmp_path, data))


@pytest.mark.parametrize(
    "scale",
    [{}, {"min_score": None, "full_score": None}, {"min_score": 4.5}],
)
def test_valid_feedback_scale_loads(tmp_path, scale):
    data = _base()
    data["scoring"]["client"]["feedback"] = scale
    Rubric.load(_write(tmp_path, data))


@pytest.mark.parametrize("path", RUBRIC_PATHS, ids=lambda p: p.parent.name)
def test_repo_rubrics_load(path):
    Rubric.load(path)


@pytest.mark.parametrize(("feedback", "points"), [(4.4, 0), (4.5, 10), (5.0, 10)])
def test_hand_built_equal_scale_does_not_divide_by_zero(feedback, points):
    scale = {"min_score": 4.5, "full_score": 4.5, "weight": 10}
    rubric = Rubric(raw={"scoring": {"client": {"feedback": scale}}})
    job = {"client_record": {"feedback_count": 3, "feedback_score": feedback}}
    assert _client_criterion(job, rubric, True)[0] == points
