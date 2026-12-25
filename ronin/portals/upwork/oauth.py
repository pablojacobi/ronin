"""OAuth de Upwork con vuelta a un servidor local (loopback)."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import tempfile
import time
import webbrowser
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx2
from mcp import Client
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, OAuthFlowError
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)

from ...errors import BilingualError, ConfigError
from ...i18n import Language, command, tr
from ...private_files import private_dir
from ...reading import read_text, reading

_LOGIN = command("login upwork")
SERVER_URL = "https://mcp.upwork.com/mcp"
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 48765
CALLBACK_PATH = "/callback"
CALLBACK_TIMEOUT_SECONDS = 600
REFRESH_MARGIN_SECONDS = 10 * 60
MAX_TOOL_PAGES = 10
SESSION_EXPIRED_MESSAGE = (
    "La sesión de Upwork venció y no se pudo renovar. "
    f"Hay que ejecutar `{_LOGIN}` (navegador y aprobación manual)."
)
_SESSION_EXPIRED_EN = (
    "The Upwork session expired and could not be renewed. "
    f"Run `{_LOGIN}` (browser and manual approval)."
)
_REFUSAL_MESSAGE = f"no hay credenciales utilizables; ejecuta `{_LOGIN}`"
_REFUSAL_EN = f"there are no usable credentials; run `{_LOGIN}`"

_SPANISH = Language("es")


class CredentialsError(BilingualError):
    pass


def is_auth_refusal(exc: BaseException) -> bool:
    return isinstance(exc, CredentialsError) and _REFUSAL_MESSAGE in str(exc)


class CallbackPortError(BilingualError):
    pass


def _atomic_write_private(path: Path, data: bytes) -> None:
    private_dir(path.parent)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


class FileTokenStorage:
    """TokenStorage respaldado por un JSON privado."""

    def __init__(self, path: Path, *, discard_existing_tokens: bool = False) -> None:
        self.path = path
        self._tokens: OAuthToken | None = None
        self._client_info: OAuthClientInformationFull | None = None
        self._previous_tokens: OAuthToken | None = None
        self._expires_at: float | None = None
        self._token_endpoint: str | None = None
        self._load()
        if discard_existing_tokens:
            self._previous_tokens = self._tokens
            self._tokens = None

    @property
    def expires_at(self) -> float | None:
        return self._expires_at

    @property
    def token_endpoint(self) -> str | None:
        return self._token_endpoint

    def _load(self) -> None:
        try:
            text = read_text(self.path)
            with reading(self.path):
                os.chmod(self.path, 0o600)
        except FileNotFoundError:
            return
        except ConfigError as exc:
            raise CredentialsError(str(exc), exc.en) from exc
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            # Sin la causa: lleva dentro el texto del archivo.
            raise CredentialsError(
                f"{self.path} no es un JSON válido",
                f"{self.path} is not valid JSON",
            ) from None
        if not isinstance(raw, dict):
            raise CredentialsError(
                f"{self.path} no contiene un objeto JSON",
                f"{self.path} does not contain a JSON object",
            )
        endpoint = raw.get("token_endpoint")
        if isinstance(endpoint, str) and endpoint:
            self._token_endpoint = endpoint
        raw_tokens = raw.get("tokens")
        try:
            if raw.get("client_info"):
                self._client_info = OAuthClientInformationFull.model_validate(
                    raw["client_info"]
                )
            if isinstance(raw_tokens, dict):
                self._tokens = OAuthToken.model_validate(raw_tokens)
                self._expires_at = _expiry_from_tokens(self.path, raw_tokens)
        except ValueError:
            # Sin la causa: su texto muestra los valores del archivo.
            raise CredentialsError(
                f"{self.path} no trae credenciales válidas",
                f"{self.path} has no valid credentials",
            ) from None

    def _save(self) -> None:
        payload: dict[str, object] = {}
        if self._client_info is not None:
            payload["client_info"] = self._client_info.model_dump(
                mode="json", exclude_none=True
            )
        tokens = self._tokens or self._previous_tokens
        if tokens is not None:
            dumped = tokens.model_dump(mode="json", exclude_none=True)
            if self._expires_at is not None:
                dumped["expires_at"] = int(self._expires_at)
            payload["tokens"] = dumped
        if self._token_endpoint:
            payload["token_endpoint"] = self._token_endpoint
        data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        _atomic_write_private(self.path, data)

    async def get_tokens(self) -> OAuthToken | None:
        return self._tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._tokens = tokens
        if tokens.expires_in is not None and tokens.expires_in > 0:
            self._expires_at = time.time() + tokens.expires_in
        else:
            self._expires_at = None
        self._save()

    def set_token_endpoint(self, endpoint: str) -> None:
        self._token_endpoint = endpoint
        self._save()

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self._client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._client_info = client_info
        self._save()


class LoopbackCallback:
    def __init__(
        self,
        host: str = CALLBACK_HOST,
        port: int = CALLBACK_PORT,
        path: str = CALLBACK_PATH,
    ) -> None:
        self.host = host
        self.port = port
        self.path = path
        self._server: asyncio.AbstractServer | None = None
        self._future: asyncio.Future[AuthorizationCodeResult] | None = None

    async def start(self) -> None:
        self._future = asyncio.get_running_loop().create_future()
        try:
            self._server = await asyncio.start_server(
                self._handle, self.host, self.port
            )
        except OSError as exc:
            raise CallbackPortError(
                f"No se pudo abrir el puerto {self.port}, que hace falta para iniciar "
                "sesión en Upwork; lo más probable es que otro proceso lo esté usando. "
                f"Cierra ese proceso y repite `{_LOGIN}`.",
                f"Port {self.port}, needed to sign in to Upwork, could not be opened; "
                "most likely another process is using it. "
                f"Close that process and run `{_LOGIN}` again.",
            ) from exc

    async def wait(self) -> AuthorizationCodeResult:
        if self._future is None:
            raise RuntimeError("servidor de callback no iniciado")
        return await asyncio.wait_for(self._future, CALLBACK_TIMEOUT_SECONDS)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = await reader.readline()
            parts = request_line.decode("latin-1").split()
            if len(parts) < 2:
                await self._respond(writer, 400, "Bad request")
                return
            target = parts[1]
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
            parsed = urlparse(target)
            if parsed.path != self.path:
                await self._respond(writer, 404, "Not found")
                return
            params = parse_qs(parsed.query)
            if self._future is None or self._future.done():
                await self._respond(writer, 200, "Callback already handled.")
                return
            if "error" in params:
                description = params.get(
                    "error_description", params.get("error", ["unknown error"])
                )[0]
                self._future.set_exception(RuntimeError(description))
                await self._respond(writer, 400, "Authorization failed.")
                return
            code = params.get("code", [None])[0]
            if not code:
                self._future.set_exception(RuntimeError("callback sin code"))
                await self._respond(writer, 400, "Missing authorization code.")
                return
            self._future.set_result(
                AuthorizationCodeResult(
                    code=code,
                    state=params.get("state", [None])[0],
                    iss=params.get("iss", [None])[0],
                )
            )
            await self._respond(
                writer, 200, "Login complete. You can close this window."
            )
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _respond(
        self, writer: asyncio.StreamWriter, status: int, message: str
    ) -> None:
        body = (
            f'<!doctype html><meta charset="utf-8"><title>Ronin</title><p>{message}</p>'
        ).encode()
        reason = "OK" if status == 200 else "Error"
        headers = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        writer.write(headers + body)
        await writer.drain()


def client_metadata() -> OAuthClientMetadata:
    return OAuthClientMetadata(
        client_name="Ronin",
        redirect_uris=[f"http://{CALLBACK_HOST}:{CALLBACK_PORT}{CALLBACK_PATH}"],
        application_type="native",
        token_endpoint_auth_method="none",
    )


def build_provider(
    storage: FileTokenStorage, redirect_handler, callback_handler
) -> OAuthClientProvider:
    return OAuthClientProvider(
        server_url=SERVER_URL,
        client_metadata=client_metadata(),
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )


async def _open_url(url: str, language: Language = _SPANISH) -> None:
    print(
        tr(
            language,
            "Abre esta URL para autorizar Ronin (el navegador puede abrirse solo):",
            "Open this URL to authorize Ronin (the browser may open by itself):",
        )
    )
    print(url)
    try:
        await asyncio.to_thread(webbrowser.open, url)
    except (OSError, webbrowser.Error) as exc:
        failed = tr(
            language,
            "No se pudo abrir el navegador",
            "Could not open the browser",
        )
        print(f"{failed}: {exc}")


async def _refuse_authorization(_url: str) -> None:
    raise CredentialsError(_REFUSAL_MESSAGE, _REFUSAL_EN)


async def _refuse_callback() -> AuthorizationCodeResult:
    raise CredentialsError(_REFUSAL_MESSAGE, _REFUSAL_EN)


def _http_client(provider: OAuthClientProvider) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        auth=provider,
        timeout=httpx2.Timeout(30.0, read=300.0),
        follow_redirects=False,
    )


async def login(oauth_path: Path, language: Language = _SPANISH) -> None:
    storage = FileTokenStorage(oauth_path, discard_existing_tokens=True)
    callback = LoopbackCallback()
    await callback.start()
    provider = build_provider(
        storage, partial(_open_url, language=language), callback.wait
    )
    try:
        async with _http_client(provider) as http_client:
            transport = streamable_http_client(SERVER_URL, http_client=http_client)
            async with Client(transport) as client:
                await client.list_tools()
    finally:
        await callback.close()
    done = tr(
        language,
        "Login completo. Credenciales en",
        "Login complete. Credentials in",
    )
    print(f"{done} {oauth_path}")


class McpTransport:
    """Transporte real contra el servidor MCP de Upwork."""

    def __init__(self, oauth_path: Path) -> None:
        self.oauth_path = oauth_path
        self._storage: FileTokenStorage | None = None
        self._http = None
        self._client = None

    async def __aenter__(self) -> McpTransport:
        await ensure_fresh_token(self.oauth_path)
        self._storage = FileTokenStorage(self.oauth_path)
        if await self._storage.get_tokens() is None:
            raise CredentialsError(
                f"no hay credenciales en {self.oauth_path}; ejecuta `{_LOGIN}`",
                f"there are no credentials in {self.oauth_path}; run `{_LOGIN}`",
            )
        provider = build_provider(
            self._storage, _refuse_authorization, _refuse_callback
        )
        self._http = _http_client(provider)
        await self._http.__aenter__()
        transport = streamable_http_client(SERVER_URL, http_client=self._http)
        self._client = Client(transport)
        await self._client.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._client is not None:
            await self._client.__aexit__(exc_type, exc, tb)
        if self._http is not None:
            await self._http.__aexit__(exc_type, exc, tb)

    async def list_tools(self) -> list[dict]:
        """Lista las herramientas publicadas, sin llamar ninguna."""
        tools: list[dict] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(MAX_TOOL_PAGES):
            result = await self._client.list_tools(cursor=cursor)
            tools.extend(
                tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                for tool in result.tools
            )
            cursor = result.next_cursor
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        return tools

    async def call_json(self, tool: str, arguments: dict) -> dict:
        result = await self._client.call_tool(tool, arguments)
        text = ""
        for item in result.content:
            text = getattr(item, "text", "") or text
        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError:
            payload = {"text": text}
        if getattr(result, "is_error", False):
            raise McpToolError(payload)
        return payload if isinstance(payload, dict) else {"data": payload}


class McpToolError(RuntimeError):
    def __init__(self, payload: dict) -> None:
        super().__init__(json.dumps(payload)[:500])
        self.payload = payload


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _expiry_from_tokens(path: Path, raw_tokens: dict) -> float | None:
    stored = _number(raw_tokens.get("expires_at"))
    if stored is not None:
        return stored
    expires_in = _number(raw_tokens.get("expires_in"))
    if expires_in is None or expires_in <= 0:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    return mtime + expires_in


def _expires_soon(storage: FileTokenStorage, *, now: float | None = None) -> bool:
    if storage.expires_at is None:
        return True
    current = time.time() if now is None else now
    return storage.expires_at - current <= REFRESH_MARGIN_SECONDS


def _metadata_url() -> str:
    parsed = urlparse(SERVER_URL)
    return f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-authorization-server"


def token_status_line(path: Path, *, now: float | None = None) -> str:
    missing = f"upwork: sin refresh token, ejecuta `{_LOGIN}`"
    try:
        storage = FileTokenStorage(path)
    except CredentialsError:
        return missing
    tokens = storage._tokens
    if tokens is None or not tokens.refresh_token:
        return missing
    current = time.time() if now is None else now
    if storage.expires_at is None or storage.expires_at <= current:
        return "upwork: token vencido, se renovará en el próximo uso"
    remaining = storage.expires_at - current
    hours = int(remaining // 3600)
    if hours >= 1:
        return f"upwork: token vence en {hours} h"
    minutes = max(1, int(remaining // 60))
    return f"upwork: token vence en {minutes} min"


def stored_access_token(path: Path) -> str | None:
    try:
        storage = FileTokenStorage(path)
    except CredentialsError:
        return None
    tokens = storage._tokens
    if tokens is None:
        return None
    return tokens.access_token


_process_lock: asyncio.Lock | None = None


def _process_refresh_lock() -> asyncio.Lock:
    global _process_lock
    if _process_lock is None:
        _process_lock = asyncio.Lock()
    return _process_lock


async def _acquire_file_lock(path: Path) -> int:
    lock_path = path.with_name(f"{path.name}.lock")
    private_dir(lock_path.parent)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        # Upwork rota el refresh token: dos procesos no pueden renovar el mismo.
        # El flock no puede bloquear el event loop: otra corrutina espera este hilo.
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release_file_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


async def ensure_fresh_token(
    path: Path,
    *,
    force: bool = False,
    current_access: str | None = None,
) -> None:
    async with _process_refresh_lock():
        fd = await _acquire_file_lock(path)
        try:
            storage = FileTokenStorage(path)
            tokens = await storage.get_tokens()
            if tokens is None:
                raise CredentialsError(
                    f"no hay credenciales en {path}; ejecuta `{_LOGIN}`",
                    f"there are no credentials in {path}; run `{_LOGIN}`",
                )
            soon = _expires_soon(storage)
            if not soon and not force:
                return
            if (
                not soon
                and force
                and current_access
                and tokens.access_token != current_access
            ):
                return
            if not tokens.refresh_token:
                raise CredentialsError(SESSION_EXPIRED_MESSAGE, _SESSION_EXPIRED_EN)
            await _refresh_tokens(storage)
        finally:
            _release_file_lock(fd)


async def _refresh_tokens(storage: FileTokenStorage) -> None:
    client_info = await storage.get_client_info()
    tokens = await storage.get_tokens()
    if (
        client_info is None
        or not client_info.client_id
        or tokens is None
        or not tokens.refresh_token
    ):
        raise CredentialsError(SESSION_EXPIRED_MESSAGE, _SESSION_EXPIRED_EN)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": tokens.refresh_token,
        "client_id": client_info.client_id,
    }
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(30.0)) as client:
        endpoint = storage.token_endpoint
        if not endpoint:
            response = await client.get(_metadata_url())
            response.raise_for_status()
            payload = response.json()
            found = payload.get("token_endpoint") if isinstance(payload, dict) else None
            if not isinstance(found, str) or not found:
                raise RuntimeError("la metadata no trae token_endpoint")
            endpoint = found
            storage.set_token_endpoint(endpoint)
        response = await client.post(endpoint, data=form)
        if response.status_code in {400, 401}:
            raise CredentialsError(SESSION_EXPIRED_MESSAGE, _SESSION_EXPIRED_EN)
        response.raise_for_status()
        payload = response.json()
    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise RuntimeError("respuesta de token inválida")
    refresh_token = payload.get("refresh_token") or tokens.refresh_token
    refreshed = OAuthToken.model_validate(
        {
            "access_token": access_token,
            "token_type": payload.get("token_type") or "Bearer",
            "expires_in": payload.get("expires_in"),
            "refresh_token": refresh_token,
            "scope": payload.get("scope") or tokens.scope,
        }
    )
    await storage.set_tokens(refreshed)


__all__ = [
    "CredentialsError",
    "CallbackPortError",
    "FileTokenStorage",
    "LoopbackCallback",
    "McpToolError",
    "McpTransport",
    "OAuthFlowError",
    "ensure_fresh_token",
    "is_auth_refusal",
    "login",
    "stored_access_token",
    "token_status_line",
]
