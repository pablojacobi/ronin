"""`ronin check`: salida JSON, qué hacer en cada fallo, y `config_version`."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from ronin import cli, preflight
from ronin.cli import main
from ronin.config import CONFIG_VERSION, ConfigError, Settings
from ronin.portals.base import Capability
from ronin.portals.freelancer.portal import Freelancer
from ronin.preflight import _submit_secrets, run_check, unmounted_binary, unmounted_cli
from ronin.redact import MASK, known_secrets, looks_like_secret, redact
from ronin.setup import run_setup
from tests.conftest import filled_example_text

REPO = Path(__file__).resolve().parents[1]
BOT_TOKEN = "123456789:" + "A" * 35
OAUTH = "oauth-inventado-1234"
STATUSES = {"ok", "warning", "error", "skipped"}


@pytest.fixture
def home(tmp_path, monkeypatch, capsys) -> Path:
    """Una instalación completa, con un proveedor claude_cli falso."""
    config = tmp_path / "config"
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\necho 1.0.0\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(binary))
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "RONIN_CLAUDE_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    answers = yaml.safe_load(filled_example_text())
    answers["llm"] = {"provider": "claude"}
    path = tmp_path / "answers.yaml"
    path.write_text(yaml.safe_dump(answers), encoding="utf-8")
    run_setup(path)
    (config / "telegram.env").write_text(
        f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_CHAT_ID=4242\n", encoding="utf-8"
    )
    (config / "claude.env").write_text(
        f"CLAUDE_CODE_OAUTH_TOKEN={OAUTH}\n", encoding="utf-8"
    )
    capsys.readouterr()
    return config


def _edit(path: Path, **changes) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) | changes
    data = {key: value for key, value in data.items() if value is not None}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _report(capsys) -> tuple[int, dict]:
    capsys.readouterr()
    code = main(["check", "--json"])
    captured = capsys.readouterr()
    assert captured.err == ""
    return code, json.loads(captured.out)


def _named(report: dict, name: str) -> list[dict]:
    return [item for item in report["checks"] if item["name"] == name]


def test_json_shape_of_a_healthy_install(home, capsys):
    code, report = _report(capsys)
    assert code == 0
    assert set(report) == {"ok", "checks"}
    assert report["ok"] is True
    for item in report["checks"]:
        assert set(item) == {"name", "status", "message", "fix"}
        assert item["status"] in STATUSES
        assert all(isinstance(value, str) for value in item.values())
        assert item["message"]
    assert _named(report, "telegram")[0]["status"] == "ok"


@pytest.mark.parametrize("language", ["es", "en"])
def test_every_failure_says_what_to_do(home, tmp_path, monkeypatch, capsys, language):
    _edit(home / "ronin.yaml", ui_language=language, timezone="Marte/Base")
    (home / "telegram.env").write_text("", encoding="utf-8")
    (home / "smtp.env").write_text("", encoding="utf-8")
    (home / "smtp.env").chmod(0o644)
    (home / "data.key").unlink()
    (home / "claude.env").unlink()
    (home / "profile.md").write_text("- NOMBRE\n", encoding="utf-8")
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(tmp_path / "no-existe"))

    code, report = _report(capsys)
    assert code == 1 and report["ok"] is False
    failed = {i["name"] for i in report["checks"] if i["status"] == "error"}
    assert {"config_files", "timezone", "email", "profile", "llm"} <= failed
    for item in report["checks"]:
        if item["status"] in ("error", "warning"):
            assert item["fix"], item

    assert run_check() == 1
    captured = capsys.readouterr()
    label = "how to fix: " if language == "en" else "qué hacer: "
    assert captured.err.count(label) == len(
        [item for item in report["checks"] if item["status"] == "error"]
    )


def test_the_provider_is_not_ready_without_claude_env(home, capsys):
    [ready] = _named(_report(capsys)[1], "llm")
    assert (ready["status"], ready["message"]) == ("ok", "proveedor de LLM: listo")

    (home / "claude.env").unlink()
    code, report = _report(capsys)
    assert code == 1
    [llm] = _named(report, "llm")
    assert llm["status"] == "skipped"
    assert llm["message"] == "proveedor de LLM: falta resolver claude.env"
    [missing] = [i for i in report["checks"] if i["status"] == "error"]
    assert missing["name"] == "config_files" and "claude.env" in missing["message"]


def test_no_secret_reaches_either_output(home, capsys):
    raw = (home / "ronin.yaml").read_text(encoding="utf-8")
    for bad in (
        raw + f"mode: {OAUTH}\n",
        raw + f"otra: [{BOT_TOKEN}\n",
        raw.replace("Etc/UTC", BOT_TOKEN),
    ):
        (home / "ronin.yaml").write_text(bad, encoding="utf-8")
        run_check()
        run_check(as_json=True)
        captured = capsys.readouterr()
        for secret in (BOT_TOKEN, "A" * 12, OAUTH):
            assert secret not in captured.out + captured.err


def test_an_unreadable_structure_is_an_error_without_its_content(home, capsys):
    (home / "ronin.yaml").write_bytes(b"mode: \xff\xfe contenido\n")
    (home / "rubric.yaml").write_bytes(b"\xff\xfe")
    code, report = _report(capsys)
    assert code == 1
    assert _named(report, "ronin_yaml")[0]["status"] == "error"
    assert _named(report, "rules")[0]["status"] == "error"
    assert _named(report, "llm") == []


def test_upwork_is_a_warning_only_when_it_is_used(home, capsys):
    main(["check", "--json"])
    assert "upwork" not in capsys.readouterr().out.lower()
    _edit(home / "searches.yaml", searches=[{"name": "a", "query": "a"}])
    code, report = _report(capsys)
    assert code == 0
    assert _named(report, "upwork")[0]["status"] == "warning"


@pytest.mark.parametrize(
    ("sources", "status", "text"),
    [
        ({"nope": {"enabled": True}}, "error", "no hay un portal llamado nope"),
        ({"himalayas": 1}, "error", "sources.himalayas debe ser un objeto"),
        (
            {"freelancer": {"enabled": True, "min_hourly_usd": "x-privado"}},
            "error",
            "min_hourly_usd debe ser un número",
        ),
        (
            {"himalayas": {"enabled": True, "queries": "x-privado"}},
            "error",
            "queries debe ser una lista de textos",
        ),
        (
            {"himalayas": {"enabled": True, "clave_rara": "x-privado"}},
            "warning",
            "no usa la clave clave_rara",
        ),
        ({"upwork": {"enabled": True}}, "warning", "upwork: no busca nada"),
        ({"upwork": {"enabled": "yes"}}, "warning", "upwork: no busca nada"),
        ({"hn": {"enabled": "x-privado"}}, "error", "sources.hn.enabled debe ser"),
        ({"nope": {"enabled": 2}}, "error", "true/false, yes/no, y/n, on/off o 1/0"),
        ({"nope": {"enabled": 1}}, "error", "no hay un portal llamado nope"),
        ({"upwork": {"enabled": 1}}, "warning", "upwork: no busca nada"),
        ({"upwork": {"enabled": "1"}}, "warning", "upwork: no busca nada"),
    ],
)
def test_a_bad_portal_block_is_reported(home, capsys, sources, status, text):
    _edit(home / "searches.yaml", sources=sources)
    code, report = _report(capsys)
    assert code == (1 if status == "error" else 0)
    found = [i for i in _named(report, "portals") if text in i["message"]]
    assert [item["status"] for item in found] == [status]
    assert found[0]["fix"]
    assert "x-privado" not in json.dumps(report)


def test_disabled_or_empty_portal_blocks_are_not_checked(home, capsys):
    sources = {
        "nope": {"enabled": False},
        "hn": None,
        "himalayas": {"enabled": "no", "clave_rara": 1},
        "upwork": {"enabled": "off"},
        "otro": {"enabled": 0},
        "otro_mas": {"enabled": "0"},
    }
    _edit(home / "searches.yaml", sources=sources)
    code, report = _report(capsys)
    assert code == 0
    assert [item["status"] for item in _named(report, "portals")] == ["ok"]


@pytest.mark.parametrize("language", ["es", "en"])
def test_bids_without_their_token_are_an_error(home, capsys, language):
    _edit(home / "ronin.yaml", ui_language=language)
    env_file = home / "freelancer.env"

    def check(bids: object, enabled: bool = True) -> tuple[int, list[dict]]:
        block = {"enabled": enabled, "queries": ["a"], "bids_enabled": bids}
        _edit(home / "searches.yaml", sources={"freelancer": block})
        code, report = _report(capsys)
        return code, _named(report, "portals")

    code, [found] = check(True)
    assert code == 1 and found["status"] == "error"
    assert "bids_enabled" in found["message"]
    assert (
        f"FREELANCER_TOKEN {'en' if language == 'es' else 'is missing in'} "
        in (found["message"])
    )
    assert str(env_file) in found["message"] and str(env_file) in found["fix"]
    assert "sources.freelancer.bids_enabled" in found["fix"]

    assert check(False)[0] == 0
    # Solo `true` prende el envío; con otro valor no se envía y no falta nada.
    for other in (1, "true", "yes"):
        assert _submit_secrets(home, Freelancer, {"bids_enabled": other}) == []
    assert _submit_secrets(home, Freelancer, {"bids_enabled": True}) != []
    assert check(True, enabled=False)[0] == 0
    env_file.write_text("FREELANCER_TOKEN=inventado\n", encoding="utf-8")
    assert check(True)[0] == 0


def test_a_portal_that_does_not_send_needs_no_token(home):
    class ReadOnly(Freelancer):
        info = replace(
            Freelancer.info,
            capabilities=Freelancer.info.capabilities - {Capability.SUBMIT},
        )

    assert _submit_secrets(home, ReadOnly, {"bids_enabled": True}) == []


def test_a_search_of_an_unknown_portal_is_an_error(home, capsys):
    search = {"name": "a", "query": "a", "portal": "nope"}
    _edit(home / "searches.yaml", searches=[search])
    code, report = _report(capsys)
    assert code == 1
    message = _named(report, "rules")[0]["message"]
    assert "portal desconocido 'nope'" in message and "upwork" in message


# --- config_version -------------------------------------------------------


@pytest.mark.parametrize("version", [None, 1])
def test_old_configs_keep_auto_send_and_are_warned(home, capsys, version):
    _edit(home / "ronin.yaml", config_version=version, proposal=None)
    settings = Settings.load(home)
    assert settings.config_version == 1
    assert settings.auto_send is True
    code, report = _report(capsys)
    assert code == 0
    assert _named(report, "auto_send")[0]["status"] == "warning"

    _edit(home / "ronin.yaml", proposal={"auto_send": True})
    assert _named(_report(capsys)[1], "auto_send")[0]["status"] == "ok"


def test_version_2_does_not_send_by_default(home, capsys):
    _edit(home / "ronin.yaml", proposal=None)
    assert Settings.load(home).auto_send is False
    assert _named(_report(capsys)[1], "auto_send")[0]["status"] == "ok"


@pytest.mark.parametrize("version", [CONFIG_VERSION + 1, 0, "dos", True])
def test_other_versions_are_rejected(home, version):
    _edit(home / "ronin.yaml", config_version=version)
    with pytest.raises(ConfigError, match="config_version") as caught:
        Settings.load(home)
    if version == CONFIG_VERSION + 1:
        assert "actualiza" in str(caught.value).lower()


# --- Docker sin CLAUDE_BINARY ---------------------------------------------


def test_run_and_check_explain_the_missing_binary(home, monkeypatch, capsys):
    # Lo que compose monta cuando CLAUDE_BINARY está vacío.
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", "/dev/null")

    def unreachable(settings):
        raise AssertionError("no debía construir el servicio")

    monkeypatch.setattr(cli, "build_service", unreachable)
    assert main(["run"]) == 1
    assert "falta CLAUDE_BINARY" in capsys.readouterr().err
    code, report = _report(capsys)
    assert code == 1
    assert "CLAUDE_BINARY" in _named(report, "llm")[0]["fix"]


def test_without_a_cli_provider_the_binary_does_not_matter(home, monkeypatch, capsys):
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", "/dev/null")
    provider = {"type": "openai", "base_url": "http://localhost:1/v1"}
    llm = {"provider": "local", "model": "m", "providers": {"local": provider}}
    _edit(home / "ronin.yaml", llm=llm)
    (home / "claude.env").unlink()
    assert unmounted_cli(Settings.load(home)) is None
    assert _report(capsys)[0] == 0


@pytest.mark.parametrize("text", ["mode: [\n", "mode: otro\n", "llm: nada\n"])
def test_an_invalid_ronin_yaml_does_not_ask_for_claude_env(home, capsys, text):
    (home / "claude.env").unlink()
    (home / "ronin.yaml").write_text(text, encoding="utf-8")
    code, report = _report(capsys)
    assert code == 1
    assert _named(report, "ronin_yaml")[0]["status"] == "error"
    assert [i["status"] for i in _named(report, "config_files")] == ["ok"]


def test_unmounted_binary_only_flags_what_is_not_a_file(tmp_path):
    assert unmounted_binary("claude") is None
    assert unmounted_binary(str(tmp_path / "no-existe")) is None
    # Docker crea un directorio cuando la ruta del host no existe.
    assert "CLAUDE_BINARY" in str(unmounted_binary(str(tmp_path)))


# --- redact ---------------------------------------------------------------


def test_redact(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "del-entorno-1")
    (tmp_path / "x.env").write_text(f"A={OAUTH}\nB=corto\n", encoding="utf-8")
    (tmp_path / "roto.env").write_bytes(b"\xff\xfe")
    shutil.copy(tmp_path / "x.env", tmp_path / "x.txt")
    found = known_secrets(tmp_path)
    assert found == {OAUTH, "del-entorno-1"}
    assert redact(f"a {OAUTH} b {BOT_TOKEN}", found) == f"a {MASK} b {MASK}"
    assert not looks_like_secret("https://example.com/una/ruta/bastante/larga-2026")
    assert not looks_like_secret("https://example.com/risk-management-framework-2026")


@pytest.mark.parametrize("secret", [BOT_TOKEN, "sk-" + "a1" * 15, "AIza" + "b" * 30])
@pytest.mark.parametrize(
    "around",
    ["https://api.telegram.org/bot{}/getUpdates", "bot{}", "x_{}", "9{}?a=1", "é{}é"],
)
def test_a_secret_glued_to_other_text(secret, around):
    text = around.format(secret)
    assert looks_like_secret(text)
    assert secret not in redact(text)
    assert secret[-20:] not in redact(text)


@pytest.mark.parametrize("word", ["network", "desk", "framework", "task", "trunk"])
def test_a_word_that_ends_like_a_prefix_is_not_a_secret(word):
    url = f"https://x.io/{word}-engineer-5f2c4b6a8d0e4f1a9b3c7d5e"
    assert not looks_like_secret(url)
    assert redact(url) == url


@pytest.mark.parametrize("before", ["_", "=", "%3A", "%3a", "/", "bot", "x/bot", "9"])
def test_a_glued_key_is_a_secret(before):
    key = "sk-" + "a1" * 15
    assert redact(f"x{before}{key}") == f"x{before}{MASK}"


def test_an_encoded_token_is_a_secret():
    assert looks_like_secret(BOT_TOKEN.replace(":", "%3A"))


def test_an_unknown_key_with_a_token_url_is_masked(home, capsys):
    token = BOT_TOKEN.replace("A", "B")  # no está en ningún .env
    owner = yaml.safe_load((home / "ronin.yaml").read_text(encoding="utf-8"))["owner"]
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    _edit(home / "ronin.yaml", owner=owner | {url: 1})
    assert run_check() == 1
    captured = capsys.readouterr()
    assert MASK in captured.err
    assert token not in captured.out + captured.err
    assert preflight.Message("solo").en == "solo"


# Cada bloque de primer nivel de cada archivo, con un valor que no es el suyo.
BLOCKS = {
    "ronin.yaml": [
        "config_version",
        "mode",
        "ui_language",
        "model",
        "fallback_model",
        "timezone",
        "schedule",
        "search_interval_minutes",
        "active_hours",
        "invitations_max_new_per_tick",
        "owner",
        "client_replies",
        "llm_timeout_seconds",
        "research_timeout_seconds",
        "steps",
        "upwork",
        "claude_binary",
        "llm",
        "llm_fallback",
        "proposal",
        "email",
    ],
    "rubric.yaml": ["filters", "pricing", "scoring", "limits", "reputation"],
    "searches.yaml": ["defaults", "searches", "sources"],
}
WRONG = ["x", "7", "-1", "true", "[1]", "[[x]]", "{a: 1}", "null", ".inf", "2024-01-01"]


def _set(path: Path, dotted: str, text: str) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    *parents, last = dotted.split(".")
    target = data
    for name in parents:
        target = target.setdefault(name, {})
    target[last] = yaml.safe_load(text)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "block"), [(name, item) for name in BLOCKS for item in BLOCKS[name]]
)
def test_no_block_with_another_shape_ends_in_a_traceback(home, capsys, name, block):
    original = (home / name).read_text(encoding="utf-8")
    for text in WRONG:
        (home / name).write_text(original, encoding="utf-8")
        _set(home / name, block, text)
        _, report = _report(capsys)
        # El respaldo por tipo de excepción no dice qué corregir.
        assert "no se pudo leer" not in json.dumps(report, ensure_ascii=False), text


@pytest.mark.parametrize(
    ("name", "block", "text", "expected"),
    [
        ("ronin.yaml", "upwork", "x", "upwork debe ser un objeto"),
        ("ronin.yaml", "upwork", "[1]", "upwork debe ser un objeto"),
        ("ronin.yaml", "llm_timeout_seconds", "x", "llm_timeout_seconds"),
        ("ronin.yaml", "research_timeout_seconds", "[1]", "research_timeout_seconds"),
        ("rubric.yaml", "scoring.bonus", "[1]", "scoring.bonus"),
        ("rubric.yaml", "scoring.criteria", "[1]", "scoring.criteria"),
        ("rubric.yaml", "scoring.discard_reasons", "x", "scoring.discard_reasons"),
        ("rubric.yaml", "limits", "[1]", "limits debe ser"),
        ("rubric.yaml", "limits.monthly_connects", "x", "limits.monthly_connects"),
        ("rubric.yaml", "filters.fixed_budget_min", "x", "filters.fixed_budget_min"),
        ("rubric.yaml", "filters.connects_max", "null", "filters.connects_max"),
        ("searches.yaml", "searches", "[1]", "la búsqueda 1"),
        ("searches.yaml", "defaults", "[1]", "'defaults'"),
    ],
)
def test_a_wrong_shape_names_the_key(home, capsys, name, block, text, expected):
    _set(home / name, block, text)
    code, report = _report(capsys)
    errors = [i["message"] for i in report["checks"] if i["status"] == "error"]
    assert code == 1
    assert any(expected in item for item in errors), errors


@pytest.mark.parametrize(
    ("small", "smallest", "warned"),
    [("199.5", "200", True), ("200", "200", False), ("49", None, True)],
)
def test_a_small_budget_that_never_applies_is_a_warning(
    home, capsys, small, smallest, warned
):
    rubric = home / "rubric.yaml"
    _set(rubric, "pricing.small_fixed_budget_max", small)
    if smallest is None:
        data = yaml.safe_load(rubric.read_text(encoding="utf-8"))
        del data["filters"]["fixed_budget_min"]
        rubric.write_text(yaml.safe_dump(data), encoding="utf-8")
    else:
        _set(rubric, "filters.fixed_budget_min", smallest)
    _, report = _report(capsys)
    rules = _named(report, "rules")
    assert "error" not in {item["status"] for item in rules}
    warnings = [item for item in rules if item["status"] == "warning"]
    assert len(warnings) == warned
    if warned:
        assert f"small_fixed_budget_max ({small})" in warnings[0]["message"]
        assert f"fixed_budget_min ({smallest or 50})" in warnings[0]["message"]


@pytest.mark.parametrize("name", [*BLOCKS, "portfolio.yaml"])
@pytest.mark.parametrize(
    "content",
    [
        b"a: " + b"[" * 3000,
        b"a: " + b"[" * 60 + b"]" * 60,
        b"a: &a [*a]\n",
        b"scoring: &a {bonus: *a}\nllm: *a\nsearches: *a\n",
        b"a: 2024-13-45\n",
        b"a: !!bool x\n",
        b"a: " + b"9" * 400,
        b"a: " + b"9" * 5000,
        b"[1, 2]\n",
        b"\xff\xfe\n",
        b"\x00",
    ],
)
def test_a_file_that_cannot_be_read_is_named(home, capsys, name, content):
    (home / name).write_bytes(content)
    code, report = _report(capsys)
    errors = [i["message"] for i in report["checks"] if i["status"] == "error"]
    assert code == 1
    assert any(str(home / name) in item for item in errors), errors


def test_json_prints_its_object_even_if_a_check_breaks(home, monkeypatch, capsys):
    def broken(*args):
        raise RuntimeError(BOT_TOKEN)

    monkeypatch.setattr(preflight, "_check_data_dir", broken)
    code, report = _report(capsys)
    assert code == 1 and report["ok"] is False
    assert "RuntimeError" in report["checks"][0]["message"]
    assert run_check() == 1
    assert BOT_TOKEN not in "".join(capsys.readouterr())


def test_a_profile_that_is_not_utf8_is_an_error(home, capsys):
    (home / "profile.md").write_bytes(b"caf\xe9\n")
    code, report = _report(capsys)
    assert code == 1
    assert _named(report, "profile")[0]["status"] == "error"


# --- proposal.auto_send_checks --------------------------------------------


def _bids(home, *, mode="live", enabled=True, **proposal) -> None:
    (home / "freelancer.env").write_text(
        "FREELANCER_TOKEN=inventado\n", encoding="utf-8"
    )
    (home / "freelancer.env").chmod(0o600)
    sources = yaml.safe_load((home / "searches.yaml").read_text(encoding="utf-8"))
    sources = sources.get("sources") or {}
    sources["freelancer"] = {"enabled": True, "bids_enabled": enabled}
    _edit(home / "searches.yaml", sources=sources)
    _edit(home / "ronin.yaml", mode=mode, proposal=proposal)


def _unchecked(capsys) -> list[dict]:
    code, report = _report(capsys)
    assert code == 0
    return [item for item in _named(report, "portals") if item["status"] == "warning"]


def test_sending_alone_without_checks_is_one_warning(home, capsys):
    _bids(home, auto_send=True)
    (found,) = _unchecked(capsys)
    assert "freelancer" in found["message"]
    assert "auto_send_checks: true" in found["fix"]


@pytest.mark.parametrize(
    "case",
    [
        {"auto_send": True, "auto_send_checks": True},
        {"auto_send": False},
        {"auto_send": True, "mode": "dry_run"},
        {"auto_send": True, "enabled": False},
    ],
)
def test_no_warning_when_checked_or_not_sending_alone(home, capsys, case):
    _bids(home, **case)
    assert _unchecked(capsys) == []


@pytest.mark.parametrize(
    ("value", "expected"), [(True, True), (False, False), (None, False)]
)
def test_auto_send_checks_values(home, value, expected):
    _edit(home / "ronin.yaml", proposal={"auto_send_checks": value})
    assert Settings.load(home).auto_send_checks is expected
    _edit(home / "ronin.yaml", proposal={"auto_send": True})
    assert Settings.load(home).auto_send_checks is False


@pytest.mark.parametrize("value", ["true", 1, "si"])
def test_auto_send_checks_must_be_a_boolean(home, value):
    _edit(home / "ronin.yaml", proposal={"auto_send_checks": value})
    with pytest.raises(ConfigError, match="proposal.auto_send_checks"):
        Settings.load(home)
