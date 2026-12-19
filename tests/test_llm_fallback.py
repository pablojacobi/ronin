from __future__ import annotations

import json
import logging
import subprocess

import httpx
import pytest

from ronin.config import ConfigError, FallbackProvider, Settings
from ronin.llm import LlmClient, LlmError


def _settings(tmp_path, providers: list[FallbackProvider] | None = None) -> Settings:
    return Settings(
        config_dir=tmp_path,
        data_dir=tmp_path / "data",
        model="model-a",
        fallback_model="model-b",
        claude_binary="claude",
        llm_timeout_seconds=5,
        research_timeout_seconds=240,
        llm_fallback=providers or [],
    )


def _claude_fails(monkeypatch) -> None:
    def fake_run(command, input, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "boom")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)


def _provider(
    name: str, base_url: str, sources: list[str], **extra
) -> FallbackProvider:
    env_names = {"hive": "HIVE_API_KEY", "free": "OPENCODE_API_KEY"}
    return FallbackProvider(
        name=name,
        base_url=base_url,
        model=f"model-{name}",
        api_key_env=extra.pop(
            "api_key_env", env_names.get(name, f"{name.upper()}_API_KEY")
        ),
        sources=list(sources),
        **extra,
    )


def _ok_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}]},
    )


def test_config_loads_llm_fallback(tmp_path, monkeypatch) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "ronin.yaml").write_text(
        """\
llm_fallback:
  - name: hive
    base_url: https://api-cdn.thehive.ai/api/v3/
    model: hive-model
    api_key_env: HIVE_API_KEY
    sources: [upwork, hn, wwr]
    timeout_seconds: 30
  - name: opencode-free
    base_url: https://opencode.ai/zen/v1
    model: free-model
    api_key_env: OPENCODE_API_KEY
    sources: [hn, wwr]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    settings = Settings.load(config)
    assert len(settings.llm_fallback) == 2
    hive, free = settings.llm_fallback
    assert hive.name == "hive"
    assert hive.base_url == "https://api-cdn.thehive.ai/api/v3"
    assert hive.sources == ["upwork", "hn", "wwr"]
    assert hive.timeout_seconds == 30
    assert free.sources == ["hn", "wwr"]
    assert free.timeout_seconds is None


@pytest.mark.parametrize(
    "yaml_text",
    [
        "llm_fallback: nope\n",
        "llm_fallback:\n  - name: x\n    base_url: u\n    model: m\n"
        "    api_key_env: K\n    sources: upwork\n",
        "llm_fallback:\n  - name: x\n    base_url: u\n    model: m\n"
        "    api_key_env: K\n    sources: [hn]\n    timeout_seconds: 0\n",
    ],
)
def test_invalid_llm_fallback_rejected(tmp_path, monkeypatch, yaml_text) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "ronin.yaml").write_text(yaml_text, encoding="utf-8")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    with pytest.raises(ConfigError):
        Settings.load(config)


def test_provider_order_and_source_gating(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.setenv("HIVE_API_KEY", "k1")
    monkeypatch.setenv("OPENCODE_API_KEY", "k2")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert request.headers["authorization"].startswith("Bearer ")
        body = json.loads(request.content)
        assert body["temperature"] == 0.1
        assert body["response_format"] == {"type": "json_object"}
        assert "esquema" in body["messages"][0]["content"]
        return _ok_response(json.dumps({"answer": "ok", "proveedor": request.url.host}))

    providers = [
        _provider("hive", "https://api.thehive.ai", ["upwork", "hn", "wwr"]),
        _provider("free", "https://opencode.ai/zen/v1", ["hn", "wwr"]),
    ]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    result = client.answer({"job": "x"}, source="wwr", lead_id=7)
    assert result["answer"] == "ok"
    assert calls == ["https://api.thehive.ai/chat/completions"]
    assert client.last_fallback_provider == "hive"


def test_free_tier_never_receives_upwork(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.setenv("HIVE_API_KEY", "k1")
    monkeypatch.setenv("OPENCODE_API_KEY", "k2")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500, text="boom")

    providers = [
        _provider("free", "https://opencode.ai/zen/v1", ["hn", "wwr"]),
        _provider("hive", "https://api.thehive.ai", ["upwork", "hn", "wwr"]),
    ]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(LlmError):
        client.score({}, {"job_id": "1"}, source="upwork")
    assert calls == ["https://api.thehive.ai/chat/completions"]


def test_unknown_source_uses_no_fallback(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.setenv("HIVE_API_KEY", "k1")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _ok_response('{"answer": "ok"}')

    providers = [_provider("hive", "https://api.thehive.ai", ["upwork"])]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(LlmError):
        client.answer({}, source=None)
    assert calls == []


def test_missing_key_skips_provider_with_warning(tmp_path, monkeypatch, caplog) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.delenv("HIVE_API_KEY", raising=False)
    monkeypatch.setenv("OPENCODE_API_KEY", "k2")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _ok_response('{"answer": "ok"}')

    providers = [
        _provider("hive", "https://api.thehive.ai", ["hn"]),
        _provider("free", "https://opencode.ai/zen/v1", ["hn"]),
    ]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.WARNING):
        result = client.answer({}, source="hn", lead_id=3)
    assert result["answer"] == "ok"
    assert calls == ["https://opencode.ai/zen/v1/chat/completions"]
    assert "HIVE_API_KEY" in caplog.text
    assert "k2" not in caplog.text


def test_provider_key_only_in_llm_env_works(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.delenv("HIVE_API_KEY", raising=False)
    (tmp_path / "llm.env").write_text("HIVE_API_KEY=file-key\n", encoding="utf-8")
    auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_headers.append(request.headers["authorization"])
        return _ok_response('{"answer": "ok"}')

    providers = [_provider("hive", "https://api.thehive.ai", ["hn"])]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    assert client.answer({}, source="hn") == {"answer": "ok"}
    assert auth_headers == ["Bearer file-key"]


def test_env_var_wins_over_llm_env_key(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.setenv("HIVE_API_KEY", "env-key")
    (tmp_path / "llm.env").write_text("HIVE_API_KEY=file-key\n", encoding="utf-8")
    auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_headers.append(request.headers["authorization"])
        return _ok_response('{"answer": "ok"}')

    providers = [_provider("hive", "https://api.thehive.ai", ["hn"])]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    assert client.answer({}, source="hn") == {"answer": "ok"}
    assert auth_headers == ["Bearer env-key"]


def test_missing_key_in_env_and_llm_env_skips_provider(
    tmp_path, monkeypatch, caplog
) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.delenv("HIVE_API_KEY", raising=False)
    (tmp_path / "llm.env").write_text("OTHER_KEY=secret-value\n", encoding="utf-8")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _ok_response('{"answer": "ok"}')

    providers = [_provider("hive", "https://api.thehive.ai", ["hn"])]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.WARNING), pytest.raises(LlmError):
        client.answer({}, source="hn")
    assert calls == []
    assert "HIVE_API_KEY" in caplog.text
    assert "secret-value" not in caplog.text


def test_json_parse_failure_tries_next_provider(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.setenv("HIVE_API_KEY", "k1")
    monkeypatch.setenv("OPENCODE_API_KEY", "k2")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "thehive" in request.url.host:
            return _ok_response("no es json")
        return _ok_response('{"answer": "ok"}')

    providers = [
        _provider("hive", "https://api.thehive.ai", ["hn"]),
        _provider("free", "https://opencode.ai/zen/v1", ["hn"]),
    ]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    assert client.answer({}, source="hn") == {"answer": "ok"}
    assert calls == [
        "https://api.thehive.ai/chat/completions",
        "https://opencode.ai/zen/v1/chat/completions",
    ]


def test_missing_required_key_tries_next_provider(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.setenv("HIVE_API_KEY", "k1")
    monkeypatch.setenv("OPENCODE_API_KEY", "k2")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "thehive" in request.url.host:
            return _ok_response('{"other": 1}')
        return _ok_response('{"answer": "ok"}')

    providers = [
        _provider("hive", "https://api.thehive.ai", ["hn"]),
        _provider("free", "https://opencode.ai/zen/v1", ["hn"]),
    ]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    assert client.answer({}, source="hn") == {"answer": "ok"}
    assert len(calls) == 2


def test_research_never_falls_back(tmp_path, monkeypatch) -> None:
    _claude_fails(monkeypatch)
    monkeypatch.setenv("HIVE_API_KEY", "k1")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return _ok_response('{"findings": "ok", "sources": []}')

    providers = [_provider("hive", "https://api.thehive.ai", ["upwork", "hn"])]
    client = LlmClient(
        _settings(tmp_path, providers),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(LlmError):
        client.research("consulta")
    assert calls == []


def test_no_fallback_config_keeps_claude_behaviour(tmp_path, monkeypatch) -> None:
    calls: list[str] = []

    def fake_run(command, input, **kwargs):
        calls.append(command[command.index("--model") + 1])
        return subprocess.CompletedProcess(command, 1, "", "boom")

    monkeypatch.setattr("ronin.llm.subprocess.run", fake_run)
    client = LlmClient(_settings(tmp_path))
    with pytest.raises(LlmError):
        client.complete("hola", {}, source="upwork")
    assert calls == ["model-a", "model-b"]
