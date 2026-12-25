"""Archivos y directorios que solo lee el dueño. Lo que ya existe no se toca."""

from __future__ import annotations

import os
from pathlib import Path

DIR_MODE = 0o700
FILE_MODE = 0o600


def private_dir(path: Path) -> None:
    """Crea en 700 el directorio y los padres que falten."""
    # `mkdir(parents=True, mode=...)` no aplica el modo a los padres.
    for parent in (*reversed(path.parents), path):
        if not parent.is_dir():
            parent.mkdir(mode=DIR_MODE, exist_ok=True)


def private_opener(path: str, flags: int) -> int:
    """`opener` de `open()`: un archivo nuevo nace en 600."""
    return os.open(path, flags, FILE_MODE)


def touch_private(path: Path) -> None:
    """Crea el archivo vacío en 600 si no existe. Si no puede, falla quien lo abra."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE))
    except OSError:
        pass
