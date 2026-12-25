"""Confirmación y cancelación del envío."""

from __future__ import annotations

from ..errors import BilingualText
from ..models import Lead
from ..portals.registry import CORE_SENDER
from ..portals.upwork.client import LocalRateLimit, UpworkError, UpworkRateLimit
from ..pricing import amount_text
from .common import (
    _JOB_UNAVAILABLE,
    AlreadySent,
    ServiceError,
    _job_no_longer_available,
    _preview_is_expired,
    _sha,
    logger,
)

PRE_EXECUTION_REJECTION_CODES: frozenset[str] = frozenset()


_PREVIEW_EXPIRED = BilingualText(
    "La vista previa de Upwork caducó; pulsa Preparar envío de nuevo.",
    "The Upwork preview expired; press Prepare proposal again.",
)


def _upwork_preview_gone(exc: UpworkError) -> bool:
    text = f"{exc.code or ''} {exc}".lower().replace("_", " ")
    return "expired" in text or "not found" in text


class ConfirmMixin:
    def _already_sent_text(self, lead: Lead) -> str | None:
        """Lo que se dice al confirmar un lead que ya se reservó para enviar."""
        if lead.status in {"sending", "sent"}:
            return self._t("Ya se envió.", "Already sent.")
        if lead.status == "send_unknown":
            return (
                self._t(
                    "No sé si ese envío salió. No reintento.",
                    "I do not know whether that send went out. I will not retry.",
                )
                + " "
                + self._unknown_send_hint(lead)
            )
        return None

    def _unknown_send_hint(self, lead: Lead) -> str:
        """Dónde mirar si un envío en duda salió, y cómo decirlo."""
        portal = self.portals.submitter(lead.source)
        if portal is not None:
            site = self._submit_name(portal.info)
        elif lead.source == CORE_SENDER or self._is_portal_preview(lead):
            site = self.portals.label(lead.source)
        else:
            site = None
        look = (
            self._t("Míralo en {site}", "Check on {site}", site=site)
            if site
            else self._t("Mira la carpeta de enviados", "Check the Sent folder")
        )
        return look + self._t(
            f" y dímelo: `/resultado {lead.id} enviado` o "
            f"`/resultado {lead.id} no_enviado`.",
            f" and tell me: `/resultado {lead.id} sent` or "
            f"`/resultado {lead.id} not_sent`.",
        )

    def not_sent_hint(self, lead: Lead) -> str:
        """Qué puede hacer el dueño con un envío en duda que al final no salió."""
        if self._is_failed_email(lead):
            return self._t(
                "Puedes prepararlo de nuevo con «Preparar envío» en su tarjeta.",
                "You can prepare it again with “Prepare proposal” on its card.",
            )
        hint = self._t(
            "Si todavía te interesa, postula a mano",
            "If you are still interested, apply by hand",
        )
        return f"{hint}: {lead.url}" if lead.url else f"{hint}."

    async def confirm(
        self,
        lead_id: int,
        telegram_user_id: int | None,
        *,
        preview_token: str | None = None,
        automatic: bool = False,
        silent_if_sent: bool = False,
    ) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.meta.get("invited"):
            if lead.status == "preview_ready":
                lead.preview_id = None
                lead.preview = {}
                lead.status = "carded"
                self.db.update_lead(lead)
            return await self._refuse_invited(lead)
        if automatic and (hold := self._auto_send_hold(lead)):
            await self._confirm_notice(
                lead,
                self._confirm_hold_message(hold, lead),
                automatic=False,
            )
            return lead
        if preview_token is not None and (
            not lead.preview_id or _sha(lead.preview_id)[:16] != preview_token
        ):
            raise ServiceError(
                self._t(
                    "usa el botón de la vista previa más reciente",
                    "use the most recent preview button",
                )
            )
        if message := self._already_sent_text(lead):
            if silent_if_sent:
                raise AlreadySent(message)
            await self._confirm_notice(lead, message, automatic=automatic)
            return lead
        if lead.status != "preview_ready":
            await self._confirm_notice(
                lead,
                self._t(
                    "Ese lead no está listo para confirmar.",
                    "That lead is not ready to confirm.",
                ),
                automatic=automatic,
            )
            return lead
        portal = self.portals.submitter(lead.source)
        if portal is not None:
            return await self._confirm_portal(lead, portal, automatic=automatic)
        if lead.source == "pasted":
            await self.notifier.send(
                self._t(
                    "Copia y pega este texto en la plataforma:\n\n",
                    "Copy and paste this text on the platform:\n\n",
                )
                + (lead.cover_letter or "")
            )
            return lead
        # De aquí en adelante todo es de Upwork: ninguna otra fuente puede pasar.
        if lead.source != "upwork":
            if lead.contact_email and self._is_portal_preview(lead):
                raise ServiceError(self._other_preview_text())
            return await self._confirm_email(
                lead, telegram_user_id, automatic=automatic
            )
        if not self.settings.is_live:
            logger.info("envio dry-run lead=%s job=%s", lead.id, lead.job_id)
            await self._confirm_notice(
                lead,
                self._t("DRY RUN: no enviado", "DRY RUN: not sent"),
                automatic=automatic,
            )
            return lead
        if not lead.preview_id:
            await self._confirm_notice(
                lead,
                self._t(
                    "No hay preview_id de Upwork para confirmar; no envío nada.",
                    "There is no Upwork preview_id to confirm; nothing is sent.",
                ),
                automatic=automatic,
            )
            return lead
        if _preview_is_expired(lead.preview, self.clock()):
            return await self._expire_preview(lead)
        self._check_limits(lead)
        self._check_lane_limits(lead)
        key = _sha(f"{lead.source}:{lead.job_id}:{lead.preview_id}")
        if not self.db.claim_for_sending(lead.id, key, self.clock()):
            current = self.db.get_lead(lead.id) or lead
            if message := self._already_sent_text(current):
                if silent_if_sent:
                    raise AlreadySent(message)
                await self._confirm_notice(lead, message, automatic=automatic)
                return current
            raise ServiceError(
                self._t(
                    "usa el botón de la vista previa más reciente",
                    "use the most recent preview button",
                )
            )
        lead.idempotency_key = key
        lead.status = "sending"
        if automatic:
            logger.info(
                "envio automatico lead=%s job=%s score=%s",
                lead.id,
                lead.job_id,
                lead.score,
            )
        try:
            with self._sending():
                await self.upwork.confirm_proposal(
                    preview_id=lead.preview_id or "",
                    telegram_user_id=telegram_user_id,
                    lead_id=lead.id,
                )
        except LocalRateLimit as exc:
            logger.warning(
                "limite local al confirmar lead=%s retry_after=%.0f s",
                lead.id,
                exc.retry_after,
            )
            lead.last_error = self._t(
                f"límite local al confirmar: {self.portal_error_text(exc)}",
                f"local limit while confirming: {self.portal_error_text(exc)}",
            )
            self.db.set_status(lead, "failed")
            await self._confirm_notice(
                lead,
                self._t(
                    f"límite local, reintenta en {exc.retry_after:.0f} s; no se envió.",
                    f"local limit, retry in {exc.retry_after:.0f} s; not sent.",
                ),
                automatic=automatic,
            )
            return lead
        except UpworkRateLimit as exc:
            logger.warning(
                "rate limit de Upwork al confirmar lead=%s retry_after=%s",
                lead.id,
                exc.retry_after,
            )
            lead.last_error = self._t(
                f"rate limit al confirmar: {self.portal_error_text(exc)}",
                f"rate limit while confirming: {self.portal_error_text(exc)}",
            )
            self.db.set_status(lead, "send_unknown")
            await self._confirm_notice(
                lead,
                self._t(
                    "No sé si Upwork alcanzó a enviar la propuesta. No reintento.",
                    "I do not know whether Upwork sent the proposal. I will not retry.",
                )
                + f" {self._unknown_send_hint(lead)}",
                automatic=automatic,
            )
            return lead
        except UpworkError as exc:
            if _upwork_preview_gone(exc):
                return await self._expire_preview(lead)
            lead.last_error = self._t(
                f"error al confirmar: {self.portal_error_text(exc)}",
                f"error while confirming: {self.portal_error_text(exc)}",
            )
            if _job_no_longer_available(exc):
                self.db.set_status(lead, "failed")
                await self._confirm_notice(
                    lead, self._shown(_JOB_UNAVAILABLE), automatic=automatic
                )
            elif exc.code and exc.code in PRE_EXECUTION_REJECTION_CODES:
                self.db.set_status(lead, "failed")
                await self._confirm_notice(
                    lead,
                    self._t("Upwork rechazó el envío:", "Upwork rejected the send:")
                    + f" {self.portal_error_text(exc)}",
                    automatic=automatic,
                )
            else:
                self.db.set_status(lead, "send_unknown")
                await self._confirm_notice(
                    lead,
                    self._t(
                        "No sé si Upwork alcanzó a enviar la propuesta. No reintento.",
                        "I do not know whether Upwork sent the proposal. "
                        "I will not retry.",
                    )
                    + f" {self._unknown_send_hint(lead)}",
                    automatic=automatic,
                )
            return lead
        self.db.set_status(lead, "sent")
        await self._confirm_notice(
            lead,
            self._t("Propuesta enviada a Upwork.", "Proposal sent to Upwork."),
            automatic=automatic,
        )
        return lead

    async def _confirm_notice(self, lead: Lead, text: str, *, automatic: bool) -> None:
        if automatic and text in {
            "Propuesta enviada a Upwork.",
            "Proposal sent to Upwork.",
        }:
            text = self._auto_sent_text(lead)
        elif automatic:
            text = f"*{lead.shown_title}* · {lead.score}/100\n{text}"
        await self.notifier.send(text)

    def _auto_sent_text(self, lead: Lead) -> str:
        job = lead.meta.get("job") or {}
        unit = "USD/h" if job.get("job_type") == "hourly" else "USD"
        lines = [
            self._t("Enviada sola", "Sent automatically") + f" · {lead.score}/100",
            lead.title,
        ]
        amount, period = lead.charged_amount, lead.meta.get("period_days")
        if self._is_portal_preview(lead):
            # Lo enviado es lo de la vista previa, que puede ser otro valor.
            amount = lead.preview.get("amount", amount)
            period = period and (lead.preview.get("period_days") or period)
        if amount is not None:
            lines.append(
                self._t("Monto:", "Amount:") + f" {amount_text(amount)} {unit}"
            )
        if period:
            lines.append(
                self._t("Plazo:", "Period:") + f" {period} " + self._t("días", "days")
            )
        if lead.connects_cost is not None:
            lines.append(f"Connects: {lead.connects_cost}")
        portal = self.portals.submitter(lead.source)
        platform = self._submit_name(portal.info) if portal is not None else "Upwork"
        lines.append(
            self._t(
                "Propuesta enviada a {platform}.",
                "Proposal sent to {platform}.",
                platform=platform,
            )
        )
        if lead.source == "upwork" and (lead.preview or {}).get("ask_user"):
            lines.append(
                self._t(
                    "Términos de Upwork aceptados (Dispute Assistance).",
                    "Upwork terms accepted (Dispute Assistance).",
                )
            )
        if lead.cover_letter:
            lines.append("")
            lines.append(lead.cover_letter)
        return "\n".join(lines)

    async def cancel(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.status == "preview_ready":
            self.db.set_status(lead, "carded")
            if (
                lead.source == "upwork"
                and self.settings.prepare_priority
                and not lead.meta.get("invited")
            ):
                await self._notify_for_lead(
                    lead,
                    self._t("Envío cancelado.", "Send cancelled."),
                    buttons=[
                        [
                            (
                                self._t("Preparar envío", "Prepare proposal"),
                                f"prepare:{lead.id}",
                            )
                        ]
                    ],
                )
            else:
                await self.notifier.send(self._t("Envío cancelado.", "Send cancelled."))
        else:
            await self.notifier.send(
                self._t(
                    "Ese lead ya no está en vista previa.",
                    "That lead is no longer in preview.",
                )
            )
        return lead

    async def _expire_preview(self, lead: Lead) -> Lead:
        lead.preview_id = None
        lead.last_error = self._t(
            "preview de Upwork caducada", "Upwork preview expired"
        )
        if lead.status == "sending":
            self.db.set_status(lead, "failed")
        if lead.status != "carded":
            self.db.set_status(lead, "carded")
        await self._notify_for_lead(
            lead,
            self._shown(_PREVIEW_EXPIRED),
            buttons=[
                [(self._t("Preparar envío", "Prepare proposal"), f"prepare:{lead.id}")]
            ],
        )
        return lead
