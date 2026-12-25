"""Cliente LLM: los pasos de Ronin y el orden en que se prueban los proveedores."""

from __future__ import annotations

import logging
import threading
from typing import Any

import httpx

from ..config import LlmPlan, LlmProvider, LlmTarget, Settings, load_profile
from ..errors import ConfigError
from ..i18n import tr
from ..prompting import (
    SCORE_PROMPT,
    needs_profile_to_score,
    render,
    rubric_for_prompt,
)
from .base import Provider
from .claude_cli import ClaudeCli
from .errors import LlmError, ProfileError
from .openai_compat import OpenAICompatible, RefusedParams
from .schemas import (
    _POSTING_RULE_FIELDS,
    ANSWER_SCHEMA,
    DRAFT_SCHEMA,
    EMAIL_DRAFT_SCHEMA,
    EMAIL_FOLLOWUP_SCHEMA,
    REPLY_DRAFT_SCHEMA,
    RESEARCH_SCHEMA,
    SCORE_SCHEMA,
    with_program_texts,
)

logger = logging.getLogger("ronin.llm")


class LlmClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        blocked_hosts: tuple[str, ...] = (),
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.blocked_hosts = blocked_hosts
        """Dominios que la búsqueda web no puede abrir."""
        self._fallback_local = threading.local()
        self._provider_local = threading.local()
        self._refused_params: RefusedParams = {}

    @property
    def last_fallback_provider(self) -> str | None:
        return getattr(self._fallback_local, "value", None)

    @last_fallback_provider.setter
    def last_fallback_provider(self, value: str | None) -> None:
        self._fallback_local.value = value

    @property
    def last_provider(self) -> str | None:
        """El último proveedor llamado en este hilo, conteste o falle."""
        return getattr(self._provider_local, "value", None)

    @last_provider.setter
    def last_provider(self, value: str | None) -> None:
        self._provider_local.value = value

    def _provider(self, config: LlmProvider) -> Provider:
        if config.type == "claude_cli":
            return ClaudeCli(
                config.binary, self.settings.claude_oauth_token, self.blocked_hosts
            )
        return OpenAICompatible(
            config,
            config_dir=self.settings.config_dir,
            transport=self.transport,
            refused=self._refused_params,
        )

    def _attempt(
        self,
        target: LlmTarget,
        prompt: str,
        schema: dict,
        *,
        effort: str,
        web: bool = False,
    ) -> dict:
        timeout = (
            self.settings.research_timeout_seconds
            if web
            else target.provider.timeout_seconds or self.settings.llm_timeout_seconds
        )
        return self._provider(target.provider).complete(
            prompt,
            schema,
            model=target.model,
            effort=effort,
            timeout=timeout,
            web=web,
        )

    def complete(
        self,
        prompt: str,
        schema: dict,
        *,
        step: str | None = None,
        source: str | None = None,
        lead_id: int | None = None,
    ) -> dict:
        self.last_fallback_provider = self.last_provider = None
        plan = self.settings.llm_plan()
        chain = plan.step(step)
        targets = chain.targets
        # Si el proveedor del paso no tiene la fuente, responde el principal.
        if chain.uncovered and source not in targets[0].provider.sources:
            rest = (item for item in targets[1:] if item != chain.uncovered)
            targets = (chain.uncovered, *rest)
        primary = targets[0].provider
        last_error: LlmError | None = None
        restricted = allowed = False
        for target in targets:
            provider = target.provider
            # Política de datos: fuera del principal, solo las fuentes declaradas.
            if provider != plan.main:
                restricted = True
                if source is None or source not in provider.sources:
                    continue
                allowed = True
            self.last_provider = provider.name
            try:
                data = self._attempt(target, prompt, schema, effort=chain.effort)
            except LlmError as exc:
                last_error = exc
                continue
            if provider != primary:
                self.last_fallback_provider = provider.name
                logger.info(
                    "proveedor de respaldo=%s paso=%s lead=%s",
                    provider.name,
                    step,
                    lead_id,
                )
            return data
        if source is None:
            if last_error is None:
                raise LlmError(
                    "sin fuente del lead; no se usa respaldo",
                    "the lead has no source; no fallback is used",
                )
        elif last_error is None or (restricted and not allowed and step != "research"):
            raise LlmError(
                f"sin proveedor de respaldo para la fuente {source}",
                f"no fallback provider for source {source}",
            )
        raise last_error

    def _research_unavailable(self, plan: LlmPlan) -> str | None:
        provider = plan.steps["research"].targets[0].provider
        if provider.web_tools:
            return None
        return tr(
            self.settings,
            "La investigación web no está disponible: el proveedor {name} no tiene "
            "herramientas web.",
            "Web research is unavailable: provider {name} has no web tools.",
            name=provider.name,
        )

    def _render(
        self,
        name: str,
        data: dict,
        *,
        site: str | None = None,
        posting_source: str | None = None,
    ) -> str:
        return render(
            name,
            data,
            owner=self.settings.owner,
            site=site,
            posting_source=posting_source,
            language=self.settings.ui_language,
        )

    def score(
        self,
        rubric_raw: dict,
        job: dict,
        *,
        source: str | None = None,
        lead_id: int | None = None,
        site: str | None = None,
    ) -> dict:
        self.last_provider = None
        owner = self.settings.owner
        data = {"rubric": rubric_for_prompt(owner, rubric_raw), "job": job}
        if needs_profile_to_score(owner):
            try:
                data["profile"] = load_profile(
                    self.settings.profile_path, required=True
                )
            except ConfigError as exc:
                raise ProfileError(str(exc), exc.en) from exc
        prompt = render(
            SCORE_PROMPT,
            data,
            owner=owner,
            rubric=rubric_raw,
            site=site,
            language=self.settings.ui_language,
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
        allowed_links: list[str] | None = None,
        source: str | None = None,
        lead_id: int | None = None,
        site: str | None = None,
        posting_rules: bool = False,
    ) -> dict:
        prompt = self._render(
            "draft.md",
            {
                "profile": profile,
                "job": job,
                "score_reasons": score_reasons,
                "allowed_links": list(allowed_links or []),
            },
            site=site,
            posting_source=(source or "") if posting_rules else "",
        )
        schema = DRAFT_SCHEMA
        if not posting_rules:
            schema = {
                **DRAFT_SCHEMA,
                "properties": {
                    key: value
                    for key, value in DRAFT_SCHEMA["properties"].items()
                    if key not in _POSTING_RULE_FIELDS
                },
                "required": [
                    key
                    for key in DRAFT_SCHEMA["required"]
                    if key not in _POSTING_RULE_FIELDS
                ],
            }
        return self.complete(
            prompt,
            with_program_texts(schema, score_reasons),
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
        prompt = self._render(
            "draft_email.md",
            {
                "profile": profile,
                "job": job,
                "score_reasons": score_reasons,
                "allowed_links": list(allowed_links or []),
            },
        )
        return self.complete(
            prompt,
            with_program_texts(EMAIL_DRAFT_SCHEMA, score_reasons),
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
        prompt = self._render(
            "draft_email_followup.md",
            {
                "profile": profile,
                "job": job,
                "score_reasons": score_reasons,
                "first_email": first_email,
                "allowed_links": list(allowed_links or []),
            },
        )
        return self.complete(
            prompt,
            with_program_texts(EMAIL_FOLLOWUP_SCHEMA, score_reasons),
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
        site: str | None = None,
    ) -> dict:
        prompt = self._render(
            "draft_reply.md",
            {
                "profile": profile,
                "job": job,
                "client_message": client_message,
            },
            site=site,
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
        site: str | None = None,
    ) -> dict:
        if isinstance(payload.get("rubric"), dict):
            rubric = rubric_for_prompt(self.settings.owner, payload["rubric"])
            payload = {**payload, "rubric": rubric}
        prompt = self._render("answer.md", payload, site=site)
        data = self.complete(
            prompt,
            ANSWER_SCHEMA,
            step="answer",
            source=source,
            lead_id=lead_id,
        )
        unavailable = self._research_unavailable(self.settings.llm_plan())
        if unavailable and data.get("research_queries"):
            # Sin búsquedas propuestas no aparecen botones que no puedan funcionar.
            answer = str(data.get("answer") or "").strip()
            data = {
                **data,
                "answer": f"{answer}\n\n{unavailable}".strip(),
                "research_queries": [],
            }
        return data

    def research(self, query: str) -> dict:
        """Solo web search y web fetch; el prompt es únicamente la consulta."""
        plan = self.settings.llm_plan()
        unavailable = self._research_unavailable(plan)
        if unavailable:
            raise LlmError(unavailable)
        step = plan.steps["research"]
        return self._attempt(
            step.targets[0], query, RESEARCH_SCHEMA, effort=step.effort, web=True
        )
