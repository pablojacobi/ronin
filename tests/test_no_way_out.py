"""La guarda de conftest: ningún test sale a la red ni abre el LLM real."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys

import httpx
import pytest

from ronin.preflight import _check_binary
from tests.conftest import blocked

OUTSIDE = ("192.0.2.1", 9)  # TEST-NET-1: no es de nadie.


@pytest.fixture
def cut():
    """Lo que la guarda cortó; reconocerlo evita que falle este test."""
    yield blocked
    blocked.clear()


def _tcp(method: str) -> None:
    with socket.socket() as sock:
        sock.settimeout(0.1)
        getattr(sock, method)(OUTSIDE)


def _udp() -> None:
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sock.sendto(b"x", OUTSIDE)


def _udp_message() -> None:
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sock.sendmsg([b"x"], [], 0, OUTSIDE)


@pytest.mark.parametrize(
    "leave",
    [
        lambda: _tcp("connect"),
        lambda: _tcp("connect_ex"),
        _udp,
        _udp_message,
        lambda: socket.create_connection(OUTSIDE, 0.1),
        lambda: socket.getaddrinfo("nadie.invalid", 443),
        lambda: socket.gethostbyname("nadie.invalid"),
        lambda: socket.gethostbyname_ex("nadie.invalid"),
        lambda: socket.gethostbyaddr("nadie.invalid"),
        lambda: socket.getnameinfo(OUTSIDE, 0),
        lambda: httpx.get("https://nadie.invalid"),
        lambda: subprocess.run(["claude", "--version"], check=False),
        lambda: subprocess.run(["/opt/claude/bin/claude"], check=False),
        lambda: subprocess.run("claude --version", shell=True, check=False),
        lambda: os.system("claude --version"),
        lambda: os.posix_spawn("/opt/claude", ["claude"], {}),
        lambda: asyncio.run(asyncio.create_subprocess_exec("claude")),
    ],
)
def test_real_exits_are_cut(leave, cut) -> None:
    with pytest.raises(RuntimeError, match="salir de verdad"):
        leave()
    assert cut


async def test_async_connections_are_cut(cut) -> None:
    with pytest.raises(RuntimeError, match="salir de verdad"):
        await asyncio.open_connection(*OUTSIDE)
    async with httpx.AsyncClient() as client:
        with pytest.raises(RuntimeError, match="salir de verdad"):
            await client.get("https://nadie.invalid")
    assert len(cut) == 2


def test_patching_the_socket_does_not_remove_the_guard(monkeypatch, cut) -> None:
    monkeypatch.setattr(socket.socket, "connect", socket.SocketType.connect)
    with pytest.raises(RuntimeError, match="salir de verdad"):
        _tcp("connect")
    assert cut


def test_the_llm_check_cannot_reach_the_real_binary(cut) -> None:
    with pytest.raises(RuntimeError, match="programa: claude"):
        _check_binary("claude")


def test_local_connections_pairs_and_programs_work(tmp_path) -> None:
    left, right = socket.socketpair()
    with left, right:
        left.sendall(b"x")
        assert right.recv(1) == b"x"
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        for host in ("127.0.0.1", "localhost"):
            with socket.create_connection((host, port), 5):
                pass
    assert socket.getnameinfo(("127.0.0.1", 9), socket.NI_NUMERICHOST)
    for command in ([sys.executable, "-c", ""], ["uname"]):
        subprocess.run(command, check=True, capture_output=True)
    # `file` falta en un Linux mínimo: se pregunta a la guarda sin ejecutarlo.
    sys.audit("subprocess.Popen", "file", ["file", "--version"], None, None)
    assert not blocked
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\necho 1.0\n", encoding="utf-8")
    fake.chmod(0o755)
    assert _check_binary(str(fake)) == []


def test_a_swallowed_error_still_fails_the_test(pytester_run) -> None:
    result = pytester_run("""
        import socket

        def test_swallows():
            try:
                socket.getaddrinfo("nadie.invalid", 443)
            except Exception:
                pass
        """)
    assert result.returncode == 1
    assert "salir de verdad (nombre: nadie.invalid)" in result.stdout


@pytest.fixture
def pytester_run(tmp_path):
    """Corre un archivo de test aparte con la guarda de este repo."""
    import textwrap

    from tests.conftest import REPO

    def run(source: str) -> subprocess.CompletedProcess[str]:
        (tmp_path / "conftest.py").write_text(
            "from tests.conftest import no_way_out  # noqa: F401\n", encoding="utf-8"
        )
        (tmp_path / "test_inner.py").write_text(textwrap.dedent(source), "utf-8")
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        return subprocess.run(
            [*command, f"--rootdir={tmp_path}", str(tmp_path)],
            env={**os.environ, "PYTHONPATH": str(REPO)},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    return run
