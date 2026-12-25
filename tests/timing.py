"""Comprobación de coste lineal que no depende de la carga de la máquina."""

from __future__ import annotations

import time
from collections.abc import Callable

_GROWTH = 8
# Lineal da ~8 y cuadrático ~64.
_MAX_RATIO = 24
# Pasado este múltiplo del límite no es ruido: no se repite la medida.
_FAR = 2
# Evita que el ruido de una medida diminuta decida el resultado.
_FLOOR_SECONDS = 0.002


def _cpu_seconds(func: Callable[[str], object], text: str) -> float:
    start = time.process_time()
    func(text)
    return time.process_time() - start


def assert_scales_linearly(
    func: Callable[[str], object], build: Callable[[int], str], size: int
) -> None:
    """Compara CPU del proceso con `size` y con una entrada ocho veces menor."""
    small_text, large_text = build(size // _GROWTH), build(size)
    small = max(min(_cpu_seconds(func, small_text) for _ in range(5)), _FLOOR_SECONDS)
    large = []
    for _ in range(3):
        large.append(_cpu_seconds(func, large_text))
        if large[-1] <= _MAX_RATIO * small:
            return
        if large[-1] > _FAR * _MAX_RATIO * small:
            break
    raise AssertionError(
        f"coste no lineal: {len(small_text)} -> {small:.4f} s, "
        f"{len(large_text)} -> {min(large):.4f} s"
    )
