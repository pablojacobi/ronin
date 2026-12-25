"""Las claves de `lead.meta` que escribe el núcleo están declaradas en un solo lugar."""

from __future__ import annotations

import ast
from pathlib import Path

import ronin
from ronin.portals.freelancer import Freelancer
from ronin.portals.registry import CORE_META_KEYS

ROOT = Path(ronin.__file__).parent

# Únicas escrituras cuya clave pone el portal, ya filtrada o revisada en el registro.
PORTAL_WRITES = {"info.submit.receipt_key", "own"}


def _is_meta(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "meta"


def _dict_keys(node: ast.AST, scope: ast.AST) -> list[ast.expr] | None:
    """Claves de un dict literal, o de la variable local que lo guarda."""
    if isinstance(node, ast.Dict):
        return [key for key in node.keys if key is not None]
    if not isinstance(node, ast.Name):
        return None
    keys: list[ast.expr] = []
    found = False
    for item in ast.walk(scope):
        if isinstance(item, ast.Assign):
            targets = item.targets
        elif isinstance(item, ast.AnnAssign):
            targets = [item.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == node.id:
                if isinstance(item.value, ast.Dict):
                    found = True
                    keys += [key for key in item.value.keys if key is not None]
            elif (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == node.id
            ):
                keys.append(target.slice)
    return keys if found else None


def written_meta_keys(source: str) -> set[str]:
    """Claves que el código escribe en un `.meta`; lo que no entiende, tal cual."""
    tree = ast.parse(source)
    constants = {
        target.id: item.value.value
        for item in tree.body
        if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant)
        for target in item.targets
        if isinstance(target, ast.Name)
    }
    written: set[str] = set()

    def add(keys: list[ast.expr]) -> None:
        for key in keys:
            if isinstance(key, ast.Constant):
                written.add(key.value)
            elif isinstance(key, ast.Name) and key.id in constants:
                written.add(constants[key.id])
            else:
                written.add(ast.unparse(key))

    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for scope in (node for node in ast.walk(tree) if isinstance(node, functions)):
        for node in ast.walk(scope):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if isinstance(target, ast.Subscript) and _is_meta(target.value):
                        add([target.slice])
                    elif _is_meta(target):
                        keys = _dict_keys(node.value, scope)
                        add([node.value] if keys is None else keys)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and _is_meta(node.func.value)
            ):
                if node.func.attr == "setdefault":
                    add([node.args[0]])
                elif node.func.attr == "update":
                    written.update(item.arg or "**" for item in node.keywords)
                    for arg in node.args:
                        keys = _dict_keys(arg, scope)
                        add([arg] if keys is None else keys)
    return written


def _core_writes() -> set[str]:
    return {
        key
        for path in ROOT.rglob("*.py")
        if "portals" not in path.relative_to(ROOT).parts
        for key in written_meta_keys(path.read_text(encoding="utf-8"))
    }


def test_every_key_the_core_writes_is_declared() -> None:
    written = _core_writes()
    assert {"contact_removed", "client_replies_failures", "invited"} <= written
    assert written - CORE_META_KEYS - PORTAL_WRITES == set()


def test_the_scan_sees_each_way_of_writing() -> None:
    source = """
NAME = "f"
def write(lead, other):
    lead.meta["a"] = 1
    lead.meta.setdefault("b", 1)
    lead.meta.update({"c": 1}, d=1)
    extra = {"e": 1}
    extra["g"] = 1
    lead.meta.update(extra)
    lead.meta[NAME] = 1
    lead.meta.update(other())
    lead.meta = {"h": 1}
"""
    assert written_meta_keys(source) == {*"abcdefgh", "other()"}


def test_builtin_portals_do_not_use_core_keys() -> None:
    own = Freelancer.draft_meta({}, None)
    assert not CORE_META_KEYS & {*own, Freelancer.info.submit.receipt_key}
