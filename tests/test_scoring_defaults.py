from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from ronin.config import ConfigError, Rubric
from ronin.rubric import parse_score
from tests.conftest import REPO, score_payload

BUNDLED_RUBRIC = REPO / "config" / "rubric.yaml"


def _bundled_data() -> dict:
    return yaml.safe_load(BUNDLED_RUBRIC.read_text(encoding="utf-8"))


def _write_legacy_rubric(tmp_path: Path, mutate=None) -> Path:
    data = _bundled_data()
    scoring = data["scoring"]
    for key in ("rate", "client", "competition"):
        scoring.pop(key, None)
    if mutate is not None:
        mutate(data)
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _excellent_job() -> dict:
    return {
        "job_type": "hourly",
        "hourly_min": 60,
        "hourly_max": 60,
        "client_record": {
            "hire_rate_percent": 80,
            "feedback_score": 4.9,
            "feedback_count": 10,
            "contracts_total": 12,
            "jobs_with_hires": 12,
        },
        "proposals_tier": "Less than 5",
        "connects_cost": 8,
        "published_at": datetime.now(UTC),
    }


def test_legacy_rubric_scores_an_excellent_job_at_ninety(tmp_path: Path) -> None:
    path = _write_legacy_rubric(tmp_path)
    rubric = Rubric.load(path)

    assert rubric.raw["scoring"]["rate"]["bands"]
    assert rubric.raw["scoring"]["client"]["signals"]
    assert rubric.raw["scoring"]["competition"]["proposals"]

    result = parse_score(
        score_payload(autonomy=20, fit=20),
        rubric,
        _excellent_job(),
    )

    assert result["breakdown"]["rate"]["points"] == 10
    assert result["breakdown"]["client"]["points"] == 30
    assert result["breakdown"]["competition"]["points"] == 10
    assert result["score"] == 90


def test_custom_scoring_settings_win_over_bundled_defaults(
    tmp_path: Path,
) -> None:
    def mutate(data: dict) -> None:
        data["scoring"]["rate"] = {
            "neutral": 7,
            "bands": [
                {"min": 55, "points": 10},
                {"min": 0, "points": 2},
            ],
        }
        data["scoring"]["client"] = {"no_history": 9}

    path = _write_legacy_rubric(tmp_path, mutate)
    rubric = Rubric.load(path)

    rate = rubric.raw["scoring"]["rate"]
    assert rate["neutral"] == 7
    assert rate["bands"] == [
        {"min": 55, "points": 10},
        {"min": 0, "points": 2},
    ]

    client = rubric.raw["scoring"]["client"]
    assert client["no_history"] == 9
    assert client["signals"]["hire_rate"]["weight"] == 8
    assert rubric.raw["scoring"]["competition"]["connects"]["missing"] == 1

    job = _excellent_job() | {"hourly_min": 52, "hourly_max": 52}
    result = parse_score(score_payload(autonomy=20, fit=20), rubric, job)
    assert result["breakdown"]["rate"]["points"] == 2


def test_custom_client_signals_subset_is_preserved(tmp_path: Path) -> None:
    def mutate(data: dict) -> None:
        data["scoring"]["client"] = {
            "signals": {
                "hire_rate": {
                    "field": "hire_rate_percent",
                    "weight": 8,
                    "full": 50,
                }
            }
        }

    path = _write_legacy_rubric(tmp_path, mutate)
    rubric = Rubric.load(path)

    client = rubric.raw["scoring"]["client"]
    assert list(client["signals"]) == ["hire_rate"]
    assert client["no_history"] == 6
    assert rubric.raw["scoring"]["competition"]["age"]["bands"]


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda data: data.__setitem__("scoring", {}), "scoring.criteria"),
        (
            lambda data: data["scoring"].__setitem__("criteria", {}),
            "scoring.criteria",
        ),
        (
            lambda data: data["scoring"].__setitem__("rate", "high"),
            "scoring.rate",
        ),
        (
            lambda data: data.__setitem__("scoring", []),
            "scoring debe ser un objeto YAML",
        ),
        (
            lambda data: data["scoring"].__setitem__("rate", {"bands": []}),
            r"scoring\.rate\.bands debe ser una lista no vacía",
        ),
        (
            lambda data: data["scoring"].__setitem__("rate", {"bands": [None]}),
            r"scoring\.rate\.bands\[0\]",
        ),
        (
            lambda data: data["scoring"].__setitem__(
                "competition", {"age": {"bands": []}}
            ),
            r"scoring\.competition\.age\.bands debe ser una lista no vacía",
        ),
        (
            lambda data: data["scoring"].__setitem__(
                "competition", {"age": {"bands": [None]}}
            ),
            r"scoring\.competition\.age\.bands\[0\]",
        ),
        (
            lambda data: data["scoring"].__setitem__("rate", {"bands": [{"min": 50}]}),
            r"scoring\.rate\.bands\[0\]\.points",
        ),
    ],
)
def test_unusable_scoring_fails_clearly(tmp_path: Path, mutate, needle: str) -> None:
    path = _write_legacy_rubric(tmp_path, mutate)
    with pytest.raises(ConfigError, match=needle):
        Rubric.load(path)


def test_rubric_without_scoring_still_loads(tmp_path: Path) -> None:
    data = _bundled_data()
    del data["scoring"]
    path = tmp_path / "rubric.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    rubric = Rubric.load(path)
    assert rubric.criteria == {}
