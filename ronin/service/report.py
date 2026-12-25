"""Informe de resultados y estado."""

from __future__ import annotations

from datetime import datetime, timedelta

from ..db import Database
from ..i18n import localized
from ..models import HIRED_OUTCOMES, INTERVIEW_OUTCOMES, REPLIED_OUTCOMES, Lead, utcnow
from ..portals.base import PortalInfo
from ..portals.registry import CORE_SENDER, PortalRegistry, builtin_registry


def _pct(part: int, total: int) -> str:
    return f"{round(part * 100 / total)}%" if total else "0%"


def _score_band(score: int | None, *, language: str = "es") -> str:
    en = language == "en"
    if score is None:
        return "no score" if en else "sin puntaje"
    if score >= 75:
        return "75+"
    if score >= 60:
        return "60-74"
    if score >= 50:
        return "50-59"
    return "under 50" if en else "menos de 50"


def _price_band(amount: float | None, *, language: str = "es") -> str:
    en = language == "en"
    if amount is None:
        return "no amount" if en else "sin monto"
    if amount < 500:
        return "under 500" if en else "menos de 500"
    if amount < 1000:
        return "500-999"
    return "1000+"


def _job_type_label(lead: Lead, *, language: str = "es") -> str:
    job = lead.meta.get("job") or {}
    value = lead.meta.get("job_kind") or (
        job.get("job_type") if isinstance(job, dict) else None
    )
    if language == "en":
        return {"fixed": "fixed", "hourly": "hourly"}.get(str(value), "other")
    return {"fixed": "fijo", "hourly": "por hora"}.get(str(value), "otro")


def _group_key(lead: Lead, by: str, *, language: str = "es") -> str:
    en = language == "en"
    if by == "source":
        return lead.source or ("(no source)" if en else "(sin fuente)")
    if by == "search":
        missing = "(no search)" if en else "(sin búsqueda)"
        return str(lead.meta.get("search_name") or missing)
    if by == "score":
        return _score_band(lead.score, language=language)
    return (
        f"{_job_type_label(lead, language=language)}, "
        f"{_price_band(lead.charged_amount, language=language)}"
    )


def _client_funnel(info: PortalInfo, leads: list[Lead], en: bool) -> list[str]:
    """Vistas y contratos por competencia, para un portal que trae esas señales."""
    sent = [lead for lead in leads if lead.source == info.name]
    if not sent:
        return []
    lines = [
        "",
        f"{info.label} · " + ("views / known" if en else "vistas / dato disponible"),
    ]
    for key, title in [
        ("competition_band", "Proposals" if en else "Competencia"),
        ("hours_band", "Est. hours" if en else "Horas estimadas"),
    ]:
        groups: dict[str, list[Lead]] = {}
        for lead in sent:
            groups.setdefault(lead.meta.get(key) or "?", []).append(lead)
        for label, group in sorted(groups.items()):
            views = [
                True if lead.outcome == "viewed" else lead.meta.get("viewed_by_client")
                for lead in group
            ]
            opened = views.count(True)
            known = len(group) - views.count(None)
            interviews = sum(x.outcome in INTERVIEW_OUTCOMES for x in group)
            hires = sum(x.outcome in HIRED_OUTCOMES for x in group)
            cost = sum(x.connects_cost or 0 for x in group)
            line = f"- {title} {label} · {len(group)} " + ("sent" if en else "envíos")
            line += f" · {opened}/{known}" if known else " · —"
            line += f" · {interviews} " + ("interviews" if en else "entrevistas")
            line += f" · {hires} " + ("hires" if en else "contratos")
            lines.append(f"{line} · {cost} Connects")
    return lines


def render_report(
    db: Database,
    *,
    days: int = 28,
    now: datetime | None = None,
    language: str = "es",
    portals: PortalRegistry | None = None,
) -> str:
    now = now or utcnow()
    en = language == "en"
    start = now - timedelta(days=days)
    leads = db.sent_leads_between(start, now)
    total = len(leads)
    if not total:
        return (
            f"Results ({days} days): no sends in the period."
            if en
            else f"Resultados ({days} días): sin envíos en el período."
        )
    replies = sum(1 for lead in leads if lead.outcome in REPLIED_OUTCOMES)
    interviews = sum(1 for lead in leads if lead.outcome in INTERVIEW_OUTCOMES)
    hires = sum(1 for lead in leads if lead.outcome in HIRED_OUTCOMES)
    if en:
        lines = [
            f"Results ({days} days): {total} sent, "
            f"{replies} replies ({_pct(replies, total)}), "
            f"{interviews} interviews ({_pct(interviews, total)}), "
            f"{hires} hired ({_pct(hires, total)})."
        ]
        titles = (
            ("By source", "source"),
            ("By search", "search"),
            ("By score", "score"),
            ("By type and price", "type"),
        )
    else:
        lines = [
            f"Resultados ({days} días): {total} enviadas, "
            f"{replies} respuestas ({_pct(replies, total)}), "
            f"{interviews} entrevistas ({_pct(interviews, total)}), "
            f"{hires} contratados ({_pct(hires, total)})."
        ]
        titles = (
            ("Por fuente", "source"),
            ("Por búsqueda", "search"),
            ("Por puntaje", "score"),
            ("Por tipo y precio", "type"),
        )
    for title, by in titles:
        buckets: dict[str, list[Lead]] = {}
        for lead in leads:
            buckets.setdefault(_group_key(lead, by, language=language), []).append(lead)
        lines.append("")
        lines.append(f"{title}:")
        for name in sorted(buckets):
            items = buckets[name]
            count = len(items)
            rep = sum(1 for item in items if item.outcome in REPLIED_OUTCOMES)
            ent = sum(1 for item in items if item.outcome in INTERVIEW_OUTCOMES)
            hire = sum(1 for item in items if item.outcome in HIRED_OUTCOMES)
            if en:
                lines.append(
                    f"- {name}: {count} sent, replies {rep} "
                    f"({_pct(rep, count)}), interviews {ent} ({_pct(ent, count)}), "
                    f"hired {hire} ({_pct(hire, count)})"
                )
            else:
                lines.append(
                    f"- {name}: {count} enviadas, respuestas {rep} "
                    f"({_pct(rep, count)}), entrevistas {ent} ({_pct(ent, count)}), "
                    f"contratados {hire} ({_pct(hire, count)})"
                )
    for portal in portals or builtin_registry():
        if portal.info.client_signals:
            lines.extend(_client_funnel(portal.info, leads, en))
    return "\n".join(lines)


class ReportMixin:
    def report(self, *, days: int = 28) -> str:
        return render_report(
            self.db,
            days=days,
            now=self.clock(),
            language=self.settings.ui_language,
            portals=self.portals,
        )

    def status_text(self) -> str:
        today = self._today()
        sent_today = self.db.sent_count_on(today)
        start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        used = self.db.connects_used_between(start, today)
        paused = self.db.get_kv("paused") == "1"
        by_source = self.db.sent_by_source_on(today)
        email_status = (
            self._t("configurado", "configured")
            if self.settings.email_configured
            else self._t("no configurado", "not configured")
        )
        lines = [
            self._t("Modo:", "Mode:") + f" {self.settings.mode}",
            self._t("Enviadas hoy:", "Sent today:") + f" {sent_today}",
            self._t("Email:", "Email:") + f" {email_status}",
        ]
        if by_source:
            detail = ", ".join(
                f"{name if name == CORE_SENDER else self.portals.label(name)}: {count}"
                for name, count in by_source.items()
            )
            lines.append(
                self._t("Enviadas hoy por fuente:", "Sent today by source:")
                + f" {detail}"
            )
        else:
            lines.append(
                self._t(
                    "Enviadas hoy por fuente: ninguna", "Sent today by source: none"
                )
            )
        since = self.clock() - timedelta(hours=24)
        searches_used = self.db.search_calls_since(since)
        new_leads = self.db.new_leads_since(since)
        cards = self.db.cards_since(since)
        sender_in_use = self.portal_in_use(CORE_SENDER)
        if (searches_used and sender_in_use) or new_leads or cards:
            quota = self.portals.traits(CORE_SENDER).daily_searches
            lines.append(
                (
                    self._t("Búsquedas 24 h:", "Searches 24h:")
                    + f" {searches_used}/{quota} · "
                    if sender_in_use
                    else self._t("Últimas 24 h: ", "Last 24h: ")
                )
                + self._t("leads nuevos:", "new leads:")
                + f" {new_leads}"
                + self._t(" · tarjetas:", " · cards:")
                + f" {cards}"
            )
        if sender_in_use or used:
            lines.append(
                self._t("Connects este mes:", "Connects this month:") + f" {used}"
            )
        lines.append(
            self._t("Pausado:", "Paused:")
            + f" {self._t('sí', 'yes') if paused else self._t('no', 'no')}"
        )
        for name, failure in self.portals.failures.items():
            lines.append(
                self._t(f"Portal {name} no cargado:", f"Portal {name} not loaded:")
                + f" {localized(self.settings, failure)}"
            )
        lines.extend(self.switch_problem_texts())
        config = self._lane_config()
        if config.get("enabled") and self._signals_site():
            lane_open, lane_reason, lane_state = self._lane_state()
            lane_status = (
                self._t("abierto", "open")
                if lane_open
                else self._t("cerrado", "closed")
                + f" ({self._lane_reason_text(lane_reason)})"
            )
            lines.extend(
                [
                    self._t("Carril reputación:", "Reputation lane:")
                    + f" {lane_status}",
                    self._t(
                        "Carril reputación enviadas esta semana:",
                        "Reputation lane sent this week:",
                    )
                    + f" {lane_state['sent_week']}/{config.get('per_week')}",
                    self._t(
                        "Carril reputación Connects este mes:",
                        "Reputation lane Connects this month:",
                    )
                    + " "
                    + f"{lane_state['connects_month']}/"
                    + f"{config.get('connects_per_month')}",
                    self._t(
                        "Carril reputación contrataciones:",
                        "Reputation lane hires:",
                    )
                    + f" {lane_state['hired']}/{config.get('until_hired')}",
                ]
            )
        return "\n".join(lines)
