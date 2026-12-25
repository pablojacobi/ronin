"""Postulación por correo."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from .. import emailer
from ..models import Lead
from .common import ServiceError, _email_domain, _sha, logger

# Con esto empieza el `last_error` de un correo, y no el de un portal.
_EMAIL_ERROR = "email: "


class EmailApplyMixin:
    def _is_failed_email(self, lead: Lead) -> bool:
        """Un correo que no llegó a entregarse: el dueño puede prepararlo otra vez.

        Se mira lo que la purga de 24 h no borra. Si el portal del lead ya no está
        cargado, no se sabe si el envío iba por ahí.
        """
        return (
            lead.status == "failed"
            and bool(lead.contact_email)
            and lead.source not in {"upwork", "pasted"}
            and self.portals.get(lead.source) is not None
            and self.portals.submitter(lead.source) is None
            and (lead.last_error or "").startswith(_EMAIL_ERROR)
        )

    def _email_subject(self, lead: Lead) -> str:
        subject = (lead.meta.get("email_subject") or lead.title or "").strip()
        if not subject:
            raise ServiceError(
                self._t(
                    "este correo ya no tiene asunto: se borró a las 24 h con el texto "
                    "del aviso. Ronin no lo envía sin asunto; envíalo tú a mano",
                    "this email no longer has a subject: it was deleted after 24 h "
                    "with the job text. Ronin does not send it without one; send it "
                    "yourself",
                )
            )
        return subject

    async def _prepare_email(self, lead: Lead, *, auto_send: bool = False) -> Lead:
        if auto_send and not lead.contact_email:
            portal = self.portals.info(lead.source)
            if portal is None or not portal.card_only:
                await self.notifier.send(
                    self._t(
                        f"No envié «{lead.title}» sola: la publicación no trae correo.",
                        f"I did not send “{lead.title}” by itself: the posting has "
                        "no email address.",
                    )
                )
            return lead
        if not lead.contact_email:
            lead.preview = {
                "manual": True,
                "final_text": lead.cover_letter,
                "url": lead.url,
            }
        else:
            lead.preview = {
                "email": True,
                "to": lead.contact_email,
                "subject": self._email_subject(lead),
                "body": lead.cover_letter or "",
                "dry_run": not self.settings.is_live,
            }
        if auto_send and lead.contact_email:
            self._check_limits(lead, include_connects=False)
        if lead.status == "failed":
            # Solo en memoria: guardado como `carded`, algo automático podría tomarlo.
            lead.status = "carded"
        self.db.set_status(lead, "preview_ready")
        if auto_send and lead.contact_email:
            return await self.confirm(lead.id, None, automatic=True)
        await self._notify_for_lead(
            lead,
            self.render_preview(lead),
            buttons=[
                [
                    (self._t("Confirmar", "Confirm"), f"confirm:{lead.id}"),
                    (self._t("Cancelar", "Cancel"), f"cancel:{lead.id}"),
                ]
            ],
        )
        return lead

    async def _confirm_email(
        self, lead: Lead, telegram_user_id: int | None, *, automatic: bool = False
    ) -> Lead:
        recipient = lead.contact_email
        body = lead.cover_letter or ""
        if not recipient:
            message = self._t(
                "Copia y pega este texto donde corresponda",
                "Copy and paste this text where it belongs",
            )
            if lead.url:
                message += f" ({lead.url})"
            await self._confirm_notice(
                lead, f"{message}:\n\n{body}", automatic=automatic
            )
            return lead
        smtp = self.settings.load_smtp()
        if smtp is None:
            await self._confirm_notice(
                lead,
                self._t(
                    "No hay correo configurado (falta smtp.env). Envía este texto a ",
                    "Email is not configured (smtp.env is missing). Send this text to ",
                )
                + f"{recipient}:\n\n{body}",
                automatic=automatic,
            )
            if automatic and lead.status == "preview_ready":
                self.db.set_status(lead, "carded")
            return lead
        subject = self._email_subject(lead)
        if not self.settings.is_live:
            logger.info("email dry-run lead=%s job=%s", lead.id, lead.job_id)
            await self._confirm_notice(
                lead,
                self._t(
                    "DRY RUN: no enviado (destinatario {recipient})",
                    "DRY RUN: not sent (recipient {recipient})",
                    recipient=recipient,
                ),
                automatic=automatic,
            )
            return lead
        self._check_limits(lead, include_connects=False)
        previous = self.db.recent_recipient_send(
            recipient, self.clock() - timedelta(days=30)
        )
        if previous is not None:
            await self._confirm_notice(
                lead,
                self._t(
                    f"Ya hay un envío a {recipient} en los últimos 30 días "
                    f"(lead {previous.id}); no envío otro.",
                    f"{recipient} already got an email in the last 30 days "
                    f"(lead {previous.id}); I will not send another.",
                ),
                automatic=automatic,
            )
            if automatic and lead.status == "preview_ready":
                self.db.set_status(lead, "carded")
            return lead
        key = _sha(f"{lead.source}:{lead.job_id}:{recipient.lower()}")
        if not self.db.claim_for_sending(lead.id, key, self.clock()):
            current = self.db.get_lead(lead.id) or lead
            await self._confirm_notice(
                lead,
                self._already_sent_text(current)
                or self._t(
                    "Ese lead no está listo para confirmar.",
                    "That lead is not ready to confirm.",
                ),
                automatic=automatic,
            )
            return current
        lead.idempotency_key = key
        lead.status = "sending"
        if automatic:
            logger.info(
                "envio automatico lead=%s job=%s score=%s destino=%s",
                lead.id,
                lead.job_id,
                lead.score,
                _email_domain(recipient),
            )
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
            "email lead=%s job=%s destino=%s resultado=%s",
            lead.id,
            lead.job_id,
            _email_domain(recipient),
            result.outcome,
        )
        error = self._shown(result.error)
        if result.outcome == emailer.SENT:
            lead.last_error = None
            self.db.set_status(lead, "sent")
            if automatic:
                await self.notifier.send(self._auto_email_sent_text(lead))
            else:
                await self.notifier.send(
                    self._t(
                        "Correo enviado a {recipient}.",
                        "Email sent to {recipient}.",
                        recipient=recipient,
                    )
                )
        elif result.outcome == emailer.FAILED:
            lead.last_error = f"{_EMAIL_ERROR}{error}"
            self.db.set_status(lead, "failed")
            text = self._t(
                "No se envió a {recipient}: {error}. Puedes prepararlo de nuevo.",
                "Not sent to {recipient}: {error}. You can prepare it again.",
                recipient=recipient,
                error=error,
            )
            if automatic:
                text = f"*{lead.title}* · {lead.score}/100\n{text}"
            retry = self._t("Preparar envío", "Prepare proposal")
            await self._notify_for_lead(
                lead, text, buttons=[[(retry, f"prepare:{lead.id}")]]
            )
        else:
            lead.last_error = f"{_EMAIL_ERROR}{error}"
            self.db.set_status(lead, "send_unknown")
            await self._confirm_notice(
                lead,
                self._t(
                    f"No sé si el correo a {recipient} salió: {error}. No reintento.",
                    f"I do not know whether the email to {recipient} went out: "
                    f"{error}. I will not retry.",
                )
                + f" {self._unknown_send_hint(lead)}",
                automatic=automatic,
            )
        return lead

    def _auto_email_sent_text(self, lead: Lead) -> str:
        lines = [
            self._t("Enviada sola", "Sent automatically") + f" · {lead.score}/100",
            lead.title,
            self._t(
                "Correo enviado a {recipient}.",
                "Email sent to {recipient}.",
                recipient=lead.contact_email,
            ),
        ]
        if lead.cover_letter:
            lines.append("")
            lines.append(lead.cover_letter)
        return "\n".join(lines)
