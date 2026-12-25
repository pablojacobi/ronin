"""Leer archivos del dueño: lo que no se puede leer da siempre el mismo error."""

from __future__ import annotations

import errno
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import ConfigError


class ReadError(ConfigError):
    """Un archivo o una carpeta que está, pero no se puede leer."""

    def __init__(self, path: Path) -> None:
        self.path = path
        if (link := looped_link(path)) is not None:
            super().__init__(
                f"{link} es un enlace que se apunta a sí mismo (bórralo o haz que "
                "apunte al archivo real)",
                f"{link} is a link that points to itself (delete it or make it point "
                "to the real file)",
            )
            return
        super().__init__(
            f"no se puede leer {path} (revisa permisos y dueño)",
            f"cannot read {path} (check its permissions and owner)",
        )


def looped_link(path: Path) -> Path | None:
    """El enlace, en la ruta o al final de ella, que no lleva a ningún lado."""
    for part in (*reversed(path.parents), path):
        if os.path.islink(part):
            try:
                os.stat(part)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return part
    return None


@contextmanager
def reading(path: Path) -> Iterator[None]:
    """Un fallo al leer `path` sale como ReadError; que falte lo decide quien llama."""
    try:
        yield
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ReadError(path) from exc


def read_text(path: Path) -> str:
    try:
        with reading(path):
            return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ConfigError(
            f"{path} no está en UTF-8; guárdalo con ese formato",
            f"{path} is not in UTF-8; save it in that format",
        ) from None


def is_there(path: Path, look: Callable[[Path], object] = os.stat) -> bool:
    """False solo si falta: lo que no se puede leer está ahí.

    `Path.exists()` no sirve para eso: sin permisos, según la versión de Python
    responde False o falla.
    """
    try:
        look(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def require_open(folder: Path) -> None:
    """ReadError si los permisos de la carpeta no dejan ver qué hay dentro."""
    try:
        with reading(folder):
            os.lstat(folder / "ronin.yaml")
    except FileNotFoundError:
        pass
    except ReadError as exc:
        # Un archivo donde va la carpeta no es un problema de permisos.
        if not isinstance(exc.__cause__, NotADirectoryError):
            raise
