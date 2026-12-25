"""Modo de lo que Ronin crea en los directorios de configuración y de datos."""

from __future__ import annotations

import logging
import os
import stat
from contextlib import closing
from pathlib import Path

import pytest

from ronin.cli import main
from ronin.config import ConfigError
from ronin.crypto import Crypto
from ronin.db import Database
from ronin.demo import prepare_demo_dirs
from ronin.logging_setup import (
    DailyRotatingFileHandler,
    configure_logging,
    reset_logging,
)
from ronin.portals.upwork.oauth import (
    _acquire_file_lock,
    _atomic_write_private,
    _release_file_lock,
)
from ronin.preflight import _check_data_dir, run_check


@pytest.fixture(autouse=True)
def _common_umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)
    reset_logging()


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _modes(root: Path) -> dict[str, int]:
    return {
        str(path.relative_to(root.parent)): _mode(path)
        for path in (root, *root.rglob("*"))
    }


def test_new_database_and_its_wal_are_private(tmp_path) -> None:
    data = tmp_path / "home" / "data"
    with closing(Database(data / "ronin.db")) as db:
        db.connection.execute("PRAGMA journal_mode=WAL")
        db.set_kv("a", "1")
        assert _modes(tmp_path / "home") == {
            "home": 0o700,
            "home/data": 0o700,
            "home/data/ronin.db": 0o600,
            "home/data/ronin.db-wal": 0o600,
            "home/data/ronin.db-shm": 0o600,
        }


def test_existing_database_and_directory_keep_their_mode(tmp_path) -> None:
    data = tmp_path / "data"
    path = data / "ronin.db"
    with closing(Database(path)) as db:
        db.set_kv("a", "1")
    data.chmod(0o755)
    path.chmod(0o644)

    with closing(Database(path)) as db:
        assert db.get_kv("a") == "1"

    assert (_mode(data), _mode(path)) == (0o755, 0o644)


def test_new_logs_are_private_from_the_start(tmp_path, monkeypatch) -> None:
    # Sin chmod: el archivo no puede nacer abierto y cerrarse después.
    monkeypatch.setattr(os, "chmod", lambda *args, **kwargs: pytest.fail("chmod"))
    configure_logging(tmp_path / "data", "UTC")
    assert _modes(tmp_path / "data") == {
        "data": 0o700,
        "data/logs": 0o700,
        "data/logs/ronin.log": 0o600,
    }


def test_existing_logs_keep_their_mode_and_the_rotated_one_is_private(
    tmp_path,
) -> None:
    logs = tmp_path / "data" / "logs"
    logs.mkdir(parents=True)
    log = logs / "ronin.log"
    log.write_text("antes\n", encoding="utf-8")
    logs.chmod(0o755)
    log.chmod(0o640)

    configure_logging(tmp_path / "data", "UTC")
    assert (_mode(logs), _mode(log)) == (0o755, 0o640)
    assert log.read_text(encoding="utf-8") == "antes\n"

    (handler,) = (
        item
        for item in logging.getLogger().handlers
        if isinstance(item, DailyRotatingFileHandler)
    )
    handler.doRollover()
    assert _mode(log) == 0o600
    assert len(list(logs.iterdir())) == 2


async def test_new_config_directory_is_private(tmp_path) -> None:
    Crypto.create_key(tmp_path / "key" / "config" / "data.key")
    _atomic_write_private(tmp_path / "token" / "config" / "oauth.json", b"{}")
    lock = await _acquire_file_lock(tmp_path / "lock" / "config" / "oauth.json")
    _release_file_lock(lock)

    for name in ("key", "token", "lock"):
        assert _mode(tmp_path / name) == 0o700
        assert _mode(tmp_path / name / "config") == 0o700
        (created,) = (tmp_path / name / "config").iterdir()
        assert _mode(created) == 0o600


def test_check_of_an_unfinished_install_leaves_a_private_data_directory(
    tmp_path, monkeypatch, capsys
) -> None:
    data = tmp_path / "home" / "data"
    config = tmp_path / "config"
    config.mkdir()
    # Sin ningún archivo de config, check no crea nada.
    (config / "ronin.yaml").write_text("mode: dry_run\n", encoding="utf-8")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    monkeypatch.setenv("RONIN_CLAUDE_BINARY", str(tmp_path / "missing"))

    assert run_check() == 1

    modes = _modes(tmp_path / "home")
    assert modes["home/data"] == 0o700
    assert {mode for mode in modes.values()} == {0o700, 0o600}


def test_the_data_directory_is_private_when_the_check_creates_it(tmp_path) -> None:
    data = tmp_path / "home" / "data"
    assert _check_data_dir(data) == []
    assert (_mode(data.parent), _mode(data)) == (0o700, 0o700)


def test_the_demo_creates_only_private_files_and_directories(tmp_path) -> None:
    config, data = tmp_path / "demo" / "config", tmp_path / "other" / "data"
    prepare_demo_dirs(config, data)
    for path in (config.parent, config, data.parent, data):
        assert _mode(path) == 0o700, path
    files = {path.name: _mode(path) for path in (*config.iterdir(), *data.iterdir())}
    assert {"ronin.yaml", "profile.md", "rubric.yaml", "searches.yaml"} < set(files)
    assert set(files.values()) == {0o600}, files


def test_the_demo_leaves_what_already_exists_as_it_is(tmp_path) -> None:
    config, data = tmp_path / "config", tmp_path / "data"
    for path in (config, data):
        path.mkdir()
        path.chmod(0o755)
    profile = config / "profile.md"
    profile.write_text("propio\n", encoding="utf-8")
    profile.chmod(0o644)
    prepare_demo_dirs(config, data)
    assert (_mode(config), _mode(data)) == (0o755, 0o755)
    assert (_mode(profile), profile.read_text("utf-8")) == (0o644, "propio\n")


@pytest.mark.parametrize(
    ("target", "usable"),
    [("nada/ronin.sqlite3", False), ("otra.db", True)],
    ids=["sin-carpeta", "por-crear"],
)
def test_a_broken_database_link_is_explained(tmp_path, target, usable) -> None:
    link = tmp_path / "ronin.sqlite3"
    link.symlink_to(tmp_path / target)
    problems = _check_data_dir(tmp_path)
    if usable:
        assert problems == []
        Database(link).close()
        assert _mode(tmp_path / target) == 0o600
        return
    with pytest.raises(ConfigError) as caught:
        Database(link)
    assert "es un enlace simbólico roto" in str(caught.value)
    assert "is a broken symbolic link" in caught.value.en
    assert str(tmp_path / target) in str(caught.value)
    assert [str(item) for item in problems] == [str(caught.value)]


def test_a_database_link_to_itself_is_told_as_that(tmp_path) -> None:
    link = tmp_path / "ronin.sqlite3"
    link.symlink_to(link)
    problems = _check_data_dir(tmp_path)
    with pytest.raises(ConfigError) as caught:
        Database(link)
    assert f"{link} es un enlace que se apunta a sí mismo" in str(caught.value)
    assert f"{link} is a link that points to itself" in caught.value.en
    assert "que no existe" not in str(caught.value)
    assert [str(item) for item in problems] == [str(caught.value)]


@pytest.mark.parametrize(
    ("language", "expected"),
    [("es", "enlace simbólico roto"), ("en", "broken symbolic link")],
)
def test_the_start_explains_a_broken_database_link(
    tmp_path, monkeypatch, capsys, language, expected
) -> None:
    config, data = tmp_path / "config", tmp_path / "data"
    config.mkdir()
    data.mkdir()
    (config / "ronin.yaml").write_text(f"ui_language: {language}\n", encoding="utf-8")
    (data / "ronin.sqlite3").symlink_to(tmp_path / "disco" / "ronin.sqlite3")
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    assert main(["notas"]) == 1
    err = capsys.readouterr().err
    assert expected in err
    assert "Traceback" not in err
