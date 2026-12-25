"""La documentación coincide con el código: claves, comandos, enlaces y ejemplos."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from ronin import config
from ronin.cli import main
from ronin.config import REPUTATION_DEFAULTS, Rubric, Settings, load_searches
from ronin.owner import OWNER_KEYS
from ronin.portals.base import Capability
from ronin.portals.registry import (
    CORE_COMMANDS,
    CORE_CONFIG_KEYS,
    _config_keys,
    builtin_registry,
    source_problems,
)
from ronin.portals.upwork.searches import META_KEYS
from ronin.setup import Language, load_answers
from tests.conftest import filled_example

REPO = Path(__file__).resolve().parents[1]
CONFIGURATION = REPO / "docs" / "configuration.md"
GUIDES = [
    *(REPO / name for name in ("README.md", "GUIDE.es.md", "AGENTS.md")),
    *sorted((REPO / "docs").glob("*.md")),
]
PAGES = [*GUIDES, *sorted((REPO / "examples").rglob("*.md"))]


def _name(path: Path) -> str:
    return str(path.relative_to(REPO))


def _section(title: str) -> str:
    text = CONFIGURATION.read_text(encoding="utf-8")
    return text.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def _rows(section: str) -> dict[str, str]:
    """Clave → valor por defecto de las tablas `| Key | Default | Effect |`."""
    found: dict[str, str] = {}
    for table in re.findall(r"^\| Key \| Default .*\n(?:\|.*\n?)+", section, re.M):
        for line in table.splitlines()[2:]:
            key, default = (cell.strip() for cell in line.split("|")[1:3])
            key = re.fullmatch(r"`([^`]+)`", key)[1]
            assert key not in found, f"{key} está dos veces"
            found[key] = default
    return found


def _leaves(keys: set[str]) -> set[str]:
    """Sin las claves que solo contienen a otras."""
    return {
        key
        for key in keys
        if not any(other.startswith((f"{key}.", f"{key}[")) for other in keys)
    }


# --- ronin.yaml -------------------------------------------------------------------

NAMED = {"llm.providers": "<name>", "llm.steps": "<step>", "steps": "<step>"}


class Recorder(dict):
    """Un dict que anota cada clave que el cargador le pide."""

    def __init__(self, data: dict, seen: set[str], path: str = "") -> None:
        self.seen, self.path = seen, path
        super().__init__(
            {key: _record(value, seen, self._full(key)) for key, value in data.items()}
        )

    def _full(self, key: Any) -> str:
        key = NAMED.get(self.path, key)
        return f"{self.path}.{key}" if self.path else str(key)

    def get(self, key, default=None):
        self.seen.add(self._full(key))
        return super().get(key, default)

    def __getitem__(self, key):
        self.seen.add(self._full(key))
        return super().__getitem__(key)

    def __contains__(self, key) -> bool:
        self.seen.add(self._full(key))
        return super().__contains__(key)


def _record(value: Any, seen: set[str], path: str) -> Any:
    if isinstance(value, dict):
        return Recorder(value, seen, path)
    if isinstance(value, list):
        return [_record(item, seen, f"{path}[]") for item in value]
    return value


OLDER = """\
model: main
steps: {score: {model: m, effort: low}}
llm_fallback:
  - {name: b, base_url: "https://llm.example/v1", model: m, api_key_env: K,
     sources: [hn], timeout_seconds: 9}
proposal: {auto_send: false}
email: {follow_up_days: 4}
upwork: {org_uid: "1"}
client_replies: {enabled: true}
owner: {role: archivist}
"""
CURRENT = """\
llm:
  provider: cli
  providers:
    cli: {type: claude_cli, binary: claude}
    api: {type: openai, base_url: "https://llm.example/v1", api_key_env: K,
          sources: [hn]}
  steps: {score: {provider: api, model: m}}
  fallback: [{provider: api, model: m}]
"""


def test_every_key_of_ronin_yaml_is_documented(tmp_path, monkeypatch) -> None:
    seen: set[str] = set()
    for text in (OLDER, CURRENT):
        raw = Recorder(yaml.safe_load(text), seen)
        monkeypatch.setattr(config.settings, "_load_yaml", lambda path, raw=raw: raw)
        Settings.load(tmp_path, tmp_path)
    # El cargador la busca solo para rechazar una clave escrita ahí.
    seen.discard("llm.providers.<name>.api_key")
    seen |= {f"owner.{key}" for key in OWNER_KEYS}

    assert _leaves(set(_rows(_section("ronin.yaml")))) == _leaves(seen)


def test_documented_defaults_of_ronin_yaml(tmp_path) -> None:
    (tmp_path / "ronin.yaml").write_text("", encoding="utf-8")
    settings = Settings.load(tmp_path, tmp_path)
    rows = _rows(_section("ronin.yaml"))
    attributes = {
        "proposal.prepare_priority": "prepare_priority",
        "proposal.allowed_links": "proposal_allowed_links",
        "email.allowed_links": "email_allowed_links",
        "email.follow_up_days": "email_follow_up_days",
        "email.follow_up_window_days": "email_follow_up_window_days",
        "client_replies.enabled": "client_replies_enabled",
        "client_replies.poll_minutes": "client_replies_poll_minutes",
        "client_replies.max_rooms_per_tick": "client_replies_max_rooms_per_tick",
    }
    same = (
        "config_version mode ui_language search_interval_minutes schedule active_hours "
        "invitations_max_new_per_tick claude_binary llm_timeout_seconds "
        "research_timeout_seconds model fallback_model"
    )
    attributes |= {name: name for name in same.split()}
    for key, attribute in attributes.items():
        documented = yaml.safe_load(rows[key].strip("`"))
        assert documented == getattr(settings, attribute), key


# --- searches.yaml ----------------------------------------------------------------


def test_every_key_of_searches_yaml_is_documented() -> None:
    rows = set(_rows(_section("searches.yaml")))
    expected = {"defaults", "searches", "sources", *CORE_CONFIG_KEYS}
    expected |= {*META_KEYS, "portal", "limit", "query", "title", "skills", "sort"}
    expected.add("proposals_max")
    for portal in builtin_registry():
        info = portal.info
        if Capability.SAVED_SEARCHES not in info.capabilities:
            own = _config_keys(info).keys() - CORE_CONFIG_KEYS.keys()
            expected |= {f"{info.name}.{key}" for key in own}
    assert rows == expected


# --- rubric.yaml ------------------------------------------------------------------

RUBRIC_NAMED = {"scoring.bonus": "<name>", "scoring.client.signals": "<name>"}


def _flatten(value: Any, path: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        found: dict[str, Any] = {}
        for key, item in value.items():
            key = RUBRIC_NAMED.get(path, key)
            found |= _flatten(item, f"{path}.{key}" if path else str(key))
        return found
    if isinstance(value, list) and value and isinstance(value[0], dict):
        found = {}
        for item in value:
            found |= _flatten(item, f"{path}[]")
        return found
    return {path: value}


def test_every_key_of_rubric_yaml_is_documented() -> None:
    shipped = _flatten(
        yaml.safe_load((REPO / "config" / "rubric.yaml").read_text(encoding="utf-8"))
    )
    rows = _rows(_section("rubric.yaml"))
    expected = shipped.keys() | {f"reputation.{key}" for key in REPUTATION_DEFAULTS}
    expected |= {f"filters.{key}" for key in config.FILTER_NUMBERS}
    assert set(rows) == expected

    for key, value in shipped.items():
        simple = isinstance(value, (int, float)) and "<" not in key and "[" not in key
        if simple:
            first = re.match(r"`([^`]+)`", rows[key])[1]
            assert yaml.safe_load(first) == value, key


# --- comandos ---------------------------------------------------------------------


def _code(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    blocks = re.findall(r"^ *```sh\n(.*?)^ *```", text, re.M | re.S)
    prose = re.sub(r"^ *```.*?^ *```", "", text, flags=re.M | re.S)
    lines = [line.strip() for block in blocks for line in block.splitlines()]
    return lines + re.findall(r"`([^`]+)`", prose)


def _cli_calls() -> set[tuple[str, tuple[str, ...]]]:
    calls = set()
    for path in PAGES:
        for code in _code(path):
            code = code.split("  #")[0].replace("\n", " ")
            found = re.search(
                r"(?:^|uv run |--entrypoint ronin |bin/)ronin ([a-z][a-z-]*)(.*)", code
            )
            if found:
                options = re.findall(r"--[a-z][a-z-]*", found[2])
                calls.add((found[1], tuple(options)))
    return calls


def test_documented_commands_exist(capsys) -> None:
    calls = _cli_calls()
    assert {"setup", "check", "run", "demo", "login", "portals"} <= {
        name for name, _ in calls
    }
    for name, options in sorted(calls):
        with pytest.raises(SystemExit) as caught:
            main([name, "--help"])
        output = capsys.readouterr()
        assert caught.value.code == 0, f"ronin {name}: {output.err}"
        for option in options:
            assert option in output.out, f"ronin {name} {option}"


@pytest.mark.parametrize("path", GUIDES, ids=_name)
def test_documented_bot_commands_exist(path) -> None:
    known = CORE_COMMANDS | {portal.info.name for portal in builtin_registry()}
    # De @BotFather y del portal de ejemplo.
    known |= {"newbot", "deletebot", "exampleboard"}
    used = set()
    for code in _code(path):
        found = re.fullmatch(r"/([a-z]+)(?: .*)?", code)
        if found:
            used.add(found[1])
    assert used <= known


def test_documented_repo_files_exist() -> None:
    pattern = r"(?:scripts|config|examples|tests)/[\w./-]+"
    for path in PAGES:
        base = path.parent if "examples" in path.parts else REPO
        for code in _code(path):
            for name in re.findall(rf"(?<![\w./~-]){pattern}", code):
                assert (base / name).exists(), f"{_name(path)}: {name}"


# --- enlaces ----------------------------------------------------------------------


def _anchors(path: Path) -> set[str]:
    text = re.sub(
        r"^ *```.*?^ *```", "", path.read_text(encoding="utf-8"), flags=re.M | re.S
    )
    titles = re.findall(r"^#+ (.+)$", text, re.M)
    return {
        re.sub(r"[^\w -]", "", title.lower()).strip().replace(" ", "-")
        for title in titles
    }


@pytest.mark.parametrize("path", PAGES, ids=_name)
def test_relative_links_resolve(path) -> None:
    text = path.read_text(encoding="utf-8")
    for link in re.findall(r"\]\(([^)\s]+)\)", text):
        if re.match(r"[a-z]+:", link):
            continue
        name, _, anchor = link.partition("#")
        target = (path.parent / name).resolve() if name else path
        assert target.exists(), link
        assert REPO in target.parents, link
        if anchor:
            assert anchor in _anchors(target), link


def test_readme_is_short_and_has_one_repository_url() -> None:
    text = (REPO / "README.md").read_text(encoding="utf-8")
    assert len(text.splitlines()) < 200
    assert (
        sum(
            path.read_text("utf-8").count("https://github.com/pablojacobi/ronin.git")
            for path in PAGES
        )
        == 1
    )


# --- ejemplos de configuración ----------------------------------------------------


def _load_example(tmp_path, name: str) -> Settings:
    text = (REPO / name).read_text(encoding="utf-8")
    (tmp_path / "ronin.yaml").write_text(text, encoding="utf-8")
    return Settings.load(tmp_path, tmp_path)


def test_example_ronin_yaml_is_safe_and_loads(tmp_path) -> None:
    settings = _load_example(tmp_path, "config/ronin.example.yaml")
    assert settings.mode == "dry_run"
    assert settings.auto_send is False
    assert settings.auto_send_declared
    assert settings.owner is not None


def test_example_answers_and_rubric_load(tmp_path) -> None:
    load_answers(filled_example(tmp_path), Language())
    Rubric.load(REPO / "config" / "rubric.yaml")


@pytest.mark.parametrize(
    "name", ["config/searches.yaml", "examples/searches/software.yaml"]
)
def test_example_searches_load(name) -> None:
    raw = yaml.safe_load((REPO / name).read_text(encoding="utf-8"))
    load_searches(REPO / name)
    assert source_problems(raw["sources"], builtin_registry()) == []


def test_default_searches_assume_nothing() -> None:
    raw = yaml.safe_load((REPO / "config/searches.yaml").read_text(encoding="utf-8"))
    assert raw["searches"] == []
    assert raw["sources"] == {}


def test_commented_searches_are_valid(tmp_path) -> None:
    text = (REPO / "config/searches.yaml").read_text(encoding="utf-8")
    text = re.sub(r"^(searches|sources): (\[\]|\{\})$", r"\1:", text, flags=re.M)
    path = tmp_path / "searches.yaml"
    path.write_text(re.sub(r"^#  ", "  ", text, flags=re.M), encoding="utf-8")

    sources = yaml.safe_load(path.read_text(encoding="utf-8"))["sources"]
    assert len(load_searches(path)) == 3
    assert {portal.info.name for portal in builtin_registry()} == {*sources, "upwork"}
    assert source_problems(sources, builtin_registry()) == []
