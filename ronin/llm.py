"""Cliente para Claude Code CLI headless (sin herramientas)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx

from .config import (
    DEFAULT_STEP_EFFORTS,
    FallbackProvider,
    Settings,
    _read_env_file,
)

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

RESEARCH_TOOLS = "WebSearch,WebFetch"
RESEARCH_DISALLOWED = (
    "WebFetch(domain:upwork.com)",
    "WebFetch(domain:www.upwork.com)",
    "WebFetch(domain:community.upwork.com)",
    "WebFetch(domain:support.upwork.com)",
)

SCORE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "criteria": {"type": "object"},
        "bonus": {"type": "object"},
        "estimated_hours": {"type": ["number", "null"]},
        "risks": {"type": "string"},
        "autonomy_notes": {"type": "string"},
        "discard_reason": {"type": ["string", "null"]},
    },
    "required": ["criteria"],
}

DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cover_letter": {"type": "string"},
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                },
                "required": ["question", "answer"],
            },
        },
        "proposed_charged_amount": {"type": "number"},
        "amount_reason": {"type": "string"},
        "estimated_duration": {
            "type": ["string", "null"],
            "enum": [
                "less_than_1_month",
                "1_to_3_months",
                "3_to_6_months",
                "more_than_6_months",
                None,
            ],
        },
        "milestones": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "amount": {"type": "number"},
                    "due_date": {"type": "string"},
                },
                "required": ["description", "amount"],
            },
        },
    },
    "required": ["cover_letter", "proposed_charged_amount"],
}


ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "proposal": {
            "type": "object",
            "properties": {
                "cover_letter": {"type": "string"},
                "charged_amount": {"type": "number"},
                "milestones": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "amount": {"type": "number"},
                            "due_date": {"type": "string"},
                        },
                        "required": ["description", "amount"],
                    },
                },
            },
        },
        "research_queries": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 2,
        },
    },
    "required": ["answer"],
}

RESEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "findings": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["findings"],
}

EMAIL_DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "body": {"type": "string"},
    },
    "required": ["subject", "body"],
}

EMAIL_FOLLOWUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "body": {"type": "string"},
    },
    "required": ["subject", "body"],
}

REPLY_DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"reply": {"type": "string"}},
    "required": ["reply"],
}


class LlmError(RuntimeError):
    pass


def _load_prompt(name: str) -> str:
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


def _extract_json(text: str) -> dict:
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
            raise LlmError("la salida no contiene JSON") from None
        try:
            value = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LlmError(f"JSON inválido: {exc}") from exc
    if not isinstance(value, dict):
        raise LlmError("la salida JSON no es un objeto")
    return value


class LlmClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.last_fallback_provider: str | None = None

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.settings.claude_oauth_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = self.settings.claude_oauth_token
        return env

    def _command(
        self,
        model: str,
        schema: dict,
        tools: str = "",
        *,
        effort: str,
        allowed_tools: str | None = None,
        disallowed_tools: tuple[str, ...] = (),
    ) -> list[str]:
        command = [
            self.settings.claude_binary,
            "-p",
            "--output-format",
            "json",
            "--model",
            model,
            "--effort",
            effort,
            "--tools",
            tools,
        ]
        if allowed_tools is not None:
            command.extend(["--allowedTools", allowed_tools])
        if disallowed_tools:
            command.extend(["--disallowedTools", *disallowed_tools])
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

    def _call_once(
        self,
        prompt: str,
        schema: dict,
        model: str,
        tools: str = "",
        *,
        effort: str,
        allowed_tools: str | None = None,
        disallowed_tools: tuple[str, ...] = (),
        timeout: int | None = None,
    ) -> dict:
        try:
            result = subprocess.run(
                self._command(
                    model,
                    schema,
                    tools,
                    effort=effort,
                    allowed_tools=allowed_tools,
                    disallowed_tools=disallowed_tools,
                ),
                input=prompt,
                text=True,
                capture_output=True,
                env=self._env(),
                timeout=(
                    timeout
                    if timeout is not None
                    else self.settings.llm_timeout_seconds
                ),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LlmError("tiempo de espera agotado") from exc
        except OSError as exc:
            raise LlmError(f"no se pudo ejecutar claude: {exc}") from exc
        if result.returncode != 0:
            raise LlmError(f"claude terminó con código {result.returncode}")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise LlmError(f"salida de claude no es JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise LlmError("salida de claude inesperada")
        if payload.get("is_error"):
            raise LlmError("claude devolvió un error")
        candidate = payload.get("structured_output")
        if candidate is None:
            candidate = payload.get("result")
        if isinstance(candidate, dict):
            return candidate
        if isinstance(candidate, str):
            return _extract_json(candidate)
        raise LlmError("claude no devolvió resultado")

    def _fallback_prompt(self, prompt: str, schema: dict) -> str:
        return (
            f"{prompt}\n\nResponde solo con un objeto JSON válido que cumpla este "
            f"esquema:\n{json.dumps(schema, ensure_ascii=False)}"
        )

    def _fallback_api_key(self, provider: FallbackProvider) -> str:
        api_key = os.environ.get(provider.api_key_env, "").strip()
        if api_key:
            return api_key
        values = _read_env_file(self.settings.config_dir / "llm.env")
        return values.get(provider.api_key_env, "").strip()

    def _call_fallback(
        self,
        provider: FallbackProvider,
        prompt: str,
        schema: dict,
        *,
        step: str | None,
        lead_id: int | None,
    ) -> dict:
        api_key = self._fallback_api_key(provider)
        if not api_key:
            logger.warning(
                "proveedor de respaldo %s omitido: falta la variable de entorno %s "
                "y no está en llm.env",
                provider.name,
                provider.api_key_env,
            )
            raise LlmError(
                f"falta la variable de entorno {provider.api_key_env} "
                f"para {provider.name}"
            )
        timeout = provider.timeout_seconds or self.settings.llm_timeout_seconds
        url = f"{provider.base_url}/chat/completions"
        body: dict[str, Any] = {
            "model": provider.model,
            "messages": [
                {
                    "role": "user",
                    "content": self._fallback_prompt(prompt, schema),
                }
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(
                transport=self.transport,
                timeout=timeout,
                follow_redirects=True,
            ) as client:
                response = client.post(url, json=body, headers=headers)
                if response.status_code in {400, 404, 422} and (
                    "response_format" in response.text
                ):
                    body.pop("response_format", None)
                    response = client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise LlmError(
                f"error HTTP con {provider.name}: {type(exc).__name__}"
            ) from exc
        if response.status_code >= 400:
            raise LlmError(f"{provider.name} respondió HTTP {response.status_code}")
        try:
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmError(f"respuesta inesperada de {provider.name}") from exc
        if not isinstance(content, str):
            raise LlmError(f"respuesta sin texto de {provider.name}")
        data = _extract_json(content)
        required = schema.get("required")
        if isinstance(required, list):
            missing = [
                key for key in required if isinstance(key, str) and key not in data
            ]
            if missing:
                raise LlmError(
                    f"respuesta de {provider.name} sin campos: {', '.join(missing)}"
                )
        logger.info(
            "proveedor de respaldo=%s paso=%s lead=%s",
            provider.name,
            step,
            lead_id,
        )
        return data

    def _complete_fallback(
        self,
        prompt: str,
        schema: dict,
        *,
        step: str | None,
        source: str | None,
        lead_id: int | None,
    ) -> dict:
        if source is None:
            raise LlmError("sin fuente del lead; no se usa respaldo")
        candidates = [
            provider
            for provider in self.settings.llm_fallback
            if source in provider.sources
        ]
        last_error: LlmError | None = None
        for provider in candidates:
            try:
                data = self._call_fallback(
                    provider,
                    prompt,
                    schema,
                    step=step,
                    lead_id=lead_id,
                )
            except LlmError as exc:
                last_error = exc
                continue
            self.last_fallback_provider = provider.name
            return data
        if last_error is not None:
            raise last_error
        raise LlmError(f"sin proveedor de respaldo para la fuente {source}")

    def complete(
        self,
        prompt: str,
        schema: dict,
        *,
        step: str | None = None,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.last_fallback_provider = None
        if step is None:
            model = self.settings.model
            effort = DEFAULT_STEP_EFFORTS["answer"]
        else:
            config = self.settings.steps[step]
            model = config.model
            effort = config.effort
        try:
            return self._call_once(prompt, schema, model, effort=effort)
        except LlmError:
            try:
                return self._call_once(
                    prompt, schema, self.settings.fallback_model, effort=effort
                )
            except LlmError:
                if (
                    step != "research"
                    and source is not None
                    and self.settings.llm_fallback
                ):
                    return self._complete_fallback(
                        prompt,
                        schema,
                        step=step,
                        source=source,
                        lead_id=lead_id,
                    )
                raise

    def score(
        self,
        rubric_raw: dict,
        job: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        prompt = _load_prompt("score.md").replace(
            "{{input}}",
            json.dumps({"rubric": rubric_raw, "job": job}, ensure_ascii=False),
        )
        return self.complete(
            prompt,
            SCORE_SCHEMA,
            step="score",
            source=source,
            lead_id=lead_id,
        )

    def draft(
        self,
        profile: str,
        job: dict,
        score_reasons: dict[str, str],
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        prompt = _load_prompt("draft.md").replace(
            "{{input}}",
            json.dumps(
                {
                    "profile": profile,
                    "job": job,
                    "score_reasons": score_reasons,
                },
                ensure_ascii=False,
            ),
        )
        return self.complete(
            prompt,
            DRAFT_SCHEMA,
            step="draft",
            source=source,
            lead_id=lead_id,
        )

    def draft_email(
        self,
        profile: str,
        job: dict,
        score_reasons: dict[str, str],
        *,
        allowed_links: list[str] | None = None,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        prompt = _load_prompt("draft_email.md").replace(
            "{{input}}",
            json.dumps(
                {
                    "profile": profile,
                    "job": job,
                    "score_reasons": score_reasons,
                    "allowed_links": list(allowed_links or []),
                },
                ensure_ascii=False,
            ),
        )
        return self.complete(
            prompt,
            EMAIL_DRAFT_SCHEMA,
            step="draft",
            source=source,
            lead_id=lead_id,
        )

    def draft_email_followup(
        self,
        profile: str,
        job: dict,
        score_reasons: dict[str, str],
        first_email: dict[str, Any],
        *,
        allowed_links: list[str] | None = None,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        prompt = _load_prompt("draft_email_followup.md").replace(
            "{{input}}",
            json.dumps(
                {
                    "profile": profile,
                    "job": job,
                    "score_reasons": score_reasons,
                    "first_email": first_email,
                    "allowed_links": list(allowed_links or []),
                },
                ensure_ascii=False,
            ),
        )
        return self.complete(
            prompt,
            EMAIL_FOLLOWUP_SCHEMA,
            step="draft",
            source=source,
            lead_id=lead_id,
        )

    def draft_reply(
        self,
        profile: str,
        job: dict,
        client_message: str,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        prompt = _load_prompt("draft_reply.md").replace(
            "{{input}}",
            json.dumps(
                {
                    "profile": profile,
                    "job": job,
                    "client_message": client_message,
                },
                ensure_ascii=False,
            ),
        )
        return self.complete(
            prompt,
            REPLY_DRAFT_SCHEMA,
            step="draft",
            source=source,
            lead_id=lead_id,
        )

    def answer(
        self,
        payload: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        prompt = _load_prompt("answer.md").replace(
            "{{input}}", json.dumps(payload, ensure_ascii=False)
        )
        return self.complete(
            prompt,
            ANSWER_SCHEMA,
            step="answer",
            source=source,
            lead_id=lead_id,
        )

    def research(self, query: str) -> dict:
        """Solo web search y web fetch; el prompt es únicamente la consulta."""
        step = self.settings.steps["research"]
        return self._call_once(
            query,
            RESEARCH_SCHEMA,
            step.model,
            tools=RESEARCH_TOOLS,
            effort=step.effort,
            allowed_tools=RESEARCH_TOOLS,
            disallowed_tools=RESEARCH_DISALLOWED,
            timeout=self.settings.research_timeout_seconds,
        )
