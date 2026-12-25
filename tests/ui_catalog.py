"""Los textos de interfaz que hay en el código, leídos sin ejecutarlo.

Cada texto vive junto a su traducción: `tr(settings, es, en)`, `self._t(es, en)`,
`say(es, en)`, `text(es, en)`, `Error(es, en)` o `BilingualText(es, en)`.

`python -m tests.ui_catalog` vuelve a escribir la copia de los textos en español.
Úsalo solo si el cambio de un texto es a propósito.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STORED = REPO / "tests" / "fixtures" / "ui_texts_es.json"
FUNCTIONS = {"tr", "_t", "say", "text"}
ROOTS = {"BilingualError", "BilingualText"}


@dataclass(frozen=True)
class Pair:
    where: str
    es: str
    en: str | None
    values: frozenset[str] | None
    es_values: frozenset[str] = frozenset()
    en_values: frozenset[str] = frozenset()


_FIELD = re.compile(r"(?<!\{)\{(\w+)\}(?!\})")


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def template(node: ast.expr | None) -> str | None:
    """El texto, con `{}` donde el programa pone un valor. None si no es literal."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(part.value) if isinstance(part, ast.Constant) else "{}"
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = template(node.left), template(node.right)
        if left is None and right is None:
            return None
        return (left or "{}") + (right or "{}")
    return None


def _values(node: ast.expr | None) -> frozenset[str]:
    """Los valores que el texto muestra: `{name}` o la expresión del f-string."""
    if node is None:
        return frozenset()
    found = {
        ast.unparse(part.value)
        for part in ast.walk(node)
        if isinstance(part, ast.FormattedValue)
    }
    return frozenset(found | set(_FIELD.findall(template(node) or "")))


def _sources(root: Path) -> list[tuple[Path, ast.Module]]:
    return [
        (path, ast.parse(path.read_text(encoding="utf-8")))
        for path in sorted((root / "ronin").rglob("*.py"))
    ]


def _bilingual(sources: list[tuple[Path, ast.Module]]) -> set[str]:
    """Las clases que llevan los dos idiomas y reciben el español primero."""
    bases = {
        node.name: ({_name(base) for base in node.bases}, node)
        for _, tree in sources
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }
    found = set(ROOTS)
    while True:
        more = {name for name, (up, _) in bases.items() if up & found} - found
        if not more:
            return found
        found |= more


def pairs(root: Path = REPO) -> list[Pair]:
    sources = _sources(root)
    classes = _bilingual(sources)
    result = []
    for path, tree in sources:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _name(node.func)
            args = list(node.args)
            if name in FUNCTIONS:
                if name == "tr" and isinstance(node.func, ast.Name):
                    args = args[1:]
            elif name not in classes:
                continue
            es = template(args[0]) if args else None
            if es is None:
                continue
            english = args[1] if len(args) > 1 else None
            for keyword in node.keywords:
                if keyword.arg == "en":
                    english = keyword.value
            text = template(english)
            if text is None and english is not None:
                text = "{}"
            values = None
            if name in FUNCTIONS and node.keywords:
                values = frozenset(item.arg or "" for item in node.keywords)
            result.append(
                Pair(
                    f"{path.relative_to(root)}:{node.lineno}",
                    es,
                    text,
                    values,
                    _values(args[0]),
                    _values(english),
                )
            )
    return result


def _literals(node: ast.expr | None) -> list[str]:
    """Los textos con letras que una expresión deja escritos ahí mismo."""
    if isinstance(node, ast.IfExp):
        return _literals(node.body) + _literals(node.orelse)
    text = template(node)
    if text is None or not re.search(r"[^\W\d_]", text.replace("{}", "")):
        return []
    return [text]


def loose_texts(root: Path = REPO) -> list[str]:
    """Textos que llegan al dueño sin pasar por una función de dos idiomas.

    Mira lo que se envía por Telegram, los botones y `last_error`.
    """
    found = []
    for path, tree in _sources(root):
        for node in ast.walk(tree):
            shown: list[ast.expr] = []
            if isinstance(node, ast.Call):
                receiver = getattr(node.func, "value", None)
                name = _name(node.func)
                sends = name == "send" and _name(receiver).endswith("notifier")
                if sends or name in ("_notify_for_lead", "InlineKeyboardButton"):
                    shown = node.args
            elif isinstance(node, ast.Assign):
                if any(_name(target) == "last_error" for target in node.targets):
                    shown = [node.value]
            elif (
                isinstance(node, ast.Tuple)
                and len(node.elts) == 2
                and re.match(r"[a-z_]+:(?!/)", template(node.elts[1]) or "")
            ):
                shown = node.elts[:1]
            found += [
                f"{path.relative_to(root)}:{node.lineno}: {text!r}"
                for item in shown
                for text in _literals(item)
            ]
    return found


def spanish(root: Path = REPO) -> list[str]:
    return sorted({pair.es for pair in pairs(root)})


if __name__ == "__main__":
    STORED.write_text(
        json.dumps(spanish(), ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
