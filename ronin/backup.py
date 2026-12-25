"""`ronin backup`: copia la configuración y los datos, también con el bot andando.

De los originales solo se lee: la base se abre en modo de solo lectura, sin pasar por
`Database`, que crea el esquema y migra.
"""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import stat
import sys
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from .errors import BilingualError
from .private_files import DIR_MODE, FILE_MODE, touch_private

DATABASE = "ronin.sqlite3"
# Lo que falte por escribir en la base ya viene en la copia que hace SQLite.
_SIDECARS = ("-wal", "-shm", "-journal")
# Entre un lote y otro la base queda libre para el bot.
PAGES_PER_BATCH = 100
# Cada escritura ajena hace que SQLite empiece de nuevo.
STALLED_SECONDS = 60
_NOT_THERE = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
GUIDE = "docs/operations.md#go-back-to-a-backup"


class BackupError(BilingualError):
    pass


@dataclass(slots=True)
class Result:
    path: Path
    database: bool = False
    missing: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)


def _shown(path: Path) -> str:
    """Sin lo que haría fallar el aviso o le daría órdenes a la terminal."""
    return "".join(
        char.encode("unicode_escape").decode()
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp")
        else char
        for char in os.fsencode(path).decode(errors="replace")
    )


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _stat(path: Path) -> os.stat_result | None:
    """None si no hay nada. Sin permiso para mirar, falla."""
    try:
        return os.stat(path)
    except OSError as exc:
        if exc.errno in _NOT_THERE:
            return None
        raise


def _mode(path: Path) -> int:
    info = _stat(path)
    return info.st_mode if info else 0


def _identity(path: Path) -> tuple[int, int] | None:
    """Lo que compara `samefile`: macOS no distingue las mayúsculas de un nombre."""
    info = _stat(path)
    return (info.st_dev, info.st_ino) if info else None


class _LeftOut:
    """Lo que no se copia como un archivo más, se llegue por el nombre que se llegue."""

    def __init__(self) -> None:
        self._files: set[tuple[int, int] | None] = set()
        # Por nombre también: el bot puede crear un `-journal` durante la copia.
        self._names: set[tuple[tuple[int, int] | None, str]] = set()

    def add(self, path: Path) -> None:
        self._files.add(_identity(path))
        self._names.add((_identity(path.parent), path.name))

    def also(self, path: Path) -> _LeftOut:
        more = _LeftOut()
        more._files = self._files | {_identity(path)}
        more._names = self._names
        return more

    def __contains__(self, path: Path) -> bool:
        found = _identity(path)
        return (found is not None and found in self._files) or (
            _identity(path.parent),
            path.name,
        ) in self._names


def _is_inside(path: Path, root: Path) -> bool:
    return stat.S_ISDIR(_mode(root)) and any(
        os.path.samefile(parent, root) for parent in (path, *path.parents)
    )


def _check_destination(directory: Path, config_dir: Path, data_dir: Path) -> None:
    shown = _shown(directory)
    if not stat.S_ISDIR(_mode(directory)):
        raise BackupError(
            f"{shown} no es un directorio que exista: créalo o elige otro",
            f"{shown} is not an existing directory: create it or choose another one",
        )
    if _is_inside(directory, config_dir) or _is_inside(directory, data_dir):
        raise BackupError(
            f"{shown} está dentro de los directorios de Ronin: elige otro",
            f"{shown} is inside Ronin's own directories: choose another one",
        )
    if any(os.path.lexists(path / ".git") for path in (directory, *directory.parents)):
        raise BackupError(
            f"{shown} está dentro de un repositorio git y la copia lleva secretos: "
            "elige otro directorio",
            f"{shown} is inside a git repository and the backup holds secrets: "
            "choose another directory",
        )


def _copy_file(source: Path, target: Path) -> bool:
    """False si no hay un archivo normal que copiar."""
    if not stat.S_ISREG(_mode(source)):
        return False
    try:
        reader = open(source, "rb")  # noqa: SIM115
    except FileNotFoundError:
        # Un temporal que el bot acaba de renombrar.
        return False
    with reader:
        runs = os.fstat(reader.fileno()).st_mode & stat.S_IXUSR
        _write_copy(reader, target, FILE_MODE | runs)
    return True


def _write_copy(reader: BinaryIO, target: Path, mode: int) -> None:
    with open(
        target, "xb", opener=lambda path, flags: os.open(path, flags, mode)
    ) as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())


def _copy_tree(source: Path, target: Path, left_out: _LeftOut, result: Result) -> None:
    with os.scandir(source) as found:
        entries = sorted(found, key=lambda entry: entry.name)
    for entry in entries:
        path = source / entry.name
        if path in left_out:
            continue
        if entry.is_dir(follow_symlinks=False):
            (target / entry.name).mkdir(mode=DIR_MODE)
            _copy_tree(path, target / entry.name, left_out, result)
        elif not _copy_file(path, target / entry.name):
            result.skipped.append(path)


def _copy_database(source: Path, target: Path) -> None:
    best: int | None = None
    since = time.monotonic()

    def progress(status: int, remaining: int, total: int) -> None:
        nonlocal best, since
        advanced = status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE) and (
            best is None or remaining < best
        )
        if advanced:
            best, since = remaining, time.monotonic()
        elif time.monotonic() - since > STALLED_SECONDS:
            raise BackupError(
                "la base de datos está ocupada y no se pudo copiar: prueba otra vez "
                "o detén Ronin antes",
                "the database is busy and could not be copied: try again, or stop "
                "Ronin first",
            )

    touch_private(target)
    copy = sqlite3.connect(target, isolation_level=None)
    try:
        # El último lote se escribe con la base del bot aún tomada: que no espere al
        # disco. Si algo falla, la copia entera se borra.
        copy.execute("PRAGMA journal_mode=OFF")
        copy.execute("PRAGMA synchronous=OFF")
        live = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
        try:
            live.backup(copy, pages=PAGES_PER_BATCH, progress=progress, sleep=0.05)
        finally:
            live.close()
        # Un solo archivo, aunque el original use WAL.
        copy.execute("PRAGMA journal_mode=DELETE")
    finally:
        copy.close()
    with open(target, "rb") as written:
        os.fsync(written.fileno())

    copy = sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True)
    try:
        healthy = copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        copy.close()
    if not healthy:
        raise _damaged()


def _damaged() -> BackupError:
    return BackupError(
        "la base de datos está dañada y no se copió: detén Ronin y guarda sus "
        "directorios a mano antes de tocar nada",
        "the database is damaged and was not copied: stop Ronin and copy its "
        "directories by hand before you change anything",
    )


def _database_error(exc: sqlite3.Error) -> BackupError:
    name = getattr(exc, "sqlite_errorname", type(exc).__name__)
    if name.startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")):
        return _damaged()
    if name == "SQLITE_READONLY_ROLLBACK":
        return BackupError(
            "la base de datos quedó con una escritura a medias: arranca Ronin una vez "
            "para que se repare y repite la copia",
            "the database was left with an unfinished write: start Ronin once so that "
            "it is repaired, and repeat the backup",
        )
    return BackupError(
        f"no se pudo copiar la base de datos ({name})",
        f"the database could not be copied ({name})",
    )


def _fill(partial: Path, config_dir: Path, data_dir: Path, result: Result) -> None:
    database = data_dir / DATABASE
    left_out = _LeftOut()
    left_out.add(data_dir / "logs")
    for path in (database, Path(os.path.realpath(database))):
        for end in ("", *_SIDECARS):
            left_out.add(path.with_name(path.name + end))

    same = _identity(config_dir) == _identity(data_dir)
    for name, source, other in (
        ("config", config_dir, data_dir),
        ("data", data_dir, config_dir),
    ):
        if not stat.S_ISDIR(_mode(source)):
            result.missing.append(source)
            continue
        target = partial / name
        target.mkdir(mode=DIR_MODE)
        if same:
            # Un solo directorio para todo: sale entero como configuración.
            if name == "config":
                _copy_tree(source, target, left_out, result)
            continue
        # Uno puede estar dentro del otro: cada cual se copia una vez.
        _copy_tree(source, target, left_out.also(other), result)

    if stat.S_ISREG(_mode(database)):
        _copy_database(database, partial / "data" / DATABASE)
        result.database = True
    elif os.path.lexists(database):
        result.skipped.append(database)


def make_backup(directory: Path, config_dir: Path, data_dir: Path) -> Result:
    try:
        return _make(directory.expanduser().resolve(), config_dir, data_dir)
    except sqlite3.Error as exc:
        raise _database_error(exc) from exc
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        if exc.filename is not None:
            detail += f": {_shown(Path(os.fsdecode(exc.filename)))}"
        raise BackupError(
            f"no se pudo hacer la copia ({detail})",
            f"the backup could not be made ({detail})",
        ) from exc


def _make(directory: Path, config_dir: Path, data_dir: Path) -> Result:
    _check_destination(directory, config_dir, data_dir)
    final = directory / f"ronin-backup-{_stamp()}"
    # Con otro nombre hasta el final: una copia interrumpida no parece terminada.
    partial = directory / f"{final.name}.partial"
    if os.path.lexists(final):
        raise _taken(final)
    try:
        partial.mkdir(mode=DIR_MODE)
    except FileExistsError:
        raise _taken(partial) from None
    result = Result(final)
    try:
        _fill(partial, config_dir, data_dir, result)
        # `rename` reemplazaría un directorio vacío.
        if os.path.lexists(final):
            raise _taken(final)
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return result


def _taken(path: Path) -> BackupError:
    return BackupError(
        f"{_shown(path)} ya existe: prueba otra vez",
        f"{_shown(path)} already exists: try again",
    )


def run_backup(
    directory: Path | None,
    config_dir: Path,
    data_dir: Path,
    text: Callable[[str, str], str],
) -> int:
    try:
        result = make_backup(directory or Path.home(), config_dir, data_dir)
    except BackupError as exc:
        print(text(str(exc), exc.en), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            text("copia cancelada", "backup cancelled"),
            file=sys.stderr,
        )
        return 130

    if result.database:
        ready = text("Copia lista: ", "Backup ready: ")
    else:
        ready = text(
            "Copia lista, sin base de datos: ", "Backup ready, without a database: "
        )
    print(ready + _shown(result.path))
    for path in result.missing:
        print(text("No existe: ", "Does not exist: ") + _shown(path))
    if result.missing:
        print(
            text(
                "RONIN_CONFIG_DIR y RONIN_DATA_DIR deben ser las que usa Ronin.",
                "RONIN_CONFIG_DIR and RONIN_DATA_DIR must be the ones Ronin uses.",
            )
        )
    for path in result.skipped:
        print(
            text(
                "No se copió, no es un archivo normal: ",
                "Not copied, it is not a regular file: ",
            )
            + _shown(path)
        )
    print(
        text(
            "Contiene tus claves y datos privados: guárdala como los originales.",
            "It holds your keys and private data: keep it as safe as the originals.",
        )
    )
    print(text("Para volver a ella: ", "To go back to it: ") + GUIDE)
    return 0


__all__ = ["BackupError", "Result", "make_backup", "run_backup"]
