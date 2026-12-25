"""Proveedor `claude` CLI headless, con la suscripción del dueño."""

from __future__ import annotations

import json
import os
import subprocess

from .errors import LlmError, LlmUnavailable, _extract_json

RESEARCH_TOOLS = "WebSearch,WebFetch"


class ClaudeCli:
    def __init__(
        self,
        binary: str,
        oauth_token: str | None = None,
        blocked_hosts: tuple[str, ...] = (),
    ) -> None:
        self.binary = binary
        self.oauth_token = oauth_token
        self.blocked_hosts = blocked_hosts

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.oauth_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = self.oauth_token
        return env

    def _command(
        self, model: str, schema: dict, *, effort: str, web: bool
    ) -> list[str]:
        command = [
            self.binary,
            "-p",
            "--output-format",
            "json",
            "--model",
            model,
            "--effort",
            effort,
            "--tools",
            RESEARCH_TOOLS if web else "",
        ]
        if web:
            command.extend(["--allowedTools", RESEARCH_TOOLS])
            if self.blocked_hosts:
                command.append("--disallowedTools")
                command.extend(
                    f"WebFetch(domain:{host})" for host in self.blocked_hosts
                )
        command.extend(
            [
                "--no-session-persistence",
                "--strict-mcp-config",
                "--restricted",
                "--json-schema",
                json.dumps(schema, ensure_ascii=False),
            ]
        )
        return command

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
        try:
            result = subprocess.run(
                self._command(model, schema, effort=effort, web=web),
                input=prompt,
                text=True,
                capture_output=True,
                env=self._env(),
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LlmUnavailable("tiempo de espera agotado", "timed out") from exc
        except OSError as exc:
            raise LlmUnavailable(
                f"no se pudo ejecutar claude: {exc}",
                f"could not run claude: {exc}",
                every_call=True,
            ) from exc
        if result.returncode != 0:
            raise LlmUnavailable(
                f"claude terminó con código {result.returncode}",
                f"claude exited with code {result.returncode}",
            )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise LlmError(
                f"salida de claude no es JSON: {exc}",
                f"the claude output is not JSON: {exc}",
            ) from exc
        except RecursionError:
            raise LlmError(
                "salida de claude demasiado anidada",
                "the claude output is nested too deeply",
            ) from None
        if not isinstance(payload, dict):
            raise LlmError("salida de claude inesperada", "unexpected claude output")
        if payload.get("is_error"):
            raise LlmUnavailable("claude devolvió un error", "claude returned an error")
        candidate = payload.get("structured_output")
        if candidate is None:
            candidate = payload.get("result")
        if isinstance(candidate, dict):
            return candidate
        if isinstance(candidate, str):
            return _extract_json(candidate)
        raise LlmError("claude no devolvió resultado", "claude returned no result")
