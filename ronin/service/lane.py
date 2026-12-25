"""Carril de reputación: límites y estado."""

from __future__ import annotations

from datetime import datetime, timedelta

from ..models import Lead
from ..rubric import REPUTATION_LANE
from .common import LimitRefused, _as_utc, _meta_time

REPUTATION_CLOSED_KV = "reputation_lane_closed_notified"


class LaneMixin:
    def _lane_config(self) -> dict:
        return self.rubric.reputation

    def _lane_leads(self) -> list[Lead]:
        return [
            lead
            for lead in self.db.list_leads()
            if lead.meta.get("lane") == REPUTATION_LANE
        ]

    def _lane_hired_count(self) -> int:
        return sum(1 for lead in self._lane_leads() if lead.outcome == "hired")

    def _lane_cards_today(self) -> int:
        today = self._today()
        start = _as_utc(today.replace(hour=0, minute=0, second=0, microsecond=0))
        end = start + timedelta(days=1)
        count = 0
        for lead in self._lane_leads():
            if lead.decision != REPUTATION_LANE:
                continue
            when = _meta_time(lead.meta.get("lane_carded_at"))
            if when is None:
                continue
            if start <= when < end:
                count += 1
        return count

    def _lane_sent_between(self, start: datetime, end: datetime) -> list[Lead]:
        sent: list[Lead] = []
        for lead in self._lane_leads():
            if lead.status not in {"sent", "sending", "send_unknown"}:
                continue
            when = lead.sent_at or lead.updated_at
            if when is None:
                continue
            when = _as_utc(when)
            if start <= when < end:
                sent.append(lead)
        return sent

    def _lane_connects_between(self, start: datetime, end: datetime) -> int:
        return sum(
            int(lead.connects_cost or 0) for lead in self._lane_sent_between(start, end)
        )

    def _lane_week_bounds(self) -> tuple[datetime, datetime]:
        today = self._today()
        start = today.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=today.weekday()
        )
        return _as_utc(start), _as_utc(start + timedelta(days=7))

    def _lane_month_bounds(self) -> tuple[datetime, datetime]:
        today = self._today()
        start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return _as_utc(start), _as_utc(today)

    def _lane_reason_text(self, reason: str | None) -> str:
        labels = {
            "disabled": self._t("apagado", "disabled"),
            "until_hired": self._t("ya cumplió sus contrataciones", "hires reached"),
            "per_week": self._t("tope semanal alcanzado", "weekly cap reached"),
            "connects_per_month": self._t(
                "tope mensual de Connects alcanzado",
                "monthly Connects cap reached",
            ),
            "monthly_connects": self._t(
                "presupuesto global de Connects agotado",
                "global Connects budget exhausted",
            ),
        }
        return labels.get(reason or "", reason or self._t("cerrado", "closed"))

    def _lane_state(self, job: dict | None = None) -> tuple[bool, str | None, dict]:
        config = self._lane_config()
        hired = self._lane_hired_count()
        sent_week = len(self._lane_sent_between(*self._lane_week_bounds()))
        month_start, month_end = self._lane_month_bounds()
        lane_connects = self._lane_connects_between(month_start, month_end)
        state = {
            "enabled": bool(config.get("enabled")),
            "hired": hired,
            "sent_week": sent_week,
            "connects_month": lane_connects,
        }
        if not state["enabled"]:
            return False, "disabled", state
        if hired >= int(config.get("until_hired", 0)):
            return False, "until_hired", state
        if sent_week >= int(config.get("per_week", 0)):
            return False, "per_week", state
        cost = int((job or {}).get("connects_cost") or 0)
        if lane_connects + cost > int(config.get("connects_per_month", 0)):
            return False, "connects_per_month", state
        total_used = self.db.connects_used_between(month_start, month_end)
        if total_used + cost > int(self.rubric.limits.get("monthly_connects", 120)):
            return False, "monthly_connects", state
        return True, None, state

    def _check_lane_limits(self, lead: Lead) -> None:
        if lead.meta.get("lane") != REPUTATION_LANE:
            return
        state_open, reason, _ = self._lane_state({"connects_cost": lead.connects_cost})
        if state_open:
            return
        raise LimitRefused(
            self._t(
                "carril reputación cerrado: {reason}",
                "reputation lane closed: {reason}",
                reason=self._lane_reason_text(reason),
            )
        )

    async def _notify_reputation_closed(self) -> None:
        config = self._lane_config()
        if not config.get("enabled"):
            return
        hired = self._lane_hired_count()
        if hired < int(config.get("until_hired", 0)):
            return
        if self.db.get_kv(REPUTATION_CLOSED_KV) == "1":
            return
        self.db.set_kv(REPUTATION_CLOSED_KV, "1")
        await self.notifier.send(
            self._t(
                f"Carril reputación cerrado: {hired} contrataciones logradas.",
                f"Reputation lane closed: {hired} hires achieved.",
            )
        )
