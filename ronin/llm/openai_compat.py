"""Proveedor HTTP compatible con OpenAI (/chat/completions)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config import LlmProvider, llm_api_key
from .errors import LlmError, LlmUnavailable, _extract_json

logger = logging.getLogger("ronin.llm")

# Parámetros que algunos modelos rechazan y los códigos con que lo hacen. Si el error
# nombra uno, se repite la petición sin él.
_OPTIONAL_PARAMS = {
    "response_format": {400, 404, 422},
    "temperature": {400, 422},
}

# Lo que la documentación de un proveedor dice que rechaza: ni se intenta. El esquema
# va igual en el mensaje. https://platform.claude.com/docs/en/api/openai-sdk
_NOT_SENT = {"api.anthropic.com": frozenset({"response_format"})}

# Fallan antes de mandar el job: la siguiente llamada falla igual.
_BEFORE_SENDING = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.UnsupportedProtocol,
    httpx.InvalidURL,
    ValueError,
)

# (base_url, modelo) -> parámetros que rechazó.
RefusedParams = dict[tuple[str, str], frozenset[str]]


def _json_prompt(prompt: str, schema: dict) -> str:
    return (
        f"{prompt}\n\nResponde solo con un objeto JSON válido que cumpla este "
        f"esquema:\n{json.dumps(schema, ensure_ascii=False)}"
    )


def _refused_param(response: httpx.Response, body: dict[str, Any]) -> str | None:
    for param, statuses in _OPTIONAL_PARAMS.items():
        if (
            param in body
            and response.status_code in statuses
            and param in response.text.lower()
        ):
            return param
    return None


class OpenAICompatible:
    def __init__(
        self,
        config: LlmProvider,
        *,
        config_dir: Path,
        transport: httpx.BaseTransport | None = None,
        refused: RefusedParams | None = None,
    ) -> None:
        self.config = config
        self.config_dir = config_dir
        self.transport = transport
        self.refused: RefusedParams = {} if refused is None else refused

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        variable = self.config.api_key_env
        if not variable:
            return headers
        api_key = llm_api_key(self.config_dir, variable)
        if not api_key:
            logger.warning(
                "proveedor %s omitido: falta la variable de entorno %s "
                "y no está en llm.env",
                self.config.name,
                variable,
            )
            raise LlmUnavailable(
                f"falta la variable de entorno {variable} para {self.config.name}",
                f"missing environment variable {variable} for {self.config.name}",
                every_call=True,
            )
        headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _status_error(self, status: int, model: str) -> LlmError:
        """Dice qué revisar, sin citar la respuesta: puede repetir la clave."""
        variable = self.config.api_key_env
        hint = hint_en = ""
        if status == 400:
            hint = (
                "el proveedor rechazó la petición; revisa el nombre del modelo "
                f"{model} y el límite de gasto de la cuenta"
            )
            hint_en = (
                f"the provider refused the request; check the model name {model} and "
                "the account's spend limit"
            )
        elif status in {401, 403}:
            if variable:
                hint = f"revisa la clave de {variable} y sus permisos"
                hint_en = f"check the key in {variable} and its permissions"
            else:
                hint = "el proveedor pide una clave y falta api_key_env en ronin.yaml"
                hint_en = (
                    "the provider asks for a key and api_key_env is missing in "
                    "ronin.yaml"
                )
        elif status == 402:
            hint = "falta saldo en la cuenta del proveedor"
            hint_en = "the provider account has no balance left"
        elif status == 404:
            hint = f"revisa el nombre del modelo {model} y base_url"
            hint_en = f"check the model name {model} and base_url"
        elif status == 429:
            hint = "cuota agotada o demasiadas peticiones; revisa el saldo o espera"
            hint_en = "quota used up or too many requests; check the balance or wait"
        elif status == 529:
            hint = "el proveedor está sobrecargado; prueba más tarde"
            hint_en = "the provider is overloaded; try again later"
        message = f"{self.config.name} respondió HTTP {status}"
        message_en = f"{self.config.name} returned HTTP {status}"
        if hint:
            message, message_en = f"{message}: {hint}", f"{message_en}: {hint_en}"
        if status == 413:
            # El aviso no cabe: esperar no lo arregla.
            return LlmError(message, message_en)
        # Los demás códigos también pueden venir de un solo aviso (403 por contenido,
        # 429 por tamaño), así que no frenan a los siguientes.
        return LlmUnavailable(message, message_en, every_call=status in {401, 404})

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
        name = self.config.name
        headers = self._headers()
        url = f"{self.config.base_url}/chat/completions"
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": _json_prompt(prompt, schema)}],
            "response_format": {"type": "json_object"},
        }
        if self.config.temperature is not None:
            body["temperature"] = self.config.temperature
        target = (self.config.base_url, model)
        dropped = set(self.refused.get(target, ()))
        for param in dropped | _NOT_SENT.get(
            urlsplit(self.config.base_url).hostname, frozenset()
        ):
            # Otro proveedor con la misma URL y modelo pudo fijar temperature y este no.
            body.pop(param, None)
        try:
            with httpx.Client(
                transport=self.transport,
                timeout=timeout,
                follow_redirects=False,
            ) as client:
                response = client.post(url, json=body, headers=headers)
                while param := _refused_param(response, body):
                    del body[param]
                    dropped.add(param)
                    response = client.post(url, json=body, headers=headers)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            # Sin encadenar: el error original puede citar la cabecera con la clave.
            raise LlmUnavailable(
                f"error HTTP con {name}: {type(exc).__name__}",
                f"HTTP error with {name}: {type(exc).__name__}",
                every_call=isinstance(exc, _BEFORE_SENDING),
            ) from None
        if 300 <= response.status_code < 400:
            # Sin el destino: puede llevar datos en la URL.
            raise LlmUnavailable(
                f"el base_url de {name} redirige (HTTP {response.status_code}); "
                "usa la URL final",
                f"the base_url of {name} redirects (HTTP "
                f"{response.status_code}); use the "
                "final URL",
                every_call=True,
            )
        if response.status_code >= 400:
            raise self._status_error(response.status_code, model)
        if dropped:
            # Solo tras una respuesta buena: un error que nombra el parámetro por otra
            # causa no lo quita de las llamadas siguientes.
            self.refused[target] = frozenset(dropped)
        try:
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
            raise LlmError(
                f"respuesta inesperada de {name}", f"unexpected response from {name}"
            ) from exc
        if not isinstance(content, str):
            raise LlmError(
                f"respuesta sin texto de {name}", f"response without text from {name}"
            )
        data = _extract_json(content)
        required = schema.get("required")
        if isinstance(required, list):
            missing = [
                key for key in required if isinstance(key, str) and key not in data
            ]
            if missing:
                raise LlmError(
                    f"respuesta de {name} sin campos: {', '.join(missing)}",
                    f"response from {name} is missing fields: {', '.join(missing)}",
                )
        return data
