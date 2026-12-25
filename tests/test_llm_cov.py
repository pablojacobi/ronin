from __future__ import annotations

import json
import subprocess

import httpx
import pytest

from ronin.config import (
    FallbackProvider,
    LlmPlan,
    LlmProvider,
    LlmStep,
    LlmTarget,
    Settings,
)
from ronin.llm import LlmClient, LlmError, _extract_json


def _settings(tmp_path, providers=None, token=None) -> Settings:
    return Settings(
        config_dir=tmp_path,
        data_dir=tmp_path / "data",
        model="model-a",
        fallback_model="model-b",
        claude_binary="claude",
        llm_timeout_seconds=5,
        research_timeout_seconds=240,
        llm_fallback=providers or [],
        claude_oauth_token=token,
    )


def _provider(name="hive", base_url="https://api.thehive.ai", sources=("hn",)):
    return FallbackProvider(
        name=name,
        base_url=base_url,
        model=f"model-{name}",
        api_key_env="HIVE_API_KEY",
        sources=list(sources),
    )


def _ok(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_extract_json_fence_without_language_and_invalid_object() -> None:
    assert _extract_json('```\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(LlmError, match="JSON inválido"):
        _extract_json("texto {no es json} final")
    with pytest.raises(LlmError, match="no es un objeto"):
        _extract_json("[1, 2]")


def test_env_includes_oauth_token_when_configured(tmp_path) -> None:
    client = LlmClient(_settings(tmp_path, token="tok-123"))
    claude = client._provider(client.settings.llm_plan().main)
    assert claude._env()["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-123"


def test_call_once_os_error_is_wrapped(tmp_path, monkeypatch) -> None:
    def fake_run(command, input, **kwargs):
        raise OSError("missing binary")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    with pytest.raises(LlmError, match="no se pudo ejecutar"):
        client.complete("hola", {})


@pytest.mark.parametrize(
    ("stdout", "message"),
    [
        ("not json", "salida de claude no es JSON"),
        ("[1, 2]", "salida de claude inesperada"),
        (json.dumps({"is_error": True}), "claude devolvió un error"),
        (json.dumps({"is_error": False}), "claude no devolvió resultado"),
    ],
)
def test_call_once_rejects_bad_payloads(tmp_path, monkeypatch, stdout, message) -> None:
    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    with pytest.raises(LlmError, match=message):
        client.complete("hola", {})


def test_fallback_retries_without_response_format(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HIVE_API_KEY", "k")
    bodies: list[dict] = []

    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(400, text="unknown field response_format")
        return _ok('{"answer": "ok"}')

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(
        _settings(tmp_path, [_provider()]), transport=httpx.MockTransport(handler)
    )
    assert client.answer({}, source="hn") == {"answer": "ok"}
    assert "response_format" in bodies[0]
    assert "response_format" not in bodies[1]
    assert client.last_fallback_provider == "hive"


def test_fallback_wraps_http_errors(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HIVE_API_KEY", "k")

    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(
        _settings(tmp_path, [_provider()]), transport=httpx.MockTransport(handler)
    )
    with pytest.raises(LlmError, match="error HTTP con hive"):
        client.answer({}, source="hn")


def test_fallback_http_status_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HIVE_API_KEY", "k")

    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(
        _settings(tmp_path, [_provider()]), transport=httpx.MockTransport(handler)
    )
    with pytest.raises(LlmError, match="hive respondió HTTP 503"):
        client.answer({}, source="hn")


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, text="no json"), "respuesta inesperada"),
        (httpx.Response(200, json={"choices": []}), "respuesta inesperada"),
        (
            httpx.Response(200, json={"choices": [{"message": {"content": 3}}]}),
            "respuesta sin texto",
        ),
    ],
)
def test_fallback_rejects_bad_response_shapes(
    tmp_path, monkeypatch, response, message
) -> None:
    monkeypatch.setenv("HIVE_API_KEY", "k")

    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    def handler(request: httpx.Request) -> httpx.Response:
        return response

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(
        _settings(tmp_path, [_provider()]), transport=httpx.MockTransport(handler)
    )
    with pytest.raises(LlmError, match=message):
        client.answer({}, source="hn")


def test_fallback_schema_without_required_list(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HIVE_API_KEY", "k")

    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok('{"answer": "ok"}')

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(
        _settings(tmp_path, [_provider()]), transport=httpx.MockTransport(handler)
    )
    assert client.complete("p", {"type": "object"}, source="hn") == {"answer": "ok"}


def test_source_without_matching_provider_raises(tmp_path, monkeypatch) -> None:
    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path, [_provider()]))
    with pytest.raises(
        LlmError, match="sin proveedor de respaldo para la fuente other"
    ):
        client.complete("p", {"type": "object"}, source="other")


def test_complete_fallback_without_source_is_refused(tmp_path) -> None:
    other = LlmProvider(name="hive", type="openai", sources=("hn",))
    step = LlmStep((LlmTarget(other, "m"),), "high")
    settings = _settings(tmp_path)
    settings.llm = LlmPlan(
        main=LlmProvider(name="claude", type="claude_cli"), steps={}, default=step
    )
    with pytest.raises(LlmError, match="sin fuente del lead"):
        LlmClient(settings).complete("p", {})
