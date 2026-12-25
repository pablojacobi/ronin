"""Error del LLM y lectura del JSON que devuelve un proveedor."""

from __future__ import annotations

import json

from ..errors import BilingualError


class LlmError(BilingualError):
    pass


class LlmUnavailable(LlmError):
    """El proveedor no llegó a responder: el mismo job puede salir bien más tarde.

    Con `every_call` la causa no depende del job, así que otra llamada falla igual.
    """

    def __init__(
        self, es: object = "", en: str = "", *, every_call: bool = False
    ) -> None:
        super().__init__(es, en)
        self.every_call = every_call


class ProfileError(LlmUnavailable):
    """Falta un perfil legible para puntuar; ningún modelo llegó a fallar."""

    def __init__(self, es: object = "", en: str = "") -> None:
        super().__init__(es, en, every_call=True)


def _extract_json(text: str) -> dict:
    try:
        return _parse_object(text)
    except RecursionError:
        raise LlmError("JSON demasiado anidado", "JSON nested too deeply") from None


def _parse_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise LlmError(
                "la salida no contiene JSON", "the output contains no JSON"
            ) from None
        try:
            value = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LlmError(f"JSON inválido: {exc}", f"invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise LlmError(
            "la salida JSON no es un objeto", "the JSON output is not an object"
        )
    return value
