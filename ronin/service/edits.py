"""Descarte y edición de un borrador."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from ..models import Lead, StateError
from ..posting_rules import starts_with_phrase, strip_leading_phrase
from ..rubric import find_contact
from ..rules.contact_text import contact_in_english
from ..rules.letter_language import (
    ai_line_for,
    lacks_ai_line,
    letter_language,
    mentions_ai,
    spanish_texts,
    strip_ai_line,
    with_ai_line,
    without_ai_lines,
)
from ..terms import rescale_milestones
from .common import ServiceError, _format_amount

DiscardOutcome = Literal["discarded", "already_discarded", "protected"]


@dataclass(frozen=True)
class DiscardResult:
    lead: Lead
    outcome: DiscardOutcome


def _last_line(text: str) -> str:
    return text.strip().rpartition("\n")[2].strip()


class EditsMixin:
    async def discard(self, lead_id: int) -> DiscardResult:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        if lead.status == "discarded":
            return DiscardResult(lead, "already_discarded")
        if lead.status in {"sent", "sending", "send_unknown"}:
            return DiscardResult(lead, "protected")
        try:
            self.db.set_status(lead, "discarded")
        except StateError as exc:
            raise ServiceError(
                self._t(
                    f"no se puede descartar un lead en estado {lead.status}",
                    f"cannot discard a lead in status {lead.status}",
                )
            ) from exc
        return DiscardResult(lead, "discarded")

    async def apply_edit(self, lead_id: int, text: str) -> Lead:
        lead = self.db.get_lead(lead_id)
        if lead is None:
            raise ServiceError(self._t("lead inexistente", "lead does not exist"))
        amount_words = "monto|amount" if self.settings.ui_language == "en" else "monto"
        amount_match = re.fullmatch(
            rf"\s*(?:{amount_words})\s+([0-9]+(?:[.,][0-9]+)?)\s*", text, re.I
        )
        if amount_match:
            lead.charged_amount = float(amount_match.group(1).replace(",", "."))
            rescaled = self._rescale_lead_milestones(lead)
            invalidated = self._invalidate_preview(lead)
            if not invalidated:
                self.db.update_lead(lead)
            message = (
                self._t("Monto actualizado a", "Amount updated to")
                + f" {_format_amount(lead.charged_amount)}."
            )
            if rescaled:
                message += " " + self._t(
                    "Milestones reescalados.", "Milestones rescaled."
                )
            message += self._invalidated_note(invalidated)
            await self.notifier.send(
                message, buttons=self._invalidate_buttons(lead, invalidated)
            )
            return lead
        self._replace_letter(lead, text)
        invalidated = self._invalidate_preview(lead)
        if not invalidated:
            self.db.update_lead(lead)
        message = self._t("Borrador actualizado.", "Draft updated.")
        phrase = self._opening_phrase(lead)
        if phrase and not starts_with_phrase(lead.cover_letter or "", phrase):
            shown = self._escape_markdown(phrase)
            message += " " + self._t(
                f"La publicación pide empezar con «{shown}» y la carta no lo incluye.",
                f"The posting asks to start with “{shown}” and the letter "
                "does not include it.",
            )
        requested_line = self._requested_details_line(lead)
        if requested_line:
            message += " " + requested_line
        message += self._ai_line_note(lead, text)
        message += self._invalidated_note(invalidated)
        await self.notifier.send(
            message, buttons=self._invalidate_buttons(lead, invalidated)
        )
        return lead

    def _invalidate_preview(self, lead: Lead) -> bool:
        if lead.status != "preview_ready":
            return False
        lead.preview_id = None
        lead.preview = {}
        self.db.set_status(lead, "carded")
        return True

    def _invalidated_note(self, invalidated: bool) -> str:
        if not invalidated:
            return ""
        return " " + self._t(
            "La vista previa anterior ya no sirve; prepara la propuesta de nuevo.",
            "The previous preview is stale; prepare the proposal again.",
        )

    def _invalidate_buttons(
        self, lead: Lead, invalidated: bool
    ) -> list[list[tuple[str, str]]] | None:
        if not invalidated:
            return None
        return [[(self._t("Preparar envío", "Prepare proposal"), f"prepare:{lead.id}")]]

    def _rescale_lead_milestones(self, lead: Lead) -> bool:
        if not lead.milestones or lead.charged_amount is None:
            return False
        total = round(
            sum(float(item.get("amount") or 0) for item in lead.milestones), 2
        )
        if total == round(float(lead.charged_amount), 2):
            return False
        lead.milestones = rescale_milestones(
            lead.milestones,
            lead.charged_amount,
            spanish=self._letter_in_spanish(lead),
        )
        return True

    @staticmethod
    def _own_ai_line(lead: Lead | None) -> str:
        """La línea de IA que el modelo escribió en el idioma de la carta, o vacío."""
        return str(lead.meta.get("letter_ai_line") or "") if lead is not None else ""

    def _letter_in_spanish(self, lead: Lead) -> bool | None:
        """None si la carta no está en español ni en inglés."""
        written = self._own_ai_line(lead)
        letter = self._language_sample(lead.cover_letter or "", lead)
        return spanish_texts(letter, written=bool(written))

    def _language_sample(self, text: str, lead: Lead | None) -> str:
        """Lo que dice el idioma de la carta: una línea de IA en inglés no cuenta.

        En una carta en español o inglés solo se quita la del final.
        """
        configured, written = self.settings.ai_line, self._own_ai_line(lead)
        body = strip_ai_line(text, configured, written)
        bare = without_ai_lines(text, configured, written).strip()
        if bare and (
            self._was_in_other_language(lead)
            or letter_language(bare) not in ("es", "en", None)
        ):
            return bare
        return body

    def _was_in_other_language(self, lead: Lead | None) -> bool:
        return lead is not None and bool(
            self._own_ai_line(lead) or lead.meta.get("ai_line_missing")
        )

    def _lead_contact_links(self, lead: Lead | None) -> tuple[list[str], list[str]]:
        if lead is None or not self.portals.traits(lead.source).posting_rules:
            return [], []
        allowed = list(self.settings.proposal_allowed_links)
        posting_links = (lead.meta.get("job") or {}).get("posting_links") or []
        return allowed, list(posting_links)

    def _replace_letter(
        self, lead: Lead, text: str, *, opening: str | None = None
    ) -> None:
        """Cambia la carta por la del dueño y anota si lleva el aviso de IA."""
        letter = self._letter_with_ai_line(text, lead, opening=opening)
        lead.cover_letter = letter
        lead.meta.pop("contact_removed", None)
        self._mark_ai_line(lead, letter)

    def _ai_line_note(self, lead: Lead, typed: str) -> str:
        """Qué decir del aviso de IA tras un cambio; `typed` es la carta que llegó."""
        if warning := self._ai_line_missing_line(lead):
            return " " + warning
        written = self._own_ai_line(lead)
        if (
            not typed.strip()
            or not lacks_ai_line(typed, self.settings.ai_line, written)
            or self._letter_in_spanish(lead) is not None
        ):
            return ""
        return " " + self._t(
            "Volví a poner la línea que dice que usas IA. Para usar otra, "
            "escríbela al final de la carta.",
            "I put back the line saying that you use AI. To use another one, "
            "write it at the end of the letter.",
        )

    def _ai_line_marker(self, text: str, body: str, lead: Lead | None) -> str:
        """La línea de IA que va al final de `body`, que es `text` sin la que traía.

        En español e inglés siempre va la del programa. En otro idioma lo que escribe
        el dueño queda como está, y solo vuelve la del programa si nada más la borró.
        """
        configured, written = self.settings.ai_line, self._own_ai_line(lead)
        sample = self._language_sample(text, lead)
        marker = ai_line_for(sample, configured, written)
        other = spanish_texts(sample, written=bool(written)) is None
        if self._was_in_other_language(lead):
            # No lo cambia una carta corta ni un aviso propio en inglés al final.
            start = sample
            if mentions_ai(_last_line(sample)):
                start = sample.rpartition("\n")[0].strip() or sample
            other = other or letter_language(start) not in ("es", "en")
        if not other:
            return marker
        if kept := text.strip()[len(body) :].strip():
            return kept
        before = (lead.cover_letter or "").strip() if lead is not None else ""
        if (
            marker
            and lacks_ai_line(body, configured, written)
            and before.endswith(marker)
            and _last_line(before[: -len(marker)]) == _last_line(body)
        ):
            return marker
        return ""

    def _letter_with_ai_line(
        self,
        text: str,
        lead: Lead | None = None,
        *,
        opening: str | None = None,
    ) -> str:
        written = self._own_ai_line(lead)
        body = strip_ai_line(text, self.settings.ai_line, written)
        marker = self._ai_line_marker(text, body, lead)
        if opening:
            body = strip_leading_phrase(body, opening).strip()
        if not body:
            raise ServiceError(
                self._t("la carta no puede quedar vacía", "the letter cannot be empty")
            )
        expected = opening
        if expected is None and lead is not None:
            expected = self._opening_phrase(lead)
        if expected and not strip_leading_phrase(body, expected).strip():
            raise ServiceError(
                self._t("la carta no puede quedar vacía", "the letter cannot be empty")
            )
        allowed, posting_links = self._lead_contact_links(lead)
        hit = find_contact(
            body,
            allowed,
            posting_links=posting_links,
            site=self._site(lead.source if lead is not None else ""),
        )
        if hit:
            raise ServiceError(
                self._t(
                    f"la carta contiene {hit}",
                    f"the letter contains {contact_in_english(hit)}",
                )
            )
        full = with_ai_line(body, marker)
        if opening:
            full = f"{opening}\n\n{full}"
        if len(full) >= 5000:
            raise ServiceError(
                self._t(
                    "la carta final supera 5000 caracteres",
                    "the final letter exceeds 5000 characters",
                )
            )
        return full
