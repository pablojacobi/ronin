from __future__ import annotations

import pytest

from ronin.http import Http, HttpError


async def test_connect_retry_failure_raises_http_error() -> None:
    import httpx

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("refused", request=request)

    http = Http(transport=httpx.MockTransport(handler))
    with pytest.raises(HttpError, match="no se pudo conectar: ConnectError"):
        await http.get_text("https://example.test")
    assert calls["n"] == 2


async def test_http_status_error_is_wrapped() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    http = Http(transport=httpx.MockTransport(handler))
    with pytest.raises(HttpError, match="error HTTP"):
        await http.get_text("https://example.test")
