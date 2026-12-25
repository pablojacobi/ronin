"""Interfaz que cumple cada proveedor."""

from __future__ import annotations

from typing import Protocol


class Provider(Protocol):
    def complete(
        self,
        prompt: str,
        schema: dict,
        *,
        model: str,
        effort: str,
        timeout: float,
        web: bool = False,
    ) -> dict:
        """Devuelve el objeto JSON que pide schema o lanza LlmError.

        web pide herramientas web; solo se usa si el proveedor las tiene.
        """
        ...
