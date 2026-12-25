"""Conversación sobre un lead."""

from __future__ import annotations

import asyncio
import json

from ..errors import english
from ..llm import LlmError
from ..models import Lead
from ..rubric import RubricError, find_contact
from ..rules.contact_text import contact_in_english
from ..terms import TermsError, validate_milestones
from .common import ServiceError, logger

RESEARCH_MAX_CHARS = 2000


class ConversationMixin:
    # ------------------------------------------------------------------
    # Conversación sobre un lead
    # ------------------------------------------------------------------
    @staticmethod
    def _empty_thread() -> dict:
        return {"messages": [], "pending_proposal": None, "pending_research": []}

    def _load_thread(self, lead: Lead) -> dict:
        stored = self.db.get_thread(lead.id) if lead.id is not None else None
        if stored is None:
            return self._empty_thread()
        try:
            data = json.loads(self.crypto.decrypt(stored[0]))
        except Exception:  # noqa: BLE001
            return self._empty_thread()
        if not isinstance(data, dict):
            return self._empty_thread()
        thread = self._empty_thread()
        messages = data.get("messages")
        if isinstance(messages, list):
            thread["messages"] = [item for item in messages if isinstance(item, dict)]
        proposal = data.get("pending_proposal")
        thread["pending_proposal"] = proposal if isinstance(proposal, dict) else None
        queries = data.get("pending_research")
        if isinstance(queries, list):
            thread["pending_research"] = [
                str(item) for item in queries if str(item).strip()
            ][:2]
        return thread

    def _save_thread(self, lead: Lead, thread: dict) -> None:
        blob = self.crypto.encrypt(json.dumps(thread, ensure_ascii=False))
        self.db.store_thread(lead.id, blob, self.clock())

    def lead_for_reply(self, message_id: int | None) -> int | None:
        if message_id is None:
            return None
        return self.db.lead_for_message(int(message_id))

    def latest_lead(self) -> int | None:
        return self.db.latest_message_lead()

    def _decrypted_job_text(self, lead: Lead) -> str | None:
        stored = self.db.get_raw(lead.id) if lead.id is not None else None
        if stored is None:
            return None
        try:
            return self.crypto.decrypt(stored[0])
        except Exception:  # noqa: BLE001
            return None

    def _answer_payload(
        self,
        lead: Lead,
        thread: dict,
        job_text: str | None,
        failed_research_query: str | None = None,
    ) -> dict:
        return {
            "job_text": job_text,
            "job_text_purged": job_text is None,
            "score_breakdown": lead.meta.get("breakdown"),
            "current_letter": lead.cover_letter,
            "charged_amount": lead.charged_amount,
            "payment_mode": lead.payment_mode,
            "milestones": lead.milestones,
            "profile": self.profile,
            "rubric": self.rubric.raw,
            "ai_line": self.settings.ai_line,
            "thread": thread["messages"],
            "failed_research_query": failed_research_query,
        }

    async def converse(self, lead_id: int, text: str) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        thread["messages"].append({"role": "owner", "text": text.strip()})
        await self._answer_step(lead, thread)
        return lead

    async def _answer_step(
        self,
        lead: Lead,
        thread: dict,
        failed_research_query: str | None = None,
    ) -> None:
        job_text = self._decrypted_job_text(lead)
        payload = self._answer_payload(lead, thread, job_text, failed_research_query)
        logger.info("conversa lead=%s job=%s", lead.id, lead.job_id)
        try:
            data = await asyncio.to_thread(
                self.llm.answer,
                payload,
                **self._llm_kwargs(self.llm.answer, lead),
            )
        except LlmError as exc:
            await self._notify_for_lead(
                lead,
                self._t(
                    f"No pude responder: {exc}.",
                    f"Could not answer: {english(exc)}.",
                ),
            )
            return
        answer = str(data.get("answer") or "").strip() or self._t(
            "No supe qué responder.", "I did not know what to answer."
        )
        thread["messages"].append({"role": "ronin", "text": answer})
        proposal = data.get("proposal")
        thread["pending_proposal"] = proposal if isinstance(proposal, dict) else None
        raw_queries = data.get("research_queries")
        queries: list[str] = []
        if isinstance(raw_queries, list):
            queries = [
                str(item).strip()
                for item in raw_queries
                if isinstance(item, str) and str(item).strip()
            ][:2]
        if failed_research_query:
            repeated = failed_research_query.strip().casefold()
            queries = [item for item in queries if item.casefold() != repeated]
        thread["pending_research"] = queries
        self._save_thread(lead, thread)
        buttons: list[list[tuple[str, str]]] = []
        if thread["pending_proposal"]:
            buttons.append(
                [
                    (
                        self._t("Usar esta versión", "Use this version"),
                        f"useproposal:{lead.id}",
                    ),
                    (self._t("Descartar", "Discard"), f"dropproposal:{lead.id}"),
                ]
            )
        for index, query in enumerate(queries):
            buttons.append(
                [
                    (
                        self._t("Buscar: {query}", "Search: {query}", query=query),
                        f"research:{lead.id}:{index}",
                    )
                ]
            )
        await self._notify_for_lead(lead, answer, buttons=buttons or None)

    def _research_text(self, data: dict) -> str:
        findings = str(data.get("findings") or "").strip()
        sources = [
            str(item).strip() for item in data.get("sources") or [] if str(item).strip()
        ]
        text = findings
        if sources:
            text += (
                "\n"
                + self._t("Fuentes:", "Sources:")
                + "\n"
                + "\n".join(f"- {source}" for source in sources)
            )
        return text[:RESEARCH_MAX_CHARS].strip()

    async def research(self, lead_id: int, index: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        queries = thread.get("pending_research") or []
        if not isinstance(index, int) or not 0 <= index < len(queries):
            await self._notify_for_lead(
                lead,
                self._t(
                    "Esa búsqueda ya no está disponible.",
                    "That search is no longer available.",
                ),
            )
            return lead
        query = str(queries[index])
        blocked = next(
            (
                host
                for host in self.portals.research_blocked_hosts()
                if host in query.lower()
            ),
            None,
        )
        if blocked:
            await self._notify_for_lead(
                lead,
                self._t(
                    f"No consulto {blocked}; pregúntame por otra fuente.",
                    f"I do not query {blocked}; ask me about another source.",
                ),
            )
            return lead
        logger.info("investigacion lead=%s job=%s", lead.id, lead.job_id)
        try:
            data = await asyncio.to_thread(self.llm.research, query)
        except LlmError:
            await self._research_failed(lead, thread, query)
            return lead
        if not str(data.get("findings") or "").strip():
            await self._research_failed(lead, thread, query)
            return lead
        text = self._research_text(data)
        thread["messages"].append({"role": "research", "text": text})
        thread["pending_research"] = []
        await self._answer_step(lead, thread)
        return lead

    async def _research_failed(self, lead: Lead, thread: dict, query: str) -> None:
        thread["messages"].append(
            {
                "role": "research",
                "text": self._t(
                    f'No se pudo completar la búsqueda de "{query}".',
                    f'Could not complete the search for "{query}".',
                ),
            }
        )
        thread["pending_research"] = []
        self._save_thread(lead, thread)
        await self._notify_for_lead(
            lead,
            self._t(
                "No pude completar la búsqueda; te respondo con lo que tengo.",
                "I could not complete the search; I will answer with what I have.",
            ),
        )
        await self._answer_step(lead, thread, failed_research_query=query)

    def _apply_proposal_fields(self, lead: Lead, proposal: dict) -> bool:
        changed = False
        letter = proposal.get("cover_letter")
        if isinstance(letter, str) and letter.strip():
            self._replace_letter(lead, letter, opening=self._opening_phrase(lead))
            changed = True
        amount = proposal.get("charged_amount")
        if amount is not None:
            try:
                value = float(amount)
            except (TypeError, ValueError) as exc:
                raise ServiceError(self._t("monto inválido", "invalid amount")) from exc
            if value <= 0:
                raise ServiceError(
                    self._t("el monto debe ser positivo", "the amount must be positive")
                )
            lead.charged_amount = value
            changed = True
        milestones = proposal.get("milestones")
        rescaled = False
        if milestones is not None:
            try:
                lead.milestones = validate_milestones(milestones, lead.charged_amount)
            except TermsError as exc:
                raise ServiceError(self._shown(exc)) from exc
            allowed, posting_links = self._lead_contact_links(lead)
            for index, item in enumerate(lead.milestones, start=1):
                hit = find_contact(
                    str(item.get("description") or ""),
                    allowed,
                    posting_links=posting_links,
                    site=self._site(lead.source),
                )
                if hit:
                    raise ServiceError(
                        self._t(
                            f"el hito {index} contiene {hit}",
                            f"milestone {index} contains {contact_in_english(hit)}",
                        )
                    )
            lead.payment_mode = "by_milestone"
            changed = True
        else:
            rescaled = self._rescale_lead_milestones(lead)
        if not changed:
            raise ServiceError(
                self._t(
                    "la propuesta no trae cambios válidos",
                    "the proposal has no valid changes",
                )
            )
        return rescaled

    async def apply_proposal(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        proposal = thread.get("pending_proposal")
        if not isinstance(proposal, dict):
            await self._notify_for_lead(
                lead,
                self._t("No hay propuesta pendiente.", "There is no pending proposal."),
            )
            return lead
        try:
            rescaled = self._apply_proposal_fields(lead, proposal)
        except (ServiceError, RubricError) as exc:
            await self._notify_for_lead(
                lead,
                self._t(
                    f"No apliqué la propuesta: {exc}",
                    f"I did not apply the proposal: {english(exc)}",
                ),
            )
            return lead
        thread["pending_proposal"] = None
        self._save_thread(lead, thread)
        invalidated = self._invalidate_preview(lead)
        if not invalidated:
            self.db.update_lead(lead)
        message = self._t("Cambios aplicados.", "Changes applied.")
        if rescaled:
            message += " " + self._t("Milestones reescalados.", "Milestones rescaled.")
        message += self._ai_line_note(lead, str(proposal.get("cover_letter") or ""))
        message += self._invalidated_note(invalidated)
        await self._notify_for_lead(
            lead, message, buttons=self._invalidate_buttons(lead, invalidated)
        )
        return lead

    async def discard_proposal(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        thread = self._load_thread(lead)
        if thread.get("pending_proposal") is None:
            await self._notify_for_lead(
                lead,
                self._t("No hay propuesta pendiente.", "There is no pending proposal."),
            )
            return lead
        thread["pending_proposal"] = None
        self._save_thread(lead, thread)
        await self._notify_for_lead(
            lead, self._t("Propuesta descartada.", "Proposal discarded.")
        )
        return lead

    async def add_note(self, text: str) -> None:
        text = text.strip()
        if not text:
            raise ServiceError(self._t("la nota está vacía", "the note is empty"))
        self.db.add_note(text, self.clock())
        logger.info("nota guardada")
