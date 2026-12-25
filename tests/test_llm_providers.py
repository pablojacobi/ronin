"""Sección llm de ronin.yaml: proveedores, pasos, respaldos y ronin check."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from ronin import preflight
from ronin.config import ConfigError, Settings
from ronin.llm import LlmClient, LlmError
from ronin.setup.questions import PRESETS
from tests.conftest import json_too_deep

REPO = Path(__file__).resolve().parents[1]
SECRET = "sk-secret-value-123"

CLAUDE_MAIN = """\
llm:
  provider: claude
  providers:
    claude:
      type: claude_cli
    api:
      type: openai
      base_url: https://api.example.com/v1
      api_key_env: EXAMPLE_API_KEY
      sources: [hn]
  fallback:
    - {provider: api, model: backup-model}
"""

API_MAIN = """\
llm:
  provider: api
  model: api-model
  providers:
    api:
      type: openai
      base_url: https://api.example.com/v1/
      api_key_env: EXAMPLE_API_KEY
      temperature: 0.1
    claude:
      type: claude_cli
      sources: [wwr]
  fallback:
    - {provider: claude, model: claude-backup}
"""

LOCAL = """\
llm:
  provider: local
  model: local-model
  providers:
    local:
      type: openai
      base_url: http://localhost:11434/v1
"""


def _load(tmp_path, monkeypatch, text: str | None) -> Settings:
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    if text is not None:
        (config / "ronin.yaml").write_text(text, encoding="utf-8")
    monkeypatch.delenv("RONIN_CLAUDE_BINARY", raising=False)
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    return Settings.load(config)


@pytest.fixture
def cli(monkeypatch):
    """CLI falso. Con fail=True todas las llamadas salen con error."""

    class Cli:
        fail = False
        reply: dict = {"answer": "desde el cli"}
        commands: list[list[str]] = []

    state = Cli()
    state.commands = []

    def fake_run(command, **kwargs):
        state.commands.append(command)
        stdout = json.dumps({"structured_output": state.reply})
        return subprocess.CompletedProcess(command, int(state.fail), stdout, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return state


def _http(status: int = 200, content: str = '{"answer": "desde la api"}'):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status != 200:
            return httpx.Response(status, text=f"error {SECRET}")
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    return httpx.MockTransport(handler), requests


def test_openai_main_works_without_the_cli(tmp_path, monkeypatch, cli) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
    transport, requests = _http()
    client = LlmClient(_load(tmp_path, monkeypatch, API_MAIN), transport=transport)

    # El principal recibe cualquier fuente, también sin fuente.
    assert client.answer({}, source="upwork") == {"answer": "desde la api"}
    assert client.answer({}) == {"answer": "desde la api"}
    assert client.complete("p", {}) == {"answer": "desde la api"}

    assert cli.commands == []
    assert client.last_fallback_provider is None
    assert str(requests[0].url) == "https://api.example.com/v1/chat/completions"
    assert json.loads(requests[0].content)["model"] == "api-model"
    assert requests[0].headers["authorization"] == f"Bearer {SECRET}"


def test_cli_as_fallback_only_receives_its_sources(tmp_path, monkeypatch, cli) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
    transport, _ = _http(503)
    client = LlmClient(_load(tmp_path, monkeypatch, API_MAIN), transport=transport)

    assert client.answer({}, source="wwr") == {"answer": "desde el cli"}
    assert client.last_fallback_provider == "claude"
    command = cli.commands[0]
    assert command[command.index("--model") + 1] == "claude-backup"

    with pytest.raises(LlmError, match="sin proveedor de respaldo"):
        client.answer({}, source="upwork")
    with pytest.raises(LlmError, match="api respondió HTTP 503"):
        client.answer({})
    assert len(cli.commands) == 1


def test_cli_main_and_openai_fallback(tmp_path, monkeypatch, cli) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
    transport, requests = _http()
    client = LlmClient(_load(tmp_path, monkeypatch, CLAUDE_MAIN), transport=transport)

    assert client.answer({}, source="hn") == {"answer": "desde el cli"}
    assert requests == []
    command = cli.commands[0]
    assert command[0] == "claude"
    assert command[command.index("--model") + 1] == "claude-opus-5-5"

    cli.fail = True
    assert client.answer({}, source="hn") == {"answer": "desde la api"}
    assert client.last_fallback_provider == "api"
    assert client.last_provider == "api"
    assert json.loads(requests[0].content)["model"] == "backup-model"
    with pytest.raises(LlmError):
        client.answer({}, source="upwork")
    # El respaldo no recibe esa fuente: el que falló es el principal.
    assert client.last_provider == "claude"
    assert len(requests) == 1


def test_step_with_another_provider_keeps_the_data_policy(
    tmp_path, monkeypatch, cli
) -> None:
    transport, requests = _http(content='{"criteria": {}}')
    text = """\
llm:
  provider: claude
  providers:
    claude: {type: claude_cli}
    local: {type: openai, base_url: "http://127.0.0.1:8000/v1", sources: [hn]}
  steps:
    score: {provider: local, model: local-model}
  fallback:
    - {provider: claude, model: claude-sonnet-5-5}
"""
    client = LlmClient(_load(tmp_path, monkeypatch, text), transport=transport)
    cli.reply = {"criteria": {}}

    client.score({}, {}, source="hn")
    assert len(requests) == 1 and cli.commands == []
    assert "authorization" not in requests[0].headers
    assert client.last_fallback_provider is None

    client.score({}, {}, source="upwork")
    assert len(requests) == 1 and len(cli.commands) == 1
    assert client.last_fallback_provider is None


def test_research_without_web_tools_says_so_and_offers_no_searches(
    tmp_path, monkeypatch
) -> None:
    content = '{"answer": "hola", "research_queries": ["una consulta"]}'
    transport, requests = _http(content=content)
    client = LlmClient(_load(tmp_path, monkeypatch, LOCAL), transport=transport)

    data = client.answer({}, source="hn")
    assert data["research_queries"] == []
    assert data["answer"].startswith("hola\n\nLa investigación web no está disponible")
    with pytest.raises(LlmError, match="no está disponible: el proveedor local"):
        client.research("consulta")
    assert len(requests) == 1


def test_research_can_use_the_cli_with_another_main(tmp_path, monkeypatch, cli) -> None:
    text = (
        LOCAL + "    web: {type: claude_cli}\n  steps:\n    research: {provider: web}\n"
    )
    content = '{"answer": "hola", "research_queries": ["q"]}'
    transport, _ = _http(content=content)
    client = LlmClient(_load(tmp_path, monkeypatch, text), transport=transport)

    assert client.answer({}, source="hn")["research_queries"] == ["q"]
    cli.reply = {"findings": "ok"}
    assert client.research("consulta") == {"findings": "ok"}
    assert "WebSearch,WebFetch" in cli.commands[0]


def test_old_keys_translate_to_the_same_plan(tmp_path, monkeypatch) -> None:
    settings = _load(
        tmp_path,
        monkeypatch,
        """\
claude_binary: /opt/claude
fallback_model: retry-model
llm_fallback:
  - name: hive
    base_url: https://api.example.com/v1
    model: hive-model
    api_key_env: HIVE_API_KEY
    sources: [hn]
""",
    )
    plan = settings.llm_plan()
    assert plan.main.binary == "/opt/claude"
    assert [(t.provider.name, t.model) for t in plan.steps["draft"].targets] == [
        ("claude", "claude-opus-5-5"),
        ("claude", "retry-model"),
        ("hive", "hive-model"),
    ]
    assert [t.provider.name for t in plan.steps["research"].targets] == [
        "claude",
        "claude",
    ]


def test_new_section_keeps_leads_retryable_only_with_another_provider(
    tmp_path, monkeypatch
) -> None:
    assert _load(tmp_path, monkeypatch, API_MAIN).llm_fallback
    assert not _load(tmp_path, monkeypatch, LOCAL).llm_fallback


def test_environment_binary_wins(tmp_path, monkeypatch) -> None:
    _load(tmp_path, monkeypatch, CLAUDE_MAIN)
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", "/env/claude")
    settings = Settings.load(tmp_path / "config")
    assert settings.llm_plan().main.binary == "/env/claude"


def _provider_yaml(body: str) -> str:
    return f"llm:\n  provider: a\n  model: m\n  providers:\n    a: {body}\n"


API = "{type: openai, base_url: 'https://api.example.com', api_key_env: K}"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("llm: nope\n", "llm debe ser un objeto YAML"),
        ("llm: {provider: a}\n", "llm.providers debe declarar al menos un"),
        (_provider_yaml("{type: other}"), r"a\.type debe ser claude_cli o openai"),
        (_provider_yaml("{type: claude_cli, base_url: x}"), "claves desconocidas"),
        (_provider_yaml(f"{{type: openai, api_key: {SECRET}}}"), "no va en el YAML"),
        (_provider_yaml("{type: openai}"), r"a\.base_url debe ser un texto"),
        (
            _provider_yaml("{type: openai, base_url: api.example.com}"),
            "base_url debe ser una URL",
        ),
        (
            _provider_yaml(f"{{type: openai, base_url: 'http://[{SECRET}'}}"),
            "base_url debe ser una URL",
        ),
        (
            _provider_yaml(f"{{type: openai, base_url: 'https://u:{SECRET}@h.com'}}"),
            "no debe llevar credenciales",
        ),
        (
            _provider_yaml("{type: openai, base_url: 'https://api.example.com'}"),
            "api_key_env es obligatorio",
        ),
        (
            _provider_yaml(
                f"{{type: openai, base_url: 'https://h.com', api_key_env: {SECRET}}}"
            ),
            "nombre de una variable",
        ),
        (
            _provider_yaml("{type: claude_cli, timeout_seconds: 0}"),
            "timeout_seconds debe ser un número positivo",
        ),
        (_provider_yaml("{type: claude_cli, sources: hn}"), "lista de fuentes"),
        (
            _provider_yaml(API).replace("provider: a", "provider: b"),
            "'b' no está en llm.providers",
        ),
        (_provider_yaml(API).replace("  model: m\n", ""), r"score\.model es oblig"),
        (_provider_yaml(API) + "  steps: {judge: {}}\n", "claves desconocidas"),
        (_provider_yaml(API) + "  steps: {score: {effort: ultra}}\n", "effort inv"),
        (_provider_yaml(API) + "  fallback: a\n", "lista de {provider, model}"),
        (_provider_yaml(API) + "  fallback: [{provider: a}]\n", r"\[0\]\.model"),
        (
            _provider_yaml(API) + "    b: {type: claude_cli}\n"
            "  fallback: [{provider: b, model: m}]\n",
            r"b\.sources debe ser una lista",
        ),
        (
            _provider_yaml(API) + "    b: {type: claude_cli}\n"
            "  steps: {score: {provider: b}}\n",
            r"b\.sources debe ser una lista",
        ),
        (
            _provider_yaml(API) + "model: x\nsteps: {}\n",
            "quita model, steps",
        ),
    ],
)
def test_invalid_llm_section(tmp_path, monkeypatch, text, message) -> None:
    with pytest.raises(ConfigError, match=message) as exc:
        _load(tmp_path, monkeypatch, text)
    assert SECRET not in str(exc.value)


OWN_SECRETS = [
    "TELEGRAM_BOT_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "SMTP_PASSWORD",
    "DATA_KEY",
    "FREELANCER_TOKEN",
]


@pytest.mark.parametrize("name", OWN_SECRETS)
def test_own_secret_is_never_an_llm_key(tmp_path, monkeypatch, name) -> None:
    """Su valor viajaría como clave al endpoint del LLM."""
    text = _provider_yaml(API.replace("api_key_env: K", f"api_key_env: {name}"))
    with pytest.raises(ConfigError, match=f"a.api_key_env no puede ser {name}"):
        _load(tmp_path, monkeypatch, text)
    old = (
        "llm_fallback:\n  - {name: a, base_url: 'https://api.example.com', model: m, "
        f"api_key_env: {name}, sources: [hn]}}\n"
    )
    with pytest.raises(ConfigError, match=f"0..api_key_env no puede ser {name}"):
        _load(tmp_path, monkeypatch, old)


@pytest.mark.parametrize(
    "key", [SECRET + "\nx", SECRET + "ñ"], ids=["newline", "non-ascii"]
)
def test_key_never_reaches_errors_or_logs(tmp_path, monkeypatch, caplog, key) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", key)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect with {SECRET}")

    client = LlmClient(
        _load(tmp_path, monkeypatch, API_MAIN),
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(LlmError) as exc:
        client.answer({})
    assert SECRET not in str(exc.value)
    assert exc.value.__cause__ is None
    assert SECRET not in caplog.text


# Forma del error de OpenAI para un modelo con razonamiento.
NO_TEMPERATURE = {
    "error": {
        "message": "Unsupported value: 'temperature' does not support 0.1 with this "
        "model. Only the default (1) value is supported.",
        "type": "invalid_request_error",
        "param": "temperature",
        "code": "unsupported_value",
    }
}
NO_FORMAT = {"error": {"message": "unknown field response_format"}}
OPTIONAL = {"temperature", "response_format"}


def _picky(refusals: list[tuple[int, str, dict]]):
    """Rechaza cada parámetro presente, en el orden dado; anota lo que recibe."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        for status, param, error in refusals:
            if param in body:
                return httpx.Response(status, json=error)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": '{"answer": "ok"}'}}]}
        )

    return httpx.MockTransport(handler), bodies


def _sent(bodies: list[dict]) -> list[set[str]]:
    return [OPTIONAL & set(body) for body in bodies]


def _api_client(tmp_path, monkeypatch, transport, text: str = API_MAIN) -> LlmClient:
    monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
    return LlmClient(_load(tmp_path, monkeypatch, text), transport=transport)


@pytest.mark.parametrize("status", [400, 422])
def test_refused_temperature_is_dropped_and_remembered(
    tmp_path, monkeypatch, cli, status
) -> None:
    transport, bodies = _picky([(status, "temperature", NO_TEMPERATURE)])
    client = _api_client(tmp_path, monkeypatch, transport)

    assert client.answer({}) == {"answer": "ok"}
    assert _sent(bodies) == [OPTIONAL, {"response_format"}]
    # El resto del cuerpo no cambia.
    assert {**bodies[1], "temperature": 0.1} == bodies[0]

    assert client.answer({}) == {"answer": "ok"}
    assert _sent(bodies[2:]) == [{"response_format"}]
    assert cli.commands == []


ANTHROPIC = """\
llm:
  provider: anthropic
  model: un-modelo
  providers:
    anthropic:
      type: openai
      base_url: BASE_URL
      api_key_env: ANTHROPIC_API_KEY
EXTRA"""
# Forma del error de la API de Anthropic para un campo que su capa de OpenAI no acepta.
NO_JSON_OBJECT = {
    "error": {
        "code": "invalid_request_error",
        "message": "response_format.type: Input should be 'json_schema'",
        "type": "invalid_request_error",
        "param": None,
    }
}


@pytest.mark.parametrize("slash", ["", "/"])
def test_anthropic_never_gets_the_json_mode_it_refuses(
    tmp_path, monkeypatch, cli, slash
) -> None:
    preset = PRESETS["anthropic"]
    monkeypatch.setenv(preset.api_key_env, SECRET)
    text = ANTHROPIC.replace("BASE_URL", preset.base_url + slash).replace("EXTRA", "")
    transport, bodies = _picky([(400, "response_format", NO_JSON_OBJECT)])
    client = LlmClient(_load(tmp_path, monkeypatch, text), transport=transport)

    for _ in range(2):
        assert client.answer({}) == {"answer": "ok"}
    # Ni una petición rechazada, y nada que su documentación no acepte.
    assert [set(body) for body in bodies] == [{"model", "messages"}] * 2
    # El esquema va en el mensaje.
    assert "esquema" in bodies[0]["messages"][0]["content"]
    assert cli.commands == []


def test_anthropic_refusing_temperature_is_remembered(
    tmp_path, monkeypatch, cli
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    text = ANTHROPIC.replace("BASE_URL", PRESETS["anthropic"].base_url)
    text = text.replace("EXTRA", "      temperature: 0.1\n")
    transport, bodies = _picky([(400, "temperature", NO_TEMPERATURE)])
    client = LlmClient(_load(tmp_path, monkeypatch, text), transport=transport)
    for _ in range(2):
        assert client.answer({}) == {"answer": "ok"}
    assert _sent(bodies) == [{"temperature"}, set(), set()]


@pytest.mark.parametrize("first", ["temperature", "response_format"])
def test_both_params_are_dropped_in_either_order(
    tmp_path, monkeypatch, cli, first
) -> None:
    refusals = [
        (400, "temperature", NO_TEMPERATURE),
        (400, "response_format", NO_FORMAT),
    ]
    if first == "response_format":
        refusals.reverse()
    transport, bodies = _picky(refusals)
    client = _api_client(tmp_path, monkeypatch, transport)

    assert client.answer({}) == {"answer": "ok"}
    assert _sent(bodies) == [OPTIONAL, OPTIONAL - {first}, set()]
    assert client.answer({}) == {"answer": "ok"}
    assert _sent(bodies[3:]) == [set()]


def test_each_param_is_resent_once_and_a_failure_is_not_remembered(
    tmp_path, monkeypatch, cli
) -> None:
    cli.fail = True
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(400, text="bad temperature and response_format")

    client = _api_client(tmp_path, monkeypatch, httpx.MockTransport(handler))
    for _ in range(2):
        with pytest.raises(LlmError, match="api respondió HTTP 400"):
            client.answer({})
    assert _sent(bodies) == [OPTIONAL, {"temperature"}, set()] * 2


@pytest.mark.parametrize("status", [401, 404, 429, 500])
def test_other_errors_naming_temperature_are_not_resent(
    tmp_path, monkeypatch, cli, status
) -> None:
    cli.fail = True
    transport, bodies = _picky([(status, "temperature", NO_TEMPERATURE)])
    client = _api_client(tmp_path, monkeypatch, transport)
    with pytest.raises(LlmError, match=f"HTTP {status}"):
        client.answer({})
    assert _sent(bodies) == [OPTIONAL]


def test_refusal_is_remembered_per_provider_and_model(
    tmp_path, monkeypatch, cli
) -> None:
    text = """\
llm:
  provider: api
  model: picky
  providers:
    api:
      type: openai
      base_url: https://api.example.com/v1
      api_key_env: EXAMPLE_API_KEY
      temperature: 0.1
    other:
      type: openai
      base_url: https://other.example.com/v1
      api_key_env: EXAMPLE_API_KEY
      temperature: 0.1
      sources: [hn]
  steps:
    score: {model: relaxed}
  fallback:
    - {provider: other, model: picky}
"""
    seen: list[tuple[str, str, bool]] = []
    down = False

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        host = request.url.host
        seen.append((host, body["model"], "temperature" in body))
        if host == "api.example.com":
            if down:
                return httpx.Response(503)
            if body["model"] == "picky" and "temperature" in body:
                return httpx.Response(400, json=NO_TEMPERATURE)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": '{"answer": "ok"}'}}]}
        )

    client = _api_client(tmp_path, monkeypatch, httpx.MockTransport(handler), text)
    client.complete("p", {}, step="answer", source="hn")
    client.complete("p", {}, step="score", source="hn")
    down = True
    client.complete("p", {}, step="answer", source="hn")
    assert seen == [
        ("api.example.com", "picky", True),
        ("api.example.com", "picky", False),
        ("api.example.com", "relaxed", True),
        ("api.example.com", "picky", False),
        ("other.example.com", "picky", True),
    ]


def test_refusal_is_shared_with_a_provider_that_sets_no_temperature(
    tmp_path, monkeypatch, cli
) -> None:
    text = """\
llm:
  provider: api
  model: picky
  providers:
    api: {type: openai, base_url: "http://127.0.0.1:8000/v1", temperature: 0.1}
    plain: {type: openai, base_url: "http://127.0.0.1:8000/v1", sources: [hn]}
  steps:
    score: {provider: plain, model: picky}
"""
    transport, bodies = _picky([(400, "temperature", NO_TEMPERATURE)])
    client = _api_client(tmp_path, monkeypatch, transport, text)

    client.complete("p", {}, step="answer")
    client.complete("p", {}, step="score", source="hn")

    without = {"response_format"}
    assert _sent(bodies) == [OPTIONAL, without, without]


@pytest.mark.parametrize(
    ("status", "hint", "hint_en"),
    [
        (
            400,
            "el proveedor rechazó la petición; revisa el nombre del modelo api-model "
            "y el límite de gasto",
            "the provider refused the request; check the model name api-model and "
            "the account's spend limit",
        ),
        (401, "revisa la clave de EXAMPLE_API_KEY", "check the key in EXAMPLE_API_KEY"),
        (403, "revisa la clave de EXAMPLE_API_KEY", "check the key in EXAMPLE_API_KEY"),
        (402, "falta saldo", "the provider account has no balance left"),
        (
            404,
            "revisa el nombre del modelo api-model",
            "check the model name api-model",
        ),
        (
            429,
            "cuota agotada o demasiadas peticiones",
            "quota used up or too many requests",
        ),
        (
            529,
            "el proveedor está sobrecargado; prueba más tarde",
            "the provider is overloaded; try again later",
        ),
    ],
)
def test_http_errors_say_what_to_check(
    tmp_path, monkeypatch, cli, caplog, status, hint, hint_en
) -> None:
    transport, requests = _http(status)
    text = API_MAIN.split("    claude:")[0]
    client = _api_client(tmp_path, monkeypatch, transport, text)
    with caplog.at_level(logging.DEBUG), pytest.raises(LlmError) as exc:
        client.answer({})
    assert str(exc.value).startswith(f"api respondió HTTP {status}: {hint}")
    assert exc.value.en.startswith(f"api returned HTTP {status}: {hint_en}")
    assert SECRET not in str(exc.value) + caplog.text
    assert len(requests) == 1


def test_unauthorized_without_key_variable_asks_for_one(
    tmp_path, monkeypatch, cli
) -> None:
    transport, _ = _http(401)
    client = _api_client(tmp_path, monkeypatch, transport, LOCAL)
    with pytest.raises(LlmError, match="HTTP 401: .*falta api_key_env"):
        client.answer({})


def _check(tmp_path, monkeypatch, text: str, *, skip: tuple[str, ...] = ()) -> int:
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    if "claude.env" not in skip:
        (config / "claude.env").write_text("x", encoding="utf-8")
    (config / "telegram.env").write_text(
        "TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=1\n", encoding="utf-8"
    )
    (config / "data.key").write_text("A" * 43 + "=", encoding="utf-8")
    (config / "profile.md").write_text("Perfil real", encoding="utf-8")
    for name in ("rubric.yaml", "searches.yaml"):
        shutil.copyfile(REPO / "config" / name, config / name)
    (config / "ronin.yaml").write_text(text, encoding="utf-8")
    monkeypatch.delenv("RONIN_CLAUDE_BINARY", raising=False)
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    return preflight.run_check()


def _no_binary(monkeypatch) -> list[str]:
    seen: list[str] = []

    def fake(binary: str) -> list[str]:
        seen.append(binary)
        return [f"no se encontró el binario del LLM {binary}"]

    monkeypatch.setattr(preflight, "_check_binary", fake)
    return seen


def test_check_local_model_needs_no_cli_nor_key(tmp_path, monkeypatch, capsys) -> None:
    seen = _no_binary(monkeypatch)

    assert _check(tmp_path, monkeypatch, LOCAL, skip=("claude.env",)) == 0
    assert seen == []
    out = capsys.readouterr().out
    assert "score: local-model (proveedor local)" in out
    assert "research: no disponible" in out


def test_check_names_the_missing_key(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("EXAMPLE_API_KEY", raising=False)
    text = API_MAIN.split("    claude:")[0]

    assert _check(tmp_path, monkeypatch, text) == 1
    assert "define EXAMPLE_API_KEY" in capsys.readouterr().err


def test_check_accepts_the_key_from_llm_env(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("EXAMPLE_API_KEY", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "llm.env").write_text(
        f"EXAMPLE_API_KEY={SECRET}\n", encoding="utf-8"
    )

    assert _check(tmp_path, monkeypatch, API_MAIN.split("    claude:")[0]) == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err


def test_check_only_warns_about_a_fallback(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("EXAMPLE_API_KEY", raising=False)
    monkeypatch.setattr(preflight, "_check_binary", lambda binary: [])

    assert _check(tmp_path, monkeypatch, CLAUDE_MAIN) == 0
    out = capsys.readouterr().out
    assert "aviso (respaldo): falta la clave del proveedor api" in out
    assert "score: claude-sonnet-5-5 (effort medium)" in out


@pytest.mark.parametrize("name", ["docs/setup.md", "config/ronin.example.yaml"])
def test_documented_examples_load(tmp_path, monkeypatch, name) -> None:
    text = (REPO / name).read_text(encoding="utf-8")
    if name.endswith(".md"):
        blocks = re.findall(r"```yaml\n(llm:\n.*?)```", text, re.S)
    else:
        commented = re.findall(r"^# llm:\n(?:#  .*\n)+", text, re.M)
        blocks = [re.sub(r"^# ", "", block, flags=re.M) for block in commented]
    assert len(blocks) == 3
    for block in blocks:
        _load(tmp_path, monkeypatch, block)


SPLIT = """\
llm:
  provider: claude
  model: main-model
  providers:
    claude: {type: claude_cli}
    api: {type: openai, base_url: "http://127.0.0.1:8000/v1", sources: [hn]}
    extra: {type: openai, base_url: "http://127.0.0.1:9000/v1", sources: [upwork]}
  steps:
    score: {provider: api, model: step-model}
"""


@pytest.mark.parametrize("source", ["upwork", None])
def test_uncovered_source_uses_the_main_provider(
    tmp_path, monkeypatch, cli, source
) -> None:
    transport, requests = _http()
    client = LlmClient(_load(tmp_path, monkeypatch, SPLIT), transport=transport)

    assert client.complete("p", {}, step="score", source=source) == cli.reply
    assert requests == []
    command = cli.commands[0]
    assert command[command.index("--model") + 1] == "main-model"
    assert client.last_fallback_provider is None


def test_uncovered_source_keeps_the_allowed_fallbacks(
    tmp_path, monkeypatch, cli
) -> None:
    transport, requests = _http()
    text = SPLIT + "  fallback: [{provider: extra, model: extra-model}]\n"
    client = LlmClient(_load(tmp_path, monkeypatch, text), transport=transport)
    cli.fail = True

    client.complete("p", {}, step="score", source="upwork")
    assert [request.url.port for request in requests] == [9000]
    assert client.last_fallback_provider == "extra"


def test_covered_source_that_fails_does_not_move_to_main(
    tmp_path, monkeypatch, cli
) -> None:
    transport, _ = _http(503)
    client = LlmClient(_load(tmp_path, monkeypatch, SPLIT), transport=transport)

    with pytest.raises(LlmError, match="api respondió HTTP 503"):
        client.complete("p", {}, step="score", source="hn")
    assert cli.commands == []


def test_openai_main_needs_a_model_for_uncovered_sources(tmp_path, monkeypatch) -> None:
    text = """\
llm:
  provider: main
  providers:
    main: {type: openai, base_url: "http://localhost:1/v1"}
    api: {type: openai, base_url: "http://localhost:2/v1", sources: [hn]}
  steps:
    score: {provider: api, model: a}
    draft: {model: b}
    answer: {model: c}
"""
    with pytest.raises(
        ConfigError, match=r"llm\.model es obligatorio: llm\.steps\.score"
    ):
        _load(tmp_path, monkeypatch, text)
    # Con el paso en el principal no hace falta.
    _load(tmp_path, monkeypatch, text.replace("provider: api, model: a", "model: a"))


def test_check_shows_where_uncovered_sources_go(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(preflight, "_check_binary", lambda binary: [])

    assert _check(tmp_path, monkeypatch, SPLIT) == 0
    assert (
        "score: step-model (proveedor api); fuentes fuera de hn: "
        "main-model (effort medium)"
    ) in capsys.readouterr().out


def test_check_shows_uncovered_sources_in_english(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(preflight, "_check_binary", lambda binary: [])

    assert _check(tmp_path, monkeypatch, "ui_language: en\n" + SPLIT) == 0
    assert (
        "score: step-model (provider api); sources other than hn: "
        "main-model (effort medium)"
    ) in capsys.readouterr().out


@pytest.mark.parametrize("status", [302, 307])
def test_redirect_is_an_error_without_the_target(tmp_path, monkeypatch, status) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if len(seen) == 1:
            location = f"https://other.example.com/{SECRET}"
            return httpx.Response(status, headers={"Location": location})
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    client = LlmClient(
        _load(tmp_path, monkeypatch, LOCAL), transport=httpx.MockTransport(handler)
    )
    with pytest.raises(LlmError, match="base_url de local redirige") as exc:
        client.complete("p", {})
    assert "other.example.com" not in str(exc.value)
    assert len(seen) == 1


@pytest.mark.parametrize("skip", [(), ("claude.env",)])
def test_check_cli_fallback_problems_are_warnings(
    tmp_path, monkeypatch, capsys, skip
) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", SECRET)
    _no_binary(monkeypatch)
    text = API_MAIN

    assert _check(tmp_path, monkeypatch, text, skip=skip) == 0
    out = capsys.readouterr().out
    assert "aviso (respaldo): no se encontró el binario del LLM claude" in out
    assert ("claude.env" in out) is bool(skip)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("base_url: 'https://h.com/v1?k=%s', api_key_env: K", "query"),
        ("base_url: 'https://h.com/v1?', api_key_env: K", "query"),
        ("base_url: 'https://h.com/v1#%s', api_key_env: K", "fragmento"),
        ("base_url: 'http://api.example.com/%s', api_key_env: K", "debe usar https"),
    ],
)
def test_unsafe_base_url(tmp_path, monkeypatch, body, message) -> None:
    body = body.replace("%s", SECRET)
    with pytest.raises(ConfigError, match=message) as exc:
        _load(tmp_path, monkeypatch, _provider_yaml(f"{{type: openai, {body}}}"))
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize("url", ["http://10.0.0.1:8000/v1", "http://ollama/v1"])
def test_local_http_with_a_key_is_allowed(tmp_path, monkeypatch, url) -> None:
    body = f"{{type: openai, base_url: '{url}', api_key_env: K}}"
    _load(tmp_path, monkeypatch, _provider_yaml(body))


DEEP = '{"a":' * 9 + "1" + "}" * 9


@pytest.mark.parametrize("content", [DEEP, "texto " + DEEP])
def test_deeply_nested_content_is_an_llm_error(tmp_path, monkeypatch, content) -> None:
    json_too_deep(monkeypatch, DEEP)
    transport, _ = _http(content=content)
    client = LlmClient(_load(tmp_path, monkeypatch, LOCAL), transport=transport)

    with pytest.raises(LlmError, match="anidado"):
        client.complete("p", {})


def test_deeply_nested_response_body_is_an_llm_error(tmp_path, monkeypatch) -> None:
    json_too_deep(monkeypatch, DEEP)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=DEEP))
    client = LlmClient(_load(tmp_path, monkeypatch, LOCAL), transport=transport)

    with pytest.raises(LlmError, match="respuesta inesperada de local"):
        client.complete("p", {})


def test_deeply_nested_cli_output_is_an_llm_error(tmp_path, monkeypatch) -> None:
    json_too_deep(monkeypatch, DEEP)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, DEEP, ""),
    )
    client = LlmClient(_load(tmp_path, monkeypatch, CLAUDE_MAIN))

    with pytest.raises(LlmError, match="anidada"):
        client.complete("p", {})


@pytest.mark.parametrize(("extra", "sent"), [("", None), ("temperature: 1", 1.0)])
def test_temperature_is_sent_only_when_configured(
    tmp_path, monkeypatch, extra, sent
) -> None:
    transport, requests = _http()
    text = f"{LOCAL}      {extra}\n"
    client = LlmClient(_load(tmp_path, monkeypatch, text), transport=transport)

    client.complete("p", {})
    assert json.loads(requests[0].content).get("temperature") == sent


def test_old_format_keeps_its_temperature(tmp_path, monkeypatch) -> None:
    settings = _load(
        tmp_path,
        monkeypatch,
        "llm_fallback:\n  - {name: h, base_url: 'https://h.com', model: m, "
        "api_key_env: K, sources: [hn]}\n",
    )
    assert settings.llm_plan().steps["score"].targets[-1].provider.temperature == 0.1


@pytest.mark.parametrize("value", ["-1", "2.5", "true", "hot", ".nan"])
def test_invalid_temperature(tmp_path, monkeypatch, value) -> None:
    body = f"{{type: openai, base_url: 'http://h', temperature: {value}}}"
    with pytest.raises(ConfigError, match="temperature debe ser un número entre"):
        _load(tmp_path, monkeypatch, _provider_yaml(body))


def test_docker_host_needs_no_key(tmp_path, monkeypatch) -> None:
    text = LOCAL.replace("localhost", "host.docker.internal")
    settings = _load(tmp_path, monkeypatch, text)
    provider = settings.llm_plan().steps["score"].targets[0].provider
    assert provider.api_key_env == ""


def test_check_reports_an_unreadable_key_file(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("EXAMPLE_API_KEY", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "llm.env").write_bytes(b"EXAMPLE_API_KEY=\xff\xfe\n")

    assert _check(tmp_path, monkeypatch, API_MAIN.split("    claude:")[0]) == 1
    assert "no se puede leer" in capsys.readouterr().err


def test_check_looks_for_a_shared_binary_once(tmp_path, monkeypatch, capsys) -> None:
    seen = _no_binary(monkeypatch)
    text = CLAUDE_MAIN.replace(
        "    api:\n", "    other: {type: claude_cli, sources: [hn]}\n    api:\n"
    ).replace("  fallback:\n", "  fallback:\n    - {provider: other, model: m}\n")

    assert _check(tmp_path, monkeypatch, text) == 1
    assert seen == ["claude"]
    assert capsys.readouterr().err.count("no se encontró el binario") == 1


def test_step_effort_is_used(tmp_path, monkeypatch) -> None:
    text = SPLIT + "    draft: {effort: low}\n"
    plan = _load(tmp_path, monkeypatch, text).llm_plan()
    assert plan.steps["draft"].effort == "low"
