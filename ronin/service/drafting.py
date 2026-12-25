"""Redacción y validación de borradores."""

from __future__ import annotations

import copy
import json
from typing import Any

from ..errors import english
from ..llm import LlmError
from ..models import Lead
from ..owner import POSTING_LANGUAGE
from ..portals.base import Portal
from ..portals.registry import CORE_META_KEYS
from ..posting_rules import (
    resolve_core_experience,
    resolve_opening,
    resolve_requested_details,
)
from ..rubric import (
    DraftContactError,
    DraftLengthError,
    DraftUnusableError,
    RubricError,
    _short_fragment,
    posting_permitted_links,
    remove_blocked_sentences,
    validate_draft,
    validate_email_draft,
)
from ..rules.letter_language import (
    count_words,
    empty_answer,
    lacks_ai_line,
    may_need_other_texts,
    other_texts,
    other_texts_request,
    spanish_texts,
    strip_ai_line,
)
from ..rules.links import Site
from .common import json_safe, logger, portal_guard

_AMOUNT_LIMIT = 1e12


class DraftingMixin:
    def _record_draft_provider(self, lead: Lead, provider: str | None) -> None:
        if provider:
            lead.meta["draft_fallback_provider"] = provider
        else:
            lead.meta.pop("draft_fallback_provider", None)

    @staticmethod
    def _draft_posting(job: dict) -> str:
        parts = [str(job.get("description") or "")]
        for question in job.get("screening_questions") or []:
            parts.append(str(question))
        return "\n".join(parts)

    def _other_texts_reason(self, job: dict, lead: Lead) -> dict[str, str]:
        """El pedido de los textos del programa, si la carta puede ir en otro idioma."""
        owner = self.settings.owner
        # Sin `owner:` las cartas van en inglés o en español (ronin/compat.py).
        if owner is None:
            return {}
        fixed = owner.letter_language
        posting = f"{job.get('title') or ''}\n{job.get('description') or ''}"
        if not may_need_other_texts(
            posting, None if fixed == POSTING_LANGUAGE else fixed, owner.languages
        ):
            return {}
        site = self._site(lead.source).label
        return {"program_texts": other_texts_request(self.settings.ai_line, site)}

    def _keep_ai_line(self, lead: Lead, data: dict, letter: str) -> None:
        """Guarda la línea que escribió el modelo, para cuando se edite la carta."""
        line = other_texts(data, self.settings.ai_line).get("ai_line")
        if line and letter.endswith(line):
            lead.meta["letter_ai_line"] = line
        else:
            lead.meta.pop("letter_ai_line", None)
        self._mark_ai_line(lead, letter)

    def _mark_ai_line(self, lead: Lead, letter: str) -> None:
        """Anota si la carta quedó sin la línea de IA: así no se envía sola."""
        written = str(lead.meta.get("letter_ai_line") or "")
        if lacks_ai_line(letter, self.settings.ai_line, written):
            lead.meta["ai_line_missing"] = True
        else:
            lead.meta.pop("ai_line_missing", None)

    def _resolve_draft_opening(
        self, lead: Lead, job: dict, data: dict, provider: str | None
    ) -> str | None:
        if not self._posting_rules(lead.source):
            lead.meta.pop("opening_rule", None)
            return None
        trusted = provider is None
        request = data.get("opening_request") if isinstance(data, dict) else None
        rule = resolve_opening(request, self._draft_posting(job), trusted)
        if rule is None:
            lead.meta.pop("opening_rule", None)
            return None
        opening: dict[str, str] = {"kind": rule.kind}
        if rule.phrase:
            opening["phrase"] = rule.phrase
        if rule.hold_kind:
            opening["hold_kind"] = rule.hold_kind
        lead.meta["opening_rule"] = opening
        return rule.phrase if rule.kind == "insert" else None

    def _resolve_draft_requested_details(
        self,
        lead: Lead,
        job: dict,
        data: dict,
        provider: str | None,
        cover_letter: str,
    ) -> None:
        if not self._posting_rules(lead.source):
            lead.meta.pop("requested_details", None)
            return
        trusted = provider is None
        request = data.get("requested_details") if isinstance(data, dict) else None
        missing = resolve_requested_details(
            request,
            str(job.get("description") or ""),
            cover_letter,
            trusted,
        )
        if missing:
            lead.meta["requested_details"] = [
                {"kind": item.kind, "quote": item.quote} for item in missing
            ]
        else:
            lead.meta.pop("requested_details", None)

    def _resolve_draft_core_experience(self, lead: Lead, job: dict, data: dict) -> None:
        if not self._posting_rules(lead.source):
            lead.meta.pop("core_experience", None)
            return
        request = data.get("core_experience") if isinstance(data, dict) else None
        rule = resolve_core_experience(
            request,
            str(job.get("description") or ""),
        )
        if rule is None:
            lead.meta.pop("core_experience", None)
            return
        stored: dict[str, Any] = {"missing": True}
        if rule.unchecked:
            stored["unchecked"] = True
        else:
            if rule.skill:
                stored["skill"] = rule.skill
            if rule.quote:
                stored["quote"] = rule.quote
        lead.meta["core_experience"] = stored

    def _decide_amount(
        self,
        job: dict,
        scored: dict,
        *,
        llm_amount: float | None = None,
        source: str | None = None,
        lane: bool = False,
    ) -> tuple[int | None, str, bool]:
        """El monto del portal; None si falló o dio algo que no se puede guardar."""
        portal = self.portals.get(source or "") or Portal
        rate_min = float(self.rubric.filters.get("hourly_rate_min", 25))
        try:
            with portal_guard():
                amount, reason, small = portal.amount(
                    copy.deepcopy(job),
                    scored.get("estimated_hours"),
                    copy.deepcopy(self.rubric.pricing),
                    rate_min=rate_min,
                    llm_amount=llm_amount,
                    language=self.settings.ui_language,
                    lane=lane,
                )
                if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                    raise TypeError("el monto no es un número")
                if not 0 <= amount < _AMOUNT_LIMIT:
                    raise ValueError("monto fuera de rango")
                reason.encode()
                return amount, reason, bool(small)
        except Exception as exc:  # noqa: BLE001
            self._log_unusable(source, "amount", exc)
            return None, "", False

    @staticmethod
    def _log_unusable(source: str | None, method: str, exc: Exception) -> None:
        logger.warning(
            "portal %s: %s() no sirve tipo=%s", source, method, type(exc).__name__
        )

    def _add_portal_meta(self, lead: Lead, job: dict, scored: dict) -> None:
        """Suma los datos del portal sin tocar los del núcleo.

        Si trae una clave del núcleo o no se puede guardar, se ignora y el lead
        espera una revisión. También si `amount()` no dio un monto.
        """
        portal = self.portals.get(lead.source) or Portal
        lead.meta.pop("portal_data_hold", None)
        if lead.charged_amount is None:
            lead.meta["portal_data_hold"] = True
        own: dict[str, Any] = {}
        try:
            with portal_guard():
                given = portal.draft_meta(
                    copy.deepcopy(job), scored.get("estimated_hours")
                )
                if not isinstance(given, dict):
                    raise TypeError("draft_meta() no devolvió un dict")
                text = json.dumps(given, ensure_ascii=False, allow_nan=False)
                text.encode()
                own = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            self._log_unusable(lead.source, "draft_meta", exc)
            lead.meta["portal_data_hold"] = True
        taken = sorted(CORE_META_KEYS & own.keys())
        if taken:
            logger.warning(
                "portal %s: draft_meta() trae claves del núcleo lead=%s claves=%s",
                lead.source,
                lead.id,
                ",".join(taken),
            )
            own = {key: value for key, value in own.items() if key not in taken}
            lead.meta["portal_data_hold"] = True
        lead.meta.update(own)

    def _store_rejected_draft(
        self,
        lead: Lead,
        attempt: int,
        data: Any,
        *,
        kind: str,
        reason: str | None = None,
        fragment: str | None = None,
    ) -> None:
        if lead.id is None:
            return
        try:
            text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
            blob = self.crypto.encrypt(text)
            self.db.store_rejected_draft(
                lead.id,
                attempt,
                kind,
                reason,
                fragment,
                blob,
                self.clock(),
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "no pude guardar el borrador rechazado lead=%s intento=%s",
                lead.id,
                attempt,
            )

    def _validate_draft_output(
        self, lead: Lead, attempt: int, data: Any, validate: Any
    ) -> dict:
        try:
            return validate()
        except DraftContactError as exc:
            self._store_rejected_draft(
                lead,
                attempt,
                data,
                kind=exc.kind or "contact",
                reason=self._shown(exc),
                fragment=exc.fragment,
            )
            raise
        except RubricError as exc:
            self._store_rejected_draft(
                lead, attempt, data, kind="validation", reason=self._shown(exc)
            )
            raise
        except Exception as exc:  # noqa: BLE001
            self._store_rejected_draft(
                lead,
                attempt,
                data,
                kind="unexpected",
                reason=str(exc) or type(exc).__name__,
            )
            raise

    async def _draft(
        self,
        job: dict,
        scored: dict,
        lead: Lead,
        *,
        attempt: int = 1,
        lane: bool = False,
        retry_reason: str | None = None,
    ) -> dict:
        if not self.profile:
            raise RubricError(
                "falta el perfil del dueño", "the owner profile is missing"
            )
        lead.meta.pop("opening_rule", None)
        lead.meta.pop("requested_details", None)
        lead.meta.pop("core_experience", None)
        lead.meta.pop("ai_line_missing", None)
        lead.meta.pop("answers_dropped", None)
        reasons = {k: v["reason"] for k, v in scored["breakdown"].items()}
        payload = json_safe(dict(job))
        traits = self.portals.traits(lead.source)
        site = self._site(lead.source)
        if self._posting_rules(lead.source):
            payload["estimated_hours"] = scored.get("estimated_hours")
        if attempt > 1 and not (
            self.portals.applies_outside(lead.source) and lead.contact_email
        ):
            reasons["retry"] = retry_reason or (
                "Máximo 85 palabras, sin datos de contacto."
            )
        reasons.update(self._other_texts_reason(job, lead))
        has_budget = (
            job.get("job_type") == "hourly" or job.get("fixed_amount") is not None
        )
        if has_budget:
            amount, reason, small = self._decide_amount(
                job, scored, source=lead.source, lane=lane
            )
            if amount is not None:
                payload["pricing"] = {
                    "amount": amount,
                    "small_job": small,
                    "reason": reason,
                }
        if self.portals.applies_outside(lead.source) and lead.contact_email:
            return await self._draft_email(payload, reasons, lead, attempt=attempt)
        configured_links, posting_links = self._draft_links(job, lead)
        data, provider = await self._audited_llm(
            "draft",
            "draft",
            self.llm.draft,
            self.profile,
            payload,
            reasons,
            allowed_links=configured_links,
            lead=lead,
        )
        self._record_draft_provider(lead, provider)
        opening_phrase = self._resolve_draft_opening(lead, job, data, provider)

        def build(candidate: dict) -> dict:
            return validate_draft(
                candidate,
                self.settings.ai_line,
                job_type=job.get("job_type"),
                max_words=traits.max_words or None,
                allowed_links=configured_links,
                posting_links=posting_links,
                opening_phrase=opening_phrase,
                site=site,
            )

        try:
            result = self._validate_draft_output(
                lead,
                attempt,
                data,
                lambda: build(data),
            )
        except DraftContactError as exc:
            if attempt < 2:
                raise
            cleaned, removed = self._clean_blocked_draft(
                data, configured_links, posting_links, site, exc
            )
            result = self._validate_draft_output(
                lead,
                attempt,
                cleaned,
                lambda: build(cleaned),
            )
            result["removed"] = removed
            dropped = len(data.get("answers") or []) - len(cleaned["answers"])
            if dropped:
                lead.meta["answers_dropped"] = dropped
        self._resolve_draft_requested_details(
            lead, job, data, provider, result["cover_letter"]
        )
        self._resolve_draft_core_experience(lead, job, data)
        self._keep_ai_line(lead, data, result["cover_letter"])
        return result

    def _clean_blocked_draft(
        self,
        data: dict,
        allowed_links: list[str],
        posting_links: list[str],
        site: Site,
        exc: DraftContactError,
    ) -> tuple[dict, list[dict[str, str]]]:
        removed: list[dict[str, str]] = []
        cover, cover_removed = remove_blocked_sentences(
            str(data.get("cover_letter") or ""),
            allowed_links,
            posting_links=posting_links,
            site=site,
        )
        removed.extend(cover_removed)
        if cover_removed and count_words(cover) < 20:
            raise DraftUnusableError(
                "el borrador solo traía contacto externo "
                f"({exc}); la carta quedaría sin texto útil",
                "the draft only had off-platform contact "
                f"({exc.en}); the letter would be left with no useful text",
                kind=exc.kind,
                fragment=exc.fragment,
            ) from exc
        texts = other_texts(data, self.settings.ai_line)
        body = strip_ai_line(cover, self.settings.ai_line, texts.get("ai_line", ""))
        spanish = spanish_texts(body, written=bool(texts))
        answers: list[dict[str, str]] = []
        for item in data.get("answers") or []:
            if not isinstance(item, dict):
                answers.append(item)
                continue
            answer, answer_removed = remove_blocked_sentences(
                str(item.get("answer") or ""),
                allowed_links,
                posting_links=posting_links,
                site=site,
            )
            removed.extend(answer_removed)
            if not answer.strip():
                if spanish is None:
                    answer = texts.get("empty_answer", "")
                else:
                    answer = empty_answer(site.label, spanish=spanish)
                if not answer:
                    continue
            answers.append({"question": item.get("question"), "answer": answer})
        milestones: list[dict] = []
        proposed = data.get("milestones") or []
        for index, item in enumerate(proposed, start=1):
            if not isinstance(item, dict):
                milestones.append(item)
                continue
            description, milestone_removed = remove_blocked_sentences(
                str(item.get("description") or ""),
                allowed_links,
                posting_links=posting_links,
                site=site,
            )
            removed.extend(milestone_removed)
            if milestone_removed and spanish is None:
                description = description or f"{index}/{len(proposed)}"
            elif milestone_removed:
                description = f"{'Hito' if spanish else 'Milestone'} {index}"
            entry = dict(item)
            entry["description"] = description
            milestones.append(entry)
        cleaned = dict(data)
        cleaned["cover_letter"] = cover
        cleaned["answers"] = answers
        if "milestones" in data:
            cleaned["milestones"] = milestones
        if not removed:
            raise exc
        return cleaned, removed

    def _draft_links(self, job: dict, lead: Lead) -> tuple[list[str], list[str]]:
        if not self.portals.traits(lead.source).posting_rules:
            return [], []
        return list(self.settings.proposal_allowed_links), posting_permitted_links(job)

    def _owner_email(self) -> str | None:
        smtp = self.settings.load_smtp()
        return smtp.sender if smtp is not None else None

    async def _draft_email(
        self,
        payload: dict,
        reasons: dict[str, str],
        lead: Lead,
        *,
        attempt: int = 1,
    ) -> dict:
        data, provider = await self._audited_llm(
            "draft",
            "draft_email",
            self.llm.draft_email,
            self.profile,
            payload,
            reasons,
            allowed_links=self.settings.email_allowed_links,
            lead=lead,
        )
        self._record_draft_provider(lead, provider)

        def build() -> dict:
            validated = validate_email_draft(
                data,
                self.settings.ai_line,
                allowed_links=self.settings.email_allowed_links,
                owner_email=self._owner_email(),
                site=self._site(lead.source),
            )
            return {
                "cover_letter": validated["body"],
                "subject": validated["subject"],
                "answers": [],
                "charged_amount": None,
                "amount_reason": "",
                "estimated_duration": None,
                "link_warning": validated["removed_links"],
            }

        result = self._validate_draft_output(lead, attempt, data, build)
        self._keep_ai_line(lead, data, result["cover_letter"])
        return result

    def _retry_feedback(
        self, exc: DraftContactError | DraftLengthError, source: str
    ) -> str:
        if isinstance(exc, DraftLengthError):
            limit = self.portals.traits(source).max_words
            # Con margen: 85 para el tope de 110.
            target = max(1, limit * 85 // 110)
            return self._t(
                f"La versión anterior superó el límite de {limit} palabras. "
                f"Escribe máximo {target} palabras de cuerpo, sin datos de contacto.",
                f"The previous version exceeded the {limit}-word limit. Write at most "
                f"{target} words of body, with no contact details.",
            )
        kind = exc.kind or "contact"
        fragment = _short_fragment(exc.fragment or "")
        return self._t(
            "La versión anterior incluyó un dato de contacto "
            f"({kind}): «{fragment}». No lo repitas y no propongas "
            f"contacto {self._site(source).outside}.",
            f"The previous version included contact data ({kind}): "
            f"“{fragment}”. Do not repeat it or propose off-platform contact.",
        )

    async def _draft_with_retry(
        self, job: dict, scored: dict, lead: Lead, *, lane: bool = False
    ) -> dict | None:
        first_error: Exception | None = None
        prior_rule = lead.meta.get("opening_rule")
        prior_details = lead.meta.get("requested_details")
        prior_core = lead.meta.get("core_experience")
        try:
            return await self._draft(job, scored, lead, attempt=1, lane=lane)
        except (DraftContactError, DraftLengthError) as exc:
            first_error = exc
        except (LlmError, RubricError) as exc:
            self._restore_opening_rule(lead, prior_rule)
            self._restore_requested_details(lead, prior_details)
            self._restore_core_experience(lead, prior_core)
            await self._draft_failed(lead, exc)
            return None
        except Exception as exc:  # noqa: BLE001
            self._restore_opening_rule(lead, prior_rule)
            self._restore_requested_details(lead, prior_details)
            self._restore_core_experience(lead, prior_core)
            await self._draft_unexpected(lead, exc)
            return None
        try:
            return await self._draft(
                job,
                scored,
                lead,
                attempt=2,
                lane=lane,
                retry_reason=self._retry_feedback(first_error, lead.source),
            )
        except DraftContactError as exc:
            self._restore_opening_rule(lead, prior_rule)
            self._restore_requested_details(lead, prior_details)
            self._restore_core_experience(lead, prior_core)
            self._mark_error(lead, f"LLM draft: {self._shown(exc)}")
            if isinstance(exc, DraftUnusableError):
                notice = self._t(
                    f"El borrador de «{lead.title}» solo traía contacto externo "
                    f"({exc}) y quedaría sin texto útil. Queda en error.",
                    f"The draft for “{lead.title}” only had off-platform contact "
                    f"({exc.en}) and would be left with no useful text. "
                    "It stays in error.",
                )
            else:
                notice = self._t(
                    f"No pude limpiar el borrador de «{lead.title}»: "
                    f"{exc}. Queda en error.",
                    f"Could not clean the draft for “{lead.title}”: "
                    f"{exc.en}. It stays in error.",
                )
            await self.notifier.send(notice)
            return None
        except (LlmError, RubricError) as exc:
            self._restore_opening_rule(lead, prior_rule)
            self._restore_requested_details(lead, prior_details)
            self._restore_core_experience(lead, prior_core)
            await self._draft_failed(lead, exc)
            return None
        except Exception as exc:  # noqa: BLE001
            self._restore_opening_rule(lead, prior_rule)
            self._restore_requested_details(lead, prior_details)
            self._restore_core_experience(lead, prior_core)
            await self._draft_unexpected(lead, exc)
            return None

    @staticmethod
    def _restore_opening_rule(lead: Lead, rule: object) -> None:
        if isinstance(rule, dict):
            lead.meta["opening_rule"] = rule
        else:
            lead.meta.pop("opening_rule", None)

    @staticmethod
    def _restore_requested_details(lead: Lead, details: object) -> None:
        if isinstance(details, list):
            lead.meta["requested_details"] = details
        else:
            lead.meta.pop("requested_details", None)

    @staticmethod
    def _restore_core_experience(lead: Lead, value: object) -> None:
        if isinstance(value, dict):
            lead.meta["core_experience"] = value
        else:
            lead.meta.pop("core_experience", None)

    async def _draft_unexpected(self, lead: Lead, exc: Exception) -> None:
        logger.exception(
            "error inesperado al redactar lead=%s job=%s",
            lead.id,
            lead.job_id,
        )
        kind = type(exc).__name__
        self._mark_error(
            lead,
            self._t(
                f"Error inesperado al redactar: {kind}",
                f"Unexpected error while drafting: {kind}",
            ),
        )
        await self.notifier.send(
            self._t(
                f"Error inesperado al redactar el borrador: {kind}. Queda en error.",
                f"Unexpected error while writing the draft: {kind}. It stays in error.",
            )
        )

    async def _draft_failed(self, lead: Lead, exc: Exception) -> None:
        self._mark_error(lead, f"LLM draft: {self._shown(exc)}")
        await self.notifier.send(
            self._t(
                f"Error al redactar «{lead.title}»: {exc}. Queda en error.",
                f"Error drafting “{lead.title}”: {english(exc)}. It stays in error.",
            )
        )
