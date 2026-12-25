"""`ronin setup`: preguntas, archivo de respuestas, escritura y secretos."""

from __future__ import annotations

import copy
import errno
import getpass
import json
import os
import re
import stat
import warnings
from pathlib import Path

import httpx
import pytest
import yaml

from ronin import preflight, setup, zone
from ronin.cli import main
from ronin.config import Rubric, Settings, load_searches, load_sources
from ronin.portals.wwr import WWR_ALL_FEED
from ronin.preflight import run_check
from ronin.rules.scoring import _rate_criterion
from ronin.setup import Console, plan, questions, secrets
from ronin.setup.plan import PLAN_FILES, Language, private_dir, write_new
from ronin.setup.questions import QUESTIONS, AnswerError
from ronin.setup.telegram import Sender, TelegramError, fetch_senders, verify_token
from tests.conftest import filled_example, filled_example_text

REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "config" / "answers.example.yaml"
BOT_TOKEN = "123456789:" + "A" * 35
API_KEY = "clave-inventada-para-pruebas"
QUESTION = {item.key: item for item in QUESTIONS}


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    config = tmp_path / "config"
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TZ", "Etc/UTC")
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\necho 1.0.0\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(binary))
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "RONIN_CLAUDE_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    return config


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _answers_file(tmp_path: Path, **changes) -> Path:
    data = yaml.safe_load(filled_example_text())
    data = copy.deepcopy(data)
    for key, value in changes.items():
        data[key] = value
    path = tmp_path / "answers.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


class Script:
    """Responde por orden y falla si se le pregunta de más."""

    def __init__(self, *replies: object) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        assert self.replies, f"pregunta inesperada: {prompt}"
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return str(reply)


def _console(
    ask: Script, hidden: Script | None = None, senders=None, verify=None
) -> Console:
    return Console(
        Language("es"),
        ask=ask,
        ask_secret=hidden or Script(),
        senders=senders or (lambda token: []),
        verify=verify or (lambda token: None),
    )


CLAUDE_REPLIES = (
    "en",
    "",  # zona detectada
    "claude",
    "",  # modelos recomendados
    "Backend developer",
    "Python, FastAPI",
    "",
    "en, es",
    "",
    "",
    "40",
    "",  # piso: el mismo mínimo
    "500",
    "himalayas",
    "",  # palabras: core_stack
    "Invented Name",
    "",
    "I maintain a booking API.",
    "I write automated tests.",
    "",
)


# --- recorridos completos -------------------------------------------------


def test_interactive_run_ends_with_a_passing_check(home, capsys):
    ask = Script(*CLAUDE_REPLIES, "", "y")
    hidden = Script(BOT_TOKEN, "oauth-inventado-1234")
    seen = []

    def senders(token):
        seen.append(token)
        return [Sender(4242, "Invented (@invented)")]

    assert setup.run_setup(console=_console(ask, hidden, senders)) == 0

    assert not ask.replies and not hidden.replies
    assert seen == [BOT_TOKEN]
    settings = Settings.load(home)
    assert settings.config_version == 2
    assert settings.mode == "dry_run"
    assert settings.auto_send is False
    assert settings.auto_send_checks is True
    assert settings.ui_language == "en"
    assert settings.timezone == "Etc/UTC"
    assert settings.telegram_chat_id == 4242
    assert settings.owner.core_stack == ("Python", "FastAPI")
    assert load_sources(home / "searches.yaml")["himalayas"]["enabled"] is True
    assert load_searches(home / "searches.yaml") == []
    rubric = Rubric.load(home / "rubric.yaml").raw
    assert rubric["filters"]["hourly_rate_min"] == 40
    assert rubric["pricing"]["floor_hourly"] == 40
    assert rubric["filters"]["fixed_budget_min"] == 500
    for path in home.iterdir():
        assert _mode(path) == 0o600, path
    assert _mode(home) == 0o700
    assert _mode(home.parent / "data") == 0o700
    captured = capsys.readouterr()
    assert "uv run ronin run" in captured.out
    assert "Files written:" in captured.out
    assert "check OK" in captured.out
    assert BOT_TOKEN not in captured.out + captured.err


def test_answers_run_names_the_files_the_owner_fills(home, tmp_path, capsys):
    assert main(["setup", "--answers", str(filled_example(home.parent))]) == 1

    assert sorted(path.name for path in home.iterdir()) == sorted(PLAN_FILES)
    out = capsys.readouterr().out
    assert f"{home / 'telegram.env'}: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID" in out
    assert f"{home / 'llm.env'}: OPENAI_API_KEY" in out
    assert "claude.env" not in out
    assert out.rstrip().endswith("uv run ronin setup")

    # Una persona completa solo lo que falta.
    ask = Script("4242")
    hidden = Script(BOT_TOKEN, API_KEY)
    assert setup.run_setup(console=_console(ask, hidden)) == 0
    assert f"OPENAI_API_KEY={API_KEY}" in (home / "llm.env").read_text("utf-8")
    assert _mode(home / "llm.env") == 0o600
    captured = capsys.readouterr()
    assert API_KEY not in captured.out + captured.err


def test_answers_run_passes_once_the_env_files_exist(home, capsys):
    main(["setup", "--answers", str(filled_example(home.parent))])
    write_new(
        home / "telegram.env",
        f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_CHAT_ID=4242\n",
    )
    write_new(home / "llm.env", f"OPENAI_API_KEY={API_KEY}\n")
    capsys.readouterr()

    assert main(["setup", "--answers", str(filled_example(home.parent))]) == 0
    out = capsys.readouterr().out
    assert "Archivos escritos" not in out
    assert str(home / "telegram.env") in out


def test_second_run_asks_nothing_and_changes_nothing(home, tmp_path, capsys):
    ask = Script(*CLAUDE_REPLIES, "4242")
    setup.run_setup(console=_console(ask, Script(BOT_TOKEN, "oauth-inventado-1234")))
    before = {path.name: path.read_bytes() for path in home.iterdir()}

    assert setup.run_setup(console=_console(Script(), Script())) == 0

    assert {path.name: path.read_bytes() for path in home.iterdir()} == before


def _ready(home) -> None:
    main(["setup", "--answers", str(filled_example(home.parent))])
    write_new(
        home / "telegram.env",
        f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_CHAT_ID=4242\n",
    )
    write_new(home / "llm.env", f"OPENAI_API_KEY={API_KEY}\n")


@pytest.mark.parametrize(
    ("name", "content", "ask", "hidden", "added"),
    [
        ("llm.env", "", [], [API_KEY], f"OPENAI_API_KEY={API_KEY}\n"),
        (
            "llm.env",
            "# mía\nOTRA=1\nOPENAI_API_KEY=",
            [],
            [API_KEY],
            f"\nOPENAI_API_KEY={API_KEY}\n",
        ),
        (
            "telegram.env",
            "",
            ["4242"],
            [BOT_TOKEN],
            f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_CHAT_ID=4242\n",
        ),
        (
            "telegram.env",
            f"export TELEGRAM_BOT_TOKEN='{BOT_TOKEN}'\n",
            ["4242"],
            [],
            "TELEGRAM_CHAT_ID=4242\n",
        ),
        (
            "telegram.env",
            "TELEGRAM_CHAT_ID=4242\n",
            [],
            [BOT_TOKEN],
            f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\n",
        ),
    ],
)
def test_only_the_missing_values_are_asked_and_added(
    home, capsys, name, content, ask, hidden, added
):
    _ready(home)
    before = {path.name: path.read_bytes() for path in home.iterdir()}
    (home / name).write_text(content, encoding="utf-8")

    assert main(["setup", "--answers", str(filled_example(home.parent))]) == 1
    captured = capsys.readouterr()
    assert "Listo" not in captured.out
    assert (home / name).read_text("utf-8") == content

    ask, hidden = Script(*ask), Script(*hidden)
    assert setup.run_setup(console=_console(ask, hidden)) == 0
    assert not ask.replies and not hidden.replies
    assert (home / name).read_text("utf-8") == content + added
    assert _mode(home / name) == 0o600
    out = capsys.readouterr().out
    assert "Se agregó lo que faltaba en:" in out and "Listo" in out
    after = {path.name: path.read_bytes() for path in home.iterdir()}
    assert {**after, name: b""} == {**before, name: b""}


def test_an_env_file_behind_a_link_is_completed_in_place(home, tmp_path):
    _ready(home)
    target = tmp_path / "secretos"
    target.write_text("OTRA=1\n", encoding="utf-8")
    (home / "llm.env").unlink()
    (home / "llm.env").symlink_to(target)
    assert setup.run_setup(console=_console(Script(), Script(API_KEY))) == 0
    assert (home / "llm.env").is_symlink()
    assert target.read_text("utf-8") == f"OTRA=1\nOPENAI_API_KEY={API_KEY}\n"


def test_a_failed_addition_keeps_the_file(home, monkeypatch):
    _ready(home)
    (home / "llm.env").write_text("OTRA=1\n", encoding="utf-8")

    def broken(source, target):
        raise OSError("disco lleno")

    monkeypatch.setattr(plan.os, "replace", broken)
    assert setup.run_setup(console=_console(Script(), Script(API_KEY))) == 1
    assert (home / "llm.env").read_text("utf-8") == "OTRA=1\n"
    assert not list(home.glob(".*"))


@pytest.mark.parametrize("bad", ["corto", BOT_TOKEN])
def test_a_token_that_is_there_is_never_changed(home, capsys, bad):
    _ready(home)
    content = f"TELEGRAM_BOT_TOKEN={bad}\n"
    (home / "telegram.env").write_text(content, encoding="utf-8")

    def verify(token):
        raise TelegramError("no lo reconoce", "unknown", bad_token=True)

    assert setup.run_setup(console=_console(Script(), verify=verify)) == 1
    assert (home / "telegram.env").read_text("utf-8") == content
    assert f"corrígelo en {home / 'telegram.env'}" in capsys.readouterr().out


def test_the_chat_id_is_added_without_network(home):
    _ready(home)
    (home / "telegram.env").write_text(f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\n")

    def verify(token):
        raise TelegramError("sin red", "no network")

    assert setup.run_setup(console=_console(Script("4242"), verify=verify)) == 0
    assert Settings.load(home).telegram_chat_id == 4242


@pytest.mark.parametrize("name", ["ronin.yaml", "data.key", "telegram.env", "x.env"])
def test_a_broken_link_stops_the_setup(home, tmp_path, capsys, name):
    home.mkdir()
    (home / name).symlink_to(tmp_path / "no-existe")
    assert setup.run_setup(console=_console(Script(), Script())) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert str(home / name) in err and str(tmp_path / "no-existe") in err
    assert [path.name for path in home.iterdir()] == [name]
    if name != "x.env":
        assert run_check() == 1
        assert "es un enlace a un archivo que no existe" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("rubric.yaml", "falta la rúbrica en {}"),
        ("profile.md", "{} está vacío"),
        ("data.key", "{} no tiene una clave válida"),
    ],
)
def test_an_empty_file_of_the_owner_is_named_and_kept(home, capsys, name, expected):
    _ready(home)
    (home / name).write_text("", encoding="utf-8")
    capsys.readouterr()
    assert setup.run_setup(console=_console(Script(), Script())) == 1
    captured = capsys.readouterr()
    assert expected.format(home / name) in captured.err
    assert "Listo" not in captured.out
    assert (home / name).read_bytes() == b""


def test_two_keys_in_the_same_file_are_both_asked(home, capsys):
    _ready(home)
    text = (home / "ronin.yaml").read_text("utf-8")
    data = yaml.safe_load(text)
    data["llm"]["providers"]["otro"] = {
        "type": "openai",
        "base_url": "https://api.example.com/v1",
        "api_key_env": "OTRA_KEY",
        "sources": ["himalayas"],
    }
    data["llm"]["steps"] = {"draft": {"provider": "otro", "model": "m"}}
    (home / "ronin.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    (home / "llm.env").unlink()
    hidden = Script(API_KEY, "otra-clave-inventada")
    assert setup.run_setup(console=_console(Script(), hidden)) == 0
    assert "OTRA_KEY=otra-clave-inventada" in (home / "llm.env").read_text("utf-8")


@pytest.mark.parametrize("name", ["anthropic", "openai", "openrouter", "gemini"])
def test_a_preset_only_asks_for_the_model(home, capsys, name, monkeypatch):
    preset = questions.PRESETS[name]
    monkeypatch.delenv(preset.api_key_env, raising=False)
    replies = [*CLAUDE_REPLIES, "4242"]
    replies[2:4] = [name, "un-modelo"]
    ask, hidden = Script(*replies), Script(BOT_TOKEN, API_KEY)
    assert setup.run_setup(console=_console(ask, hidden)) == 0
    assert not ask.replies and not hidden.replies

    llm = yaml.safe_load((home / "ronin.yaml").read_text("utf-8"))["llm"]
    assert llm == {
        "provider": name,
        "model": "un-modelo",
        "providers": {
            name: {
                "type": "openai",
                "base_url": preset.base_url,
                "api_key_env": preset.api_key_env,
            }
        },
    }
    assert (home / "llm.env").read_text("utf-8") == f"{preset.api_key_env}={API_KEY}\n"
    out = capsys.readouterr().out
    for option in questions.PRESETS:
        assert f"  {option}: " in out
    assert f"Models: {preset.models}" in out
    assert f"created at {preset.keys}" in out


def test_the_answers_file_accepts_a_preset(home, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    path = _answers_file(tmp_path, llm={"provider": "gemini", "model": "un-modelo"})
    assert setup.run_setup(path) == 1
    out = capsys.readouterr().out
    assert f"{home / 'llm.env'}: GEMINI_API_KEY" in out
    assert "se crea en https://aistudio.google.com/apikey" in out
    provider = Settings.load(home).llm_plan().main
    assert provider.base_url == questions.PRESETS["gemini"].base_url


@pytest.mark.parametrize("name", ["openai", "local", "api"])
def test_a_model_or_an_unknown_url_has_no_default(home, tmp_path, capsys, name):
    assert setup.run_setup(_answers_file(tmp_path, llm={"provider": name})) == 1
    err = capsys.readouterr().err
    assert "llm.model: falta" in err
    assert ("llm.base_url: falta" in err) is (name == "api")


def test_an_existing_file_is_kept_and_named(home, capsys):
    home.mkdir()
    home.chmod(0o755)
    rubric = (REPO / "config" / "rubric.yaml").read_text(encoding="utf-8")
    (home / "rubric.yaml").write_text(rubric, encoding="utf-8")

    main(["setup", "--answers", str(filled_example(home.parent))])

    assert (home / "rubric.yaml").read_text(encoding="utf-8") == rubric
    assert _mode(home) == 0o755
    out = capsys.readouterr().out
    kept = out[out.index("Ya existían") :]
    assert str(home / "rubric.yaml") in kept.split("\n\n")[0]


def test_upwork_and_local_model(home, tmp_path):
    path = _answers_file(
        tmp_path,
        llm={"provider": "local", "model": "modelo-local"},
        portals=["upwork"],
        search={"keywords": ["python", "fastapi"]},
    )
    main(["setup", "--answers", str(path)])

    searches = load_searches(home / "searches.yaml")
    assert [item["query"] for item in searches] == ["python", "fastapi"]
    assert load_sources(home / "searches.yaml") == {}
    settings = Settings.load(home)
    plan_ = settings.llm_plan()
    assert plan_.steps["score"].targets[0].model == "modelo-local"
    assert [item.name for item in secrets.secret_files(home)] == ["telegram.env"]


def test_the_example_answers_give_no_warning_of_rules(home, tmp_path, capsys):
    main(["setup", "--answers", str(_answers_file(tmp_path))])
    capsys.readouterr()

    run_check(as_json=True)
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert [item["status"] for item in checks if item["name"] == "rules"] == ["ok"]
    rubric = yaml.safe_load((home / "rubric.yaml").read_text(encoding="utf-8"))
    assert rubric["pricing"]["small_fixed_budget_max"] == 500


def test_every_builtin_portal_yields_a_valid_config(home, tmp_path, capsys):
    path = _answers_file(tmp_path, portals=list(questions.portal_choices()))
    main(["setup", "--answers", str(path)])
    capsys.readouterr()

    run_check(as_json=True)
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert [item for item in checks if item["name"] in ("rules", "portals")] == [
        {"name": "rules", "status": "ok", "message": "rúbrica: válida", "fix": ""},
        {"name": "portals", "status": "ok", "message": "portales: válidos", "fix": ""},
    ]


TRANSLATOR_REPLIES = (
    *CLAUDE_REPLIES[:4],
    "Translator",
    "legal translation, proofreading",
    *CLAUDE_REPLIES[6:13],
    "himalayas, freelancer, wwr",
    *CLAUDE_REPLIES[14:],
)


@pytest.mark.parametrize("from_file", [True, False])
def test_portals_search_with_the_words_of_the_owner(home, tmp_path, from_file):
    words = ["legal translation", "proofreading"]
    if from_file:
        path = _answers_file(
            tmp_path,
            portals=["himalayas", "freelancer", "wwr"],
            search={"keywords": words},
        )
        setup.run_setup(path)
    else:
        ask = Script(*TRANSLATOR_REPLIES)
        setup.run_setup(console=_console(ask, Script(*[""] * 9)))
    sources = load_sources(home / "searches.yaml")
    assert sources["himalayas"]["queries"] == words
    assert sources["freelancer"]["queries"] == words
    assert sources["wwr"]["feeds"] == [WWR_ALL_FEED]


@pytest.mark.parametrize(
    ("portals", "words", "said"),
    [
        (["pythonorg"], ["proofreading"], True),
        (["pythonorg"], ["proofreading", "Python 3"], False),
        (["pythonorg"], ["FastAPI"], False),
        (["himalayas"], ["proofreading"], False),
    ],
)
def test_the_python_board_is_explained(home, tmp_path, capsys, portals, words, said):
    owner = {"role": "Translator", "core_stack": ["legal"], "languages": ["en"]}
    path = _answers_file(
        tmp_path, portals=portals, search={"keywords": words}, owner=owner
    )
    setup.run_setup(path)
    out = capsys.readouterr().out
    assert ("python.org solo publica trabajos de Python" in out) is said
    # Con searches.yaml ya escrito, la respuesta no se usa.
    setup.run_setup(path)
    assert "python.org solo publica" not in capsys.readouterr().out


def test_the_console_explains_the_python_board(home, capsys):
    replies = list(TRANSLATOR_REPLIES)
    replies[13] = "pythonorg"
    setup.run_setup(console=_console(Script(*replies), Script("", "")))
    assert "python.org only has Python jobs" in capsys.readouterr().out


def test_installed_portals_are_offered_by_name(monkeypatch):
    monkeypatch.setattr(questions, "installed_names", lambda: ["externo", "llm"])
    choices = questions.portal_choices()
    assert choices["externo"].label == "externo"
    assert "llm" not in choices
    lines = questions.portal_lines()
    assert "externo: externo" in lines
    name = "contractsfinder: Contracts Finder"
    keys = "keywords, max_value_gbp"
    assert f"{name} (contratos públicos del Reino Unido: {keys})" in lines
    english = questions.portal_lines(en=True)
    assert "externo: externo" in english
    assert f"{name} (UK public contracts: {keys})" in english


# --- interrupciones -------------------------------------------------------


def test_interrupted_write_leaves_no_half_file(home, monkeypatch):
    calls = []
    link = os.link

    def failing(source, target):
        calls.append(target)
        if len(calls) == 2:
            raise KeyboardInterrupt
        link(source, target)

    monkeypatch.setattr(plan.os, "link", failing)
    assert setup.run_setup(filled_example(home.parent)) == 130
    assert [path.name for path in home.iterdir()] == ["ronin.yaml"]
    first = (home / "ronin.yaml").read_bytes()

    monkeypatch.setattr(plan.os, "link", link)
    setup.run_setup(filled_example(home.parent))
    assert sorted(path.name for path in home.iterdir()) == sorted(PLAN_FILES)
    assert (home / "ronin.yaml").read_bytes() == first


def test_write_error_is_reported(home, monkeypatch, capsys):
    def failing(source, target):
        raise PermissionError("sin permiso")

    monkeypatch.setattr(plan.os, "link", failing)
    assert setup.run_setup(filled_example(home.parent)) == 1
    assert "no se pudo escribir" in capsys.readouterr().err
    assert list(home.iterdir()) == []


@pytest.mark.parametrize(
    ("error", "tty", "code", "text"),
    [
        (EOFError(), False, 1, "--answers"),
        (EOFError(), True, 1, "Se cerró la entrada"),
        (setup.NoTerminal(), True, 1, "--answers"),
        (KeyboardInterrupt(), True, 130, "Interrumpido"),
    ],
)
def test_stopping_before_writing(home, monkeypatch, capsys, error, tty, code, text):
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: tty)
    assert setup.run_setup(console=_console(Script(error))) == code
    err = capsys.readouterr().err
    assert text in err
    assert "No se escribió nada" in err
    assert ("necesita una terminal" in err) == (text == "--answers")
    assert not home.exists()


@pytest.mark.parametrize("error", [EOFError(), KeyboardInterrupt()])
def test_stopping_at_the_secrets(home, monkeypatch, capsys, error):
    """La primera vez ya hay archivos; la segunda, esa corrida no escribió ninguno."""
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    setup.run_setup(console=_console(Script(*CLAUDE_REPLIES), Script(error)))
    assert "What was written is complete" in capsys.readouterr().err
    before = sorted(home.iterdir())
    setup.run_setup(console=_console(Script(), Script(error)))
    assert "No se escribió nada" in capsys.readouterr().err
    assert sorted(home.iterdir()) == before


def test_write_new_never_overwrites(tmp_path):
    target = tmp_path / "a.yaml"
    assert write_new(target, "uno\n") is True
    assert write_new(target, "dos\n") is False
    assert target.read_text(encoding="utf-8") == "uno\n"
    (tmp_path / "roto").symlink_to(tmp_path / "no-existe")
    assert write_new(tmp_path / "roto", "tres\n") is False


@pytest.fixture(params=["ENOTSUP", "EOPNOTSUPP", "EPERM", "EXDEV", "ENOSYS"])
def no_links(request, monkeypatch):
    def refused(source, target):
        raise OSError(getattr(errno, request.param), "sin enlaces duros")

    monkeypatch.setattr(plan.os, "link", refused)


def test_without_hard_links_the_file_is_still_new(tmp_path, no_links):
    target = tmp_path / "data.key"
    assert write_new(target, "uno\n") is True
    assert write_new(target, "dos\n") is False
    assert target.read_text(encoding="utf-8") == "uno\n"
    assert _mode(target) == 0o600
    (tmp_path / "roto").symlink_to(tmp_path / "no-existe")
    assert write_new(tmp_path / "roto", "tres\n") is False
    assert sorted(path.name for path in tmp_path.iterdir()) == ["data.key", "roto"]


@pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "lleno"), KeyboardInterrupt()])
def test_without_hard_links_a_failed_write_leaves_nothing(
    tmp_path, monkeypatch, no_links, error
):
    fsync, calls = os.fsync, []

    def second_fails(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise error
        fsync(fd)

    monkeypatch.setattr(plan.os, "fsync", second_fails)
    with pytest.raises(type(error)):
        write_new(tmp_path / "data.key", "uno\n")
    assert len(calls) == 2
    assert list(tmp_path.iterdir()) == []


def test_a_file_created_at_the_last_moment_is_kept(tmp_path, monkeypatch):
    target = tmp_path / "data.key"
    fchmod = os.fchmod

    def late(fd, mode):
        target.write_text("la del otro\n", encoding="utf-8")
        fchmod(fd, mode)

    monkeypatch.setattr(plan.os, "fchmod", late)
    assert write_new(target, "la mía\n") is False
    assert target.read_text(encoding="utf-8") == "la del otro\n"
    assert [path.name for path in tmp_path.iterdir()] == ["data.key"]


def test_the_lock_is_held_while_asking(home, capsys):
    """El segundo setup se detiene; el primero no pierde lo que ya respondieron."""
    ask = Script(*CLAUDE_REPLIES)
    second: list[int] = []

    def last(prompt):
        reply = ask(prompt)
        if not ask.replies:
            second.append(setup.run_setup(console=_console(Script())))
        return reply

    setup.run_setup(console=_console(last, Script(EOFError())))
    assert second == [1]
    assert "otro `uv run ronin setup` está en marcha" in capsys.readouterr().err
    assert sorted(path.name for path in home.iterdir()) == sorted(PLAN_FILES)


def test_stopping_keeps_a_directory_that_was_there(home):
    private_dir(home)
    assert setup.run_setup(console=_console(Script(KeyboardInterrupt()))) == 130
    assert list(home.iterdir()) == []


def test_two_setups_at_once(home, capsys):
    private_dir(home)
    with plan.config_lock(home):
        assert setup.run_setup(console=_console(Script())) == 1
    err = capsys.readouterr().err
    assert "`uv run ronin setup`" in err and str(home) in err
    assert list(home.iterdir()) == []

    assert main(["setup", "--answers", str(filled_example(home.parent))]) == 1
    assert sorted(path.name for path in home.iterdir()) == sorted(PLAN_FILES)


def test_private_dir_tightens_only_an_empty_directory(tmp_path):
    empty, used = tmp_path / "vacio", tmp_path / "usado"
    for path in (empty, used):
        path.mkdir()
        path.chmod(0o755)
    (used / "algo").touch()
    private_dir(empty)
    private_dir(used)
    assert (_mode(empty), _mode(used)) == (0o700, 0o755)


def test_a_changed_template_is_noticed(monkeypatch, tmp_path):
    answers = setup.load_answers(filled_example(tmp_path), Language())
    template = tmp_path / "rubric.yaml"
    monkeypatch.setattr(plan, "BUNDLED_RUBRIC_PATH", template)
    original = (REPO / "config" / "rubric.yaml").read_text(encoding="utf-8")
    for text in (
        "filters: {}\n",
        re.sub(r"reputation:\n", "otra:\n", original),
        original.replace("- {min: 50, points: 10}", "- {points: 10, min: 50}"),
        original.replace("  small_fixed_budget_max:", "  'small_fixed_budget_max':"),
        original.replace("  fixed_rate_min:", "  'fixed_rate_min':"),
    ):
        template.write_text(text, encoding="utf-8")
        with pytest.raises(RuntimeError, match="default_rubric"):
            plan.build_files(answers, ["rubric.yaml"], Language())


def _rubric(tmp_path: Path, low: object, floor: object, fixed: object) -> Rubric:
    answers = setup.load_answers(filled_example(tmp_path), Language())
    for key, value in (
        ("rates.hourly_min", low),
        ("rates.hourly_floor", floor),
        ("rates.fixed_min", fixed),
    ):
        answers[key] = QUESTION[key].parse(value)
    path = tmp_path / "rubric.yaml"
    text = plan.build_files(answers, ["rubric.yaml"], Language())["rubric.yaml"]
    path.write_text(text, encoding="utf-8")
    return Rubric.load(path)


def test_the_shipped_rates_give_the_shipped_amounts(tmp_path):
    _rubric(tmp_path, 25, 45, 50)
    shipped = (REPO / "config" / "rubric.yaml").read_text(encoding="utf-8")
    assert (tmp_path / "rubric.yaml").read_text(encoding="utf-8") == shipped.replace(
        "reputation:\n  enabled: true", "reputation:\n  enabled: false"
    )


def test_a_lower_rate_scores_the_jobs_that_pay_it(tmp_path):
    rubric = _rubric(tmp_path, 15, 18, 100)
    points = {
        pay: _rate_criterion({"job_type": "hourly", "hourly_max": pay}, None, rubric)[0]
        for pay in (14, 15, 20, 21, 30)
    }
    assert points == {14: 0, 15: 4, 20: 4, 21: 7, 30: 10}
    caps = rubric.raw["scoring"]["client"]["low_rate"]["caps"]
    assert caps == [{"below": 9, "cap": 8}, {"below": 15, "cap": 18}]
    assert rubric.raw["pricing"]["small_fixed_budget_max"] == 200


@pytest.mark.parametrize(
    "rate", ["0.00001", "0.125", "3.33", "17.75", "33.333333", 60, 10**9]
)
def test_amounts_stay_ordered_and_valid_with_any_rate(tmp_path, rate):
    raw = _rubric(tmp_path, rate, rate, rate).raw
    bands = [band["min"] for band in raw["scoring"]["rate"]["bands"]]
    assert bands == sorted(set(bands), reverse=True)
    assert bands[-2:] == [float(rate), 0]
    low, high = (cap["below"] for cap in raw["scoring"]["client"]["low_rate"]["caps"])
    assert 0 < low < high == float(rate)
    assert raw["filters"]["hourly_rate_min"] == float(rate)
    assert raw["pricing"]["small_fixed_budget_max"] >= 1


# --- archivo de respuestas ------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "label"),
    [
        ({"telegram": {"bot_token": "x"}}, "telegram.bot_token"),
        ({"TELEGRAM_CHAT_ID": 4242}, "TELEGRAM_CHAT_ID"),
        ({"llm": {"provider": "api", "api_key": "x"}}, "llm.api_key"),
        ({"profile": {"facts": ["bien", BOT_TOKEN]}}, "profile.facts[1]"),
        ({"llm": {"api_key_env": "sk-" + "a" * 30}}, "llm.api_key_env"),
        ({"otros": {"sk-" + "b" * 30: 1}}, "otros"),
    ],
)
def test_a_secret_in_the_answers_file_is_rejected(home, tmp_path, capsys, extra, label):
    path = _answers_file(tmp_path, **extra)
    assert setup.run_setup(path) == 1
    err = capsys.readouterr().err
    assert "no admite secretos" in err
    assert label in err
    for value in (BOT_TOKEN, "a" * 30, "b" * 30):
        assert value not in err
    assert not home.exists()


def test_the_untouched_example_is_refused(home, capsys):
    assert main(["setup", "--answers", str(EXAMPLE)]) == 1
    err = capsys.readouterr().err
    for key in ("profile.name", "profile.location", "profile.facts"):
        assert f"{key}: sigue siendo la del ejemplo; escribe la tuya" in err
    # Lo que una persona real puede compartir con el ejemplo no se objeta.
    assert "owner." not in err and "rates." not in err
    assert not home.exists()


def test_one_example_fact_among_real_ones_is_refused(home, tmp_path, capsys):
    data = yaml.safe_load(filled_example_text())
    fact = setup.EXAMPLE_ANSWERS["profile.facts"]
    data |= {"ui_language": "en"}
    data["profile"]["facts"].append(fact)
    path = tmp_path / "answers.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert setup.run_setup(path) == 1
    err = capsys.readouterr().err
    assert "profile.facts: it is still the example's; write your own" in err
    assert "profile.name" not in err


@pytest.mark.parametrize(
    ("language", "choices"), [("es", "? (s, n): "), ("en", "? (y, n): ")]
)
def test_the_chat_id_prompt_offers_the_keys_of_its_language(language, choices):
    ask = Script("", choices[3])
    console = _console(ask, senders=lambda token: [Sender(4242, "Ana")])
    console.language.ui_language = language
    assert setup._ask_chat_id(console, BOT_TOKEN) == 4242
    assert ask.prompts[-1].endswith(choices)


def test_all_the_errors_are_reported_together(home, tmp_path, capsys):
    data = yaml.safe_load(filled_example_text())
    del data["rates"]["fixed_min"]
    data |= {"ui_language": "en", "timezone": "Marte/Base", "color": "azul"}
    path = tmp_path / "answers.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    assert setup.run_setup(path) == 1
    err = capsys.readouterr().err
    assert "color: unknown key" in err
    assert "timezone: it is not an IANA timezone" in err
    assert "rates.fixed_min: it is missing" in err


def test_a_key_of_another_provider_is_an_error(home, tmp_path, capsys):
    path = _answers_file(
        tmp_path, llm={"provider": "claude", "base_url": "https://example.com/v1"}
    )
    assert setup.run_setup(path) == 1
    assert "llm.base_url: no se usa con llm.provider claude" in capsys.readouterr().err


@pytest.mark.parametrize("text", [None, "a: [secreto-suelto\n", "- lista\n"])
def test_an_unusable_answers_file(home, tmp_path, capsys, text):
    path = tmp_path / "answers.yaml"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert setup.run_setup(path) == 1
    err = capsys.readouterr().err
    assert "YAML" in err
    assert "secreto-suelto" not in err


@pytest.mark.parametrize(
    ("line", "text"),
    [
        ("timezone: 2024-13-45", "entre comillas"),
        ("timezone: &z Etc/UTC\nowner: *z", "alias"),
        ("owner: &o [*o]", "alias"),
        ("- *importante", "alias"),
        ("rates: 1" + "0" * 40, "demasiado grande"),
        ("rates: 1" + "0" * 5000, "entre comillas"),
        ("rates: 0x1" + "0" * 5000, "demasiado grande"),
        ("a: " + "[" * 60 + "]" * 60, "demasiados niveles"),
        ("a: " + "[" * 5000 + "]" * 5000, "demasiados niveles"),
        ("a: b: c", "línea 1"),
    ],
)
def test_a_value_yaml_cannot_read_is_one_line(home, tmp_path, capsys, line, text):
    path = tmp_path / "answers.yaml"
    path.write_text(line + "\n", encoding="utf-8")
    assert setup.run_setup(path) == 1
    err = capsys.readouterr().err
    assert text in err
    assert len(err.splitlines()) == 1 and len(err) < 400
    assert not home.exists()


@pytest.mark.parametrize(
    ("old", "new", "text"),
    [
        ("fixed_min: 500", "fixed_min: 1.000", "rates.fixed_min: escribe el número"),
        ("fixed_min: 500", "fixed_min: 1,000", "rates.fixed_min: escribe el número"),
        ("fixed_min: 500", "fixed_min: 1.0e+300", "rates.fixed_min: es demasiado"),
        ("facts:", "facts:\n    - Logro: bajé costos", "hecho 1: debe ser un texto"),
    ],
)
def test_what_yaml_changes_is_not_accepted(home, tmp_path, capsys, old, new, text):
    source = filled_example_text()
    assert source.count(old) == 1
    path = tmp_path / "answers.yaml"
    path.write_text(source.replace(old, new), encoding="utf-8")
    assert setup.run_setup(path) == 1
    err = capsys.readouterr().err
    assert text in err
    if "hecho" in text:
        assert "entre comillas" in err
    assert not home.exists()


# --- validadores ----------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("ui_language", "EN", "en"),
        ("timezone", "Etc/UTC", "Etc/UTC"),
        ("llm.provider", "local", "local"),
        ("llm.base_url", "http://localhost:1/v1", "http://localhost:1/v1"),
        ("llm.api_key_env", "MI_CLAVE", "MI_CLAVE"),
        ("llm.model", " un  modelo ", "un modelo"),
        ("llm.claude_model", "", None),
        ("owner.role", "Dev", "Dev"),
        ("owner.core_stack", "a, b,,a", ["a", "b"]),
        ("owner.other_stack", [], []),
        ("owner.languages", "es, en", ["es", "en"]),
        ("owner.max_hours_per_week", "30", 30),
        ("owner.max_hours_per_week", None, None),
        ("owner.letter_language", "posting", "posting"),
        ("rates.hourly_min", "32.5", 32.5),
        ("rates.hourly_floor", 40, 40),
        ("rates.hourly_floor", "0.125", 0.125),
        ("rates.fixed_min", "500", 500),
        ("portals", "Himalayas", ["himalayas"]),
        ("search.keywords", ["python"], ["python"]),
        ("profile.name", "Alguien", "Alguien"),
        ("profile.location", None, None),
        ("profile.facts", "uno\ndos", ["uno", "dos"]),
        ("profile.facts", "HECHO 10\nNIVELES", ["HECHO 10", "NIVELES"]),
    ],
)
def test_valid_answers(key, value, expected):
    assert QUESTION[key].parse(value) == expected


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ui_language", "fr"),
        ("timezone", "Marte/Base"),
        ("llm.provider", "otro"),
        ("llm.base_url", "ftp://example.com"),
        ("llm.base_url", "https://u:p@example.com"),
        ("llm.base_url", "https://api.example.com/v1?k=1"),
        ("llm.base_url", "HTTP://api.example.com/v1"),
        ("llm.base_url", f"https://api.telegram.org/bot{BOT_TOKEN}/getMe"),
        ("llm.api_key_env", "minusculas"),
        ("llm.api_key_env", "TELEGRAM_BOT_TOKEN"),
        ("llm.api_key_env", "FREELANCER_TOKEN"),
        ("llm.model", " "),
        ("llm.model", f"x_{BOT_TOKEN}"),
        ("llm.claude_model", ["lista"]),
        ("owner.role", "x" * 201),
        ("owner.role", True),
        ("owner.role", "sk-" + "a" * 30),
        ("owner.core_stack", ","),
        ("owner.other_stack", 3),
        ("owner.languages", "xx"),
        ("owner.max_hours_per_week", 200),
        ("owner.letter_language", "xx"),
        ("rates.hourly_min", 0),
        ("rates.hourly_floor", "nan"),
        ("rates.hourly_floor", True),
        ("rates.fixed_min", "mucho"),
        ("rates.fixed_min", "1.000"),
        ("rates.fixed_min", "1,000"),
        ("rates.fixed_min", "1.234.567"),
        ("rates.fixed_min", 10**400),
        ("portals", "no-existe"),
        ("search.keywords", []),
        ("profile.name", "NOMBRE"),
        ("profile.location", "CIUDAD"),
        ("profile.facts", []),
        ("profile.facts", 3),
        ("profile.facts", ["HECHO 1: algo"]),
        ("owner.role", "NIVEL developer"),
        ("owner.core_stack", "Python, NIVEL"),
        ("owner.other_stack", ["HECHO 2"]),
        ("profile.facts", [f"uso bot{BOT_TOKEN}"]),
    ],
)
def test_invalid_answers(key, value):
    with pytest.raises(AnswerError) as caught:
        QUESTION[key].parse(value)
    assert caught.value.es and caught.value.en


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("NIVEL developer", False),
        ("NIVELES developer", True),
        ("HECHO 1.", False),
        ("HECHO 12", True),
        ("RENOMBRE", True),
        ("(CIUDAD)", False),
    ],
)
@pytest.mark.parametrize(
    "key", ["owner.role", "owner.core_stack", "profile.name", "profile.facts"]
)
def test_setup_and_check_agree_on_placeholders(tmp_path, key, value, accepted):
    answers = setup.load_answers(filled_example(tmp_path), Language())
    as_list = isinstance(answers[key], list)
    answers[key] = [value] if as_list else value
    path = tmp_path / "profile.md"
    path.write_text(
        plan.build_files(answers, ["profile.md"], Language())["profile.md"],
        encoding="utf-8",
    )
    assert (preflight._check_profile(path) == []) is accepted
    if accepted:
        assert QUESTION[key].parse(value) == answers[key]
    else:
        with pytest.raises(AnswerError, match="marcadores"):
            QUESTION[key].parse(value)


def test_every_question_has_a_valid_and_an_invalid_case():
    def keys(test):
        return {case[0] for case in test.pytestmark[0].args[1]}

    assert keys(test_valid_answers) == set(QUESTION)
    assert keys(test_invalid_answers) == set(QUESTION)


def test_the_console_repeats_a_question_until_it_is_valid(capsys):
    console = _console(Script("", "fr", "en"))
    question = copy.copy(QUESTION["ui_language"])
    object.__setattr__(question, "default", questions.REQUIRED)
    assert setup._ask(question, console, {}) == "en"
    out = capsys.readouterr().out
    assert "hace falta una respuesta" in out
    assert "usa uno de: es, en" in out


def test_the_detected_timezone_is_offered_to_confirm(monkeypatch, capsys):
    monkeypatch.setenv("TZ", "America/Lima")
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return ""

    assert setup._ask(QUESTION["timezone"], _console(ask), {}) == "America/Lima"
    assert "[America/Lima]" in prompts[0]
    assert "Detectada en esta máquina: America/Lima" in capsys.readouterr().out


def test_an_undetected_timezone_is_said(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(zone, "LOCALTIME", tmp_path / "no")
    monkeypatch.setattr(zone, "TIMEZONE_FILE", tmp_path / "no")
    console = _console(Script("America/Lima"))
    assert setup._ask(QUESTION["timezone"], console, {}) == "America/Lima"
    assert "No se pudo detectar" in capsys.readouterr().out


# --- secretos y chat id ---------------------------------------------------


def _claude_ready(home) -> None:
    ask = Script(*CLAUDE_REPLIES)
    assert setup.run_setup(console=_console(ask, Script("", ""))) == 1


def test_skipped_secrets_are_listed(home, capsys):
    _claude_ready(home)
    out = capsys.readouterr().out
    assert "You still have to fill in" in out
    assert "claude.env: CLAUDE_CODE_OAUTH_TOKEN" in out
    assert not (home / "telegram.env").exists()


def test_the_chat_id_dialog(home, capsys):
    _claude_ready(home)
    results = [
        TelegramError("sin red", "no network"),
        [],
        [Sender(1, "Otro"), Sender(4242, "Alguien")],
    ]

    def senders(token):
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    ask = Script("-5", "", "", "", "n", "sí")
    hidden = Script("no-es-un-token", BOT_TOKEN, "")
    console = _console(ask, hidden, senders)
    console.language.ui_language = setup.saved_language(home)
    setup.run_setup(console=console)

    assert "TELEGRAM_CHAT_ID=4242\n" in (home / "telegram.env").read_text("utf-8")
    out = capsys.readouterr().out
    assert "it does not look like a bot token" in out
    assert "no network" in out
    assert "there are no messages yet" in out
    assert "the chat id is a positive number" in out


def test_a_rejected_token_is_asked_again(home):
    _claude_ready(home)

    def senders(token):
        raise TelegramError("no", "no", bad_token=True)

    hidden = Script(BOT_TOKEN, "", "")
    setup.run_setup(console=_console(Script(""), hidden, senders))
    assert not hidden.replies
    assert not (home / "telegram.env").exists()


def test_a_revoked_token_is_rejected_when_the_chat_id_is_typed(home, capsys):
    _claude_ready(home)
    revoked = BOT_TOKEN.replace("A", "B")

    def verify(token):
        if token == revoked:
            raise TelegramError("revocado", "revoked", bad_token=True)

    ask, hidden = Script("4242"), Script(revoked, BOT_TOKEN, "")
    setup.run_setup(console=_console(ask, hidden, verify=verify))
    assert "revocado" in capsys.readouterr().out
    assert BOT_TOKEN in (home / "telegram.env").read_text("utf-8")


def test_without_network_the_token_is_saved_unverified(home, capsys):
    _claude_ready(home)

    def verify(token):
        raise TelegramError("sin red", "no network")

    console = _console(Script("4242"), Script(BOT_TOKEN, ""), verify=verify)
    setup.run_setup(console=console)
    out = capsys.readouterr().out
    assert "sin red" in out and "sin verificar" in out
    assert BOT_TOKEN in (home / "telegram.env").read_text("utf-8")


def test_portal_secrets_are_optional(home, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    main(["setup", "--answers", str(filled_example(home.parent))])
    info = SimpleNamespace(name="himalayas", label="Himalayas", secrets=("UN_SECRETO",))
    monkeypatch.setattr(
        secrets, "load_registry", lambda sources: [SimpleNamespace(info=info)]
    )
    capsys.readouterr()
    main(["setup", "--answers", str(filled_example(home.parent))])
    assert "himalayas.env: UN_SECRETO (opcional)" in capsys.readouterr().out


def test_a_broken_existing_file_reaches_the_check(home, capsys):
    home.mkdir()
    (home / "ronin.yaml").write_text("mode: [sin cerrar\n", encoding="utf-8")
    assert main(["setup", "--answers", str(filled_example(home.parent))]) == 1
    captured = capsys.readouterr()
    assert "configuración inválida" in captured.err
    assert captured.out.rstrip().endswith("uv run ronin check")


def test_hidden_input_never_falls_back_to_echo(monkeypatch):
    monkeypatch.setattr(getpass, "getpass", lambda prompt: "valor")
    assert setup.ask_hidden("x: ") == "valor"

    def echoing(prompt):
        warnings.warn("se vería", getpass.GetPassWarning, stacklevel=1)
        return "visible"

    monkeypatch.setattr(getpass, "getpass", echoing)
    with pytest.raises(EOFError):
        setup.ask_hidden("x: ")


def _transport(
    status: int, payload: object, method: str = "getUpdates"
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/bot{BOT_TOKEN}/{method}"
        if isinstance(payload, str):
            return httpx.Response(status, text=payload)
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler)


def _update(chat_id: int, kind: str = "private", **user) -> dict:
    return {"message": {"chat": {"id": chat_id, "type": kind}, "from": user}}


def test_fetch_senders():
    updates = [
        _update(1, first_name="Ana", last_name="B", username="ana"),
        _update(2, first_name="x\u202e\n\x1b[31m" + "y" * 200),
        _update(-3, "group", first_name="Grupo"),
        _update(1, first_name="Ana"),
        {"edited_message": {}},
        "basura",
        _update(4),
    ]
    found = fetch_senders(
        BOT_TOKEN, transport=_transport(200, {"ok": True, "result": updates})
    )
    assert [item.chat_id for item in found] == [4, 1, 2]
    assert found[0].name == "?"
    assert found[2].name.isprintable() and len(found[2].name) <= 80


@pytest.mark.parametrize(
    ("status", "payload", "text", "bad_token"),
    [
        (401, {}, "no reconoce", True),
        (409, {}, "webhook", False),
        (502, "<html>", "HTTP 502", False),
        (200, {"ok": False}, "HTTP 200", False),
    ],
)
def test_fetch_senders_errors(status, payload, text, bad_token):
    with pytest.raises(TelegramError, match=text) as caught:
        fetch_senders(BOT_TOKEN, transport=_transport(status, payload))
    assert caught.value.bad_token is bad_token


def test_verify_token():
    ok = _transport(200, {"ok": True, "result": {"id": 1}}, "getMe")
    assert verify_token(BOT_TOKEN, transport=ok) is None
    for status, payload, bad in ((401, {}, True), (200, {"result": []}, False)):
        with pytest.raises(TelegramError) as caught:
            verify_token(BOT_TOKEN, transport=_transport(status, payload, "getMe"))
        assert caught.value.bad_token is bad


def test_a_network_error_does_not_show_the_token():
    def handler(request):
        raise httpx.ConnectError(f"falló {request.url}", request=request)

    with pytest.raises(TelegramError) as caught:
        fetch_senders(BOT_TOKEN, transport=httpx.MockTransport(handler))
    assert "ConnectError" in caught.value.es
    assert BOT_TOKEN not in caught.value.es + caught.value.en
    assert caught.value.__suppress_context__
