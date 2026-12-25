"""Mensajes de seguimiento."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from .. import emailer
from ..llm import LlmError
from ..models import Lead, outcome_rank
from ..rubric import RubricError, validate_email_draft
from ..rules.letter_language import lacks_ai_line, other_texts
from .common import (
    _LINK_REMOVED_WARNING,
    ServiceError,
    _email_domain,
    logger,
)


class FollowupsMixin:
    async def prepare_followups(self) -> list[Lead]:
        """Ofrece un único seguimiento por correo a leads sin respuesta."""
        now = self.clock()
        newest = now - timedelta(days=self.settings.email_follow_up_days)
        oldest = now - timedelta(
            days=(
                self.settings.email_follow_up_days
                + self.settings.email_follow_up_window_days
            )
        )
        prepared: list[Lead] = []
        for listed in self.db.list_leads(status="sent"):
            # Entre un lead y otro hay esperas: el dueño pudo tocar un botón.
            lead = self.db.get_lead(listed.id) or listed
            if not self.portals.applies_outside(lead.source) or not lead.contact_email:
                continue
            if lead.sent_at is None or lead.sent_at > newest:
                continue
            if lead.sent_at < oldest:
                continue
            if outcome_rank(lead.outcome) >= outcome_rank("replied"):
                continue
            entry = lead.meta.get("follow_up")
            entry = entry if isinstance(entry, dict) else None
            if entry is not None and entry.get("body"):
                if not entry.get("card_sent") and not self._followup_blocked(
                    lead, entry
                ):
                    try:
                        await self._send_followup_card(lead)
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "no pude enviar la tarjeta de seguimiento lead=%s",
                            lead.id,
                        )
                        continue
                    self._mark_followup_card(lead)
                continue
            attempts = int(entry.get("attempts") or 0) if entry else 0
            if attempts >= 2 or self.db.followup_maybe_offered(
                lead, self.settings.email_follow_up_days
            ):
                continue
            try:
                draft = await self._draft_followup(lead)
            except (LlmError, RubricError):
                lead = self.db.get_lead(lead.id) or lead
                attempts += 1
                entry = dict(entry or {})
                entry["attempts"] = attempts
                entry["last_attempt_at"] = now.isoformat()
                lead.meta["follow_up"] = entry
                self.db.update_lead(lead)
                logger.info("seguimiento falló lead=%s intento=%s", lead.id, attempts)
                continue
            lead = self.db.get_lead(lead.id) or lead
            current = lead.meta.get("follow_up")
            entry = dict(current) if isinstance(current, dict) else {}
            if entry.get("body") or self._followup_blocked(lead, entry):
                continue
            entry.update(
                {
                    "offered_at": now.isoformat(),
                    "sent_at": None,
                    "state": "offered",
                    **draft,
                }
            )
            lead.meta["follow_up"] = entry
            self.db.update_lead(lead)
            try:
                await self._send_followup_card(lead)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "no pude enviar la tarjeta de seguimiento lead=%s", lead.id
                )
                continue
            prepared.append(self._mark_followup_card(lead))
        return prepared

    def _mark_followup_card(self, lead: Lead) -> Lead:
        """Anota la tarjeta sin pisar lo que el dueño decidió mientras salía."""
        lead = self.db.get_lead(lead.id) or lead
        lead.meta["follow_up"] = {**lead.meta["follow_up"], "card_sent": True}
        self.db.update_lead(lead)
        return lead

    async def _draft_followup(self, lead: Lead) -> dict[str, Any]:
        if not self.profile:
            raise RubricError(
                "falta el perfil del dueño", "the owner profile is missing"
            )
        first = {
            "subject": lead.meta.get("email_subject") or lead.title,
            "body": lead.cover_letter or "",
        }
        reasons = {
            key: str(value.get("reason") or "")
            for key, value in (lead.meta.get("breakdown") or {}).items()
            if isinstance(value, dict)
        }
        job = lead.meta.get("job") or {}
        reasons.update(self._other_texts_reason(job, lead))
        data = await asyncio.to_thread(
            self.llm.draft_email_followup,
            self.profile,
            job,
            reasons,
            first,
            allowed_links=self.settings.email_allowed_links,
            **self._llm_kwargs(self.llm.draft_email_followup, lead),
        )
        stored, configured = self._own_ai_line(lead), self.settings.ai_line
        if (
            stored
            and isinstance(data, dict)
            and not other_texts(data, configured).get("ai_line")
        ):
            data = {**data, "program_texts": {"ai_line": stored}}
        validated = validate_email_draft(
            data,
            self.settings.ai_line,
            allowed_links=self.settings.email_allowed_links,
            owner_email=self._owner_email(),
            site=self._site(lead.source),
        )
        draft = {
            "subject": validated["subject"],
            "body": validated["body"],
            "link_warning": validated["removed_links"],
        }
        written = other_texts(data, configured).get("ai_line", "")
        if lacks_ai_line(validated["body"], configured, written):
            draft["ai_line_missing"] = True
        return draft

    def render_followup(self, lead: Lead) -> str:
        data = lead.meta.get("follow_up") or {}
        lines = [
            f"*{self._t('Seguimiento de correo', 'Email follow-up')}: {lead.title}*"
        ]
        if not self.settings.is_live:
            lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
        if data.get("link_warning"):
            lines.append(self._shown(_LINK_REMOVED_WARNING))
        if data.get("ai_line_missing"):
            lines.append(
                self._t(
                    "Este correo no lleva el aviso de que usas IA: no lo tengo en su "
                    "idioma. Confírmalo solo si está bien así.",
                    "This email has no line saying that you use AI: I do not have it "
                    "in its language. Confirm it only if that is fine.",
                )
            )
        lines.append(self._t("Para:", "To:") + f" {lead.contact_email}")
        lines.append(self._t("Asunto:", "Subject:") + f" {data.get('subject')}")
        lines.append("")
        lines.append(str(data.get("body") or ""))
        return "\n".join(lines)

    async def _send_followup_card(self, lead: Lead) -> None:
        await self._notify_for_lead(
            lead,
            self.render_followup(lead),
            buttons=[
                [
                    (self._t("Confirmar", "Confirm"), f"followup:{lead.id}"),
                    (self._t("Cancelar", "Cancel"), f"followup_cancel:{lead.id}"),
                ]
            ],
        )

    def _followup_blocked(self, lead: Lead, data: dict[str, Any]) -> str | None:
        if data.get("cancelled_at"):
            return self._t(
                "Ese seguimiento fue cancelado; no se envía.",
                "That follow-up was cancelled; it is not sent.",
            )
        if outcome_rank(lead.outcome) >= outcome_rank("replied"):
            return self._t(
                "El lead ya tiene una respuesta registrada; no envío el seguimiento.",
                "The lead already has a recorded reply; I will not send the follow-up.",
            )
        if data.get("sent_at") or data.get("state") == "sent":
            return self._t(
                "Ese seguimiento ya se envió.", "That follow-up was already sent."
            )
        if data.get("state") == "send_unknown":
            return self._t(
                "No sé si el seguimiento salió: revisa la carpeta de enviados. "
                "No lo reenvío.",
                "I do not know whether the follow-up went out: check the sent folder. "
                "I will not resend it.",
            )
        if data.get("state") == "sending":
            return self._t(
                "Ese seguimiento ya se está enviando.",
                "That follow-up is already being sent.",
            )
        return None

    async def confirm_followup(
        self, lead_id: int, telegram_user_id: int | None = None
    ) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        data = lead.meta.get("follow_up")
        if not isinstance(data, dict) or not data.get("body"):
            await self.notifier.send(
                self._t(
                    "No hay seguimiento pendiente para ese lead.",
                    "There is no pending follow-up for that lead.",
                )
            )
            return lead
        blocked = self._followup_blocked(lead, data)
        if blocked is not None:
            await self.notifier.send(blocked)
            return lead
        recipient = lead.contact_email
        body = str(data.get("body") or "")
        if not recipient:
            await self.notifier.send(
                self._t(
                    "Ese lead no tiene correo de destino.",
                    "That lead has no destination email.",
                )
            )
            return lead
        smtp = self.settings.load_smtp()
        if smtp is None:
            await self.notifier.send(
                self._t(
                    "No hay correo configurado (falta smtp.env). Envía este "
                    "seguimiento a ",
                    "Email is not configured (smtp.env is missing). Send this "
                    "follow-up to ",
                )
                + f"{recipient}:\n\n{body}"
            )
            return lead
        if not self.settings.is_live:
            logger.info("email followup dry-run lead=%s job=%s", lead.id, lead.job_id)
            await self.notifier.send(
                self._t(
                    "DRY RUN: no enviado (destinatario {recipient})",
                    "DRY RUN: not sent (recipient {recipient})",
                    recipient=recipient,
                )
            )
            return lead
        self._check_paused()
        now = self.clock()
        if not self.db.claim_followup_send(lead.id, now):
            current = self.db.get_lead(lead.id) or lead
            current_data = current.meta.get("follow_up")
            current_data = current_data if isinstance(current_data, dict) else {}
            blocked = self._followup_blocked(current, current_data)
            await self.notifier.send(
                blocked
                or self._t(
                    "No hay seguimiento pendiente para ese lead.",
                    "There is no pending follow-up for that lead.",
                )
            )
            return current
        data["state"] = "sending"
        data["claimed_at"] = now.isoformat()
        lead.meta["follow_up"] = data
        subject = str(data.get("subject") or lead.meta.get("email_subject") or "")
        with self._sending():
            result = await asyncio.to_thread(
                emailer.send_email,
                smtp,
                recipient=recipient,
                subject=subject,
                body=body,
                factory=self.smtp_factory,
            )
        logger.info(
            "email followup lead=%s job=%s destino=%s resultado=%s",
            lead.id,
            lead.job_id,
            _email_domain(recipient),
            result.outcome,
        )
        error = self._shown(result.error)
        if result.outcome == emailer.SENT:
            data["state"] = "sent"
            data["sent_at"] = self.clock().isoformat()
            data.pop("last_error", None)
            lead.meta["follow_up"] = data
            self.db.update_lead(lead)
            await self.notifier.send(
                self._t(
                    "Seguimiento enviado a {recipient}.",
                    "Follow-up sent to {recipient}.",
                    recipient=recipient,
                )
            )
        elif result.outcome == emailer.SEND_UNKNOWN:
            data["state"] = "send_unknown"
            data["last_error"] = error
            lead.meta["follow_up"] = data
            lead.last_error = f"email followup: {error}"
            self.db.update_lead(lead)
            await self.notifier.send(
                self._t(
                    f"No sé si el seguimiento a {recipient} salió: {error}. "
                    "Revisa la carpeta de enviados; no lo reenvío.",
                    f"I do not know whether the follow-up to {recipient} went out: "
                    f"{error}. Check the sent folder; I will not resend it.",
                )
            )
        else:
            data["state"] = "offered"
            data.pop("claimed_at", None)
            data["last_error"] = error
            lead.meta["follow_up"] = data
            lead.last_error = f"email followup: {error}"
            self.db.update_lead(lead)
            await self.notifier.send(
                self._t(
                    f"No se envió el seguimiento a {recipient}: {error}. "
                    "Puedes reintentarlo con el botón.",
                    f"The follow-up to {recipient} was not sent: {error}. "
                    "You can retry with the button.",
                )
            )
        return lead

    async def cancel_followup(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        data = lead.meta.get("follow_up")
        if (
            isinstance(data, dict)
            and not data.get("sent_at")
            and data.get("state") not in {"sending", "send_unknown"}
        ):
            data["cancelled_at"] = self.clock().isoformat()
            lead.meta["follow_up"] = data
            self.db.update_lead(lead)
            await self.notifier.send(
                self._t("Seguimiento cancelado.", "Follow-up cancelled.")
            )
        elif isinstance(data, dict) and data.get("state") in {
            "sending",
            "send_unknown",
        }:
            await self.notifier.send(
                self._t(
                    "Ese seguimiento ya está en curso o salió; no puedo cancelarlo.",
                    "That follow-up is already in progress or went out; "
                    "I cannot cancel it.",
                )
            )
        else:
            await self.notifier.send(
                self._t(
                    "No hay seguimiento pendiente para ese lead.",
                    "There is no pending follow-up for that lead.",
                )
            )
        return lead
