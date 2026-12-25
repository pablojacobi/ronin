"""Preparación del envío y vista previa."""

from __future__ import annotations

import contextlib

from ..jobs import has_job_payload
from ..models import Lead
from ..portals.upwork.client import (
    LocalRateLimit,
    ProposalRequirementError,
    UpworkAuthError,
    UpworkError,
    UpworkRateLimit,
    is_job_closed_or_private,
)
from ..portals.upwork.records import OUTCOMES_BY_STATUS, invitation_pages, is_for_job
from ..portals.upwork.terms import format_ask_user
from ..pricing import amount_text
from ..rubric import normalize_job
from ..terms import PAYMENT_MODES, TermsError, validate_milestones
from .common import (
    _JOB_CLOSED,
    _JOB_CLOSED_REASON,
    _JOB_UNAVAILABLE,
    _LINK_REMOVED_WARNING,
    AlreadyApplied,
    LimitRefused,
    ServiceError,
    _format_amount,
    _job_no_longer_available,
    _preview_is_expired,
    _sha,
    logger,
)


class PrepareMixin:
    # ------------------------------------------------------------------
    # Preparar y confirmar
    # ------------------------------------------------------------------
    async def _mandatory_checks(self, job_id: str, *, paced: bool = False) -> None:
        async with contextlib.aclosing(
            invitation_pages(self.upwork, job_id, paced=paced)
        ) as pages:
            async for page in pages:
                if any(is_for_job(item, job_id) for item in page["items"]):
                    raise AlreadyApplied(
                        "ya tienes una invitación para este job",
                        "you already have an invitation for this job",
                    )
        for status in OUTCOMES_BY_STATUS:
            async with contextlib.aclosing(
                self._proposal_pages(status, paced=paced)
            ) as proposals_pages:
                async for proposals in proposals_pages:
                    if any(is_for_job(item, job_id) for item in proposals):
                        raise AlreadyApplied(
                            f"ya existe una propuesta ({status})",
                            f"a proposal already exists ({status})",
                        )

    def _check_paused(self) -> None:
        if self.db.get_kv("paused") == "1":
            raise LimitRefused(self._t("el envío está en pausa", "sending is paused"))

    def _check_limits(self, lead: Lead, *, include_connects: bool = True) -> None:
        self._check_paused()
        limits = self.rubric.limits
        today = self._today()
        sent_today = self.db.sent_count_on(today)
        if sent_today >= int(limits.get("proposals_per_day", 5)):
            raise LimitRefused(
                self._t(
                    "límite diario de propuestas alcanzado",
                    "daily proposal limit reached",
                )
            )
        if include_connects:
            start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            used = self.db.connects_used_between(start, today)
            budget = int(limits.get("monthly_connects", 120))
            cost = lead.connects_cost or 0
            if used + cost > budget:
                raise LimitRefused(
                    self._t(
                        "presupuesto mensual de Connects agotado",
                        "monthly Connects budget exhausted",
                    )
                )
        stop_after = int(limits.get("stop_loss_proposals", 15))
        if self._sent_since_engagement() >= stop_after:
            raise LimitRefused(
                self._t(
                    f"stop-loss: {stop_after} propuestas sin respuesta desde "
                    "el último engagement",
                    f"stop-loss: {stop_after} proposals without a reply since the "
                    "last engagement",
                )
            )

    def _sent_since_engagement(self) -> int:
        base = int(self.db.get_kv("stop_loss_base", "0") or 0)
        return max(self.db.proposal_count() - base, 0)

    def needs_payment_terms(self, lead_id: int) -> bool:
        lead = self.db.get_lead(lead_id)
        if lead is None or lead.source != "upwork":
            return False
        return (lead.meta.get("job") or {}).get("job_type") == "fixed"

    async def start_prepare(self, lead_id: int, telegram_user_id: int) -> Lead:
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
        if self.needs_payment_terms(lead_id):
            return await self.ask_payment(lead_id)
        return await self.prepare(lead_id, telegram_user_id)

    async def ask_payment(self, lead_id: int) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.status == "preview_ready":
            await self.notifier.send(
                self._t(
                    "Ya está preparado; usa los botones del último mensaje.",
                    "It is already prepared; use the buttons on the last message.",
                )
            )
            return lead
        lines = [
            self._t("*Pago del job fijo:", "*Fixed-price payment:") + f" {lead.title}*"
        ]
        if lead.charged_amount is not None:
            lines.append(
                self._t("Monto:", "Amount:")
                + f" {amount_text(lead.charged_amount)} USD"
            )
        if lead.milestones:
            lines.append(self._t("Propuesta por milestones:", "Proposed milestones:"))
            for item in lead.milestones:
                lines.append(
                    f"- {item['description']}: {amount_text(item['amount'])} USD"
                )
        lines.append(self._t("¿Cómo quieres cobrar?", "How do you want to get paid?"))
        await self._notify_for_lead(
            lead,
            "\n".join(lines),
            buttons=[
                [
                    (
                        self._t("Por milestones", "By milestones"),
                        f"terms:{lead.id}:by_milestone",
                    ),
                    (
                        self._t("Por proyecto", "By project"),
                        f"terms:{lead.id}:by_project",
                    ),
                ]
            ],
        )
        return lead

    async def prepare(
        self,
        lead_id: int,
        telegram_user_id: int | None,
        *,
        payment_mode: str | None = None,
        milestones: list[dict] | None = None,
        automatic: bool = False,
        auto_send: bool = False,
    ) -> Lead:
        async with self._prepare_lock:
            return await self._prepare(
                lead_id, payment_mode, milestones, automatic, auto_send
            )

    async def _prepare(
        self,
        lead_id: int,
        payment_mode: str | None,
        milestones: list[dict] | None,
        automatic: bool,
        auto_send: bool,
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
        if lead.status == "preview_ready":
            await self.notifier.send(
                self._t(
                    "Ya está preparado; usa los botones del último mensaje.",
                    "It is already prepared; use the buttons on the last message.",
                )
            )
            return lead
        manual = not (automatic or auto_send)
        if lead.status not in {"carded", "digest"} and not (
            manual and self._is_failed_email(lead)
        ):
            raise ServiceError(
                self._t(
                    f"el lead está en estado {lead.status}",
                    f"the lead is in status {lead.status}",
                )
            )
        if automatic and (hold := self._auto_send_hold(lead)):
            raise ServiceError(self._prepare_hold_message(hold, lead))
        portal = self.portals.submitter(lead.source)
        if portal is not None:
            return await self._prepare_portal(lead, portal, auto_send=auto_send)
        if lead.source == "pasted":
            lead.preview = {
                "pasted": True,
                "final_text": lead.cover_letter,
            }
            self.db.set_status(lead, "preview_ready")
            await self._notify_for_lead(
                lead,
                self.render_preview(lead),
                buttons=[
                    [
                        (
                            self._t("Ver texto final", "See final text"),
                            f"confirm:{lead.id}",
                        )
                    ]
                ],
            )
            return lead
        # De aquí en adelante todo es de Upwork: ninguna otra fuente puede pasar.
        if lead.source != "upwork":
            return await self._prepare_email(lead, auto_send=auto_send)
        if self.settings.is_live and (self.settings.prepare_priority or automatic):
            if any(
                pending.source == "upwork"
                and pending.preview_id
                and not _preview_is_expired(pending.preview, self.clock())
                for pending in self.db.list_leads(status="preview_ready")
            ):
                if automatic:
                    return lead
                raise ServiceError(
                    self._t(
                        "revisa o cancela primero la vista previa pendiente de Upwork",
                        "review or cancel the pending Upwork preview first",
                    )
                )
            if automatic:
                self._check_limits(lead)
        self._check_lane_limits(lead)
        try:
            await self._mandatory_checks(lead.job_id, paced=automatic)
        except AlreadyApplied:
            lead.decision = "discard"
            lead.discard_reason = self._t(
                "chequeo obligatorio: ya existe propuesta o invitación",
                "required check: a proposal or invitation already exists",
            )
            self.db.set_status(lead, "discarded")
            await self.notifier.send(
                self._t(
                    "Ese job ya tiene propuesta o invitación; lo descarté.",
                    "That job already has a proposal or invitation; I discarded it.",
                )
            )
            return lead
        except UpworkAuthError:
            if self.settings.is_live:
                raise
            await self.notifier.send(
                self._t(
                    "No pude verificar Upwork (credenciales); sigo en DRY RUN.",
                    "Could not verify Upwork (credentials); staying in DRY RUN.",
                )
            )
        except UpworkRateLimit:
            raise
        except UpworkError as exc:
            if self.settings.is_live:
                if is_job_closed_or_private(exc):
                    return await self._discard_closed_job(lead, automatic=automatic)
                return await self._prepare_upwork_failed(lead, exc, automatic=automatic)
            await self.notifier.send(
                self._t(
                    "No pude verificar Upwork: {exc}",
                    "Could not verify Upwork: {exc}",
                    exc=self.portal_error_text(exc),
                )
            )
        except LocalRateLimit as exc:
            await self._notify_local_limit(exc)
            return lead

        self._check_limits(lead)
        job_type = (lead.meta.get("job") or {}).get("job_type")
        fixed = lead.source == "upwork" and job_type == "fixed"
        if payment_mode is not None:
            if payment_mode not in PAYMENT_MODES:
                raise ServiceError(
                    self._t("modo de pago inválido", "invalid payment mode")
                )
            lead.payment_mode = payment_mode
        if automatic and fixed and lead.payment_mode is None:
            lead.payment_mode = "by_milestone" if lead.milestones else "by_project"
        if fixed and lead.payment_mode == "by_milestone":
            chosen = milestones if milestones is not None else lead.milestones
            try:
                lead.milestones = validate_milestones(chosen, lead.charged_amount)
            except TermsError as exc:
                raise ServiceError(self._shown(exc)) from exc
        if automatic and lead.source == "upwork":
            held = await self._recheck_job_before_send(lead)
            if held is not None:
                return held
        if self.settings.is_live:
            duration = (
                lead.meta.get("estimated_duration") if job_type == "fixed" else None
            )
            send_mode = lead.payment_mode if fixed else None
            send_milestones = (
                lead.milestones if fixed and send_mode == "by_milestone" else None
            )
            highlight = {}
            if (
                not automatic
                and lead.source == "upwork"
                and "portfolio_id" in lead.meta
            ):
                uid = lead.meta["portfolio_id"]
                if uid not in self.portfolio:
                    raise ServiceError(
                        self._t("Elige otra muestra", "Choose another sample")
                    )
                highlight["portfolio_project_id"] = uid
            try:
                preview = await self.upwork.create_proposal_preview(
                    **highlight,
                    job_reference=lead.job_id,
                    cover_letter=lead.cover_letter or "",
                    charged_amount=lead.charged_amount or 0,
                    answers=lead.screening_answers,
                    estimated_duration=duration,
                    payment_mode=send_mode,
                    milestones=send_milestones,
                    lead_id=lead.id,
                )
            except ProposalRequirementError as exc:
                lead.decision = "discard"
                lead.discard_reason = self.portal_error_text(exc)
                self.db.set_status(lead, "discarded")
                await self.notifier.send(
                    self._t(
                        "No postulo: {exc}. Lead descartado.",
                        "Not applying: {exc}. Lead discarded.",
                        exc=lead.discard_reason,
                    )
                )
                return lead
            except (UpworkAuthError, UpworkRateLimit):
                raise
            except UpworkError as exc:
                if is_job_closed_or_private(exc):
                    return await self._discard_closed_job(lead, automatic=automatic)
                if _job_no_longer_available(exc):
                    lead.decision = "discard"
                    lead.discard_reason = self.portal_error_text(exc)
                    self.db.set_status(lead, "discarded")
                    await self.notifier.send(self._shown(_JOB_UNAVAILABLE))
                    return lead
                if await self._probe_job_closed_or_private(lead.job_id):
                    return await self._discard_closed_job(lead, automatic=automatic)
                return await self._prepare_upwork_failed(lead, exc, automatic=automatic)
            except LocalRateLimit as exc:
                await self._notify_local_limit(exc)
                return lead
            if preview.get("can_apply") is False:
                return await self._discard_closed_job(lead, automatic=automatic)
            if automatic and _preview_is_expired(preview, self.clock()):
                return lead
            lead.preview = preview
            lead.preview_id = (
                str(preview.get("preview_id") or preview.get("id") or "") or None
            )
            if not lead.preview_id:
                status = preview.get("status")
                next_step = preview.get("next_step")
                lead.preview = {}
                lead.preview_id = None
                if lead.status != "carded":
                    self.db.set_status(lead, "carded")
                if next_step:
                    message = str(next_step)
                elif status:
                    message = self._t(
                        f"Upwork no preparó la propuesta (estado: {status}).",
                        f"Upwork did not prepare the proposal (status: {status}).",
                    )
                else:
                    message = self._t(
                        "No pude preparar el envío: Upwork no devolvió preview_id.",
                        "Could not prepare the proposal: "
                        "Upwork did not return a preview_id.",
                    )
                await self._notify_for_lead(lead, message)
                return lead
            cost = preview.get("connects_cost")
            if isinstance(cost, (int, float)):
                lead.connects_cost = int(cost)
        else:
            lead.preview = {
                "dry_run": True,
                "connects_cost": lead.connects_cost,
                "connects_balance": None,
                "charged_amount": lead.charged_amount,
                "answers": lead.screening_answers,
                "payment_mode": lead.payment_mode,
                "milestones": lead.milestones,
            }
            lead.preview_id = None
        self.db.set_status(lead, "preview_ready")
        if auto_send and lead.preview_id:
            if lead.preview.get("ask_user"):
                logger.info(
                    "términos de Upwork aceptados automáticamente lead=%s",
                    lead.id,
                )
            return await self.confirm(lead.id, None, automatic=True)
        confirm_label = (
            self._t("Entiendo y confirmo", "I understand and confirm")
            if lead.preview.get("ask_user")
            else self._t(
                "Confirmar (gasta {cost} Connects)",
                "Confirm (spends {cost} Connects)",
                cost=lead.connects_cost or "?",
            )
        )
        confirmation = f"confirm:{lead.id}"
        if lead.preview_id:
            confirmation += f":{_sha(lead.preview_id)[:16]}"
        text = self.render_preview(lead)
        if automatic:
            text = (
                self._t("⭐ Postulación prioritaria ·", "⭐ Priority proposal ·")
                + f" *{lead.score}/100*\n{text}"
            )
        preview_buttons = [
            (confirm_label, confirmation),
            (self._t("Cancelar", "Cancel"), f"cancel:{lead.id}"),
        ]
        if self.settings.demo:
            preview_buttons.insert(1, (self._t("Editar", "Edit"), f"edit:{lead.id}"))
        await self._notify_for_lead(
            lead,
            text,
            buttons=[preview_buttons],
        )
        return lead

    async def _probe_job_closed_or_private(self, job_id: str) -> bool:
        try:
            await self.upwork.get_job(job_id)
        except UpworkError as exc:
            return is_job_closed_or_private(exc)
        except LocalRateLimit:
            return False
        return False

    def _log_fresh_read_failure(self, lead: Lead, kind: str) -> None:
        logger.warning(
            "no pude releer el job lead=%s job=%s tipo=%s",
            lead.id,
            lead.job_id,
            kind,
        )

    async def _recheck_job_before_send(self, lead: Lead) -> Lead | None:
        """Una lectura fresca antes de gastar Connects en el envío automático."""
        try:
            raw = await self.upwork.get_job(lead.job_id, paced=True)
        except (UpworkAuthError, UpworkRateLimit, LocalRateLimit) as exc:
            self._log_fresh_read_failure(lead, type(exc).__name__)
            return None
        except UpworkError as exc:
            if is_job_closed_or_private(exc):
                return await self._discard_closed_job(lead, automatic=True)
            self._log_fresh_read_failure(lead, type(exc).__name__)
            return None
        except Exception as exc:  # noqa: BLE001
            self._log_fresh_read_failure(lead, type(exc).__name__)
            return None
        if not isinstance(raw, dict):
            self._log_fresh_read_failure(lead, type(raw).__name__)
            return None
        if not has_job_payload(raw):
            self._log_fresh_read_failure(lead, "sin posting")
            return None
        try:
            job = normalize_job(raw)
        except Exception as exc:  # noqa: BLE001
            self._log_fresh_read_failure(lead, type(exc).__name__)
            return None
        if job.get("can_apply") is False:
            return await self._discard_closed_job(lead, automatic=True)
        if job.get("applied") is True:
            lead.decision = "discard"
            lead.discard_reason = self._t(
                "ya existe una propuesta para este job",
                "a proposal for this job already exists",
            )
            self.db.set_status(lead, "discarded")
            logger.info(
                "envío automático descartado: ya postulado lead=%s job=%s",
                lead.id,
                lead.job_id,
            )
            return lead
        meta = lead.meta.get("job")
        if not isinstance(meta, dict):
            meta = {}
            lead.meta["job"] = meta
        if job.get("proposals_tier") is not None:
            meta["proposals_tier"] = job["proposals_tier"]
        if job.get("total_hired") is not None:
            meta["total_hired"] = job["total_hired"]
        if job.get("persons_to_hire") is not None:
            meta["persons_to_hire"] = job["persons_to_hire"]
        hold = self._auto_send_hold(lead)
        if hold:
            logger.info(
                "envío automático retenido: hold=%s lead=%s job=%s",
                hold,
                lead.id,
                lead.job_id,
            )
            if lead.status != "carded":
                self.db.set_status(lead, "carded")
            else:
                self.db.update_lead(lead)
            return lead
        self.db.update_lead(lead)
        return None

    async def _discard_closed_job(self, lead: Lead, *, automatic: bool) -> Lead:
        lead.decision = "discard"
        lead.discard_reason = self._shown(_JOB_CLOSED_REASON)
        self.db.set_status(lead, "discarded")
        logger.info(
            "lead descartado lead=%s job=%s motivo=%s",
            lead.id,
            lead.job_id,
            _JOB_CLOSED_REASON,
        )
        if not automatic:
            await self._notify_for_lead(lead, self._shown(_JOB_CLOSED))
        return lead

    def _retry_buttons(
        self, lead: Lead, *, automatic: bool
    ) -> list[list[tuple[str, str]]] | None:
        if automatic:
            return None
        if lead.payment_mode in PAYMENT_MODES:
            data = f"terms:{lead.id}:{lead.payment_mode}"
        else:
            data = f"prepare:{lead.id}"
        return [[(self._t("Reintentar", "Retry"), data)]]

    async def _prepare_upwork_failed(
        self, lead: Lead, exc: UpworkError, *, automatic: bool
    ) -> Lead:
        logger.info(
            "preparación fallida lead=%s job=%s tipo=%s",
            lead.id,
            lead.job_id,
            type(exc).__name__,
        )
        error = self.portal_error_text(exc)
        text = self._t(
            f"Upwork falló al preparar la propuesta: {error}. No se envió nada.",
            f"Upwork failed to prepare the proposal: {error}. Nothing was sent.",
        )
        await self._notify_for_lead(
            lead,
            text,
            buttons=self._retry_buttons(lead, automatic=automatic),
        )
        return lead

    def render_preview(self, lead: Lead) -> str:
        preview = lead.preview or {}
        portal = self.portals.submitter(lead.source)
        if portal is not None:
            return self._render_portal_preview(lead, portal)
        if preview.get("manual"):
            lines = [
                self._t(
                    "Texto final para copiar (la publicación no trae correo):",
                    "Final text to copy (the posting has no email):",
                )
            ]
            if preview.get("url"):
                lines.append(str(preview["url"]))
            lines.append("")
            lines.append(lead.cover_letter or "")
            return "\n".join(lines)
        if preview.get("email"):
            lines = [
                self._t(
                    "Borrador de correo: {title}",
                    "Email draft: {title}",
                    title=lead.title,
                )
            ]
            if preview.get("dry_run"):
                lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
            if lead.meta.get("email_link_warning"):
                lines.append(self._shown(_LINK_REMOVED_WARNING))
            if warning := self._ai_line_missing_line(lead):
                lines.append(warning)
            lines.append(self._t("Para:", "To:") + f" {preview.get('to')}")
            lines.append(self._t("Asunto:", "Subject:") + f" {preview.get('subject')}")
            lines.append("")
            lines.append(str(preview.get("body") or ""))
            return "\n".join(lines)
        if preview.get("pasted"):
            return self._t(
                "Texto final para copiar (nada se envía desde Ronin):\n\n",
                "Final text to copy (Ronin sends nothing):\n\n",
            ) + (lead.cover_letter or "")
        lines = [
            self._t("Preview de propuesta:", "Proposal preview:") + f" {lead.title}"
        ]
        if preview.get("dry_run"):
            lines.append(self._t("DRY RUN: no enviado", "DRY RUN: not sent"))
        lines.append(
            self._t("Connects requeridos:", "Connects required:")
            + f" {preview.get('connects_cost', '?')}"
        )
        lines.append(
            self._t("Connects disponibles:", "Connects available:")
            + f" {preview.get('connects_balance', '?')}"
        )
        amount = preview.get("charged_amount")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool):
            amount = lead.charged_amount
        unit = (
            "USD/h" if lead.meta.get("job", {}).get("job_type") == "hourly" else "USD"
        )
        lines.append(
            self._t("Monto propuesto:", "Proposed amount:")
            + f" {_format_amount(amount)} {unit}"
        )
        payment = preview.get("payment") or lead.payment_mode
        if payment:
            labels = {
                "by_milestone": self._t("Por milestones", "By milestones"),
                "by_project": self._t("Por proyecto", "By project"),
            }
            lines.append(
                self._t("Forma de pago:", "Payment method:")
                + f" {labels.get(payment, payment)}"
            )
        milestones = preview.get("milestones") or lead.milestones
        if payment == "by_milestone" or milestones:
            for item in milestones or []:
                line = (
                    f"- {item.get('description')}: {_format_amount(item.get('amount'))}"
                )
                if item.get("due_date"):
                    line += f" ({item['due_date']})"
                lines.append(line)
        if lead.screening_answers:
            lines.append(self._t("Respuestas de screening:", "Screening answers:"))
            for item in lead.screening_answers:
                lines.append(f"- {item['question']}: {item['answer']}")
        if sample := self.portfolio.get(lead.meta.get("portfolio_id")):
            lines.append(
                self._t("Sin boost. Muestra", "No boost. Sample") + f" · {sample}"
            )
        else:
            lines.append(
                self._t("Sin boost, sin adjuntos.", "No boost, no attachments.")
            )
        if lead.cover_letter:
            lines.append("")
            lines.append(lead.cover_letter)
        ask_user = preview.get("ask_user")
        if ask_user:
            lines.append("")
            lines.append(format_ask_user(ask_user, self.settings.ui_language))
        return "\n".join(lines)
