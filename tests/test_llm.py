from __future__ import annotations

import json
import subprocess

import pytest

from ronin.config import ConfigError, Settings
from ronin.llm import RESEARCH_SCHEMA, LlmClient, LlmError
from ronin.portals.registry import builtin_registry


def _settings(tmp_path) -> Settings:
    return Settings(
        config_dir=tmp_path,
        data_dir=tmp_path / "data",
        model="model-a",
        fallback_model="model-b",
        claude_binary="claude",
        llm_timeout_seconds=5,
        research_timeout_seconds=240,
    )


def _yaml_settings(tmp_path, monkeypatch, yaml_text: str | None = None) -> Settings:
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    if yaml_text is not None:
        (config / "ronin.yaml").write_text(yaml_text, encoding="utf-8")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    return Settings.load(config)


def test_auto_send_is_on_unless_the_yaml_turns_it_off(tmp_path, monkeypatch) -> None:
    assert _yaml_settings(tmp_path, monkeypatch).auto_send is True
    assert _yaml_settings(tmp_path, monkeypatch, "mode: live\n").auto_send is True
    turned_off = _yaml_settings(
        tmp_path,
        monkeypatch,
        "mode: live\nproposal:\n  auto_send: false\n",
    )
    assert turned_off.auto_send is False
    assert Settings(config_dir=tmp_path, data_dir=tmp_path / "data").auto_send is False


def test_command_has_no_tools_and_no_sessions(tmp_path, monkeypatch) -> None:
    calls: list[list[str]] = []
    prompts: list[str] = []

    def fake_run(command, input, **kwargs):
        calls.append(command)
        prompts.append(input)
        payload = {"is_error": False, "structured_output": {"ok": True}}
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    assert client.complete("hola", {"type": "object"}) == {"ok": True}
    assert calls[0] == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--model",
        "model-a",
        "--effort",
        "high",
        "--tools",
        "",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--restricted",
        "--json-schema",
        json.dumps({"type": "object"}),
    ]
    assert prompts == ["hola"]


def test_research_uses_only_web_tools_and_the_query(tmp_path, monkeypatch) -> None:
    calls: list[list[str]] = []
    prompts: list[str] = []

    def fake_run(command, input, **kwargs):
        calls.append(command)
        prompts.append(input)
        payload = {
            "is_error": False,
            "structured_output": {
                "findings": "ok",
                "sources": ["https://example.com"],
            },
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(
        _settings(tmp_path),
        blocked_hosts=builtin_registry().research_blocked_hosts(),
    )
    result = client.research("¿Discogs permite scraping?")
    assert result["findings"] == "ok"
    assert prompts == ["¿Discogs permite scraping?"]
    assert calls[0] == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--model",
        "claude-sonnet-5-5",
        "--effort",
        "medium",
        "--tools",
        "WebSearch,WebFetch",
        "--allowedTools",
        "WebSearch,WebFetch",
        "--disallowedTools",
        "WebFetch(domain:upwork.com)",
        "WebFetch(domain:www.upwork.com)",
        "WebFetch(domain:community.upwork.com)",
        "WebFetch(domain:support.upwork.com)",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--restricted",
        "--json-schema",
        json.dumps(RESEARCH_SCHEMA),
    ]


def test_research_uses_its_own_timeout(tmp_path, monkeypatch) -> None:
    timeouts: list[int] = []

    def fake_run(command, input, **kwargs):
        timeouts.append(kwargs["timeout"])
        payload = {
            "is_error": False,
            "structured_output": {"findings": "ok", "sources": []},
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    client.research("¿Discogs permite scraping?")
    client.complete("hola", {"type": "object"})
    assert timeouts == [240, 5]


def test_research_does_not_retry_with_fallback(tmp_path, monkeypatch) -> None:
    models: list[str] = []

    def fake_run(command, input, **kwargs):
        models.append(command[command.index("--model") + 1])
        return subprocess.CompletedProcess(command, 1, "", "boom")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    with pytest.raises(LlmError):
        client.research("¿Discogs permite scraping?")
    assert models == ["claude-sonnet-5-5"]


def test_step_models_and_efforts_default_without_steps(tmp_path, monkeypatch) -> None:
    settings = _yaml_settings(tmp_path, monkeypatch)
    assert settings.steps["score"].model == "claude-sonnet-5-5"
    assert settings.steps["score"].effort == "medium"
    assert settings.steps["research"].model == "claude-sonnet-5-5"
    assert settings.steps["research"].effort == "medium"
    assert settings.steps["draft"].model == "claude-opus-5-5"
    assert settings.steps["draft"].effort == "high"
    assert settings.steps["answer"].model == "claude-opus-5-5"
    assert settings.steps["answer"].effort == "high"


def test_each_step_passes_its_model_and_effort(tmp_path, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command, input, **kwargs):
        calls.append(command)
        payload = {
            "is_error": False,
            "structured_output": {"findings": "ok", "sources": []},
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_yaml_settings(tmp_path, monkeypatch))
    client.score({}, {})
    client.draft("perfil", {}, {})
    client.draft_email("perfil", {}, {})
    client.answer({})
    client.research("consulta")

    expected = [
        ("claude-sonnet-5-5", "medium"),
        ("claude-opus-5-5", "high"),
        ("claude-opus-5-5", "high"),
        ("claude-opus-5-5", "high"),
        ("claude-sonnet-5-5", "medium"),
    ]
    assert len(calls) == len(expected)
    for command, (model, effort) in zip(calls, expected, strict=True):
        assert command[:9] == [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--model",
            model,
            "--effort",
            effort,
            "--tools",
        ]


def test_steps_override_from_yaml(tmp_path, monkeypatch) -> None:
    settings = _yaml_settings(
        tmp_path,
        monkeypatch,
        """\
steps:
  score:
    model: custom-score
    effort: low
  draft:
    model: custom-draft
    effort: xhigh
  answer:
    model: custom-answer
    effort: max
  research:
    model: custom-research
    effort: high
""",
    )
    assert settings.steps["score"].model == "custom-score"
    assert settings.steps["score"].effort == "low"
    assert settings.steps["draft"].model == "custom-draft"
    assert settings.steps["draft"].effort == "xhigh"
    assert settings.steps["answer"].model == "custom-answer"
    assert settings.steps["answer"].effort == "max"
    assert settings.steps["research"].model == "custom-research"
    assert settings.steps["research"].effort == "high"


def test_invalid_step_effort_is_rejected(tmp_path, monkeypatch) -> None:
    with pytest.raises(ConfigError) as exc:
        _yaml_settings(
            tmp_path,
            monkeypatch,
            "steps:\n  score:\n    effort: ultra\n",
        )
    message = str(exc.value)
    assert "score" in message
    assert "effort" in message
    assert "ultra" in message


def test_top_level_model_still_applies_to_steps(tmp_path, monkeypatch) -> None:
    settings = _yaml_settings(
        tmp_path,
        monkeypatch,
        "model: legacy-model\nfallback_model: legacy-fallback\n",
    )
    assert settings.steps["score"].model == "legacy-model"
    assert settings.steps["draft"].model == "legacy-model"
    assert settings.fallback_model == "legacy-fallback"


def test_step_fallback_uses_fallback_model_and_keeps_effort(
    tmp_path, monkeypatch
) -> None:
    calls: list[list[str]] = []

    def fake_run(command, input, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 1, "", "boom")
        payload = {"is_error": False, "result": '{"ok": true}'}
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    settings = _yaml_settings(
        tmp_path,
        monkeypatch,
        """\
fallback_model: fallback-x
steps:
  score:
    model: step-score
    effort: low
""",
    )
    client = LlmClient(settings)
    assert client.score({}, {}) == {"ok": True}
    assert [command[command.index("--model") + 1] for command in calls] == [
        "step-score",
        "fallback-x",
    ]
    assert [command[command.index("--effort") + 1] for command in calls] == [
        "low",
        "low",
    ]


def test_retry_uses_fallback_model(tmp_path, monkeypatch) -> None:
    models: list[str] = []

    def fake_run(command, input, **kwargs):
        models.append(command[command.index("--model") + 1])
        if len(models) == 1:
            return subprocess.CompletedProcess(command, 1, "", "boom")
        payload = {"is_error": False, "result": '{"ok": true}'}
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    assert client.complete("hola", {}) == {"ok": True}
    assert models == ["model-a", "model-b"]


def test_two_failures_raise(tmp_path, monkeypatch) -> None:
    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    with pytest.raises(LlmError):
        client.complete("hola", {})


def test_timeout_raises(tmp_path, monkeypatch) -> None:
    def fake_run(command, input, **kwargs):
        raise subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    with pytest.raises(LlmError):
        client.complete("hola", {})


def test_upwork_draft_schema_requires_the_opening_request(
    tmp_path, monkeypatch
) -> None:
    client = LlmClient(_settings(tmp_path))
    seen: list[dict] = []

    def fake_complete(prompt, schema, **kwargs):
        seen.append(schema)
        return {}

    monkeypatch.setattr(client, "complete", fake_complete)
    client.draft("perfil", {}, {}, source="upwork", posting_rules=True)
    client.draft("perfil", {}, {}, source="freelancer")

    assert "opening_request" in seen[0]["required"]
    assert "opening_request" in seen[0]["properties"]
    assert "requested_details" in seen[0]["required"]
    assert "requested_details" in seen[0]["properties"]
    assert "opening_request" not in seen[1].get("required", [])
    assert "opening_request" not in seen[1]["properties"]
    assert "requested_details" not in seen[1].get("required", [])
    assert "requested_details" not in seen[1]["properties"]
