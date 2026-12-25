"""Cobertura del OAuth de Upwork: flujo loopback, login, transporte y casos límite."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest

import ronin.portals.upwork.oauth as oauth
from ronin.portals.upwork.oauth import (
    CallbackPortError,
    CredentialsError,
    FileTokenStorage,
    LoopbackCallback,
    McpToolError,
    McpTransport,
    OAuthToken,
    _atomic_write_private,
    _expires_soon,
    _expiry_from_tokens,
    build_provider,
    ensure_fresh_token,
    is_auth_refusal,
    login,
    stored_access_token,
    token_status_line,
)
from tests.test_oauth_refresh import (
    TOKEN_ENDPOINT,
    WELL_KNOWN,
    TokenHttp,
    write_token,
)

REFUSAL = "no hay credenciales utilizables; ejecuta `uv run ronin login upwork`"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class _Reader:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""


class _Writer:
    def __init__(self, *, wait_closed_error: BaseException | None = None) -> None:
        self.data = bytearray()
        self.closed = False
        self._wait_closed_error = wait_closed_error

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        if self._wait_closed_error is not None:
            raise self._wait_closed_error

    def text(self) -> str:
        return self.data.decode("latin-1")


def _install_http(monkeypatch, handler) -> None:
    transport = httpx2.MockTransport(handler)
    original = oauth.httpx2.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    monkeypatch.setattr(oauth.httpx2, "AsyncClient", factory)


def test_atomic_write_ignores_chmod_parent_error(tmp_path, monkeypatch) -> None:
    real_chmod = os.chmod
    calls: list[tuple[Path, int]] = []

    def flaky_chmod(path, mode):
        calls.append((Path(path), int(mode)))
        if len(calls) == 1:
            raise PermissionError("no chmod")
        return real_chmod(path, mode)

    monkeypatch.setattr(oauth.os, "chmod", flaky_chmod)
    path = tmp_path / "nested" / "secret.json"

    _atomic_write_private(path, b"data")

    assert path.read_bytes() == b"data"
    assert _mode(path) == 0o600
    assert calls[0] == (path.parent, 0o700)


def test_atomic_write_removes_temp_file_on_error(tmp_path, monkeypatch) -> None:
    path = tmp_path / "secret.json"

    def boom(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(oauth.os, "replace", boom)

    with pytest.raises(OSError, match="replace failed"):
        _atomic_write_private(path, b"x")

    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_atomic_write_tolerates_missing_temp_during_cleanup(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "secret.json"

    def boom(_src, _dst):
        raise OSError("no replace")

    def missing(name):
        raise FileNotFoundError(name)

    monkeypatch.setattr(oauth.os, "replace", boom)
    monkeypatch.setattr(oauth.os, "unlink", missing)

    with pytest.raises(OSError, match="no replace"):
        _atomic_write_private(path, b"x")

    assert not path.exists()


async def test_discard_existing_tokens_keeps_previous_for_save(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    write_token(path, access="access-old", refresh="refresh-old")

    storage = FileTokenStorage(path, discard_existing_tokens=True)

    assert await storage.get_tokens() is None
    assert storage._previous_tokens is not None
    storage.set_token_endpoint("https://example.test/token")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["refresh_token"] == "refresh-old"
    assert raw["token_endpoint"] == "https://example.test/token"


def test_load_invalid_json_raises_credentials_error(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    path.write_text('{"tokens": "secreto-1', encoding="utf-8")

    with pytest.raises(CredentialsError, match="no es un JSON válido") as raised:
        FileTokenStorage(path)
    assert raised.value.en == f"{path} is not valid JSON"
    assert "secreto-1" not in "".join(traceback.format_exception(raised.value))
    assert raised.value.__cause__ is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root lee todo")
def test_load_unreadable_file_raises_credentials_error(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    write_token(path)
    path.chmod(0)

    with pytest.raises(CredentialsError, match=f"no se puede leer {path}") as raised:
        FileTokenStorage(path)
    assert raised.value.en.startswith(f"cannot read {path}")
    assert stored_access_token(path) is None


def test_load_link_to_itself_raises_credentials_error(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    path.symlink_to(path)

    with pytest.raises(CredentialsError, match="se apunta a sí mismo"):
        FileTokenStorage(path)


def test_load_not_utf8_does_not_show_the_content(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    path.write_bytes(b'{"tokens": "secreto-1\xff"}')

    with pytest.raises(CredentialsError, match="no está en UTF-8") as raised:
        FileTokenStorage(path)
    assert "secreto-1" not in "".join(traceback.format_exception(raised.value))


def test_load_invalid_tokens_do_not_show_the_content(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    tokens = {"refresh_token": "secreto-1"}
    path.write_text(json.dumps({"tokens": tokens}), encoding="utf-8")

    with pytest.raises(CredentialsError, match="no trae credenciales") as raised:
        FileTokenStorage(path)
    assert "secreto-1" not in "".join(traceback.format_exception(raised.value))


def test_load_non_object_json_raises_credentials_error(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    path.write_text('["no", "objeto"]', encoding="utf-8")

    with pytest.raises(CredentialsError, match="no contiene un objeto JSON"):
        FileTokenStorage(path)


async def test_empty_storage_saves_without_tokens_or_endpoint(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    storage = FileTokenStorage(path)

    assert storage.expires_at is None
    assert storage.token_endpoint is None
    assert await storage.get_tokens() is None
    assert await storage.get_client_info() is None

    storage.set_token_endpoint("")
    assert json.loads(path.read_text(encoding="utf-8")) == {}


@pytest.mark.parametrize("expires_in", [None, 0, -10])
async def test_set_tokens_without_positive_expiry_clears_expires_at(
    tmp_path, expires_in
) -> None:
    path = tmp_path / "oauth.json"
    storage = FileTokenStorage(path)
    await storage.set_tokens(
        OAuthToken(
            access_token="access-first",
            token_type="Bearer",
            expires_in=3600,
        )
    )
    assert storage.expires_at is not None

    await storage.set_tokens(
        OAuthToken(
            access_token="access-second",
            token_type="Bearer",
            expires_in=expires_in,
        )
    )

    assert storage.expires_at is None
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-second"
    assert "expires_at" not in raw["tokens"]


async def test_set_client_info_persists_client_info(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    storage = FileTokenStorage(path)
    info = oauth.OAuthClientInformationFull(
        client_id="client-42", token_endpoint_auth_method="none"
    )

    await storage.set_client_info(info)

    loaded = await storage.get_client_info()
    assert loaded is not None
    assert loaded.client_id == "client-42"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["client_info"]["client_id"] == "client-42"
    assert "tokens" not in raw


def test_loopback_callback_init_defaults_and_overrides() -> None:
    callback = LoopbackCallback("localhost", 1234, "/other")

    assert callback.host == "localhost"
    assert callback.port == 1234
    assert callback.path == "/other"
    assert callback._server is None
    assert callback._future is None


async def test_wait_before_start_raises() -> None:
    with pytest.raises(RuntimeError, match="no iniciado"):
        await LoopbackCallback().wait()


async def test_start_wraps_bind_error(monkeypatch) -> None:
    async def refuse(*_args, **_kwargs):
        raise OSError("address already in use")

    monkeypatch.setattr(oauth.asyncio, "start_server", refuse)
    callback = LoopbackCallback()

    with pytest.raises(CallbackPortError) as raised:
        await callback.start()

    message = str(raised.value)
    for text in (message, raised.value.en):
        assert "48765" in text
        assert "uv run ronin login upwork" in text
        assert "CALLBACK_PORT" not in text


async def test_close_without_start_is_noop() -> None:
    callback = LoopbackCallback()

    await callback.close()

    assert callback._server is None


async def test_start_and_close_stops_server(monkeypatch) -> None:
    callback = LoopbackCallback()

    class FakeServer:
        def __init__(self) -> None:
            self.closed = False
            self.waited = False

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            self.waited = True

    server = FakeServer()
    bound: list[tuple[object, str, int]] = []

    async def fake_start(handler, host, port):
        bound.append((handler, host, port))
        return server

    monkeypatch.setattr(oauth.asyncio, "start_server", fake_start)

    await callback.start()
    assert bound == [(callback._handle, oauth.CALLBACK_HOST, oauth.CALLBACK_PORT)]
    assert callback._future is not None

    await callback.close()

    assert server.closed
    assert server.waited
    assert callback._server is None


def _callback_with_future() -> LoopbackCallback:
    callback = LoopbackCallback()
    callback._future = asyncio.get_running_loop().create_future()
    return callback


def _request(target: str) -> list[bytes]:
    return [f"GET {target} HTTP/1.1\r\n".encode(), b"Host: localhost\r\n", b"\r\n"]


async def test_handle_success_sets_result_and_responds_200() -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(
        _Reader(_request("/callback?code=abc&state=s1&iss=https://iss")), writer
    )

    result = callback._future.result()
    assert result.code == "abc"
    assert result.state == "s1"
    assert result.iss == "https://iss"
    assert writer.closed
    text = writer.text()
    assert text.startswith("HTTP/1.1 200 OK\r\n")
    assert "Login complete" in text
    assert "Content-Length: " in text


async def test_handle_success_without_state_or_iss() -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(_Reader(_request("/callback?code=only")), writer)

    result = callback._future.result()
    assert result.code == "only"
    assert result.state is None
    assert result.iss is None
    assert "HTTP/1.1 200 OK" in writer.text()


@pytest.mark.parametrize("wait_closed_error", [ConnectionError("gone"), OSError("bad")])
async def test_handle_ignores_wait_closed_errors(wait_closed_error) -> None:
    callback = _callback_with_future()
    writer = _Writer(wait_closed_error=wait_closed_error)

    await callback._handle(_Reader(_request("/callback?code=abc")), writer)

    assert callback._future.result().code == "abc"
    assert writer.closed


async def test_handle_duplicate_callback_does_not_overwrite_result() -> None:
    callback = _callback_with_future()
    callback._future.set_result("first")
    writer = _Writer()

    await callback._handle(_Reader(_request("/callback?code=second")), writer)

    assert callback._future.result() == "first"
    assert writer.text().startswith("HTTP/1.1 200 OK")
    assert "Callback already handled." in writer.text()


async def test_handle_without_future_reports_already_handled() -> None:
    callback = LoopbackCallback()
    writer = _Writer()

    await callback._handle(_Reader(_request("/callback?code=abc")), writer)

    assert "HTTP/1.1 200 OK" in writer.text()
    assert "Callback already handled." in writer.text()


async def test_handle_error_param_sets_exception_with_description() -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(
        _Reader(
            _request("/callback?error=access_denied&error_description=user+denied")
        ),
        writer,
    )

    with pytest.raises(RuntimeError, match="user denied"):
        callback._future.result()
    assert writer.text().startswith("HTTP/1.1 400 Error")
    assert "Authorization failed." in writer.text()


async def test_handle_error_param_without_description_uses_error_code() -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(_Reader(_request("/callback?error=denied")), writer)

    with pytest.raises(RuntimeError, match="denied"):
        callback._future.result()
    assert "Authorization failed." in writer.text()


async def test_handle_missing_code_sets_exception() -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(_Reader(_request("/callback?state=s1")), writer)

    with pytest.raises(RuntimeError, match="callback sin code"):
        callback._future.result()
    assert writer.text().startswith("HTTP/1.1 400 Error")
    assert "Missing authorization code." in writer.text()


async def test_handle_wrong_path_returns_404() -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(_Reader(_request("/favicon.ico")), writer)

    assert callback._future.done() is False
    assert writer.text().startswith("HTTP/1.1 404 Error")
    assert "Not found" in writer.text()


@pytest.mark.parametrize("line", [b"", b"GET\r\n", b"\r\n"])
async def test_handle_malformed_request_line_returns_400(line) -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(_Reader([line]), writer)

    assert callback._future.done() is False
    assert writer.text().startswith("HTTP/1.1 400 Error")
    assert "Bad request" in writer.text()


async def test_handle_headers_may_end_at_eof() -> None:
    callback = _callback_with_future()
    writer = _Writer()

    await callback._handle(
        _Reader([b"GET /callback?code=abc HTTP/1.1\r\n"]),
        writer,
    )

    assert callback._future.result().code == "abc"


async def test_wait_returns_result_and_times_out(monkeypatch) -> None:
    callback = _callback_with_future()
    callback._future.set_result("done")
    assert await callback.wait() == "done"

    monkeypatch.setattr(oauth, "CALLBACK_TIMEOUT_SECONDS", 0.01)
    pending = _callback_with_future()
    with pytest.raises(TimeoutError):
        await pending.wait()


async def test_open_url_prints_and_opens_browser(monkeypatch, capsys) -> None:
    opened: list[str] = []
    monkeypatch.setattr(
        oauth.webbrowser, "open", lambda url: opened.append(url) or True
    )

    await oauth._open_url("https://example.test/auth")

    assert opened == ["https://example.test/auth"]
    out = capsys.readouterr().out
    assert "https://example.test/auth" in out
    assert "Abre esta URL" in out


@pytest.mark.parametrize(
    "error",
    [OSError("no display"), oauth.webbrowser.Error("no browser")],
)
async def test_open_url_handles_browser_error(monkeypatch, capsys, error) -> None:
    import webbrowser

    def fail(_url):
        raise error

    monkeypatch.setattr(oauth.webbrowser, "open", fail)

    await oauth._open_url("https://example.test/auth")

    out = capsys.readouterr().out
    assert "No se pudo abrir el navegador" in out
    assert str(error) in out
    assert isinstance(error, (OSError, webbrowser.Error))


async def test_refuse_callbacks_raise_auth_refusal() -> None:
    with pytest.raises(CredentialsError) as raised:
        await oauth._refuse_authorization("https://example.test")
    assert is_auth_refusal(raised.value)

    with pytest.raises(CredentialsError) as raised_callback:
        await oauth._refuse_callback()
    assert is_auth_refusal(raised_callback.value)


def test_is_auth_refusal_distinguishes_other_errors() -> None:
    assert is_auth_refusal(CredentialsError(REFUSAL)) is True
    assert is_auth_refusal(CredentialsError("otra cosa")) is False
    assert is_auth_refusal(RuntimeError(REFUSAL)) is False


def test_build_provider_and_client_metadata(tmp_path) -> None:
    storage = FileTokenStorage(tmp_path / "oauth.json")

    async def redirect(_url: str) -> None:
        return None

    async def callback():
        return None

    provider = build_provider(storage, redirect, callback)

    context = provider.context
    assert context.server_url == oauth.SERVER_URL
    assert context.storage is storage
    assert context.redirect_handler is redirect
    assert context.callback_handler is callback
    metadata = context.client_metadata
    expected = (
        f"http://{oauth.CALLBACK_HOST}:{oauth.CALLBACK_PORT}{oauth.CALLBACK_PATH}"
    )
    assert [str(uri) for uri in metadata.redirect_uris] == [expected]
    assert metadata.client_name == "Ronin"
    assert metadata.token_endpoint_auth_method == "none"


async def _run_login(path: Path, monkeypatch, *, fail: bool = False):
    events: list[object] = []
    provider_seen: list[object] = []

    class FakeCallback:
        def __init__(self) -> None:
            events.append("callback_init")

        async def start(self) -> None:
            events.append("start")

        async def wait(self):
            events.append("wait")
            return "result"

        async def close(self) -> None:
            events.append("close")

    class FakeHttp:
        async def __aenter__(self):
            events.append("http_enter")
            return self

        async def __aexit__(self, *exc):
            events.append("http_exit")

    transport_obj = object()

    class FakeClient:
        def __init__(self, transport) -> None:
            events.append(("client_init", transport))

        async def __aenter__(self):
            events.append("client_enter")
            return self

        async def __aexit__(self, *exc):
            events.append("client_exit")

        async def list_tools(self):
            events.append("list_tools")
            if fail:
                raise RuntimeError("boom")
            return []

    def fake_http_client(provider):
        provider_seen.append(provider)
        events.append("provider")
        return FakeHttp()

    monkeypatch.setattr(oauth, "LoopbackCallback", FakeCallback)
    monkeypatch.setattr(oauth, "_http_client", fake_http_client)
    monkeypatch.setattr(
        oauth, "streamable_http_client", lambda _url, http_client: transport_obj
    )
    monkeypatch.setattr(oauth, "Client", FakeClient)

    await login(path)
    return events, provider_seen


async def test_login_runs_flow_and_closes_callback(
    tmp_path, monkeypatch, capsys
) -> None:
    path = tmp_path / "oauth.json"

    events, providers = await _run_login(path, monkeypatch)

    assert events == [
        "callback_init",
        "start",
        "provider",
        "http_enter",
        ("client_init", events[4][1]),
        "client_enter",
        "list_tools",
        "client_exit",
        "http_exit",
        "close",
    ]
    assert isinstance(providers[0], oauth.OAuthClientProvider)
    assert f"Login completo. Credenciales en {path}" in capsys.readouterr().out


async def test_login_discards_existing_tokens_for_new_authorization(
    tmp_path, monkeypatch, capsys
) -> None:
    path = tmp_path / "oauth.json"
    write_token(path, access="old-access", refresh="old-refresh")

    _events, providers = await _run_login(path, monkeypatch)

    storage = providers[0].context.storage
    assert storage._tokens is None
    assert storage._previous_tokens is not None
    assert storage._previous_tokens.access_token == "old-access"
    assert "Login completo" in capsys.readouterr().out


async def test_login_closes_callback_when_flow_fails(tmp_path, monkeypatch) -> None:
    path = tmp_path / "oauth.json"

    with pytest.raises(RuntimeError, match="boom"):
        await _run_login(path, monkeypatch, fail=True)


async def test_transport_requires_tokens_after_fresh_check(
    tmp_path, monkeypatch
) -> None:
    async def noop(_path) -> None:
        return None

    monkeypatch.setattr(oauth, "ensure_fresh_token", noop)

    with pytest.raises(CredentialsError, match="no hay credenciales") as raised:
        async with McpTransport(tmp_path / "oauth.json"):
            pass

    assert str(tmp_path / "oauth.json") in str(raised.value)


async def test_transport_exit_skips_missing_resources(tmp_path) -> None:
    transport = McpTransport(tmp_path / "oauth.json")

    await transport.__aexit__(None, None, None)

    events: list[str] = []

    class FakeClient:
        async def __aexit__(self, *exc):
            events.append("client")

    class FakeHttp:
        async def __aexit__(self, *exc):
            events.append("http")

    transport._client = FakeClient()
    transport._http = None
    await transport.__aexit__(None, None, None)
    assert events == ["client"]

    transport._client = None
    transport._http = FakeHttp()
    await transport.__aexit__(None, None, None)
    assert events == ["client", "http"]


class _ToolClient:
    def __init__(self, result) -> None:
        self.result = result
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, tool: str, arguments: dict):
        self.calls.append((tool, arguments))
        return self.result


async def test_call_json_uses_last_nonempty_text_and_returns_payload(tmp_path) -> None:
    result = SimpleNamespace(
        content=[
            SimpleNamespace(text='{"a": 1}'),
            SimpleNamespace(text='{"b": 2}'),
            SimpleNamespace(other="sin texto"),
            SimpleNamespace(text=""),
        ],
        is_error=False,
    )
    client = _ToolClient(result)
    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = client

    payload = await transport.call_json("upwork__search", {"query": "python"})

    assert payload == {"b": 2}
    assert client.calls == [("upwork__search", {"query": "python"})]


async def test_call_json_plain_text_and_empty_content(tmp_path) -> None:
    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = _ToolClient(
        SimpleNamespace(content=[SimpleNamespace(text="no es json")])
    )
    assert await transport.call_json("tool", {}) == {"text": "no es json"}

    transport._client = _ToolClient(SimpleNamespace(content=[]))
    assert await transport.call_json("tool", {}) == {}


async def test_call_json_wraps_non_dict_json(tmp_path) -> None:
    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = _ToolClient(
        SimpleNamespace(content=[SimpleNamespace(text="[1, 2]")])
    )
    assert await transport.call_json("tool", {}) == {"data": [1, 2]}


async def test_list_tools_dumps_published_schemas_with_wire_names(tmp_path) -> None:
    from mcp.types import ListToolsResult, Tool

    class FakeClient:
        def __init__(self, pages: list[ListToolsResult]) -> None:
            self.pages = list(pages)
            self.cursors: list[str | None] = []

        async def list_tools(self, *, cursor: str | None = None) -> ListToolsResult:
            self.cursors.append(cursor)
            return self.pages.pop(0)

    find_jobs = Tool(name="find_jobs", inputSchema={"type": "object"})
    list_accounts = Tool(name="list_accounts", inputSchema={})
    client = FakeClient(
        [ListToolsResult(tools=[find_jobs, list_accounts], next_cursor=None)]
    )
    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = client

    assert await transport.list_tools() == [
        {"name": "find_jobs", "inputSchema": {"type": "object"}},
        {"name": "list_accounts", "inputSchema": {}},
    ]
    assert client.cursors == [None]


async def test_list_tools_follows_next_cursor_until_empty(tmp_path) -> None:
    from mcp.types import ListToolsResult, Tool

    class FakeClient:
        def __init__(self, pages: list[ListToolsResult]) -> None:
            self.pages = list(pages)
            self.cursors: list[str | None] = []

        async def list_tools(self, *, cursor: str | None = None) -> ListToolsResult:
            self.cursors.append(cursor)
            return self.pages.pop(0)

    client = FakeClient(
        [
            ListToolsResult(
                tools=[Tool(name="first", inputSchema={})], next_cursor="page-2"
            ),
            ListToolsResult(
                tools=[Tool(name="second", inputSchema={})], next_cursor="page-3"
            ),
            ListToolsResult(
                tools=[Tool(name="third", inputSchema={})], next_cursor=None
            ),
        ]
    )
    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = client

    assert [tool["name"] for tool in await transport.list_tools()] == [
        "first",
        "second",
        "third",
    ]
    assert client.cursors == [None, "page-2", "page-3"]


async def test_list_tools_stops_on_repeated_cursor(tmp_path) -> None:
    from mcp.types import ListToolsResult, Tool

    class FakeClient:
        def __init__(self, pages: list[ListToolsResult]) -> None:
            self.pages = list(pages)
            self.cursors: list[str | None] = []

        async def list_tools(self, *, cursor: str | None = None) -> ListToolsResult:
            self.cursors.append(cursor)
            return self.pages.pop(0)

    client = FakeClient(
        [
            ListToolsResult(
                tools=[Tool(name="first", inputSchema={})], next_cursor="loop"
            ),
            ListToolsResult(
                tools=[Tool(name="second", inputSchema={})], next_cursor="loop"
            ),
            ListToolsResult(
                tools=[Tool(name="never", inputSchema={})], next_cursor=None
            ),
        ]
    )
    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = client

    assert [tool["name"] for tool in await transport.list_tools()] == [
        "first",
        "second",
    ]
    assert client.cursors == [None, "loop"]


async def test_call_json_raises_tool_error_on_error_result(tmp_path) -> None:
    transport = McpTransport(tmp_path / "oauth.json")
    transport._client = _ToolClient(
        SimpleNamespace(
            content=[SimpleNamespace(text='{"error_code": "BAD"}')],
            is_error=True,
        )
    )

    with pytest.raises(McpToolError) as raised:
        await transport.call_json("tool", {"action": "search"})

    assert raised.value.payload == {"error_code": "BAD"}
    assert "BAD" in str(raised.value)


@pytest.mark.parametrize(
    "tokens",
    [
        {},
        {"expires_in": None},
        {"expires_in": 0},
        {"expires_in": -5},
        {"expires_in": True},
        {"expires_in": "86400"},
    ],
)
def test_expiry_ignores_missing_or_invalid_expires_in(tokens) -> None:
    assert _expiry_from_tokens(Path("/nonexistent/oauth.json"), tokens) is None


def test_expiry_returns_none_when_stat_fails(tmp_path) -> None:
    missing = tmp_path / "missing.json"
    assert _expiry_from_tokens(missing, {"expires_in": 100}) is None


def test_expires_soon_handles_missing_expiry_and_boundaries(tmp_path) -> None:
    storage = FileTokenStorage(tmp_path / "oauth.json")
    assert _expires_soon(storage) is True

    storage._expires_at = 1000.0
    margin = oauth.REFRESH_MARGIN_SECONDS
    assert _expires_soon(storage, now=1000.0 - margin) is True
    assert _expires_soon(storage, now=1000.0 - margin - 1) is False
    assert _expires_soon(storage, now=1000.0 - margin + 1) is True

    storage._expires_at = time.time() + 3600
    assert _expires_soon(storage) is False


def test_token_status_line_minutes_and_expired(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    write_token(path, refresh="r", expires_at=1600)

    assert token_status_line(path, now=1000.0) == "upwork: token vence en 10 min"
    assert token_status_line(path, now=1599.0) == "upwork: token vence en 1 min"
    assert (
        token_status_line(path, now=1600.0)
        == "upwork: token vencido, se renovará en el próximo uso"
    )
    assert (
        token_status_line(path, now=5000.0)
        == "upwork: token vencido, se renovará en el próximo uso"
    )


def test_token_status_line_without_expiry_is_expired(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    write_token(path, refresh="r", expires_in=0)

    assert (
        token_status_line(path, now=1000.0)
        == "upwork: token vencido, se renovará en el próximo uso"
    )


@pytest.mark.parametrize("content", ["{broken", '["not", "object"]'])
def test_token_status_line_invalid_file_is_missing(tmp_path, content) -> None:
    path = tmp_path / "oauth.json"
    path.write_text(content, encoding="utf-8")

    assert (
        token_status_line(path)
        == "upwork: sin refresh token, ejecuta `uv run ronin login upwork`"
    )


def test_stored_access_token_handles_missing_invalid_and_empty(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    assert stored_access_token(path) is None

    path.write_text("{broken", encoding="utf-8")
    assert stored_access_token(path) is None

    path.write_text(json.dumps({"client_info": {"client_id": "c"}}), encoding="utf-8")
    assert stored_access_token(path) is None

    write_token(path, access="access-1")
    assert stored_access_token(path) == "access-1"


async def test_acquire_file_lock_closes_fd_when_flock_fails(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "oauth.json"
    closed: list[int] = []
    real_close = os.close

    def spy_close(fd):
        closed.append(fd)
        return real_close(fd)

    def boom(_fd, _operation):
        raise OSError("flock failed")

    monkeypatch.setattr(oauth.fcntl, "flock", boom)
    monkeypatch.setattr(oauth.os, "close", spy_close)

    with pytest.raises(OSError, match="flock failed"):
        await oauth._acquire_file_lock(path)

    assert closed
    assert path.with_name(path.name + ".lock").exists()


async def test_ensure_fresh_token_missing_file_raises(tmp_path) -> None:
    path = tmp_path / "missing.json"

    with pytest.raises(CredentialsError, match="ronin login upwork") as raised:
        await ensure_fresh_token(path)

    assert str(path) in str(raised.value)


async def test_force_refresh_skips_when_another_process_already_refreshed(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "oauth.json"
    write_token(
        path,
        access="access-current",
        refresh="refresh-old",
        expires_at=int(time.time()) + 3600,
        endpoint=TOKEN_ENDPOINT,
    )

    def no_http(*_args, **_kwargs):
        raise AssertionError("no debe refrescar")

    monkeypatch.setattr(oauth.httpx2, "AsyncClient", no_http)

    await ensure_fresh_token(path, force=True, current_access="access-stale")

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-current"


async def test_force_refresh_refreshes_when_access_token_matches(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "oauth.json"
    write_token(
        path,
        access="access-old",
        refresh="refresh-old",
        expires_at=int(time.time()) + 3600,
        endpoint=TOKEN_ENDPOINT,
    )
    http = TokenHttp()
    http.install(monkeypatch)

    await ensure_fresh_token(path, force=True, current_access="access-old")

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-new"
    assert http.urls.count(TOKEN_ENDPOINT) == 1
    assert WELL_KNOWN not in http.urls


async def test_force_refresh_without_current_access_refreshes(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "oauth.json"
    write_token(
        path,
        access="access-old",
        refresh="refresh-old",
        expires_at=int(time.time()) + 3600,
        endpoint=TOKEN_ENDPOINT,
    )
    http = TokenHttp()
    http.install(monkeypatch)

    await ensure_fresh_token(path, force=True)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-new"
    assert http.urls.count(TOKEN_ENDPOINT) == 1


async def test_expired_token_without_refresh_raises_session_expired(tmp_path) -> None:
    path = tmp_path / "oauth.json"
    write_token(
        path,
        refresh=None,
        expires_at=int(time.time()) - 10,
        endpoint=TOKEN_ENDPOINT,
    )

    with pytest.raises(CredentialsError) as raised:
        await ensure_fresh_token(path)

    assert str(raised.value) == oauth.SESSION_EXPIRED_MESSAGE


async def test_refresh_without_client_info_raises_session_expired(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "oauth.json"
    write_token(
        path,
        expires_at=int(time.time()) - 10,
        endpoint=TOKEN_ENDPOINT,
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("client_info")
    path.write_text(json.dumps(raw), encoding="utf-8")
    http = TokenHttp()
    http.install(monkeypatch)

    with pytest.raises(CredentialsError) as raised:
        await ensure_fresh_token(path)

    assert str(raised.value) == oauth.SESSION_EXPIRED_MESSAGE
    assert http.urls == []


class _RefreshStorage:
    def __init__(self, client_info, tokens) -> None:
        self._client_info = client_info
        self._tokens = tokens

    async def get_client_info(self):
        return self._client_info

    async def get_tokens(self):
        return self._tokens


@pytest.mark.parametrize(
    ("client_info", "tokens"),
    [
        (None, OAuthToken(access_token="a", refresh_token="r", token_type="Bearer")),
        (
            SimpleNamespace(client_id=""),
            OAuthToken(access_token="a", refresh_token="r", token_type="Bearer"),
        ),
        (
            SimpleNamespace(client_id="c"),
            None,
        ),
        (
            SimpleNamespace(client_id="c"),
            OAuthToken(access_token="a", token_type="Bearer"),
        ),
    ],
)
async def test_refresh_tokens_requires_client_info_and_refresh_token(
    client_info, tokens
) -> None:
    storage = _RefreshStorage(client_info, tokens)

    with pytest.raises(CredentialsError) as raised:
        await oauth._refresh_tokens(storage)

    assert str(raised.value) == oauth.SESSION_EXPIRED_MESSAGE


@pytest.mark.parametrize(
    "metadata_payload",
    [
        {"issuer": "https://mcp.upwork.com"},
        ["not", "an", "object"],
        {"token_endpoint": ""},
        {"token_endpoint": 123},
    ],
)
async def test_refresh_metadata_without_valid_token_endpoint_fails(
    tmp_path, monkeypatch, metadata_payload
) -> None:
    path = tmp_path / "oauth.json"
    write_token(path, expires_at=int(time.time()) - 10)
    seen: list[str] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(200, json=metadata_payload)

    _install_http(monkeypatch, handler)

    with pytest.raises(RuntimeError, match="token_endpoint"):
        await ensure_fresh_token(path)

    assert seen == [WELL_KNOWN]


@pytest.mark.parametrize(
    "body",
    [
        {"expires_in": 100},
        {"access_token": ""},
        {"access_token": 123},
        ["not", "an", "object"],
    ],
)
async def test_refresh_invalid_token_payload_keeps_old_tokens(
    tmp_path, monkeypatch, body
) -> None:
    path = tmp_path / "oauth.json"
    write_token(
        path,
        access="access-old",
        expires_at=int(time.time()) - 10,
        endpoint=TOKEN_ENDPOINT,
    )
    urls: list[str] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        urls.append(str(request.url))
        return httpx2.Response(200, json=body)

    _install_http(monkeypatch, handler)

    with pytest.raises(RuntimeError, match="respuesta de token inválida"):
        await ensure_fresh_token(path)

    assert urls == [TOKEN_ENDPOINT]
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-old"


async def test_refresh_server_error_propagates_and_keeps_old_tokens(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "oauth.json"
    write_token(
        path,
        access="access-old",
        expires_at=int(time.time()) - 10,
        endpoint=TOKEN_ENDPOINT,
    )

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"error": "unavailable"})

    _install_http(monkeypatch, handler)

    with pytest.raises(httpx2.HTTPStatusError):
        await ensure_fresh_token(path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-old"
