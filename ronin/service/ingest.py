"""Ingreso y puntuación de jobs."""

from __future__ import annotations

import json
from datetime import datetime

from ..contacts import find_application_email
from ..errors import english
from ..i18n import command
from ..jobs import proposal_lower_bound, stated_counts
from ..llm import LlmError, LlmUnavailable, ProfileError
from ..models import Lead
from ..portals.base import (
    Capability,
    Portal,
    PortalAuthNeeded,
    PortalError,
    PortalJobClosed,
)
from ..rubric import (
    REPUTATION_LANE,
    fixed_rate_reason,
    hard_filter_hits,
    normalize_job,
    parse_score,
    posting_permitted_links,
    reputation_eligibility,
)
from ..terms import rescale_milestones
from .common import (
    _JOB_CLOSED,
    SCORE_NOTICE_GAP,
    LimitRefused,
    SearchStats,
    ServiceError,
    _sha,
    json_safe,
    logger,
    name_portal,
    portal_call,
    portal_guard,
)

OUTAGE_FAILURES = 3
"""Fallos seguidos del modelo, sin un aviso puntuado entre medio, que son un corte."""
JOB_TRIES = 3
"""Intentos de un aviso que falla mientras el modelo puntúa otros."""
WAITING_TITLES = 10
"""Avisos en espera que se nombran en un mensaje."""


def _competition_band(tier: object) -> str:
    low = proposal_lower_bound(tier)
    if low is None:
        return "?"
    if low < 10:
        return "<10"
    return "10–19" if low < 20 else "20+"


class IngestMixin:
    # ------------------------------------------------------------------
    # Ingreso y puntuación
    # ------------------------------------------------------------------
    async def ingest_job(
        self,
        raw: dict,
        *,
        source: str,
        apply_filters: bool = True,
        payment_verified: bool = False,
        stats: SearchStats | None = None,
        max_age_hours: float | None = None,
        invitation_uid: str | None = None,
        invited: bool = False,
        search_name: str | None = None,
        asked: bool = False,
    ) -> Lead:
        job = normalize_job(raw)
        if not job["job_id"]:
            raise ServiceError(self._t("el job no tiene id", "the job has no id"))
        traits = self.portals.traits(source)
        known = self._leads_of_job(source, job["job_id"])
        existing = known[0] if known else None
        if existing is not None and existing.status not in {"new", "error"}:
            return existing
        # Una invitación lo sigue siendo aunque el aviso llegue de nuevo por otra vía.
        inherited = not invited and any(lead.meta.get("invited") for lead in known)
        invited = invited or inherited
        is_new_lead = existing is None
        if is_new_lead:
            lead = Lead(
                id=None,
                source=source,
                job_id=job["job_id"],
                title=job["title"],
                url=None if source == "pasted" else job.get("url"),
                connects_cost=job.get("connects_cost"),
            )
            self.db.add_lead(lead)
        else:
            lead = existing
            lead.title = job["title"]
            lead.url = None if source == "pasted" else job.get("url")
            lead.connects_cost = job.get("connects_cost")
            if lead.status == "error":
                lead.last_error = None
        now = self.clock()
        description = job.get("description") or ""
        self.db.store_raw(lead.id, self.crypto.encrypt(description), now)
        found_email = find_application_email(description)
        if found_email:
            lead.contact_email = found_email.lower()
        retry = lead.meta.get("score_retry") if lead.status == "new" else None
        invitation_uid = invitation_uid or lead.meta.get("invitation_uid")
        waiting = inherited or lead.meta.get("invitation_waiting")
        lead.meta = {"job": self._meta_job(job), "payment_verified": payment_verified}
        if self._portal_checks(source):
            lead.meta["job"]["stated_counts"] = stated_counts(raw)
        if retry:
            lead.meta["score_retry"] = retry
        if invited:
            lead.meta["invited"] = True
        if waiting:
            # Si ahora falla, la próxima vuelta de invitaciones saca la tarjeta.
            lead.meta["invitation_waiting"] = True
        if invitation_uid:
            lead.meta["invitation_uid"] = invitation_uid
        if search_name:
            lead.meta["search_name"] = str(search_name)
        self.db.update_lead(lead)

        if apply_filters:
            hits = hard_filter_hits(
                job,
                self.rubric,
                now=now,
                max_age_hours=max_age_hours,
                site=traits.label if traits.client_signals else "",
            )
            if invited:
                hits = [hit for hit in hits if hit[0] == "no se puede postular"]
            if hits:
                reasons = [reason for _, reason in hits]
                lead.decision = "discard"
                lead.discard_reason = "; ".join(reasons)
                if stats is not None:
                    stats.note_filter(hits)
                logger.info(
                    "descartado por filtros lead=%s job=%s motivo=%s",
                    lead.id,
                    lead.job_id,
                    lead.discard_reason,
                )
                self.db.set_status(lead, "discarded")
                return lead

        if stats is not None and is_new_lead:
            stats.new_found += 1
        if stats is not None and stats.llm_down:
            # Solo llega aquí una invitación: las búsquedas ya se detuvieron.
            stats.pending += 1
            await self._notify_invitation_waiting(lead)
            return lead
        try:
            scored = await self._score(job, lead)
        except LlmError as exc:
            message = f"LLM score: {self._shown(exc)}"
            outage, spent = self._note_not_scored(lead, exc)
            if stats is not None:
                stats.llm_down = outage
            if self._model_unavailable(exc) and not spent:
                lead.last_error = message
                self.db.update_lead(lead)
                if stats is not None:
                    stats.pending += 1
                if asked:
                    await self._notify_not_scored(lead, exc)
                    return lead
                if invited:
                    await self._notify_invitation_waiting(lead)
                if outage:
                    await self.notify_score_unavailable_once(exc)
                return lead
            self._mark_error(lead, message)
            if stats is not None:
                stats.errors += 1
            await self.notifier.send(
                self._t(
                    f"Error al puntuar «{lead.title}»: {exc}. Queda en error.",
                    f"Error scoring “{lead.title}”: {english(exc)}. It stays in error.",
                )
            )
            return lead
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "error inesperado al puntuar lead=%s job=%s",
                lead.id,
                lead.job_id,
            )
            failed = self._t(
                f"Error inesperado al puntuar «{lead.title}»: {type(exc).__name__}",
                f"Unexpected error while scoring “{lead.title}”: {type(exc).__name__}",
            )
            self._mark_error(lead, failed)
            if stats is not None:
                stats.errors += 1
            await self.notifier.send(
                failed + self._t(". Queda en error.", ". It stays in error.")
            )
            return lead

        if invited:
            scored = {**scored, "discard_reason": None, "decision": "card"}

        if scored["discard_reason"]:
            lead.score = scored["score"]
            lead.decision = "discard"
            lead.discard_reason = scored["discard_reason"]
            if stats is not None:
                stats.score_discarded += 1
            logger.info(
                "puntaje lead=%s job=%s score=%s decision=discard motivo=puntaje",
                lead.id,
                lead.job_id,
                lead.score,
            )
            lead.meta.update(
                {
                    "breakdown": scored["breakdown"],
                    "bonus": scored["bonus"],
                    "risks": scored["risks"],
                    "autonomy_notes": scored["autonomy_notes"],
                }
            )
            self.db.set_status(lead, "discarded")
            return lead

        fixed_reason = (
            None
            if invited
            else fixed_rate_reason(job, scored["estimated_hours"], self.rubric)
        )
        if fixed_reason:
            lead.score = scored["score"]
            lead.decision = "discard"
            lead.discard_reason = fixed_reason
            lead.meta.update(
                {
                    "breakdown": scored["breakdown"],
                    "bonus": scored["bonus"],
                    "risks": scored["risks"],
                    "autonomy_notes": scored["autonomy_notes"],
                    "estimated_hours": scored["estimated_hours"],
                }
            )
            if stats is not None:
                stats.score_discarded += 1
            logger.info(
                "puntaje lead=%s job=%s score=%s decision=discard motivo=tarifa fija",
                lead.id,
                lead.job_id,
                lead.score,
            )
            self.db.set_status(lead, "discarded")
            return lead

        lead.score = scored["score"]
        if not invited and self._lane_config().get("enabled"):
            await self._notify_reputation_closed()
            eligible, _unmet = reputation_eligibility(
                job,
                scored,
                client_signals=traits.client_signals,
                payment_verified=bool(lead.meta.get("payment_verified")),
                reputation=self._lane_config(),
            )
            if eligible:
                lane_open, lane_reason, _state = self._lane_state(job)
                if lane_open and self._lane_cards_today() >= int(
                    self._lane_config().get("cards_per_day", 3)
                ):
                    lane_open = False
                    lane_reason = "cards_per_day"
                if lane_open:
                    scored["decision"] = REPUTATION_LANE
                else:
                    logger.info(
                        "carril reputación cerrado lead=%s motivo=%s",
                        lead.id,
                        lane_reason,
                    )
        lane = scored["decision"] == REPUTATION_LANE
        lead.decision = scored["decision"]
        logger.info(
            "puntaje lead=%s job=%s score=%s decision=%s",
            lead.id,
            lead.job_id,
            lead.score,
            lead.decision,
        )
        lead.meta.update(
            {
                "breakdown": scored["breakdown"],
                "bonus": scored["bonus"],
                "risks": scored["risks"],
                "autonomy_notes": scored["autonomy_notes"],
                "estimated_hours": scored["estimated_hours"],
            }
        )
        if traits.client_signals:
            lead.meta["competition_band"] = _competition_band(job.get("proposals_tier"))
            lead.meta["job_kind"] = job.get("job_type")
            hours = scored.get("estimated_hours")
            if type(hours) in (float, int) and hours > 0:
                lead.meta["hours_band"] = "≤5" if hours <= 5 else ">5"
        if lane:
            lead.meta["lane"] = REPUTATION_LANE
        self.db.update_lead(lead)
        if lead.status in {"new", "error"}:
            self.db.set_status(lead, "scored")

        if scored["decision"] in {"card", REPUTATION_LANE}:
            draft = await self._draft_with_retry(job, scored, lead, lane=lane)
            if draft is None:
                if stats is not None:
                    stats.errors += 1
                return lead
            lead.cover_letter = draft["cover_letter"]
            removed = draft.get("removed") or []
            if removed:
                lead.meta["contact_removed"] = removed
            else:
                lead.meta.pop("contact_removed", None)
            amount, reason, _small = self._decide_amount(
                job,
                scored,
                llm_amount=draft["charged_amount"],
                source=lead.source,
                lane=lane,
            )
            lead.charged_amount = amount
            lead.screening_answers = draft["answers"]
            if draft.get("subject"):
                lead.meta["email_subject"] = draft["subject"]
            if draft.get("link_warning"):
                lead.meta["email_link_warning"] = True
            else:
                lead.meta.pop("email_link_warning", None)
            lead.meta["amount_reason"] = reason
            lead.meta["estimated_duration"] = draft.get("estimated_duration")
            self._add_portal_meta(lead, job, scored)
            if (
                traits.proposal_extras
                and job.get("job_type") == "fixed"
                and amount is not None
            ):
                proposed = draft.get("milestones") or []
                lead.milestones = rescale_milestones(
                    proposed,
                    lead.charged_amount,
                    spanish=self._letter_in_spanish(lead),
                )
            lead.meta.pop("invitation_waiting", None)
            self.db.set_status(lead, "carded")
            if stats is not None:
                stats.carded += 1
                if lane:
                    stats.lane_cards += 1
            rep_auto_send = self._lane_config().get("auto_send") is True
            if (
                self.settings.is_live
                and not invited
                and not self._saved_searches_off(lead.source)
                and self._auto_send_hold(lead) is None
                and self._auto_send_floor_failure(lead) is None
            ):
                if lane:
                    auto_ready = self._source_auto_send_allowed(lead) and rep_auto_send
                else:
                    auto_ready = self._is_priority(lead) and (
                        self._source_auto_send_allowed(lead)
                        or (self.settings.prepare_priority and traits.auto_prepare)
                    )
                if auto_ready:
                    auto_mode = None
                    if traits.proposal_extras and job.get("job_type") == "fixed":
                        auto_mode = "by_milestone" if lead.milestones else "by_project"
                    try:
                        prepared = await self.prepare(
                            lead.id,
                            None,
                            payment_mode=auto_mode,
                            automatic=True,
                            auto_send=self.settings.auto_send,
                        )
                    except PortalAuthNeeded as exc:
                        await self.notify_portal_problem(exc)
                    except LimitRefused as exc:
                        logger.info(
                            "envío automático omitido lead=%s motivo=%s",
                            lead.id,
                            exc,
                        )
                        fresh = self.db.get_lead(lead.id) or lead
                        if self.settings.auto_send:
                            await self.notifier.send(
                                self._not_auto_sent_text(fresh, exc)
                            )
                        if fresh.status != "carded":
                            return fresh
                        lead = fresh
                    except (PortalError, ServiceError) as exc:
                        logger.info(
                            "preparación automática omitida lead=%s tipo=%s",
                            lead.id,
                            type(exc).__name__,
                        )
                        fresh = self.db.get_lead(lead.id) or lead
                        if (
                            isinstance(exc, ServiceError)
                            and self.portals.submitter(lead.source) is not None
                            and self.settings.auto_send
                        ):
                            await self.notifier.send(
                                self._not_auto_sent_text(fresh, exc)
                            )
                        if fresh.status != "carded":
                            return fresh
                        lead = fresh
                    else:
                        if prepared.status != "carded":
                            return prepared
                        lead = prepared
            try:
                await self._send_invite_or_card(lead, invited=invited)
            except Exception as exc:  # noqa: BLE001
                logger.exception("no se pudo entregar la tarjeta lead=%s", lead.id)
                try:
                    await self.notifier.send(
                        self._t(
                            f"No pude entregar la tarjeta del lead {lead.id}: "
                            f"{type(exc).__name__}. "
                            "La reintento en la próxima búsqueda.",
                            f"Could not deliver the card for lead {lead.id}: "
                            f"{type(exc).__name__}. "
                            "I will retry on the next search.",
                        )
                    )
                except Exception:  # noqa: BLE001
                    pass

        elif scored["decision"] == "digest":
            self.db.set_status(lead, "digest")
            if stats is not None:
                stats.digest += 1
        elif stats is not None:
            stats.stored += 1
        return lead

    def _not_auto_sent_text(self, lead: Lead, exc: Exception) -> str:
        return self._t(
            f"No envié «{lead.title}» sola: {exc}",
            f"I did not send “{lead.title}” automatically: {english(exc)}",
        )

    def _meta_job(self, job: dict) -> dict:
        published = job.get("published_at")
        return {
            "job_id": job["job_id"],
            "title": job.get("title"),
            "url": job.get("url"),
            "posting_links": posting_permitted_links(job),
            "job_type": job.get("job_type"),
            "fixed_amount": job.get("fixed_amount"),
            "hourly_min": job.get("hourly_min"),
            "hourly_max": job.get("hourly_max"),
            "proposals_tier": job.get("proposals_tier"),
            "total_hired": job.get("total_hired"),
            "persons_to_hire": job.get("persons_to_hire"),
            "connects": job.get("connects_cost"),
            "client_record": job.get("client_record"),
            "client_country": job.get("client_country"),
            "screening_questions": job.get("screening_questions"),
            "skills": job.get("skills"),
            "published_at": published.isoformat() if published else None,
            "currency": job.get("currency"),
            "budget_min": job.get("budget_min"),
            "budget_max": job.get("budget_max"),
            "bid_count": job.get("bid_count"),
            "bid_period": job.get("bid_period"),
        }

    async def _score(self, job: dict, lead: Lead) -> dict:
        payload = json_safe({**job, "source": lead.source})
        data, _fallback = await self._audited_llm(
            "score", "score", self.llm.score, self.rubric.raw, payload, lead=lead
        )
        scored = parse_score(
            data,
            self.rubric,
            job,
            client_signals=self._client_signals(lead),
            signals_site=self._signals_site(),
            now=self.clock(),
            language=self.settings.ui_language,
        )
        state = self._score_state()
        state["calls"] += 1
        self._save_score_state(state, failures=0, scored=state["calls"])
        self.db.set_kv("score_unavailable_notified", "0")
        lead.meta.pop("score_retry", None)
        return scored

    def _score_state(self) -> dict[str, int]:
        """`failures` seguidos, `calls` hechas y la última en que se puntuó algo."""
        saved = json.loads(self.db.get_kv("score_state") or "{}")
        return {"failures": 0, "calls": 0, "scored": 0, **saved}

    def _save_score_state(self, state: dict[str, int], **changes: int) -> None:
        self.db.set_kv("score_state", json.dumps({**state, **changes}))

    def _score_outage(self) -> bool:
        return self._score_state()["failures"] >= OUTAGE_FAILURES

    def _model_unavailable(self, exc: Exception) -> bool:
        """Con respaldos `exc` es solo el fallo del último proveedor: cuenta igual."""
        return isinstance(exc, LlmUnavailable) or (
            isinstance(exc, LlmError) and bool(self.settings.llm_fallback)
        )

    def _note_not_scored(self, lead: Lead, exc: Exception) -> tuple[bool, bool]:
        """Si el modelo está caído y si el aviso ya gastó sus intentos.

        Un intento solo cuenta cuando se puntuó otro aviso desde el fallo anterior de
        este: ahí el problema es el aviso y no el modelo. Quien llama guarda el lead.
        """
        if not self._model_unavailable(exc):
            return False, False
        state = self._score_state()
        state["calls"] += 1
        state["failures"] += 1
        if getattr(exc, "every_call", False) and (
            isinstance(exc, ProfileError) or not self.settings.llm_fallback
        ):
            state["failures"] = max(state["failures"], OUTAGE_FAILURES)
        self._save_score_state(state)
        outage = state["failures"] >= OUTAGE_FAILURES
        retry = lead.meta.setdefault("score_retry", {})
        if not outage and state["scored"] > retry.get("failed_at", state["calls"]):
            retry["tries"] = retry.get("tries", 0) + 1
        retry["failed_at"] = state["calls"]
        retry["at"] = self.clock().isoformat()
        return outage, retry.get("tries", 0) >= JOB_TRIES

    async def _notify_invitation_waiting(self, lead: Lead) -> None:
        """Una vez por invitación, aunque el corte del modelo ya esté avisado."""
        retry = lead.meta.setdefault("score_retry", {})
        if retry.get("told"):
            return
        text = self._t(
            f"Te invitaron a «{lead.title}» y todavía no puedo puntuar el aviso; "
            "lo reintento solo.",
            f"You were invited to “{lead.title}” and I cannot score the job yet; "
            "I will retry on my own.",
        )
        await self.notifier.send(f"{text}\n{lead.url}" if lead.url else text)
        retry["told"] = True
        self.db.update_lead(lead)

    async def notify_waiting_jobs(self) -> None:
        """Nombra, una vez cada uno, los avisos que llevan horas sin puntaje.

        Solo los reintenta una búsqueda que los traiga de nuevo, y puede no pasar.
        """
        if self._told_recently("score_waiting_told_at"):
            return
        now = self.clock()
        waiting = []
        for lead in self.db.list_leads(status="new"):
            retry = lead.meta.get("score_retry") or {}
            tried_at = None if retry.get("told") else retry.get("at")
            if tried_at and now - datetime.fromisoformat(tried_at) > SCORE_NOTICE_GAP:
                waiting.append(lead)
        if not waiting:
            return
        lines = [
            self._t(
                "No pude puntuar estos avisos. Los reintento solo si una búsqueda los "
                "trae de nuevo; si te interesan, revísalos:",
                "I could not score these jobs. I only retry them if a search brings "
                "them back; if they interest you, check them:",
            )
        ]
        for lead in waiting[:WAITING_TITLES]:
            title = lead.shown_title
            lines.append(self._t(f"«{title}»", f"“{title}”"))
            if lead.url:
                lines.append(lead.url)
        if (more := len(waiting) - WAITING_TITLES) > 0:
            lines.append(
                self._t(
                    f"Y {more} más ({len(waiting)} en total).",
                    f"And {more} more ({len(waiting)} in total).",
                )
            )
        # La hora va antes del envío para que otra tarea no mande el mismo mensaje.
        previous = self.db.get_kv("score_waiting_told_at") or ""
        self.db.set_kv("score_waiting_told_at", now.isoformat())
        try:
            await self.notifier.send("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            self.db.set_kv("score_waiting_told_at", previous)
            logger.warning("avisos en espera sin avisar tipo=%s", type(exc).__name__)
            return
        for lead in waiting:
            # Durante el envío pudo puntuarse: se marca lo que hay ahora.
            current = self.db.get_lead(lead.id)
            if current is not None and "score_retry" in current.meta:
                current.meta["score_retry"]["told"] = True
                self.db.update_lead(current)

    async def _notify_not_scored(self, lead: Lead, exc: LlmError) -> None:
        """Responde a un aviso que mandó el dueño: ninguna búsqueda lo retoma."""
        await self.notifier.send(
            self._t(
                f"No pude puntuar «{lead.title}»: {exc}. Mándamelo de nuevo más tarde.",
                f"I could not score “{lead.title}”: {english(exc)}. "
                "Send it to me again later.",
            )
        )
        lead.meta["score_retry"]["told"] = True
        self.db.update_lead(lead)

    def _mark_error(self, lead: Lead, message: str) -> None:
        lead.last_error = message
        if lead.status != "error":
            self.db.set_status(lead, "error")
        else:
            self.db.update_lead(lead)

    async def ingest_link(self, url: str) -> Lead:
        name = self.portals.for_url(url)
        portal = self._portal(name) if name else None
        with portal_guard():
            job_id = portal.job_id_from_url(url) if portal else None
        if not job_id:
            raise ServiceError(
                self._t(
                    "ese enlace no es de un portal que pueda leer",
                    "that link is not from a portal I can read",
                )
            )
        try:
            raw = await portal_call(lambda: portal.get_job(job_id))
        except PortalJobClosed as exc:
            raise ServiceError(self._shown(_JOB_CLOSED)) from exc
        except PortalAuthNeeded as exc:
            name_portal(exc, name)
            if self._has_session(portal):
                raise
            label = portal.info.label
            login = command(f"login {name}")
            raise ServiceError(
                self._t(
                    f"no hay una sesión de {label}. Pega el texto del aviso, o inicia "
                    f"sesión con `{login}` y manda el enlace de nuevo",
                    f"there is no {label} session. Paste the job text, or sign in "
                    f"with `{login}` and send the link again",
                )
            ) from exc
        except PortalError as exc:
            name_portal(exc, name)
            raise
        return await self.ingest_job(raw, source=name, asked=True)

    @staticmethod
    def _has_session(portal: Portal) -> bool:
        """False solo si el portal inicia sesión y no hay ninguna guardada."""
        if Capability.LOGIN not in portal.info.capabilities:
            return True
        with portal_guard():
            return portal.session_status(portal.ctx.session_path)[0]

    async def ingest_pasted(self, text: str) -> Lead:
        text = text.strip()
        if not text:
            raise ServiceError(self._t("texto vacío", "empty text"))
        job_id = _sha(text)[:16]
        title = text.splitlines()[0][:120]
        raw = {
            "id": job_id,
            "title": title,
            "description": text,
            "job_type": "fixed",
            "languages": [],
        }
        return await self.ingest_job(
            raw, source="pasted", apply_filters=False, asked=True
        )
