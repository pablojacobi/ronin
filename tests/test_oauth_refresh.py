"""La sesión de Upwork se renueva sola: caducidad, refresh y un solo aviso."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import stat
import time
from pathlib import Path
from urllib.parse import parse_qs

import httpx2
import pytest

from ronin.db import Database
from ronin.portals.upwork.client import UpworkAuthError, UpworkClient, UpworkError
from ronin.portals.upwork.oauth import (
    CredentialsError,
    FileTokenStorage,
    McpToolError,
    McpTransport,
    OAuthToken,
    ensure_fresh_token,
)
from ronin.preflight import run_check
from tests.conftest import build_env
from tests.test_deploy import _valid_config

WELL_KNOWN = "https://mcp.upwork.com/.well-known/oauth-authorization-server"
TOKEN_ENDPOINT = "https://www.upwork.com/api/v3/oauth2/token"
BAD_TOKEN_ENDPOINT = "https://mcp.upwork.com/token"
REFUSAL = "no hay credenciales utilizables; ejecuta `uv run ronin login upwork`"
AUTH_ALERT = (
    "La sesión de Upwork venció y no se pudo renovar sola. "
    "Hay que volver a iniciar sesión con `uv run ronin login upwork`. "
    "Mientras tanto no busco ni envío nada en Upwork."
)
CLIENT_SECRET = "secret-should-not-be-sent"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def write_token(
    path: Path,
    *,
    access: str = "access-old",
    refresh: str | None = "refresh-old",
    expires_in: int = 86400,
    expires_at: int | None = None,
    endpoint: str | None = None,
) -> None:
    tokens: dict[str, object] = {
        "access_token": access,
        "expires_in": expires_in,
        "token_type": "Bearer",
    }
    if refresh is not None:
        tokens["refresh_token"] = refresh
    if expires_at is not None:
        tokens["expires_at"] = expires_at
    payload: dict[str, object] = {
        "client_info": {
            "client_id": "client-public",
            "token_endpoint_auth_method": "none",
            "client_secret": CLIENT_SECRET,
        },
        "tokens": tokens,
    }
    if endpoint is not None:
        payload["token_endpoint"] = endpoint
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)


def _metadata() -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "issuer": "https://www.upwork.com",
            "authorization_endpoint": (
                "https://www.upwork.com/ab/account-security/oauth2/authorize"
            ),
            "token_endpoint": TOKEN_ENDPOINT,
            "token_endpoint_auth_methods_supported": ["none"],
        },
    )


def _token_response(*, rotate: bool) -> httpx2.Response:
    body: dict[str, object] = {
        "access_token": "access-new",
        "expires_in": 86400,
        "token_type": "Bearer",
    }
    if rotate:
        body["refresh_token"] = "refresh-rotated"
    return httpx2.Response(200, json=body)


class TokenHttp:
    def __init__(self, *, rotate: bool = True, status: int | None = None) -> None:
        self.rotate = rotate
        self.status = status
        self.urls: list[str] = []
        self.bodies: list[str] = []
        self.network_error = False
        self.delay = 0.0

    def install(self, monkeypatch) -> None:
        import ronin.portals.upwork.oauth as oauth

        transport = httpx2.MockTransport(self._handle)
        original = oauth.httpx2.AsyncClient

        def factory(*args, **kwargs):
            kwargs["transport"] = transport
            return original(*args, **kwargs)

        monkeypatch.setattr(oauth.httpx2, "AsyncClient", factory)

        class Dummy:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        monkeypatch.setattr(oauth, "Client", Dummy)
        monkeypatch.setattr(oauth, "streamable_http_client", lambda *a, **k: Dummy())

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.delay:
            await asyncio.sleep(self.delay)
        url = str(request.url)
        self.urls.append(url)
        if self.network_error:
            raise httpx2.ConnectError("sin red")
        if url == WELL_KNOWN:
            return _metadata()
        if url == TOKEN_ENDPOINT:
            self.bodies.append(request.content.decode())
            if self.status is not None:
                return httpx2.Response(self.status, json={"error": "invalid_grant"})
            return _token_response(rotate=self.rotate)
        return httpx2.Response(404, json={"error": "not_found"})


async def _enter(path: Path) -> None:
    async with McpTransport(path):
        return None


def _client(tmp_path: Path) -> UpworkClient:
    return UpworkClient(
        db=Database(tmp_path / "db.sqlite3"),
        oauth_path=tmp_path / "upwork-oauth.json",
        org_uid="ORG",
    )


def _patch_transport(monkeypatch, call_json):
    import ronin.portals.upwork.client as client_mod

    class Stub:
        def __init__(self, oauth_path: Path) -> None:
            self.oauth_path = oauth_path

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call_json(self, tool: str, arguments: dict) -> dict:
            return await call_json(tool, arguments)

    monkeypatch.setattr(client_mod, "McpTransport", Stub)


async def test_save_persists_expires_at_and_keeps_mode_600(tmp_path) -> None:
    path = tmp_path / "upwork-oauth.json"
    storage = FileTokenStorage(path)
    before = time.time()
    await storage.set_tokens(
        OAuthToken(
            access_token="access-old",
            refresh_token="refresh-old",
            expires_in=86400,
            token_type="Bearer",
        )
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    expires_at = raw["tokens"]["expires_at"]
    assert before + 86400 - 5 <= expires_at <= time.time() + 86400 + 5
    assert _mode(path) == 0o600
    loaded = FileTokenStorage(path)
    assert (await loaded.get_tokens()).refresh_token == "refresh-old"


def test_old_file_without_expires_at_is_estimated_from_mtime(
    tmp_path, monkeypatch, capsys
) -> None:
    _config, data = _valid_config(tmp_path, monkeypatch)
    path = data / "upwork-oauth.json"
    write_token(path)
    remaining = 23 * 3600 + 1800
    mtime = time.time() - (86400 - remaining)
    os.utime(path, (mtime, mtime))

    assert run_check() == 0
    assert "upwork: token vence en 23 h" in capsys.readouterr().out


async def test_estimated_near_expiry_refreshes_before_use(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path)
    os.utime(path, (time.time() - (86400 - 300),) * 2)
    http = TokenHttp()
    http.install(monkeypatch)

    await _enter(path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["refresh_token"] == "refresh-rotated"
    assert raw["tokens"]["expires_at"] > time.time() + 80000
    assert _mode(path) == 0o600


def test_check_reports_expiry_without_network(tmp_path, monkeypatch, capsys) -> None:
    import ronin.portals.upwork.oauth as oauth

    def factory(*args, **kwargs):
        raise AssertionError("check no debe usar la red")

    monkeypatch.setattr(oauth.httpx2, "AsyncClient", factory)
    _config, data = _valid_config(tmp_path, monkeypatch)
    path = data / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) + 23 * 3600 + 1800)

    assert run_check() == 0
    assert "upwork: token vence en 23 h" in capsys.readouterr().out

    write_token(path, expires_at=int(time.time()) - 30)
    assert run_check() == 0
    assert "upwork: token vencido, se renovará en el próximo uso" in (
        capsys.readouterr().out
    )

    write_token(path, refresh=None, expires_at=int(time.time()) + 86400)
    assert run_check() == 0
    assert (
        "upwork: sin refresh token, ejecuta `uv run ronin login upwork`"
        in capsys.readouterr().out
    )

    path.unlink()
    assert run_check() == 0
    assert (
        "upwork: sin refresh token, ejecuta `uv run ronin login upwork`"
        in capsys.readouterr().out
    )


async def test_near_expiry_refreshes_caches_endpoint_and_rotates(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) + 5 * 60)
    http = TokenHttp()
    http.install(monkeypatch)

    await _enter(path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-new"
    assert raw["tokens"]["refresh_token"] == "refresh-rotated"
    assert raw["token_endpoint"] == TOKEN_ENDPOINT
    assert raw["tokens"]["expires_at"] > time.time() + 80000
    assert _mode(path) == 0o600
    assert http.bodies
    body = http.bodies[0]
    form = parse_qs(body)
    assert form["grant_type"] == ["refresh_token"]
    assert form["client_id"] == ["client-public"]
    assert "client_secret" not in form
    assert CLIENT_SECRET not in body
    assert "resource" not in form
    assert BAD_TOKEN_ENDPOINT not in http.urls
    assert WELL_KNOWN in http.urls
    assert http.urls.count(TOKEN_ENDPOINT) == 1

    raw["tokens"]["expires_at"] = int(time.time()) + 60
    path.write_text(json.dumps(raw), encoding="utf-8")
    path.chmod(0o600)
    await _enter(path)

    assert http.urls.count(WELL_KNOWN) == 1
    assert http.urls.count(TOKEN_ENDPOINT) == 2
    assert BAD_TOKEN_ENDPOINT not in http.urls
    lock = path.with_name(path.name + ".lock")
    assert lock.exists()
    assert _mode(lock) == 0o600
    assert _mode(path) == 0o600


async def test_valid_token_is_not_refreshed(tmp_path, monkeypatch) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) + 23 * 3600, endpoint=TOKEN_ENDPOINT)
    http = TokenHttp()
    http.install(monkeypatch)

    await _enter(path)

    assert http.urls == []
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["refresh_token"] == "refresh-old"
    assert _mode(path) == 0o600


async def test_refresh_keeps_previous_refresh_token_when_omitted(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) + 60, endpoint=TOKEN_ENDPOINT)
    http = TokenHttp(rotate=False)
    http.install(monkeypatch)

    await _enter(path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-new"
    assert raw["tokens"]["refresh_token"] == "refresh-old"
    assert WELL_KNOWN not in http.urls


async def test_refusal_refreshes_once_and_retries_confirm(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) + 23 * 3600, endpoint=TOKEN_ENDPOINT)
    http = TokenHttp()
    http.install(monkeypatch)
    calls = {"n": 0}

    async def call_json(tool: str, arguments: dict) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            raise CredentialsError(REFUSAL)
        if calls["n"] > 2:
            raise AssertionError("segundo reintento")
        return {"ok": True}

    _patch_transport(monkeypatch, call_json)
    client = _client(tmp_path)

    result = await client.confirm_proposal(preview_id="pv-1", telegram_user_id=7)

    assert result == {"ok": True}
    assert calls["n"] == 2
    assert http.urls.count(TOKEN_ENDPOINT) == 1
    assert BAD_TOKEN_ENDPOINT not in http.urls
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["refresh_token"] == "refresh-rotated"
    assert _mode(path) == 0o600


async def test_second_refusal_does_not_retry_again(tmp_path, monkeypatch) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) + 23 * 3600, endpoint=TOKEN_ENDPOINT)
    http = TokenHttp()
    http.install(monkeypatch)
    calls = {"n": 0}

    async def call_json(tool: str, arguments: dict) -> dict:
        calls["n"] += 1
        raise CredentialsError(REFUSAL)

    _patch_transport(monkeypatch, call_json)
    client = _client(tmp_path)

    with pytest.raises(UpworkAuthError):
        await client.search_jobs({"query": "python"})

    assert calls["n"] == 2
    assert http.urls.count(TOKEN_ENDPOINT) == 1


@pytest.mark.parametrize(
    "error",
    [
        McpToolError({"error_code": "BAD_REQUEST", "message": "nope"}),
        TimeoutError("timed out"),
    ],
)
async def test_tool_and_network_errors_do_not_refresh(
    tmp_path, monkeypatch, error
) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) + 23 * 3600, endpoint=TOKEN_ENDPOINT)
    http = TokenHttp()
    http.install(monkeypatch)
    calls = {"n": 0}

    async def call_json(tool: str, arguments: dict) -> dict:
        calls["n"] += 1
        raise error

    from ronin.portals.upwork import client as client_mod

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(client_mod.asyncio, "sleep", _no_sleep)
    _patch_transport(monkeypatch, call_json)
    client = _client(tmp_path)

    with pytest.raises(UpworkError) as raised:
        await client.search_jobs({"query": "python"})

    assert not isinstance(raised.value, UpworkAuthError)
    expected = (
        1
        if isinstance(error, McpToolError)
        else 1 + len(client_mod.NETWORK_BACKOFF_SECONDS)
    )
    assert calls["n"] == expected
    assert http.urls == []


async def test_invalid_grant_raises_relogin_error_once(tmp_path, monkeypatch) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) - 10)
    http = TokenHttp(status=400)
    http.install(monkeypatch)
    client = _client(tmp_path)

    with pytest.raises(UpworkAuthError) as raised:
        await client.search_jobs({"query": "python"})

    cause = raised.value.__cause__
    assert isinstance(cause, CredentialsError)
    text = str(cause)
    assert "venció" in text
    assert "no se pudo renovar" in text
    assert "ronin login upwork" in text
    assert http.urls.count(TOKEN_ENDPOINT) == 1
    assert BAD_TOKEN_ENDPOINT not in http.urls
    assert WELL_KNOWN in http.urls


async def test_refresh_network_error_is_not_an_auth_alert(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    env = build_env(tmp_path)
    path = env.settings.oauth_path
    write_token(path, expires_at=int(time.time()) - 10)
    http = TokenHttp()
    http.network_error = True
    http.install(monkeypatch)
    env.service.upwork = UpworkClient(db=env.db, oauth_path=path, org_uid="ORG")
    env.service.searches = [{"name": "python", "query": "python"}]
    env.service.sources = {}
    env.settings.telegram_bot_token = "123456:test-token"
    env.settings.telegram_chat_id = 123
    application = telegram_bot.build_application(env.settings, env.service)
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    run_search = next(
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_search"
    )
    ctx = type(
        "Ctx",
        (),
        {"application": application, "job_queue": application.job_queue},
    )()
    await run_search.callback(ctx)

    assert AUTH_ALERT not in sent
    assert not any("Búsqueda falló" in message for message in sent)
    assert "con error" in (env.service.last_search_summary or "")
    assert env.db.get_kv("auth_notified") != "1"
    assert http.urls
    assert BAD_TOKEN_ENDPOINT not in http.urls
    assert any(url in {WELL_KNOWN, TOKEN_ENDPOINT} for url in http.urls)


async def test_second_process_does_not_refresh_a_fresh_token(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(path, expires_at=int(time.time()) - 10)
    http = TokenHttp()
    http.install(monkeypatch)
    real_flock = fcntl.flock
    written = {"done": False}

    def wrapped(fd, operation) -> None:
        real_flock(fd, operation)
        if operation & fcntl.LOCK_EX and not written["done"]:
            written["done"] = True
            write_token(
                path,
                access="access-other",
                refresh="refresh-other",
                expires_at=int(time.time()) + 20 * 3600,
                endpoint=TOKEN_ENDPOINT,
            )

    monkeypatch.setattr(fcntl, "flock", wrapped)

    await _enter(path)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tokens"]["access_token"] == "access-other"
    assert raw["tokens"]["refresh_token"] == "refresh-other"
    assert http.urls == []
    lock = path.with_name(path.name + ".lock")
    assert lock.exists()
    assert _mode(lock) == 0o600
    assert _mode(path) == 0o600


async def test_invalid_grant_alerts_once_and_resets_after_success(
    tmp_path, monkeypatch
) -> None:
    from ronin import telegram_bot

    env = build_env(tmp_path)
    path = env.settings.oauth_path
    write_token(path, expires_at=int(time.time()) - 10)
    http = TokenHttp(status=401)
    http.install(monkeypatch)
    real = UpworkClient(db=env.db, oauth_path=path, org_uid="ORG")
    env.service.searches = [{"name": "python", "query": "python"}]
    env.service.sources = {}
    env.settings.telegram_bot_token = "123456:test-token"
    env.settings.telegram_chat_id = 123
    application = telegram_bot.build_application(env.settings, env.service)
    sent: list[str] = []

    async def fake_send(self, text: str, buttons=None) -> None:
        sent.append(text)

    monkeypatch.setattr(telegram_bot.TelegramNotifier, "send", fake_send)
    run_search = next(
        job
        for job in application.job_queue.jobs()
        if job.callback.__name__ == "run_search"
    )
    ctx = type(
        "Ctx", (), {"application": application, "job_queue": application.job_queue}
    )()

    env.service.upwork = real
    await run_search.callback(ctx)
    await run_search.callback(ctx)
    assert sent.count(AUTH_ALERT) == 1

    env.service.upwork = env.upwork
    env.mcp.responses[("find_jobs", "search")] = {"jobs": []}
    await run_search.callback(ctx)
    assert sent.count(AUTH_ALERT) == 1

    env.service.upwork = real
    await run_search.callback(ctx)
    assert sent.count(AUTH_ALERT) == 2


async def test_concurrent_refresh_does_not_block_the_loop(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "upwork-oauth.json"
    write_token(
        path,
        expires_at=int(time.time()) + 60,
        endpoint=TOKEN_ENDPOINT,
    )
    http = TokenHttp()
    http.delay = 0.05
    http.install(monkeypatch)

    async def both() -> None:
        await asyncio.gather(
            ensure_fresh_token(path),
            ensure_fresh_token(path),
        )

    await asyncio.wait_for(both(), timeout=30)
    assert http.urls.count(TOKEN_ENDPOINT) == 1
