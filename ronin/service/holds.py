"""Motivos para retener un envío o pedir revisión."""

from __future__ import annotations

from ..jobs import (
    has_unknown_openings,
    is_job_filled,
    is_stated,
    proposal_lower_bound,
    stated_range,
)
from ..models import Lead
from ..posting_rules import clean_text
from ..rubric import _client_criterion, has_client_history
from .common import _DETAIL_LABELS


class HoldsMixin:
    def _client_signals(self, lead: Lead) -> bool:
        return self.portals.traits(lead.source).client_signals

    def _portal_checks(self, source: str) -> bool:
        """True si ese portal envía solo y el dueño pidió comprobar antes.

        Upwork no pasa por aquí: no declara SUBMIT y ya comprueba por sus rasgos.
        """
        if not (self.settings.auto_send and self.settings.auto_send_checks):
            return False
        portal = self.portals.submitter(source)
        return portal is not None and self._portal_send_enabled(portal.info)

    def _posting_rules(self, source: str) -> bool:
        """True si el borrador responde también lo que pide el anuncio."""
        return self.portals.traits(source).posting_rules or self._portal_checks(source)

    def _is_priority(self, lead: Lead) -> bool:
        return lead.score is not None and lead.score >= self.rubric.decisions.get(
            "priority_min", 75
        )

    def _auto_send_floor_failure(self, lead: Lead) -> str | None:
        english = self.settings.ui_language == "en"
        labels = (
            {"autonomy": "autonomy", "fit": "fit", "client": "client"}
            if english
            else {"autonomy": "autonomía", "fit": "encaje", "client": "cliente"}
        )
        breakdown = lead.meta.get("breakdown") or {}
        failed: list[str] = []
        for key, floor in self.rubric.auto_send_floors.items():
            if key == "client" and not self._client_signals(lead):
                continue
            item = breakdown.get(key)
            if not isinstance(item, dict):
                continue
            points = item.get("points")
            if not isinstance(points, (int, float)):
                continue
            if points < floor:
                failed.append(f"{labels.get(key, key)} {points:g}/{floor}")
        if not failed:
            return None
        prefix = (
            "Auto-send floor not met: "
            if english
            else "Piso de autoenvío no cumplido: "
        )
        return prefix + ", ".join(failed)

    def _source_auto_send_allowed(self, lead: Lead) -> bool:
        if not self.settings.auto_send:
            return False
        # Segunda barrera: otro llamador puede no mirar las retenciones antes.
        if self._auto_send_hold(lead):
            return False
        portal = self.portals.submitter(lead.source)
        return portal is None or self._portal_send_enabled(portal.info)

    def _auto_send_proposals_below(self) -> int:
        raw = self.rubric.filters.get("auto_send_proposals_below", 20)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 20

    def _checks_hiring(self, lead: Lead) -> bool:
        return self._client_signals(lead) or self._portal_checks(lead.source)

    def _known_proposals(self, lead: Lead) -> int | None:
        """Las propuestas que ya tiene el anuncio, al menos; None si no se sabe."""
        job = lead.meta.get("job")
        if not isinstance(job, dict):
            return None
        if self._portal_checks(lead.source):
            return self._stated_proposals(job)
        return proposal_lower_bound(job.get("proposals_tier"))

    @staticmethod
    def _stated_counts(job: dict) -> dict:
        stated = job.get("stated_counts")
        return stated if isinstance(stated, dict) else {}

    def _stated_proposals(self, job: dict) -> int | None:
        """La cuenta más alta que da el portal; None si podría llegar al tope.

        Un dato ilegible o demasiado abierto («Less than 50») no cuenta como bajo.
        """
        count = self._stated_counts(job).get("bid_count", job.get("bid_count"))
        stated = [v for v in (count, job.get("proposals_tier")) if is_stated(v)]
        ranges = [stated_range(value) for value in stated]
        readable = [item for item in ranges if item is not None]
        if not readable:
            return None
        limit = self._auto_send_proposals_below()
        lower = max(low for low, _high in readable)
        if lower >= limit:
            return lower
        tops = [high for _low, high in readable if high is not None]
        if len(readable) < len(ranges) or not tops:
            return None
        # Si los dos datos se contradicen, decide el más alto.
        top = min(tops) if min(tops) >= lower else max(tops)
        open_ended = len(tops) < len(readable) and min(tops) < lower
        return None if open_ended or top >= limit else lower

    def _crowded_hold(self, lead: Lead) -> bool:
        if not self._checks_hiring(lead):
            return False
        lower = self._known_proposals(lead)
        return lower is not None and lower >= self._auto_send_proposals_below()

    def _crowded_unknown_hold(self, lead: Lead) -> bool:
        return self._portal_checks(lead.source) and self._known_proposals(lead) is None

    def _client_hold(self, lead: Lead) -> str | None:
        """Por qué no basta lo que el portal dice del cliente.

        Con historial valen los puntos y el piso de Upwork. Sin él, el portal
        tiene que decir que el pago está verificado.
        """
        # Con `client_signals`, el piso del cliente ya se mira con el puntaje.
        if not self._portal_checks(lead.source) or self._client_signals(lead):
            return None
        floor = self.rubric.auto_send_floors.get("client", 0)
        if floor <= 0:
            return None
        job = lead.meta.get("job")
        record = job.get("client_record") if isinstance(job, dict) else None
        if not isinstance(record, dict):
            record = {}
        if has_client_history(record):
            points, _reason = _client_criterion(job, self.rubric, True)
            return "client_floor" if points < floor else None
        verified = record.get("payment_verified")
        if verified is False:
            return "client_unverified"
        # La búsqueda pudo pedir solo clientes con el pago verificado; vale si el
        # anuncio no dice nada, no si lo que dice no se entiende.
        if verified is None:
            verified = lead.meta.get("payment_verified")
        return None if verified is True else "client_unknown"

    def _hired(self, lead: Lead, job: dict) -> int | None:
        """Cuántos contrató; si la búsqueda y el detalle difieren, el mayor."""
        hired = self._stated_counts(job).get("total_hired")
        if not self._portal_checks(lead.source) or not isinstance(hired, list):
            return job.get("total_hired")
        ranges = [stated_range(value) for value in hired]
        # Lo que no es un número exacto lo retiene `_hired_unknown_hold`.
        exact = [item[0] for item in ranges if item and item[0] == item[1]]
        return max(exact, default=None)

    def _filled_hold(self, lead: Lead) -> bool:
        if not self._checks_hiring(lead):
            return False
        job = lead.meta.get("job")
        if not isinstance(job, dict):
            return False
        return is_job_filled(self._hired(lead, job), job.get("persons_to_hire"))

    def _hired_unknown_openings_hold(self, lead: Lead) -> bool:
        if not self._checks_hiring(lead):
            return False
        job = lead.meta.get("job")
        if not isinstance(job, dict):
            return False
        return has_unknown_openings(self._hired(lead, job), job.get("persons_to_hire"))

    def _hired_unknown_hold(self, lead: Lead) -> bool:
        """True si el portal dice algo de contrataciones que no se entiende."""
        job = lead.meta.get("job")
        if not self._portal_checks(lead.source) or not isinstance(job, dict):
            return False
        hired = self._stated_counts(job).get("total_hired")
        values = hired if isinstance(hired, list) else [job.get("total_hired")]
        for value in values:
            if is_stated(value):
                counted = stated_range(value)
                if counted is None or counted[0] != counted[1]:
                    return True
        return False

    def _core_experience(self, lead: Lead) -> dict | None:
        value = lead.meta.get("core_experience")
        return value if isinstance(value, dict) else None

    def _core_experience_holds(self, lead: Lead) -> bool:
        if not self._posting_rules(lead.source) or "core_experience" not in lead.meta:
            return False
        value = lead.meta.get("core_experience")
        if not isinstance(value, dict):
            return True
        if value.get("unchecked") is True:
            return True
        return value.get("missing") is not False

    def _selection_holds(self, lead: Lead) -> list[str]:
        holds: list[str] = []
        if self._opening_holds(lead):
            holds.append("opening")
        if self._requested_details_holds(lead):
            holds.append("requested_details")
        if self._crowded_hold(lead):
            holds.append("crowded")
        if self._filled_hold(lead):
            holds.append("filled")
        if self._hired_unknown_openings_hold(lead):
            holds.append("hired_unknown_openings")
        if self._core_experience_holds(lead):
            holds.append("core_experience")
        if self._crowded_unknown_hold(lead):
            holds.append("crowded_unknown")
        if self._hired_unknown_hold(lead):
            holds.append("hired_unknown")
        if client := self._client_hold(lead):
            holds.append(client)
        return holds

    def _auto_send_hold(self, lead: Lead) -> str | None:
        if lead.meta.get("ai_line_missing"):
            return "ai_line_missing"
        # Va antes que el contacto quitado: siempre llegan juntos y este dice más.
        if lead.meta.get("answers_dropped"):
            return "answers_dropped"
        if lead.meta.get("contact_removed"):
            return "contact_removed"
        if lead.meta.get("portal_data_hold"):
            return "portal_data"
        holds = self._selection_holds(lead)
        return holds[0] if holds else None

    def _checks_off_advice(self, lead: Lead) -> str | None:
        """Cómo dejar de exigir un dato que el portal no dio."""
        if not any(hold.endswith("_unknown") for hold in self._selection_holds(lead)):
            return None
        return self._t(
            "Para no exigir ese dato, pon `proposal.auto_send_checks: false` en "
            "ronin.yaml y reinicia Ronin.",
            "To stop requiring that datum, set `proposal.auto_send_checks: false` in "
            "ronin.yaml and restart Ronin.",
        )

    def _portal_check_reason(self, hold: str, lead: Lead) -> str | None:
        """El motivo de una retención de `proposal.auto_send_checks`, sin punto."""
        if hold == "crowded_unknown":
            return self._t(
                "El portal no dice cuántas propuestas tiene el anuncio",
                "The portal does not say how many proposals the posting has",
            )
        if hold == "hired_unknown":
            return self._t(
                "No entiendo lo que el portal dice de cuántos contrató el cliente",
                "I cannot read what the portal says about how many people the "
                "client hired",
            )
        job = lead.meta.get("job")
        record = job.get("client_record") if isinstance(job, dict) else None
        if hold == "client_unknown" and (
            isinstance(record, dict) and record.get("payment_verified") is not None
        ):
            return self._t(
                "No entiendo lo que el portal dice del pago del cliente; no "
                "significa que sea malo",
                "I cannot read what the portal says about the client's payment; it "
                "does not mean the client is bad",
            )
        if hold == "client_unknown":
            return self._t(
                "El portal no dio datos para comprobar al cliente; no significa "
                "que sea malo",
                "The portal gave no data to check the client; it does not mean "
                "the client is bad",
            )
        if hold == "client_unverified":
            return self._t(
                "El portal dice que el cliente no tiene el pago verificado",
                "The portal says the client's payment is not verified",
            )
        if hold == "client_floor":
            return self._t(
                "El historial del cliente no llega al piso de autoenvío",
                "The client's history does not reach the auto-send floor",
            )
        return None

    def _portal_check_message(self, hold: str, lead: Lead) -> str | None:
        reason = self._portal_check_reason(hold, lead)
        advice = self._checks_off_advice(lead) if reason else None
        return f"{reason}. {advice[:-1]}" if advice else reason

    def _prepare_hold_message(self, hold: str, lead: Lead) -> str:
        if reason := self._portal_check_message(hold, lead):
            return self._t(
                f"{reason}. Revisa la carta y prepara el envío a mano",
                f"{reason}. Review the letter and prepare the proposal manually",
            )
        if hold == "ai_line_missing":
            return self._t(
                "la carta quedó sin el aviso de que usas IA; agrégalo como última "
                "línea o prepara el envío a mano",
                "the letter has no line saying that you use AI; add it as the last "
                "line or prepare the proposal manually",
            )
        if hold == "answers_dropped":
            return self._t(
                "falta la respuesta a una pregunta del cliente; revisa la carta y "
                "prepara el envío a mano",
                "the answer to a question from the client is missing; review the "
                "letter and prepare the proposal manually",
            )
        if hold == "contact_removed":
            return self._t(
                "el borrador tuvo datos de contacto quitados; revísalo y "
                "prepara el envío a mano",
                "contact data was removed from the draft; review it and "
                "prepare the proposal manually",
            )
        if hold == "portal_data":
            return self._t(
                "el portal dio datos que no pude usar; revisa la tarjeta y "
                "prepara el envío a mano",
                "the portal gave data I could not use; review the card and "
                "prepare the proposal manually",
            )
        if hold == "opening":
            return self._t(
                "la publicación pide una frase que no puedo añadir sola; "
                "revisa la carta y prepara el envío a mano",
                "the posting asks for a phrase I cannot add on my own; "
                "review the letter and prepare the proposal manually",
            )
        if hold == "requested_details":
            return self._t(
                "el anuncio pide datos que no pude confirmar en la carta; "
                "revisa la carta y prepara el envío a mano",
                "the posting asks for details I could not confirm in the "
                "letter; review the letter and prepare the proposal manually",
            )
        if hold == "crowded":
            return self._t(
                "el anuncio ya tiene muchas propuestas; revisa la carta y "
                "prepara el envío a mano",
                "the posting already has many proposals; review the letter "
                "and prepare the proposal manually",
            )
        if hold == "filled":
            return self._t(
                "el cliente ya contrató para este anuncio; revisa la carta y "
                "prepara el envío a mano",
                "the client already hired for this posting; review the letter "
                "and prepare the proposal manually",
            )
        if hold == "hired_unknown_openings":
            return self._t(
                "el cliente ya contrató a alguien y no sé si quedan cupos; "
                "revisa la carta y prepara el envío a mano",
                "the client already hired someone and I cannot tell whether "
                "openings remain; review the letter and prepare the proposal "
                "manually",
            )
        return self._t(
            "quizá el perfil no cubre la experiencia central que pide el "
            "anuncio; revisa la carta y prepara el envío a mano",
            "the profile may not cover the main experience the posting asks "
            "for; review the letter and prepare the proposal manually",
        )

    def _confirm_hold_message(self, hold: str, lead: Lead) -> str:
        if reason := self._portal_check_message(hold, lead):
            return self._t(
                f"{reason}. Revisa la carta y confírmala a mano. No se envía sola.",
                f"{reason}. Review the letter and confirm it manually. It is not "
                "sent automatically.",
            )
        if hold == "ai_line_missing":
            return self._t(
                "La carta quedó sin el aviso de que usas IA; agrégalo como última "
                "línea o confírmala a mano. No se envía sola.",
                "The letter has no line saying that you use AI; add it as the last "
                "line or confirm it manually. It is not sent automatically.",
            )
        if hold == "answers_dropped":
            return self._t(
                "Falta la respuesta a una pregunta del cliente; revisa la carta y "
                "confírmala a mano. No se envía sola.",
                "The answer to a question from the client is missing; review the "
                "letter and confirm it manually. It is not sent automatically.",
            )
        if hold == "contact_removed":
            return self._t(
                "Ese borrador tuvo datos de contacto quitados; revisa el "
                "texto y confírmalo a mano. No se envía solo.",
                "Contact data was removed from that draft; review the text "
                "and confirm it manually. It is not sent automatically.",
            )
        if hold == "portal_data":
            return self._t(
                "El portal dio datos que no pude usar; revisa la vista previa "
                "y confírmala a mano. No se envía sola.",
                "The portal gave data I could not use; review the preview and "
                "confirm it manually. It is not sent automatically.",
            )
        if hold == "opening":
            return self._t(
                "La publicación pide una frase que no puedo añadir sola; "
                "revisa la carta y confírmala a mano. No se envía sola.",
                "The posting asks for a phrase I cannot add on my own; "
                "review the letter and confirm it manually. It is not sent "
                "automatically.",
            )
        if hold == "requested_details":
            return self._t(
                "El anuncio pide datos que no pude confirmar en la carta; "
                "revisa la carta y confírmala a mano. No se envía sola.",
                "The posting asks for details I could not confirm in the "
                "letter; review the letter and confirm it manually. It is "
                "not sent automatically.",
            )
        if hold == "crowded":
            return self._t(
                "El anuncio ya tiene muchas propuestas; revisa la carta y "
                "confírmala a mano. No se envía sola.",
                "The posting already has many proposals; review the letter "
                "and confirm it manually. It is not sent automatically.",
            )
        if hold == "filled":
            return self._t(
                "El cliente ya contrató para este anuncio; revisa la carta y "
                "confírmala a mano. No se envía sola.",
                "The client already hired for this posting; review the letter "
                "and confirm it manually. It is not sent automatically.",
            )
        if hold == "hired_unknown_openings":
            return self._t(
                "El cliente ya contrató a alguien y no sé si quedan cupos; "
                "revisa la carta y confírmala a mano. No se envía sola.",
                "The client already hired someone and I cannot tell whether "
                "openings remain; review the letter and confirm it manually. "
                "It is not sent automatically.",
            )
        return self._t(
            "Quizá el perfil no cubre la experiencia central que pide el "
            "anuncio; revisa la carta y confírmala a mano. No se envía sola.",
            "The profile may not cover the main experience the posting asks "
            "for; review the letter and confirm it manually. It is not sent "
            "automatically.",
        )

    @staticmethod
    def _opening_rule(lead: Lead) -> dict[str, str] | None:
        rule = lead.meta.get("opening_rule")
        return rule if isinstance(rule, dict) else None

    def _opening_phrase(self, lead: Lead) -> str | None:
        rule = self._opening_rule(lead)
        if rule is None or rule.get("kind") != "insert":
            return None
        phrase = rule.get("phrase")
        return str(phrase) if phrase else None

    def _opening_holds(self, lead: Lead) -> bool:
        rule = self._opening_rule(lead)
        return bool(rule and rule.get("kind") == "hold")

    @staticmethod
    def _requested_details(lead: Lead) -> list[dict[str, str]]:
        raw = lead.meta.get("requested_details")
        if not isinstance(raw, list):
            return []
        details: list[dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            quote = item.get("quote")
            if (
                isinstance(kind, str)
                and kind in _DETAIL_LABELS
                and isinstance(quote, str)
            ):
                cleaned = clean_text(quote)
                if cleaned:
                    details.append({"kind": kind, "quote": cleaned})
        return details

    def _requested_details_holds(self, lead: Lead) -> bool:
        return bool(self._requested_details(lead))
