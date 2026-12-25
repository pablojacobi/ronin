"""Tarjetas de Telegram: contenido, envío y reentrega."""

from __future__ import annotations

import re
from datetime import timedelta

from ..models import Lead
from ..posting_rules import starts_with_phrase
from ..pricing import amount_text
from ..rubric import REPUTATION_LANE
from .common import _DETAIL_LABELS, ServiceError, _as_utc, logger

CARD_REDELIVERY_WINDOW = timedelta(hours=72)
CARD_REDELIVERY_GRACE = timedelta(minutes=30)
_NOT_ALONE = re.compile(
    r"[;:.] (?:no (?:se|la) env\w+ sol[ao]|it (?:is not|will not be) sent "
    r"automatically|I will not send it by myself)(?=\.(?:$| [^»”]*$))",
    re.IGNORECASE,
)
"""El «no se envía sola» de un motivo, al final o antes de otra frase.

Después no puede cerrarse una cita: lo que dice el anuncio o la carta no se toca.
"""


class CardsMixin:
    # ------------------------------------------------------------------
    # Tarjetas y estados
    # ------------------------------------------------------------------
    async def _notify_for_lead(
        self,
        lead: Lead,
        text: str,
        buttons: list[list[tuple[str, str]]] | None = None,
    ) -> None:
        message_id = await self.notifier.send(text, buttons=buttons)
        if message_id is not None and lead.id is not None:
            self.db.record_message(int(message_id), lead.id, self.clock())

    def _invite_buttons(self, lead: Lead) -> list[list[tuple[str, str]]]:
        return [
            [
                (self._t("Editar", "Edit"), f"edit:{lead.id}"),
                (self._t("Descartar", "Discard"), f"discard:{lead.id}"),
            ]
        ]

    def _card_payload(self, lead: Lead) -> tuple[str, list[list[tuple[str, str]]]]:
        if lead.meta.get("invited"):
            return self.render_card(lead), self._invite_buttons(lead)
        buttons = [
            [
                (self._t("Preparar envío", "Prepare proposal"), f"prepare:{lead.id}"),
                (self._t("Editar", "Edit"), f"edit:{lead.id}"),
                (self._t("Descartar", "Discard"), f"discard:{lead.id}"),
            ]
        ]
        if self.portals.traits(lead.source).proposal_extras and self.portfolio:
            selected = self.portfolio.get(lead.meta.get("portfolio_id"))
            label = selected or self._t("Elegir muestra", "Choose sample")
            buttons.append([(f"📎 {label}", f"portfolio:{lead.id}")])
        return self.render_card(lead), buttons

    async def choose_portfolio(self, lead_id: int, uid: str | None) -> None:
        async with self._prepare_lock:
            lead = self.db.get_lead(lead_id)
            if (
                not lead
                or not self.portals.traits(lead.source).proposal_extras
                or not self.portfolio
                or lead.meta.get("invited")
                or lead.status != "carded"
            ):
                raise ServiceError(self._t("Tarjeta no disponible", "Card unavailable"))
            if uid is None:
                rows = [
                    [(name, f"portfolio:{lead.id}:{key}")]
                    for key, name in self.portfolio.items()
                ]
                rows.append(
                    [(self._t("Sin muestra", "No sample"), f"portfolio:{lead.id}:none")]
                )
                await self._notify_for_lead(
                    lead,
                    self._t("Elige una muestra", "Choose one sample")
                    + f" · {lead.title}",
                    buttons=rows,
                )
                return
            if uid == "none":
                lead.meta.pop("portfolio_id", None)
            elif uid in self.portfolio:
                lead.meta["portfolio_id"] = uid
            else:
                raise ServiceError(self._t("Muestra desconocida", "Unknown sample"))
            self.db.update_lead(lead)
            await self._send_card(lead)

    async def _send_card(self, lead: Lead) -> None:
        text, buttons = self._card_payload(lead)
        await self._notify_for_lead(lead, text, buttons=buttons)
        current = self.db.get_lead(lead.id) if lead.id is not None else None
        target = current if current is not None else lead
        changed = False
        if lead.meta.get("invited") and target.meta.get("invite_card_pending"):
            target.meta["invite_card_pending"] = False
            changed = True
        if (
            not target.meta.get("invited")
            and target.meta.get("lane") == REPUTATION_LANE
            and not target.meta.get("lane_carded_at")
        ):
            target.meta["lane_carded_at"] = _as_utc(self.clock()).isoformat()
            changed = True
        if changed and current is not None:
            self.db.update_lead(current)
        if "invite_card_pending" in target.meta:
            lead.meta["invite_card_pending"] = target.meta["invite_card_pending"]
        if "lane_carded_at" in target.meta:
            lead.meta["lane_carded_at"] = target.meta["lane_carded_at"]

    async def _send_invite_or_card(self, lead: Lead, *, invited: bool) -> None:
        if not invited:
            if lead.meta.get("lane") == REPUTATION_LANE and not lead.meta.get(
                "lane_carded_at"
            ):
                lead.meta["lane_carded_at"] = _as_utc(self.clock()).isoformat()
                self.db.update_lead(lead)
            await self._send_card(lead)
            return
        lead.meta["invite_card_sent"] = True
        self.db.update_lead(lead)
        await self._send_card(lead)

    @staticmethod
    def _escape_markdown(text: str) -> str:
        text = text.replace("\\", "\\\\")
        return re.sub(r"([_*`\[\]])", r"\\\1", text)

    def _ai_line_missing_line(self, lead: Lead) -> str | None:
        if not lead.meta.get("ai_line_missing"):
            return None
        return self._t(
            "La carta no lleva el aviso de que usas IA: no lo tengo en su idioma. "
            "Edítala y agrégalo como última línea. No se envía sola. Si ya lo "
            "escribiste con tus palabras, puedes enviarla.",
            "The letter has no line saying that you use AI: I do not have it in its "
            "language. Edit it and add the line at the end. It will not be sent "
            "automatically. If you already wrote it in your own words, you can send "
            "it.",
        )

    def _answers_dropped_line(self, lead: Lead) -> str | None:
        dropped = lead.meta.get("answers_dropped")
        if not dropped:
            return None
        return self._t(
            "Preguntas del cliente que quedaron sin respuesta: {count}. La respuesta "
            "solo traía contacto y no tengo una frase en ese idioma. Edita la carta "
            "para responder ahí. No se envía sola.",
            "Client questions left without an answer: {count}. The answer only had "
            "contact details and I have no sentence in that language. Edit the "
            "letter to answer there. It will not be sent automatically.",
            count=dropped,
        )

    def _contact_removed_line(self, lead: Lead) -> str | None:
        removed = lead.meta.get("contact_removed")
        if not isinstance(removed, list) or not removed:
            return None
        english = self.settings.ui_language == "en"
        outside = self._site(lead.source).outside
        labels = {
            "email": ("un correo electrónico", "an email address"),
            "phone": ("un teléfono", "a phone number"),
            "url": (f"un enlace {outside}", "an off-platform link"),
            "domain": (f"un dominio {outside}", "an off-platform domain"),
            "handle": ("un handle de contacto", "a contact handle"),
            "channel": (
                f"un canal de contacto {outside}",
                "an off-platform contact channel",
            ),
            "lines": (
                "teléfonos en varias líneas",
                "phone numbers over several lines",
            ),
        }

        def label(kind: str | None) -> str:
            pair = labels.get(kind or "")
            if pair is None:
                pair = ("datos de contacto", "contact details")
            return pair[1] if english else pair[0]

        first = removed[0]
        fragment = first.get("fragment") if isinstance(first, dict) else ""
        fragment = self._escape_markdown(str(fragment))
        if len(removed) == 1:
            return self._t(
                f"Quité una frase con {label(first.get('kind'))} "
                f"(«{fragment}»). Revisa el texto: no se envía solo.",
                f"Removed one sentence with {label(first.get('kind'))} "
                f"(“{fragment}”). Review the text: it will not be sent automatically.",
            )
        fragments = ", ".join(
            f"«{self._escape_markdown(str(item.get('fragment')))}»"
            for item in removed
            if isinstance(item, dict)
        )
        block = any(
            isinstance(item, dict) and item.get("kind") == "lines" for item in removed
        )
        line = self._t(
            f"Quité {len(removed)} frases con datos de contacto ({fragments}). "
            "Revisa el texto: no se envía solo.",
            f"Removed {len(removed)} sentences with contact details ({fragments}). "
            "Review the text: it will not be sent automatically.",
        )
        if block:
            line += " " + self._t(
                "También quité enteras las líneas que seguían formando teléfonos.",
                "I also removed the lines that kept forming phone numbers.",
            )
        return line

    def _opening_line(self, lead: Lead) -> str | None:
        rule = self._opening_rule(lead)
        if rule is None:
            return None
        phrase = str(rule.get("phrase") or "")
        shown = self._escape_markdown(phrase)
        if rule.get("kind") == "insert":
            if phrase and starts_with_phrase(lead.cover_letter or "", phrase):
                return self._t(
                    f"La publicación pide empezar con «{shown}» y la carta ya lo hace.",
                    f"The posting asks to start with “{shown}” and the letter does.",
                )
            return self._t(
                f"La publicación pide empezar con «{shown}» y la carta "
                "no lo incluye; agrégalo si quieres.",
                f"The posting asks to start with “{shown}” and the letter "
                "does not; add it if you want.",
            )
        hold_kind = rule.get("hold_kind") or ""
        if hold_kind == "ai_check":
            reason_es = "para comprobar si eres humano o IA"
            reason_en = "to check whether you are human or AI"
        else:
            reason_es = "que no puedo añadir con seguridad"
            reason_en = "that I cannot add safely"
        if phrase:
            asks_es = f"empezar con «{shown}»"
            asks_en = f"start with “{shown}”"
        else:
            asks_es = "una frase de apertura"
            asks_en = "an opening phrase"
        return self._t(
            f"La publicación pide {asks_es} {reason_es}; no se enviará sola.",
            f"The posting asks to {asks_en} {reason_en}; "
            "it will not be sent automatically.",
        )

    def _requested_details_line(self, lead: Lead) -> str | None:
        details = self._requested_details(lead)
        if not details:
            return None
        english = self.settings.ui_language == "en"
        parts: list[str] = []
        for item in details:
            pair = _DETAIL_LABELS.get(item["kind"], _DETAIL_LABELS["other"])
            label = pair[1] if english else pair[0]
            quote = self._escape_markdown(item["quote"])
            if english:
                parts.append(f"{label} (“{quote}”)")
            else:
                parts.append(f"{label} («{quote}»)")
        listed = ", ".join(parts)
        if len(details) == 1:
            return self._t(
                f"El anuncio pide: {listed}. No pude confirmar que la carta lo "
                "incluya; revísala antes de enviar. No se envía solo.",
                f"The posting asks for: {listed}. I could not confirm that the "
                "letter includes it; review it before sending. It is not sent "
                "automatically.",
            )
        return self._t(
            f"El anuncio pide: {listed}. No pude confirmar que la carta los "
            "incluya; revísala antes de enviar. No se envía solo.",
            f"The posting asks for: {listed}. I could not confirm that the "
            "letter includes them; review it before sending. It is not sent "
            "automatically.",
        )

    def _crowded_line(self, lead: Lead) -> str | None:
        if not self._crowded_hold(lead):
            return None
        lower = self._known_proposals(lead) or 0
        return self._t(
            f"El anuncio ya tiene {lower} propuestas o más; no se envía sola.",
            f"The posting already has {lower} proposals or more; "
            "it is not sent automatically.",
        )

    def _filled_line(self, lead: Lead) -> str | None:
        if not self._filled_hold(lead):
            return None
        return self._t(
            "El cliente ya contrató para este anuncio; no se envía sola.",
            "The client already hired for this posting; it is not sent automatically.",
        )

    def _hired_unknown_openings_line(self, lead: Lead) -> str | None:
        if not self._hired_unknown_openings_hold(lead):
            return None
        return self._t(
            "El cliente ya contrató a alguien y no sé si quedan cupos; "
            "no se envía sola.",
            "The client already hired someone and I cannot tell whether "
            "openings remain; it is not sent automatically.",
        )

    def _portal_check_lines(self, lead: Lead) -> list[str]:
        holds = self._selection_holds(lead)
        reasons = [self._portal_check_reason(hold, lead) for hold in holds]
        return [f"{reason}." for reason in reasons if reason]

    def _hold_lines(self, lead: Lead) -> list[str]:
        """Por qué no sale sola, un motivo por línea.

        Con `proposal.auto_send_checks` puede haber varios: lo que vale para
        todos («No se envía sola») va una vez, al final.
        """
        portal_data = (
            self._t(
                "{name} dio datos que no pude usar. Revisa el monto y el plazo; "
                "no la envío sola.",
                "{name} gave data I could not use. Check the amount and period; "
                "I will not send it by myself.",
                name=self.portals.label(lead.source),
            )
            if lead.meta.get("portal_data_hold")
            else None
        )
        found = (
            self._ai_line_missing_line(lead),
            self._answers_dropped_line(lead),
            self._contact_removed_line(lead),
            portal_data,
            self._opening_line(lead),
            self._requested_details_line(lead),
            self._crowded_line(lead),
            self._filled_line(lead),
            self._hired_unknown_openings_line(lead),
            self._core_experience_line(lead),
        )
        lines = [line for line in found if line]
        floor = self._auto_send_floor_failure(lead) if self._is_priority(lead) else None
        after = [floor] if floor else []
        if not self._portal_checks(lead.source):
            return lines + after
        reasons = [_NOT_ALONE.sub("", line) for line in lines]
        checks = self._portal_check_lines(lead)
        said = [m for line in lines if (m := _NOT_ALONE.search(line))]
        # Un solo motivo que lo dice a mitad de línea ya está bien como está.
        inside = len(said) == 1 and said[0].end() + 1 < len(said[0].string)
        if not checks and (not said or inside):
            return lines + after
        ending = self._t("No se envía sola.", "It is not sent automatically.")
        advice = self._checks_off_advice(lead)
        return [
            *reasons,
            *checks,
            *after,
            f"{ending} {advice}" if advice else ending,
        ]

    def _core_experience_line(self, lead: Lead) -> str | None:
        if not self._core_experience_holds(lead):
            return None
        value = self._core_experience(lead) or {}
        if value.get("unchecked") is True:
            return self._t(
                "No pude comprobar si el perfil cubre la experiencia central "
                "del anuncio; no se envía sola.",
                "I could not check whether the profile covers the posting's "
                "main experience; it is not sent automatically.",
            )
        quote = value.get("quote")
        if quote:
            shown = self._escape_markdown(str(quote))
            return self._t(
                f"El anuncio pide «{shown}» y el perfil no lo cubre; no se envía sola.",
                f"The posting asks for “{shown}” and the profile does not "
                "cover it; it is not sent automatically.",
            )
        skill = value.get("skill")
        if skill:
            shown = self._escape_markdown(str(skill))
            return self._t(
                f"El modelo marcó «{shown}» como experiencia central que "
                "falta; no se envía sola.",
                f"The model flagged “{shown}” as main experience that is "
                "missing; it is not sent automatically.",
            )
        return self._t(
            "Quizá el perfil no cubre la experiencia central del anuncio; "
            "no se envía sola.",
            "The profile may not cover the posting's main experience; "
            "it is not sent automatically.",
        )

    def render_card(self, lead: Lead) -> str:
        job = lead.meta.get("job", {})
        invited = bool(lead.meta.get("invited"))
        headline = (
            self._t(
                "⭐ Postulación prioritaria · ",
                "⭐ Priority proposal · ",
            )
            if self._is_priority(lead)
            else ""
        )
        if invited:
            lines = [
                self._t("📩 Invitación de cliente", "📩 Client invitation"),
                f"*{lead.title}*",
            ]
        else:
            lines = [f"*{headline}{lead.title}*"]
        if lead.meta.get("lane") == REPUTATION_LANE and not invited:
            lines.insert(
                0,
                self._t(
                    "Carril reputación: trabajo chico y automatizable para "
                    "sumar reseñas.",
                    "Reputation lane: small automatable job to earn reviews.",
                ),
            )
        if lead.score is not None:
            lines.append(self._t("Puntaje:", "Score:") + f" *{lead.score}/100*")
        lines.extend(self._hold_lines(lead))
        if lead.charged_amount is not None:
            unit = "USD/h" if job.get("job_type") == "hourly" else "USD"
            lines.append(
                self._t("Monto propuesto:", "Proposed amount:")
                + f" {amount_text(lead.charged_amount)} {unit}"
            )
            if lead.meta.get("amount_reason"):
                lines.append(str(lead.meta["amount_reason"]))
        if lead.connects_cost is not None:
            lines.append(
                self._t("Connects estimados:", "Estimated Connects:")
                + f" {lead.connects_cost}"
            )
        lines.append(self._t("Origen:", "Source:") + f" {lead.source}")
        portal = self.portals.info(lead.source)
        if portal is not None and portal.attribution:
            lines.append(self._shown(portal.attribution))
        if job.get("job_type") == "hourly":
            low = job.get("hourly_min")
            high = job.get("hourly_max")
            if low or high:
                lines.append(
                    self._t("Tarifa:", "Rate:") + f" {low or '?'}-{high or '?'} USD/h"
                )
        else:
            amount = job.get("fixed_amount")
            if amount is not None:
                lines.append(
                    self._t("Presupuesto:", "Budget:") + f" {amount_text(amount)} USD"
                )
        if lead.meta.get("period_days"):
            lines.append(
                self._t("Plazo sugerido:", "Suggested period:")
                + f" {lead.meta['period_days']} "
                + self._t("días", "days")
            )
        if lead.meta.get("bid_count") is not None:
            lines.append(
                self._t("Bids recibidos:", "Bids received:")
                + f" {lead.meta['bid_count']}"
            )
        record = job.get("client_record") or {}
        signals = []
        if job.get("client_country"):
            signals.append(str(job["client_country"]))
        if record.get("hire_rate_percent") is not None:
            signals.append(
                self._t("contratación", "hire rate")
                + f" {record['hire_rate_percent']:g}%"
            )
        if record.get("feedback_score") is not None:
            signals.append(
                f"feedback {record['feedback_score']:g}"
                f" ({record.get('feedback_count', '?')})"
            )
        if record.get("contracts_total") is not None:
            signals.append(
                f"{record['contracts_total']} " + self._t("contratos", "contracts")
            )
        if record.get("jobs_with_hires") is not None:
            signals.append(
                f"{record['jobs_with_hires']} "
                + self._t("jobs con contratación", "jobs with hires")
            )
        if signals:
            lines.append(self._t("Cliente:", "Client:") + " " + ", ".join(signals))
        label = self.portals.label(lead.source)
        if self._client_hold(lead) == "client_unverified":
            pass  # El motivo de arriba ya dice que el pago no está verificado.
        elif lead.meta.get("payment_verified"):
            lines.append(
                self._t(
                    f"Pago verificado (filtro de {label})",
                    f"Payment verified ({label} filter)",
                )
            )
        elif not self._client_signals(lead) and record.get("payment_verified") is True:
            lines.append(self._t("Pago verificado", "Payment verified"))
        else:
            lines.append(
                self._t(
                    "Verificación de pago: no disponible por API",
                    "Payment verification: not available via API",
                )
            )
        if lead.milestones:
            lines.append(self._t("Milestones propuestos:", "Proposed milestones:"))
            for item in lead.milestones:
                line = f"- {item['description']}: {amount_text(item['amount'])}"
                if item.get("due_date"):
                    line += f" ({item['due_date']})"
                lines.append(line)
        for key, item in (lead.meta.get("breakdown") or {}).items():
            lines.append(f"- {key}: {item['points']}/{item['max']} — {item['reason']}")
        for key, item in (lead.meta.get("bonus") or {}).items():
            if item.get("points"):
                lines.append(f"- bonus {key}: +{item['points']}")
        if lead.meta.get("risks"):
            lines.append(self._t("Riesgos:", "Risks:") + f" {lead.meta['risks']}")
        if lead.url:
            if invited:
                lines.append(
                    self._t(
                        f"Responde la invitación en {label}",
                        f"Reply to the invitation on {label}",
                    )
                    + f": {lead.url}"
                )
            elif self.portals.applies_outside(lead.source):
                lines.append(self._t("Postula aquí:", "Apply here:") + f" {lead.url}")
            elif self.portals.submitter(lead.source) is not None:
                lines.append(self._t("Proyecto:", "Project:") + f" {lead.url}")
            else:
                lines.append(str(lead.url))
        if lead.cover_letter:
            lines.append("")
            if lead.meta.get("draft_fallback_provider"):
                lines.append(self._t("Borrador de respaldo", "Fallback draft"))
            lines.append(self._t("Borrador:", "Draft:"))
            lines.append(lead.cover_letter)
        return "\n".join(lines)

    async def redeliver_cards(self) -> list[Lead]:
        now = self.clock()
        since = now - CARD_REDELIVERY_WINDOW
        until = now - CARD_REDELIVERY_GRACE
        if self._search_lock.locked():
            pending = self.db.carded_leads_without_message(since, until)
            logger.info(
                "búsqueda en curso; se omite el reenvío de tarjetas lead_ids=%s",
                [lead.id for lead in pending],
            )
            return []
        async with self._search_lock:
            pending = self.db.carded_leads_without_message(since, until)
            sent: list[Lead] = []
            for lead in pending:
                fresh = self.db.get_lead(lead.id)
                if fresh is None or fresh.status != "carded":
                    continue
                if self.db.lead_has_message(fresh.id) and not fresh.meta.get(
                    "invite_card_pending"
                ):
                    continue
                try:
                    await self._send_card(fresh)
                except Exception:  # noqa: BLE001
                    logger.exception("no se pudo reenviar la tarjeta lead=%s", fresh.id)
                    continue
                sent.append(fresh)
            return sent
