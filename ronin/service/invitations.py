"""Avisos a los que el cliente invitó al dueño."""

from __future__ import annotations

from collections.abc import Collection
from functools import partial
from typing import Any

from ..models import Lead
from ..portals.base import (
    Capability,
    Portal,
    PortalError,
    PortalRateLimited,
)
from ..rubric import normalize_job
from .common import (
    _JOB_CLOSED_REASON,
    SearchStats,
    _next_page,
    limit_is_local,
    logger,
    portal_call,
    portal_guard,
)
from .searches import _counts_toward_cap

INVITATION_UPGRADE_STATUSES = frozenset(
    {"new", "scored", "carded", "digest", "error", "preview_ready"}
)
INVITATION_ACTIVE_STATUSES = frozenset({"sending", "sent", "send_unknown", "failed"})


class InvitationsMixin:
    async def _refuse_invited(self, lead: Lead) -> Lead:
        label = self.portals.label(lead.source)
        message = self._t(
            f"Responde la invitación en {label}",
            f"Answer the invitation on {label}",
        )
        if lead.url:
            message = f"{message}: {lead.url}"
        await self.notifier.send(message)
        return lead

    async def sync_invitations(
        self, *, paced: bool = False, only: Collection[str] | None = None
    ) -> list[Lead]:
        leads: list[Lead] = []
        problems: dict[str, Exception] = {}
        for name in self._portals_in_use(Capability.INVITATIONS):
            if only is not None and name not in only:
                continue
            try:
                await self._sync_portal_invitations(
                    self._portal(name, paced=paced), leads
                )
            except Exception as exc:  # noqa: BLE001
                problems[name] = exc
            else:
                self._portals_recovered("invitations", [name])
        await self._raise_portal_problems(problems, scheduled="invitations")
        return leads

    async def _sync_portal_invitations(self, portal: Portal, leads: list[Lead]) -> None:
        """Primero las nuevas; después, las que esperan un puntaje.

        Sin modelo, las nuevas igual se leen y se avisan, y los reintentos esperan.
        """
        room = self.settings.invitations_max_new_per_tick
        source = portal.info.name
        stats = SearchStats()
        retries: list[dict[str, Any]] = []
        with portal_guard():
            pages = portal.invitations()
        while (page := await _next_page(pages)) is not None:
            for item in page:
                known = self.known_lead(source, str(item.get("id") or ""))
                if known and known.status == "new" and known.meta.get("invited"):
                    retries.append(item)
                    continue
                lead = await self._ingest_invitation(portal, item, stats)
                if lead is not None:
                    leads.append(lead)
                    room -= 1
                if room <= 0:
                    return
        for item in sorted(retries, key=partial(self._failed_at, source)):
            if stats.llm_down or room <= 0:
                return
            lead = await self._ingest_invitation(portal, item, stats)
            if lead is not None:
                leads.append(lead)
                room -= _counts_toward_cap(lead)

    async def _ingest_invitation(
        self, portal: Portal, item: dict[str, Any], stats: SearchStats
    ) -> Lead | None:
        source = portal.info.name
        has_detail = Capability.FETCH_JOB in portal.info.capabilities
        posting = dict(item)
        uid = posting.pop("invitation_id", None)
        job_id = str(posting.get("id") or "")
        if not job_id:
            return None
        if self._invitation_done(source, job_id):
            return None
        try:
            detail = (
                await portal_call(partial(portal.get_job, job_id)) if has_detail else {}
            )
        except PortalError as exc:
            if isinstance(exc, PortalRateLimited) and limit_is_local(exc):
                # Sin cupo propio, las demás invitaciones esperan a la próxima vuelta.
                raise
            logger.warning(
                "invitación job=%s no se pudo leer tipo=%s",
                job_id,
                type(exc).__name__,
            )
            return None
        if self._invitation_done(source, job_id):
            return None
        existing = self.known_lead(source, job_id)
        merged = {**posting, **detail}
        merged.setdefault("id", job_id)
        if merged.get("can_apply") is False:
            logger.info("invitación job=%s omitida: no se puede postular", job_id)
            return None
        try:
            if existing is None or (
                existing.meta.get("invited") and existing.status == "new"
            ):
                return await self.ingest_job(
                    merged,
                    source=source,
                    apply_filters=True,
                    invitation_uid=uid,
                    invited=True,
                    stats=stats,
                )
            return await self._upgrade_invitation(existing, merged, uid, stats)
        finally:
            self._invitation_done(source, job_id)

    def _invitation_done(self, source: str, job_id: str) -> bool:
        """True si un lead del aviso ya atendió la invitación.

        Solo entonces marca los demás, para que tampoco se postule por ellos. Antes no:
        una marca puesta de más haría pasar por atendida una invitación sin avisar.
        """
        leads = self._leads_of_job(source, job_id)
        if not any(self._invitation_handled(lead) for lead in leads):
            return False
        for lead in leads:
            if not lead.meta.get("invited"):
                lead.meta["invited"] = True
                self.db.update_lead(lead)
        return True

    @staticmethod
    def _invitation_handled(lead: Lead) -> bool:
        """Una invitación que sigue en `new` se quedó sin puntuar: se reintenta.

        También si el aviso volvió por otra vía, como un enlace, y quedó en `error`.
        """
        waiting = lead.status == "error" and lead.meta.get("invitation_waiting")
        return bool(lead.meta.get("invited")) and lead.status != "new" and not waiting

    def _invitation_upgradeable(self, lead: Lead) -> bool:
        if self._invitation_handled(lead) or (
            lead.meta.get("invited") and lead.status == "new"
        ):
            return False
        if lead.status == "discarded":
            return bool(lead.discard_reason) and (
                lead.discard_reason
                not in {str(_JOB_CLOSED_REASON), _JOB_CLOSED_REASON.en}
            )
        return lead.status in INVITATION_UPGRADE_STATUSES

    async def _upgrade_invitation(
        self, lead: Lead, raw: dict, uid: str | None, stats: SearchStats
    ) -> Lead | None:
        status = lead.status
        if status in INVITATION_ACTIVE_STATUSES:
            current = self.db.get_lead(lead.id)
            if current is None:
                return None
            current.meta["invited"] = True
            if uid:
                current.meta["invitation_uid"] = uid
            self.db.update_lead(current)
            return None
        if not self._invitation_upgradeable(lead):
            return None
        job = normalize_job(raw)
        if not job["job_id"]:
            return None
        meta = {"job": self._meta_job(job), "invited": True}
        if uid:
            meta["invitation_uid"] = uid
        score = lead.score
        score_meta: dict | None = None
        if status == "preview_ready":
            preview_id = None
            preview: dict = {}
        elif lead.score is None and not stats.llm_down:
            try:
                scored = await self._score(job, lead)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "invitación job=%s no se pudo puntuar tipo=%s",
                    lead.job_id,
                    type(exc).__name__,
                )
                # Sale igual con su tarjeta, sin puntaje: no hay nada que reintentar.
                stats.llm_down, _spent = self._note_not_scored(lead, exc)
                if stats.llm_down:
                    await self.notify_score_unavailable_once(exc)
            else:
                score = scored["score"]
                score_meta = {
                    "breakdown": scored["breakdown"],
                    "bonus": scored["bonus"],
                    "risks": scored["risks"],
                    "autonomy_notes": scored["autonomy_notes"],
                    "estimated_hours": scored["estimated_hours"],
                }
        current = self.db.get_lead(lead.id)
        if (
            current is None
            or current.status != status
            or not self._invitation_upgradeable(current)
        ):
            logger.info(
                "invitación lead=%s job=%s sin cambios: estado %s",
                lead.id,
                lead.job_id,
                current.status if current is not None else "ausente",
            )
            return None
        current.title = job["title"]
        current.url = job.get("url")
        current.connects_cost = job.get("connects_cost")
        current.meta.update(meta)
        current.meta.pop("score_retry", None)
        current.meta.pop("invitation_waiting", None)
        current.last_error = None
        current.decision = "card"
        current.discard_reason = None
        current.score = score
        if score_meta is not None:
            current.meta.update(score_meta)
        if status == "preview_ready":
            current.preview_id = preview_id
            current.preview = preview
        current.status = "carded"
        current.meta["invite_card_sent"] = True
        current.meta["invite_card_pending"] = True
        self.db.update_lead(current)
        try:
            await self._send_card(current)
        except Exception as exc:  # noqa: BLE001
            logger.exception("no se pudo entregar la invitación lead=%s", lead.id)
            try:
                await self.notifier.send(
                    self._t(
                        f"No pude entregar la invitación del lead {lead.id}: "
                        f"{type(exc).__name__}. "
                        "La reintento en la próxima búsqueda.",
                        f"Could not deliver the invitation for lead {lead.id}: "
                        f"{type(exc).__name__}. "
                        "I will retry on the next search.",
                    )
                )
            except Exception:  # noqa: BLE001
                pass
        return current
