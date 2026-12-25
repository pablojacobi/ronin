"""Los comandos que se le escriben al dueño corren tal como se leen."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from ronin.i18n import command
from tests.ui_catalog import REPO

_BARE = re.compile(
    r"(?:python -m )?\bronin (?:setup|check|run|login|init-key|demo|portals|status"
    r"|upwork-login|maintenance|notas|reporte|borradores|backup)\b"
)
# No son comandos para copiar: la marca del demo y una línea del log.
_NOT_SHOWN = {"ronin demo\n", "ronin run terminó por un error"}


def bare_commands(root: Path) -> list[str]:
    found = []
    for path in sorted((root / "ronin").rglob("*.py")):
        name = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # Un texto suelto, sin usar, es documentación del código.
        docs = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        found += [
            f"{name}:{node.lineno}: {node.value!r}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docs
            and node.value not in _NOT_SHOWN
            and _BARE.search(node.value)
        ]
    return found


def test_command_is_what_the_owner_types() -> None:
    assert command("setup") == "uv run ronin setup"


def test_every_message_takes_its_command_from_the_helper() -> None:
    assert bare_commands(REPO) == []


@pytest.mark.parametrize(
    "code",
    [
        'x = "corre `ronin setup`"',
        'x = f"run `ronin login {name}`"',
        'x = "corre `python -m ronin init-key`"',
        'x = "uv run ronin check"',
    ],
)
def test_a_command_written_by_hand_is_caught(tmp_path: Path, code: str) -> None:
    (tmp_path / "ronin").mkdir()
    (tmp_path / "ronin" / "a.py").write_text(f'"""`ronin run`"""\n{code}\n')
    assert len(bare_commands(tmp_path)) == 1


def test_the_example_files_show_the_whole_command() -> None:
    texts = {
        path.name: path.read_text(encoding="utf-8")
        for path in (REPO / "config").rglob("*.yaml")
    }
    assert "answers.example.yaml" in texts
    assert [
        name
        for name, text in texts.items()
        if _BARE.search(text.replace("uv run ronin", ""))
    ] == []
