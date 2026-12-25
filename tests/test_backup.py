"""`ronin backup`: una copia completa y privada que no toca una instalación andando."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from ronin import backup
from ronin.cli import main
from ronin.db import Database

SECRET = "not-a-real-key-000000"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Una instalación en `config` y `data`, y `out` para las copias."""
    config, data = tmp_path / "config", tmp_path / "data"
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(data))
    monkeypatch.setenv("HOME", str(tmp_path / "out"))
    (tmp_path / "out").mkdir()
    (config / "prompts").mkdir(parents=True)
    (config / "ronin.yaml").write_text("ui_language: es\n", encoding="utf-8")
    (config / "llm.env").write_text(f"KEY={SECRET}\n", encoding="utf-8")
    (config / "prompts" / "own.md").write_text("texto", encoding="utf-8")
    with closing(Database(data / "ronin.sqlite3")) as db:
        db.set_kv("a", "1")
    (data / "upwork-oauth.json").write_text("{}", encoding="utf-8")
    (data / "logs").mkdir()
    (data / "logs" / "ronin.log").write_text("x", encoding="utf-8")
    return tmp_path


def _only_copy(home: Path) -> Path:
    [copy] = (home / "out").iterdir()
    return copy


def _names(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*")}


def _snapshot(*roots: Path) -> dict[str, tuple]:
    found = {}
    for root in roots:
        for path in (root, *root.rglob("*")):
            info = path.lstat()
            content = path.read_bytes() if path.is_file() else b""
            found[str(path)] = (info.st_mode, info.st_mtime_ns, info.st_ino, content)
    return found


def _count(path: Path, table: str = "t") -> int:
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_copies_everything_but_the_logs_and_leaves_the_originals(home, capsys):
    before = _snapshot(home / "config", home / "data")
    assert main(["backup"]) == 0

    copy = _only_copy(home)
    assert backup.datetime.strptime(copy.name, "ronin-backup-%Y%m%d-%H%M%S")
    assert _names(copy) == {
        "config",
        "config/ronin.yaml",
        "config/llm.env",
        "config/prompts",
        "config/prompts/own.md",
        "data",
        "data/ronin.sqlite3",
        "data/upwork-oauth.json",
    }
    assert (copy / "config" / "llm.env").read_text() == f"KEY={SECRET}\n"
    with closing(Database(copy / "data" / "ronin.sqlite3")) as db:
        assert db.get_kv("a") == "1"
    assert _snapshot(home / "config", home / "data") == before

    printed = capsys.readouterr()
    assert printed.err == "" and SECRET not in printed.out
    assert f"Copia lista: {copy.resolve()}" in printed.out
    assert "Contiene tus claves" in printed.out
    assert "docs/operations.md#go-back-to-a-backup" in printed.out


def test_in_english(home, capsys):
    (home / "config" / "ronin.yaml").write_text("ui_language: en\n", encoding="utf-8")
    assert main(["backup", str(home / "out")]) == 0
    out = capsys.readouterr().out
    assert "Backup ready: " in out and "It holds your keys" in out
    assert "Copia" not in out
    assert main(["backup", str(home / "nowhere")]) == 1
    assert "is not an existing directory" in capsys.readouterr().err


def test_a_broken_configuration_is_copied_in_both_languages(home, capsys):
    (home / "config" / "ronin.yaml").write_text("a: [", encoding="utf-8")
    assert main(["backup"]) == 0
    assert (_only_copy(home) / "config" / "ronin.yaml").read_text() == "a: ["
    assert "Copia lista:  / Backup ready: " in capsys.readouterr().out


def test_the_schema_is_not_created_nor_migrated(home):
    live = home / "data" / "ronin.sqlite3"
    live.unlink()
    with closing(sqlite3.connect(live)) as db:
        db.execute("CREATE TABLE t(a)")
        db.commit()
    assert main(["backup"]) == 0
    for path in (live, _only_copy(home) / "data" / "ronin.sqlite3"):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("t",)]


def test_every_mode_is_private_from_the_start(home, monkeypatch):
    seen = set()
    real = backup.shutil.copyfileobj

    def look(reader, writer):
        seen.add(stat.S_IMODE(os.fstat(writer.fileno()).st_mode))
        partial = Path(writer.name).parent
        seen.add(stat.S_IMODE(partial.stat().st_mode) & 0o077)
        real(reader, writer)

    monkeypatch.setattr(backup.shutil, "copyfileobj", look)
    monkeypatch.setattr(os, "chmod", lambda *args, **kwargs: pytest.fail("chmod"))
    for path in (home / "config" / "llm.env", home / "data" / "ronin.sqlite3"):
        with open(path) as stream:
            os.fchmod(stream.fileno(), 0o644)
    previous = os.umask(0)
    try:
        assert main(["backup"]) == 0
    finally:
        os.umask(previous)
    copy = _only_copy(home)
    for path in (copy, *copy.rglob("*")):
        expected = 0o700 if path.is_dir() else 0o600
        assert stat.S_IMODE(path.stat().st_mode) == expected, path
    assert seen == {0o600, 0}


# --- con el bot andando -----------------------------------------------------------

WRITER = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=30)
db.execute(f"PRAGMA journal_mode={sys.argv[2]}")
db.execute("CREATE TABLE t(a, b)")
db.execute("CREATE INDEX i ON t(b)")
db.executemany("INSERT INTO t VALUES(?, ?)", [(n, "x" * 500) for n in range(4000)])
db.commit()
print("ready", flush=True)
done = 0
while not select.select([sys.stdin], [], [], 0.03)[0]:
    # Siempre de a dos: una copia con un número impar está cortada.
    db.executemany("INSERT INTO t VALUES(?, ?)", [(done, "y" * 500)] * 2)
    db.commit()
    done += 1
print(done, flush=True)
"""


WRITE_WAIT_SECONDS = 60


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_another_process_writes_during_the_backup(home, monkeypatch, journal):
    live = home / "data" / "ronin.sqlite3"
    real, seen = sqlite3.connect, []

    class Live(sqlite3.Connection):
        def backup(self, target, *, progress, **options):
            def wait_for_a_write(status, remaining, total):
                with closing(real(live)) as other:
                    count = "SELECT count(*) FROM t"
                    first = other.execute(count).fetchone()[0]
                    limit = time.monotonic() + WRITE_WAIT_SECONDS
                    while not seen and other.execute(count).fetchone()[0] == first:
                        if time.monotonic() > limit:
                            pytest.fail(
                                "el otro proceso no escribió durante la copia en "
                                f"{WRITE_WAIT_SECONDS} s (código de salida: "
                                f"{writer.poll()})"
                            )
                        time.sleep(0.005)
                # A media copia: quedan páginas y el otro proceso ya escribió.
                seen.append(remaining)
                progress(status, remaining, total)

            super().backup(target, progress=wait_for_a_write, **options)

    def connect(path, **options):
        return real(path, factory=Live, **options)

    writer = subprocess.Popen(
        [sys.executable, "-c", "import select" + WRITER, str(live), journal],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert writer.stdout.readline() == "ready\n"
        # Con todo en WAL, el archivo principal solo cambia en un checkpoint.
        assert (home / "data" / "ronin.sqlite3-wal").exists() is (journal == "WAL")
        monkeypatch.setattr(backup.sqlite3, "connect", connect)
        assert main(["backup"]) == 0
    finally:
        done, _ = writer.communicate("stop")
    assert writer.returncode == 0 and int(done) > 0 and seen[0] > 0
    monkeypatch.undo()

    copy = _only_copy(home) / "data" / "ronin.sqlite3"
    assert _names(copy.parent) == {"ronin.sqlite3", "upwork-oauth.json"}
    count = _count(copy)
    assert count >= 4000 and count % 2 == 0
    assert _count(live) == 4000 + 2 * int(done)


def test_what_is_only_in_the_wal_is_copied(home):
    live = home / "data" / "ronin.sqlite3"
    with closing(sqlite3.connect(live)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE t(a)")
        db.execute("INSERT INTO t VALUES(1)")
        db.commit()
        files = [live, live.with_name(live.name + "-wal")]
        before = [path.read_bytes() for path in files]
        assert main(["backup"]) == 0
        assert [path.read_bytes() for path in files] == before
    assert _count(_only_copy(home) / "data" / "ronin.sqlite3") == 1


def test_the_bot_can_write_between_batches(home, monkeypatch):
    """Sin esperar nada: el candado no pasa de un lote."""
    live = home / "data" / "ronin.sqlite3"
    with closing(sqlite3.connect(live)) as db:
        db.execute("CREATE TABLE t(a)")
        db.executemany("INSERT INTO t VALUES(?)", [("x" * 3000,)] * 500)
        db.commit()
    monkeypatch.setattr(backup, "PAGES_PER_BATCH", 50)
    real, written = sqlite3.connect, []

    class Live(sqlite3.Connection):
        def backup(self, target, *, progress, **options):
            def write(*args):
                if len(written) < 3:
                    with closing(real(live, timeout=0)) as bot:
                        bot.execute("INSERT INTO t VALUES('y')")
                        bot.commit()
                    written.append(args)
                progress(*args)

            super().backup(target, progress=write, **options)

    def connect(path, **options):
        assert "mode=ro" in str(path) or ".partial" in str(path)
        return real(path, factory=Live, **options)

    monkeypatch.setattr(backup.sqlite3, "connect", connect)
    assert main(["backup"]) == 0
    monkeypatch.undo()
    assert len(written) == 3
    assert _count(_only_copy(home) / "data" / "ronin.sqlite3") == 503


def test_a_database_that_stays_locked_is_given_up(home, monkeypatch, capsys):
    monkeypatch.setattr(backup, "STALLED_SECONDS", -1)
    real = sqlite3.connect
    monkeypatch.setattr(
        backup.sqlite3, "connect", lambda *a, **k: real(*a, **{**k, "timeout": 0})
    )
    with closing(real(home / "data" / "ronin.sqlite3")) as db:
        db.execute("BEGIN EXCLUSIVE")
        assert main(["backup"]) == 1
    assert "está ocupada" in capsys.readouterr().err
    assert list((home / "out").iterdir()) == []


# --- fallos -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        (OSError(28, "No space left on device"), 1, "No space left on device"),
        (sqlite3.OperationalError("x"), 1, "no se pudo copiar la base de datos"),
        (KeyboardInterrupt(), 130, "copia cancelada"),
    ],
)
def test_a_failure_half_way_leaves_nothing(
    home, monkeypatch, capsys, error, code, message
):
    old = home / "out" / "ronin-backup-20200101-000000"
    old.mkdir()
    before = _snapshot(home)

    def fail(source, target):
        [partial] = (home / "out").glob("*.partial")
        assert (partial / "config" / "ronin.yaml").exists()
        raise error

    monkeypatch.setattr(backup, "_copy_database", fail)
    assert main(["backup"]) == code
    printed = capsys.readouterr()
    assert message in printed.err and printed.out == ""
    after = _snapshot(home)
    # Solo cambia la fecha del directorio donde se creó y se borró la copia.
    before.pop(str(home / "out")), after.pop(str(home / "out"))
    assert after == before


@pytest.mark.parametrize("name", ["S", "S.partial"])
def test_nothing_is_overwritten(home, monkeypatch, capsys, name):
    monkeypatch.setattr(backup, "_stamp", lambda: "S")
    taken = home / "out" / f"ronin-backup-{name}"
    taken.mkdir()
    assert main(["backup"]) == 1
    assert "ya existe" in capsys.readouterr().err
    assert list((home / "out").iterdir()) == [taken]


def test_a_name_taken_meanwhile_is_respected(home, monkeypatch, capsys):
    monkeypatch.setattr(backup, "_stamp", lambda: "S")
    final = home / "out" / "ronin-backup-S"
    monkeypatch.setattr(backup, "_copy_database", lambda *args: final.mkdir())
    assert main(["backup"]) == 1
    assert "ya existe" in capsys.readouterr().err
    assert list((home / "out").iterdir()) == [final]


def test_a_damaged_database_is_reported(home, monkeypatch, capsys):
    live = home / "data" / "ronin.sqlite3"
    live.write_bytes(b"not a database" * 500)
    assert main(["backup"]) == 1
    assert "está dañada" in capsys.readouterr().err

    # Páginas que se copian bien pero no cuadran entre sí.
    live.unlink()
    with closing(sqlite3.connect(live)) as db:
        db.execute("CREATE TABLE t(a)")
        db.executemany("INSERT INTO t VALUES(?)", [("x" * 3000,)] * 20)
        db.commit()
    with open(live, "r+b") as stream:
        stream.seek(5 * 4096)
        stream.write(b"\xff" * 4096)
    assert main(["backup"]) == 1
    assert "está dañada" in capsys.readouterr().err

    # Un índice que no dice lo mismo que su tabla: solo lo ve el control del final.
    live.unlink()
    with closing(sqlite3.connect(live)) as db:
        db.execute("CREATE TABLE t(a)")
        db.execute("INSERT INTO t VALUES('valor')")
        db.execute("CREATE INDEX i ON t(a)")
        db.commit()
    head, _, tail = live.read_bytes().rpartition(b"valor")
    live.write_bytes(head + b"otros" + tail)
    assert main(["backup"]) == 1
    assert "está dañada" in capsys.readouterr().err
    assert list((home / "out").iterdir()) == []


def test_an_unfinished_write_asks_to_start_ronin(home, capsys):
    crash = (
        "import os, sqlite3, sys\n"
        "db = sqlite3.connect(sys.argv[1])\n"
        "db.execute('PRAGMA cache_size=1')\n"
        "db.execute('CREATE TABLE t(a)')\n"
        "db.execute('BEGIN')\n"
        "db.executemany('INSERT INTO t VALUES(?)', [('x' * 3000,)] * 500)\n"
        "os._exit(0)\n"
    )
    live = home / "data" / "ronin.sqlite3"
    subprocess.run([sys.executable, "-c", crash, str(live)], check=True)
    before = _snapshot(home / "data")
    assert main(["backup"]) == 1
    assert "arranca Ronin una vez" in capsys.readouterr().err
    assert _snapshot(home / "data") == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root lee todo")
@pytest.mark.parametrize("path", ["config/llm.env", "config", "config/prompts"])
def test_what_cannot_be_read_is_not_left_out_in_silence(home, capsys, path):
    (home / path).chmod(0)
    try:
        assert main(["backup"]) == 1
    finally:
        (home / path).chmod(0o700)
    assert "Permission denied" in capsys.readouterr().err
    assert list((home / "out").iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root lee todo")
def test_a_folder_that_only_lists_its_names(home, capsys):
    (home / "config" / "prompts").chmod(0o400)
    try:
        assert main(["backup"]) == 1
    finally:
        (home / "config" / "prompts").chmod(0o700)
    assert "Permission denied" in capsys.readouterr().err


# --- destinos que no sirven --------------------------------------------------------


@pytest.mark.parametrize(
    ("place", "message"),
    [
        ("config", "directorios de Ronin"),
        ("config/prompts", "directorios de Ronin"),
        ("data/logs", "directorios de Ronin"),
        ("link", "directorios de Ronin"),
        ("clone/sub", "repositorio git"),
        ("worktree", "repositorio git"),
        ("nowhere", "no es un directorio"),
        ("config/ronin.yaml", "no es un directorio"),
    ],
)
def test_refused_destinations(home, capsys, place, message):
    (home / "link").symlink_to(home / "data")
    (home / "clone" / ".git").mkdir(parents=True)
    (home / "clone" / "sub").mkdir()
    (home / "worktree").mkdir()
    (home / "worktree" / ".git").write_text("gitdir: x", encoding="utf-8")
    before = _snapshot(home)
    assert main(["backup", str(home / place)]) == 1
    printed = capsys.readouterr()
    assert message in printed.err and printed.out == ""
    assert _snapshot(home) == before


# --- piezas que faltan o no son archivos -------------------------------------------


def test_without_a_database(home, capsys):
    (home / "data" / "ronin.sqlite3").unlink()
    assert main(["backup"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Copia lista, sin base de datos: ")
    assert "RONIN_DATA_DIR" not in out
    assert _names(_only_copy(home) / "data") == {"upwork-oauth.json"}
    assert not (home / "data" / "ronin.sqlite3").exists()


@pytest.mark.parametrize("missing", ["config", "data"])
def test_with_only_one_directory(home, capsys, missing):
    shutil.rmtree(home / missing)
    assert main(["backup"]) == 0
    out = capsys.readouterr().out
    assert "No existe: " in out and f"{home / missing}\n" in out
    assert "RONIN_CONFIG_DIR y RONIN_DATA_DIR deben ser las que usa Ronin" in out
    first = out.splitlines()[0]
    assert ("sin base de datos" in first) is (missing == "data")
    assert {path.name for path in _only_copy(home).iterdir()} == {
        "config",
        "data",
    } - {missing}
    assert not (home / missing).exists()


def test_links_and_special_files(home, capsys):
    config, data = home / "config", home / "data"
    (home / "real.md").write_text("perfil", encoding="utf-8")
    (home / "folder").mkdir()
    (config / "profile.md").symlink_to(home / "real.md")
    (config / "folder").symlink_to(home / "folder")
    (config / "broken").symlink_to(home / "gone")
    os.mkfifo(config / "pipe")
    assert main(["backup"]) == 0
    copied = _only_copy(home) / "config"
    assert (copied / "profile.md").read_text() == "perfil"
    assert not (copied / "profile.md").is_symlink()
    out = capsys.readouterr().out
    for name in ("folder", "broken", "pipe"):
        assert f"no es un archivo normal: {config / name}" in out
        assert not os.path.lexists(copied / name)
    assert str(data) not in out


def test_a_database_behind_a_link(home, capsys):
    live = home / "data" / "ronin.sqlite3"
    live.rename(home / "elsewhere.db")
    live.symlink_to(home / "elsewhere.db")
    assert main(["backup"]) == 0
    copy = _only_copy(home)
    assert not (copy / "data" / "ronin.sqlite3").is_symlink()
    assert _count(copy / "data" / "ronin.sqlite3", "kv") > 0

    shutil.rmtree(copy)
    (home / "elsewhere.db").unlink()
    capsys.readouterr()
    assert main(["backup"]) == 0
    out = capsys.readouterr().out
    assert "sin base de datos: " in out and str(live) in out


def test_a_temporary_file_that_goes_away(home, monkeypatch, capsys):
    gone = home / "data" / ".upwork-oauth.json.x.tmp"
    gone.write_text("{}", encoding="utf-8")
    real = backup._mode

    def renamed_after_looking(path):
        mode = real(path)
        if path == gone:
            gone.unlink()
        return mode

    monkeypatch.setattr(backup, "_mode", renamed_after_looking)
    assert main(["backup"]) == 0
    assert str(gone) in capsys.readouterr().out
    assert gone.name not in _names(_only_copy(home) / "data")


@pytest.mark.parametrize("data", ["config/data", "config"])
def test_directories_that_overlap(home, monkeypatch, data):
    """La base nunca sale como un archivo más, aunque esté bajo la configuración."""
    shutil.copytree(home / "data", home / data, dirs_exist_ok=True)
    monkeypatch.setenv("RONIN_DATA_DIR", str(home / data))
    assert main(["backup"]) == 0
    copy = _only_copy(home)
    databases = [path.relative_to(copy) for path in copy.rglob("ronin.sqlite3*")]
    assert databases == [Path("data/ronin.sqlite3")]
    assert len(list(copy.rglob("upwork-oauth.json"))) == 1
    assert list(copy.rglob("logs")) == []


@pytest.mark.parametrize(("config", "data"), [("c", "C/d"), ("C/d", "c"), ("c", "C")])
def test_directories_written_with_another_case(home, monkeypatch, config, data):
    (home / "c").mkdir()
    if not (home / "C").exists():
        pytest.skip("este disco distingue las mayúsculas")
    shutil.copytree(home / "config", home / config, dirs_exist_ok=True)
    shutil.copytree(home / "data", home / data, dirs_exist_ok=True)
    monkeypatch.setenv("RONIN_CONFIG_DIR", str(home / config))
    monkeypatch.setenv("RONIN_DATA_DIR", str(home / data))
    assert main(["backup"]) == 0
    copy = _only_copy(home)
    databases = [path.relative_to(copy) for path in copy.rglob("ronin.sqlite3*")]
    assert databases == [Path("data/ronin.sqlite3")]
    assert len(list(copy.rglob("upwork-oauth.json"))) == 1
    assert len(list(copy.rglob("ronin.yaml"))) == 1
    assert list(copy.rglob("logs")) == []


def test_a_journal_born_during_the_backup_is_left_out(home, monkeypatch):
    real = backup._copy_file

    def copy_file(source, target):
        (home / "data" / "ronin.sqlite3-journal").touch()
        return real(source, target)

    monkeypatch.setattr(backup, "_copy_file", copy_file)
    monkeypatch.setattr(backup, "_copy_database", lambda source, target: None)
    assert main(["backup"]) == 0
    assert _names(_only_copy(home) / "data") == {"upwork-oauth.json"}


def test_a_program_still_runs_after_going_back(home):
    wrapper = home / "config" / "wrapper"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    previous = os.umask(0)
    try:
        assert main(["backup"]) == 0
    finally:
        os.umask(previous)
    copied = _only_copy(home) / "config"
    assert stat.S_IMODE((copied / "wrapper").stat().st_mode) == 0o700
    assert stat.S_IMODE((copied / "llm.env").stat().st_mode) == 0o600


def test_names_do_not_reach_the_terminal_raw(home, capsys):
    os.mkfifo(home / "config" / "a\nb\x1b[31m\u202eñ")
    assert main(["backup"]) == 0
    out = capsys.readouterr().out
    assert "a\\nb\\x1b[31m\\u202eñ\n" in out
    assert "\x1b" not in out and "\u202e" not in out
