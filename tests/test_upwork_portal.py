"""Lo que el portal de Upwork y la clase base responden sin red."""

from __future__ import annotations

import socket
from dataclasses import replace
from functools import partial
from pathlib import Path

import httpx2
import pytest

from ronin.cli import main
from ronin.portals.base import Capability, Portal, PortalError, PortalInfo
from ronin.portals.testing import make_context
from ronin.portals.upwork import oauth
from ronin.portals.upwork.portal import Upwork


async def test_upwork_says_what_the_context_lacks() -> None:
    portal = Upwork(make_context(Upwork))
    with pytest.raises(PortalError, match="falta el cliente"):
        portal.search_run()
    with pytest.raises(PortalError, match="falta la ruta de la sesión"):
        await portal.login()


@pytest.mark.parametrize("command", [["login", "upwork"], ["upwork-login"]])
@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("es", "No hay conexión con Upwork (ConnectError). Revisa la red y repite."),
        (
            "en",
            "Upwork cannot be reached (ConnectError). Check the network and try again.",
        ),
    ],
)
def test_login_without_network_is_one_line(
    tmp_path, monkeypatch, capsys, command, language, text
) -> None:
    class Callback:
        async def start(self) -> None: ...

        async def wait(self) -> None: ...

        async def close(self) -> None: ...

    def refuse(request):
        raise httpx2.ConnectError("sin red", request=request)

    monkeypatch.setenv("RONIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "ronin.yaml").write_text(f"ui_language: {language}\n")
    monkeypatch.setattr(oauth, "LoopbackCallback", Callback)
    monkeypatch.setattr(
        oauth,
        "_http_client",
        lambda auth: httpx2.AsyncClient(
            auth=auth, transport=httpx2.MockTransport(refuse)
        ),
    )
    assert main(command) == 1
    assert capsys.readouterr().err.splitlines() == [text]


@pytest.mark.parametrize(
    ("language", "text"),
    [
        (
            "es",
            "No se pudo abrir el puerto {port}, que hace falta para iniciar sesión en "
            "Upwork; lo más probable es que otro proceso lo esté usando. Cierra ese "
            "proceso y repite `uv run ronin login upwork`.",
        ),
        (
            "en",
            "Port {port}, needed to sign in to Upwork, could not be opened; most "
            "likely another process is using it. Close that process and run "
            "`uv run ronin login upwork` again.",
        ),
    ],
)
def test_login_with_the_port_taken_is_one_line(
    tmp_path, monkeypatch, capsys, language, text
) -> None:
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "ronin.yaml").write_text(f"ui_language: {language}\n")
    with socket.create_server((oauth.CALLBACK_HOST, 0)) as taken:
        port = taken.getsockname()[1]
        callback = partial(oauth.LoopbackCallback, port=port)
        monkeypatch.setattr(oauth, "LoopbackCallback", callback)
        assert main(["login", "upwork"]) == 1
    assert capsys.readouterr().err.splitlines() == [text.format(port=port)]


async def test_login_keeps_an_error_that_is_not_the_network(monkeypatch) -> None:
    async def broken(path, language) -> None:
        raise ExceptionGroup("tareas", [ValueError("roto")])

    monkeypatch.setattr("ronin.portals.upwork.portal.login", broken)
    portal = Upwork(make_context(Upwork))
    portal.ctx = replace(portal.ctx, session_path=Path("oauth.json"))
    with pytest.raises(ExceptionGroup):
        await portal.login()


async def test_upwork_messages_are_not_marked_without_a_known_account() -> None:
    class Client:
        org_uid = None

        async def get_room(self, room):
            return [{"id": "m-1", "sender": "a-1", "text": room}]

    class Sent:
        def __init__(self, **meta) -> None:
            self.meta = meta

    portal = Upwork(make_context(Upwork, client=Client()))
    assert await portal.replies(Sent()) == []
    assert await portal.replies(Sent(room_id="r-1")) == [
        {"id": "m-1", "sender": "a-1", "text": "r-1"}
    ]


class _Plain(Portal):
    info = PortalInfo(
        name="plain",
        label="Plain",
        capabilities=frozenset({Capability.SAVED_SEARCHES, Capability.LOGIN}),
    )


def test_base_portal_has_neutral_setup_and_session_answers(tmp_path) -> None:
    assert _Plain.starter_searches(["python"]) == {
        "searches": [{"name": "python", "query": "python"}]
    }
    session = tmp_path / "plain-oauth.json"
    assert _Plain.session_status(session)[0] is False
    session.write_text("{}", encoding="utf-8")
    assert _Plain.session_status(session) == (
        True,
        "plain: sesión guardada",
        "plain: session saved",
    )
