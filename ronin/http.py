"""Cliente HTTP mínimo y acotado para las fuentes externas."""

from __future__ import annotations

import httpx

from .errors import BilingualError

USER_AGENT = "Ronin/0.1 (personal job alerts)"
TIMEOUT_SECONDS = 20.0
MAX_BYTES = 8 * 1024 * 1024


class HttpError(BilingualError):
    pass


class Http:
    """Descargar texto con límite de tamaño, sin cookies ni reintentos extra."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = TIMEOUT_SECONDS,
        max_bytes: int = MAX_BYTES,
        user_agent: str = USER_AGENT,
    ) -> None:
        self.transport = transport
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.user_agent = user_agent

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    async def _fetch(self, client: httpx.AsyncClient, url: str) -> str:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > self.max_bytes:
                    raise HttpError(
                        f"respuesta mayor a {self.max_bytes} bytes",
                        f"response larger than {self.max_bytes} bytes",
                    )
                chunks.append(chunk)
            encoding = response.encoding or "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace")

    async def get_text(self, url: str) -> str:
        async with self._client() as client:
            try:
                return await self._fetch(client, url)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                try:
                    return await self._fetch(client, url)
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    raise HttpError(
                        f"no se pudo conectar: {type(exc).__name__}",
                        f"could not connect: {type(exc).__name__}",
                    ) from exc
            except httpx.HTTPError as exc:
                raise HttpError(
                    f"error HTTP: {type(exc).__name__}",
                    f"HTTP error: {type(exc).__name__}",
                ) from exc


__all__ = ["Http", "HttpError", "MAX_BYTES", "TIMEOUT_SECONDS", "USER_AGENT"]
