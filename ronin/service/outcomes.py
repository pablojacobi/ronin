"""Recuperación, mantenimiento y resultados de las propuestas."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from typing import Any

from ..models import OUTCOMES, PORTAL_OUTCOME_SOURCE, Lead, outcome_rank
from ..portals.base import Capability, PortalError
from ..portals.registry import CORE_SENDER
from ..portals.upwork.client import LocalRateLimit, UpworkError
from ..portals.upwork.records import OUTCOMES_BY_STATUS, bare_job_id, job_id_of
from .common import ServiceError, _next_page, logger, portal_guard

_OUTCOME_ALIASES = {
    "none": "none",
    "nada": "none",
    "viewed": "viewed",
    "visto": "viewed",
    "vista": "viewed",
    "replied": "replied",
    "respondio": "replied",
    "respondió": "replied",
    "interview": "interview",
    "entrevista": "interview",
    "offer": "offer",
    "oferta": "offer",
    "hired": "hired",
    "contratado": "hired",
    "contratada": "hired",
    "declined": "declined",
    "rechazado": "declined",
    "rechazada": "declined",
    "no_response": "no_response",
    "sin_respuesta": "no_response",
}


# Lo que el dueño dice de un envío en duda: True si salió.
_SETTLED_ALIASES = {
    "enviado": True,
    "enviada": True,
    "sent": True,
    "no_enviado": False,
    "no_enviada": False,
    "not_sent": False,
}


_PROPOSAL_GUARD_LIMIT = 25
_PROPOSAL_GUARD_CAP = 4

# Búsqueda de los envíos en duda en la lista de propuestas de Upwork.
_SEND_CHECKS_PER_DAY = 5
_SEND_DOUBT_DAYS = 3


def normalize_outcome(value: str) -> str | None:
    return _OUTCOME_ALIASES.get(_alias_key(value))


def settled_send(value: str) -> bool | None:
    """True si dice que el envío salió, False si no salió, None si es otra cosa."""
    return _SETTLED_ALIASES.get(_alias_key(value))


def _alias_key(value: str) -> str:
    return "_".join(value.strip().casefold().split())


def _attempt_at(lead: Lead) -> datetime:
    """Cuándo se intentó un envío en duda."""
    return lead.sent_at or lead.updated_at


def _find_key(data: Any, key: str) -> Any:
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if key in item:
                return item[key]
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return None


class OutcomesMixin:
    async def _proposal_pages(self, status: str, *, paced: bool = False):
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_PROPOSAL_GUARD_CAP):
            proposals, next_cursor = await self.upwork.proposals_page(
                status,
                limit=_PROPOSAL_GUARD_LIMIT,
                cursor=cursor,
                sort_field="CREATEDDATETIME",
                sort_order="DESC",
                paced=paced,
            )
            yield proposals
            if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    # ------------------------------------------------------------------
    # Recuperación y mantenimiento
    # ------------------------------------------------------------------
    async def recover_sending(self) -> list[Lead]:
        recovered = self.db.recover_sending()
        failure: Exception | None = None
        for lead in recovered:
            try:
                await self._recover_send(lead)
            except Exception as exc:  # noqa: BLE001
                self._log_lost_notice(lead, exc)
                failure = failure or exc
        if failure is not None:
            # El arranque le dice al dueño que algo quedó sin verificar.
            raise failure
        return recovered

    async def _recover_send(self, lead: Lead) -> None:
        title = lead.shown_title
        if lead.source == CORE_SENDER:
            await self.notifier.send(
                self._t(
                    f"Había un envío a medias para «{title}»; "
                    "lo marqué como desconocido y lo verificaré.",
                    f"A send for “{title}” was left halfway; "
                    "I marked it as unknown and will check it.",
                )
            )
            await self.resolve_send_unknown(lead)
            return
        await self.notifier.send(
            self._t(
                f"Había un envío a medias para «{title}» y no sé si salió. "
                "No reintento.",
                f"A send for “{title}” was left halfway and I do not know "
                "whether it went out. I will not retry.",
            )
            + f" {self._unknown_send_hint(lead)}"
        )

    async def resolve_send_unknown(self, lead: Lead) -> Lead:
        """Busca en Upwork un envío en duda, al arrancar. No envía nada."""
        balance = None
        try:
            dashboard = await self.upwork.dashboard()
            balance = _find_key(dashboard, "connects_balance")
        except (UpworkError, LocalRateLimit):
            pass
        jobs, error = await self._proposed_jobs([lead])
        if settled := self._settled_meanwhile(lead):
            return settled
        if self._settle_if_listed(lead, jobs):
            await self._tell_sent(lead, balance)
            return lead
        title = lead.shown_title
        if error is None:
            text = self._t(
                f"No encontré la propuesta de «{title}» en la lista de Upwork.",
                f"I did not find the proposal for “{title}” in the Upwork list.",
            )
            await self.notifier.send(self._still_in_doubt(lead, text))
            return lead
        reason = self.portal_error_text(error)
        await self.notifier.send(
            self._t(
                f"No pude resolver el envío dudoso de «{title}»: {reason}. "
                "La busco de nuevo cada día.",
                f"Could not settle the uncertain send of “{title}”: {reason}. "
                "I will look for it again every day.",
            )
            + f" {self._unknown_send_hint(lead)}"
        )
        return lead

    def _still_in_doubt(self, lead: Lead, text: str) -> str:
        """`text`, lo que eso no prueba y cómo cerrar el envío a mano."""
        text += self._t(
            " Eso no prueba que no haya salido. La busco de nuevo cada día.",
            " That does not prove it was not sent. I will look for it again every day.",
        )
        text += f" {self._unknown_send_hint(lead)}"
        # La limpieza borra el título; el enlace dice cuál es.
        return f"{text}\n{lead.url}" if lead.url else text

    async def _proposed_jobs(
        self, leads: list[Lead], *, paced: bool = False
    ) -> tuple[set[str], UpworkError | LocalRateLimit | None]:
        """Avisos con propuesta en Upwork, y el error que cortó la lectura.

        Se detiene al encontrar todos los `leads` o al primer error.
        """
        wanted = {bare_job_id(lead.job_id) for lead in leads}
        jobs: set[str] = set()
        try:
            for status in OUTCOMES_BY_STATUS:
                async with contextlib.aclosing(
                    self._proposal_pages(status, paced=paced)
                ) as proposal_pages:
                    async for proposals in proposal_pages:
                        jobs.update(
                            bare_job_id(job_id)
                            for item in proposals
                            if (job_id := job_id_of(item))
                        )
                        if wanted <= jobs:
                            return jobs, None
        except (UpworkError, LocalRateLimit) as exc:
            return jobs, exc
        return jobs, None

    def _settle_if_listed(self, lead: Lead, jobs: set[str]) -> bool:
        """Lo da por enviado, con la fecha del intento, si está en la lista.

        No estar no prueba nada, y darlo por no enviado podría llevar a una segunda
        propuesta: eso solo lo dice el dueño, con /resultado.
        """
        if bare_job_id(lead.job_id) not in jobs:
            return False
        lead.sent_at = _attempt_at(lead)
        self.db.set_status(lead, "sent")
        return True

    async def _tell_sent(self, lead: Lead, balance: Any = None) -> None:
        title = lead.shown_title
        text = self._t(
            f"Confirmado: la propuesta de «{title}» sí se envió.",
            f"Confirmed: the proposal for “{title}” was sent.",
        )
        if balance is not None:
            text += self._t(
                f" Connects disponibles: {balance}.",
                f" Connects available: {balance}.",
            )
        await self.notifier.send(text)

    def _unknown_upwork_sends(self) -> list[Lead]:
        """Los envíos en duda que Ronin puede buscar, el intento más antiguo primero."""
        return sorted(
            (
                lead
                for lead in self.db.list_leads(status="send_unknown")
                if lead.source == CORE_SENDER
            ),
            key=_attempt_at,
        )

    async def recheck_unknown_sends(self) -> None:
        """Busca de nuevo en Upwork los envíos en duda. No envía nada.

        Una sola lectura de la lista sirve para todos los del día.
        """
        # Primero los que llevan más sin buscarse: unos que no se pueden cerrar no
        # dejan fuera a los demás.
        batch = sorted(
            self._unknown_upwork_sends(),
            key=lambda lead: lead.meta.get("send_checked_at") or "",
        )[:_SEND_CHECKS_PER_DAY]
        if batch:
            jobs, error = await self._proposed_jobs(batch, paced=True)
            if error is not None:
                logger.warning("envios en duda sin comprobar: %s", type(error).__name__)
            for old in batch:
                # El dueño pudo cerrarlo mientras se consultaba.
                lead = self.db.get_lead(old.id)
                if lead is None or lead.status != "send_unknown":
                    continue
                if self._settle_if_listed(lead, jobs):
                    try:
                        await self._tell_sent(lead)
                    except Exception as exc:  # noqa: BLE001
                        self._log_lost_notice(lead, exc)
                elif error is None:
                    lead.meta["send_checked_at"] = self.clock().isoformat()
                    self.db.update_lead(lead)
        await self._remind_unknown_sends()

    async def _remind_unknown_sends(self) -> None:
        """Dice una sola vez que un envío sigue en duda, y cómo cerrarlo a mano."""
        cutoff = self.clock() - timedelta(days=_SEND_DOUBT_DAYS)
        for old in self._unknown_upwork_sends():
            lead = self.db.get_lead(old.id)
            if (
                lead is None
                or lead.status != "send_unknown"
                or lead.meta.get("send_doubt_told") is True
                or _attempt_at(lead) > cutoff
            ):
                continue
            title = lead.shown_title
            text = self._t(
                f"Pasaron {_SEND_DOUBT_DAYS} días y no encontré la propuesta de "
                f"«{title}» en la lista de Upwork.",
                f"After {_SEND_DOUBT_DAYS} days I have not found the proposal for "
                f"“{title}” in the Upwork list.",
            )
            try:
                await self.notifier.send(self._still_in_doubt(lead, text))
            except Exception as exc:  # noqa: BLE001
                self._log_lost_notice(lead, exc)
                continue
            # Se lee de nuevo: el dueño pudo cerrarlo mientras salía el aviso.
            if told := self.db.get_lead(lead.id):
                told.meta["send_doubt_told"] = True
                self.db.update_lead(told)

    @staticmethod
    def _log_lost_notice(lead: Lead, exc: Exception) -> None:
        logger.warning(
            "aviso de envio en duda sin entregar lead=%s: %s",
            lead.id,
            type(exc).__name__,
        )

    def _settled_meanwhile(self, lead: Lead) -> Lead | None:
        """El lead, si el dueño lo cerró con /resultado mientras se consultaba."""
        current = self.db.get_lead(lead.id)
        settled = current is not None and current.status != "send_unknown"
        return current if settled else None

    async def maintenance(self) -> None:
        # Antes de la limpieza, que borra los títulos.
        await self.notify_waiting_jobs()
        cutoff = self.clock() - timedelta(hours=24)
        self.db.purge_threads(cutoff)
        self.db.purge_derived(cutoff)
        self.db.purge_rejected_drafts(self.clock() - timedelta(days=30))
        engaged = await self.sync_outcomes()
        self.mark_no_response()
        await self.prepare_followups()
        await self._notify_reputation_closed()
        if engaged:
            self._restart_stop_loss()
        stop_after = int(self.rubric.limits.get("stop_loss_proposals", 15))
        if (
            self._sent_since_engagement() >= stop_after
            and self.db.get_kv("paused") != "1"
        ):
            self.db.set_kv("paused", "1")
            await self.notifier.send(
                self._t(
                    f"Stop-loss: {stop_after} propuestas sin respuesta desde el último "
                    "engagement. Envío pausado.",
                    f"Stop-loss: {stop_after} proposals with no reply since the last "
                    "engagement. Sending is paused.",
                )
            )
        # Al final: espera la cuota de Upwork, y así no retrasa lo demás.
        await self.recheck_unknown_sends()

    def _apply_outcome(self, lead: Lead, outcome: str, source: str) -> bool:
        if lead.status != "sent":
            return False
        try:
            return self.db.set_outcome(lead, outcome, source=source, when=self.clock())
        except ValueError:
            # Una fila que no se puede guardar no detiene el mantenimiento.
            return False

    async def sync_outcomes(self) -> bool:
        """Trae el estado de las propuestas enviadas. True si un cliente avanzó."""
        engaged = False
        for name in self.portals.names_with(Capability.OUTCOMES):
            if not self._portal_followed(name):
                continue
            try:
                with portal_guard():
                    pages = self._portal(name).outcomes()
                while (page := await _next_page(pages)) is not None:
                    for item in page:
                        engaged = self._record_outcome(name, item) or engaged
            except Exception as exc:  # noqa: BLE001
                # Ni los demás portales ni el resto del mantenimiento se detienen.
                logger.warning(
                    self._t(
                        "resultados de %s no disponibles: %s",
                        "results from %s are not available: %s",
                    ),
                    name,
                    type(exc).__name__,
                )
                if isinstance(exc, PortalError):
                    await self._tell_portal_problem(name, exc)
        return engaged

    def _record_outcome(self, source: str, item: dict[str, Any]) -> bool:
        """Guarda el estado de una propuesta. True si es una oferta o un contrato."""
        job_id = item.get("job_id")
        lead = self.db.find_lead(source, job_id) if job_id else None
        if lead is None:
            return False
        changed = False
        proposal_id = item.get("proposal_id")
        if proposal_id and lead.meta.get("proposal_id") != proposal_id:
            lead.meta["proposal_id"] = proposal_id
            changed = True
        if item.get("viewed") is not None:
            viewed = lead.meta.get("viewed_by_client") is True or item["viewed"]
            if lead.meta.get("viewed_by_client") != viewed:
                lead.meta["viewed_by_client"] = viewed
                changed = True
        if changed:
            self.db.update_lead(lead)
        outcome = item.get("outcome")
        if outcome is None or (outcome == "no_response" and lead.outcome != "none"):
            return False
        applied = self._apply_outcome(lead, outcome, PORTAL_OUTCOME_SOURCE)
        return applied and outcome in {"offer", "hired"}

    def mark_no_response(self) -> int:
        cutoff = self.clock() - timedelta(days=14)
        changed = 0
        for lead in self.db.list_leads(status="sent"):
            if lead.outcome != "none" or lead.sent_at is None:
                continue
            if lead.sent_at <= cutoff and self._apply_outcome(
                lead, "no_response", "auto"
            ):
                changed += 1
        return changed

    def settle_send(self, lead_id: int, *, sent: bool) -> Lead:
        """Cierra un envío en duda con lo que vio el dueño. No envía nada."""
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.status != "send_unknown":
            raise ServiceError(
                self._t(
                    "solo un envío en duda se marca como enviado o no enviado",
                    "only an uncertain send can be marked as sent or not sent",
                )
            )
        if sent:
            return self.db.set_status(lead, "sent")
        return self._settle_not_sent(lead)

    def _restart_stop_loss(self) -> None:
        """La cuenta vuelve a empezar; un envío en curso ya cuenta en la nueva.

        Si quedara en la base y terminara sin salir, el stop-loss daría una de más.
        """
        self.db.set_kv("stop_loss_base", str(self.db.finished_proposal_count()))

    def _settle_not_sent(self, lead: Lead) -> Lead:
        """El envío deja de contar, sin dar una propuesta de más al stop-loss.

        La base baja primero: si el proceso se corta entre medio, falta una y no sobra.
        """
        base = int(self.db.get_kv("stop_loss_base", "0") or 0)
        self.db.set_kv("stop_loss_base", str(max(base - 1, 0)))
        return self.db.set_status(lead, "failed")

    def set_outcome_manual(self, lead_id: int, value: str) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        outcome = normalize_outcome(value)
        if outcome is None or outcome not in OUTCOMES:
            raise ServiceError(
                self._t(
                    "resultado no válido; usa viewed, replied, interview, offer, "
                    "hired, declined o no_response",
                    "invalid outcome; use viewed, replied, interview, offer, "
                    "hired, declined or no_response",
                )
            )
        if lead.status == "send_unknown":
            text = self._t(
                "primero hay que saber si ese envío salió.",
                "first I need to know whether that send went out.",
            )
            text += f" {self._unknown_send_hint(lead)}"
            raise ServiceError(text)
        if lead.status != "sent":
            raise ServiceError(
                self._t(
                    "solo las propuestas enviadas pueden tener resultado",
                    "only sent proposals can have an outcome",
                )
            )
        if outcome == lead.outcome:
            return lead
        if outcome_rank(outcome) < outcome_rank(lead.outcome):
            raise ServiceError(
                self._t(
                    "el resultado no puede retroceder",
                    "the outcome cannot move backwards",
                )
            )
        self.db.set_outcome(lead, outcome, source="owner", when=self.clock())
        return lead
