"""Respuestas de clientes a las propuestas enviadas."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from ..models import Lead
from ..portals.base import (
    Capability,
    PortalAuthNeeded,
    PortalError,
    PortalRateLimited,
)
from .common import _as_utc, _meta_time, json_safe, logger, portal_call

SEARCH_ROOM_FAILURES_META = "client_replies_failures"
SEARCH_ROOM_MAX_FAILURES = 3


_CLIENT_REPLY_MAX_AGE_DAYS = 30
_CLIENT_REPLIES_LAST_POLL = "client_replies_last_poll"
_CLIENT_REPLY_SEEN_LIMIT = 50


class RepliesMixin:
    def _normalize_reply_text(self, value: Any) -> str:
        return " ".join(str(value or "").split())

    def _cover_prefix(self, lead: Lead) -> str:
        return self._normalize_reply_text(lead.cover_letter)[:200]

    def _matches_cover(self, text: Any, prefix: str) -> bool:
        return bool(prefix) and self._normalize_reply_text(text).startswith(prefix)

    def _own_identities(self, lead: Lead, messages: list[dict]) -> set[str]:
        """Identidades propias vistas en esta sala, no solo configuradas.

        Un remitente es propio si el portal lo dice o si mandó la carta. Con
        ninguno de los dos, una respuesta propia se tomaría por del cliente.
        """
        own: set[str] = set()
        prefix = self._cover_prefix(lead)
        for message in messages:
            sender = message.get("sender")
            if not sender:
                continue
            identity = str(sender).strip().casefold()
            if message.get("own") is True or (
                prefix and self._matches_cover(message.get("text"), prefix)
            ):
                own.add(identity)
        return own

    def _is_system_message(self, message: dict) -> bool:
        kind = str(message.get("kind") or "").casefold().replace("_", "-")
        return any(
            token in kind
            for token in (
                "system",
                "event",
                "offer",
                "invitation",
                "proposal-submitted",
            )
        )

    def _reply_seen_state(self, lead: Lead) -> tuple[datetime | None, list[str]]:
        high = _meta_time(lead.meta.get("client_reply_seen_at"))
        if high is None:
            high = _meta_time(lead.meta.get("client_reply_at"))
        raw = lead.meta.get("client_reply_seen_ids")
        seen = [str(item) for item in raw] if isinstance(raw, list) else []
        legacy_id = lead.meta.get("client_reply_id")
        if legacy_id and str(legacy_id) not in seen:
            seen.append(str(legacy_id))
        return high, seen

    def _store_reply_seen(self, lead: Lead, high: datetime, seen: list[str]) -> None:
        lead.meta["client_reply_seen_at"] = _as_utc(high).isoformat()
        lead.meta["client_reply_seen_ids"] = list(seen)[-_CLIENT_REPLY_SEEN_LIMIT:]
        lead.meta.pop("client_reply_at", None)
        lead.meta.pop("client_reply_id", None)
        self.db.update_lead(lead)

    def _advance_reply_seen(
        self,
        lead: Lead,
        ordered: list[dict],
        high: datetime | None,
        seen: list[str],
    ) -> None:
        identifiers = list(seen)
        current = high
        for message in ordered:
            identifier = str(message.get("id"))
            if identifier not in identifiers:
                identifiers.append(identifier)
            when = _as_utc(message["timestamp"])
            if current is None or when > current:
                current = when
        self._store_reply_seen(lead, current or _as_utc(self.clock()), identifiers)

    def _timed_reply_messages(self, lead: Lead, messages: list[dict]) -> list[dict]:
        ordered: list[dict] = []
        missing = 0
        for message in messages:
            if message.get("timestamp") is None:
                missing += 1
                continue
            ordered.append(message)
        if missing and not lead.meta.get("client_reply_missing_time_logged"):
            lead.meta["client_reply_missing_time_logged"] = True
            self.db.update_lead(lead)
            logger.info(
                "mensajes de sala sin fecha ignorados lead=%s cantidad=%s",
                lead.id,
                missing,
            )
        ordered.sort(key=lambda message: _as_utc(message["timestamp"]))
        return ordered

    def _log_missing_identity(self, lead: Lead, messages: list[dict]) -> None:
        if lead.meta.get("client_reply_identity_logged"):
            return
        keys = sorted({str(key) for message in messages for key in message})
        lead.meta["client_reply_identity_logged"] = True
        self.db.update_lead(lead)
        logger.info(
            "sala sin identidad propia lead=%s claves=%s",
            lead.id,
            ",".join(keys),
        )

    def _client_reply_candidates(
        self,
        lead: Lead,
        ordered: list[dict],
        own: set[str],
        high: datetime | None,
        seen: list[str],
    ) -> list[dict]:
        sent_at = _as_utc(lead.sent_at) if lead.sent_at else None
        cover = self._normalize_reply_text(lead.cover_letter)
        candidates: list[dict] = []
        for message in ordered:
            sender = str(message.get("sender") or "").strip()
            if not sender or sender.casefold() in own:
                continue
            if self._is_system_message(message):
                continue
            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            # Nuestra carta nunca es respuesta, aunque `own` venga incompleto.
            if cover and self._normalize_reply_text(text) == cover:
                continue
            if str(message.get("id")) in seen:
                continue
            when = _as_utc(message["timestamp"])
            if high is not None and when <= high:
                continue
            if sent_at is not None and when <= sent_at:
                continue
            candidates.append(message)
        return candidates

    async def _draft_reply(self, lead: Lead, client_message: str) -> str | None:
        if not self.profile:
            return None
        job = lead.meta.get("job") or {}
        try:
            data = await asyncio.to_thread(
                self.llm.draft_reply,
                self.profile,
                json_safe(dict(job)),
                client_message,
                **self._llm_kwargs(self.llm.draft_reply, lead),
            )
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "no pude redactar la respuesta lead=%s tipo=%s",
                lead.id,
                type(exc).__name__,
            )
            return None
        reply = data.get("reply") if isinstance(data, dict) else None
        text = str(reply).strip() if reply else ""
        return text or None

    async def _notify_client_reply(self, lead: Lead, message: dict) -> None:
        text = str(message.get("text") or "").strip()
        title = lead.title or self._t("Propuesta", "Proposal")
        url = lead.meta.get("room_url") or lead.url
        label = self.portals.label(lead.source)
        url_buttons = (
            [(self._t(f"Abrir en {label}", f"Open on {label}"), url)] if url else None
        )
        await self.notifier.send(
            f"💬 *{title}*\n\n"
            + self._t("El cliente respondió:", "The client replied:")
            + f"\n{text}",
            url_buttons=url_buttons,
        )
        draft = await self._draft_reply(lead, text)
        if draft:
            await self.notifier.send(f"```\n{draft}\n```")
        self.db.set_outcome(lead, "replied", source="auto", when=self.clock())

    @staticmethod
    def _room_failures(lead: Lead) -> int:
        try:
            return max(0, int(lead.meta.get(SEARCH_ROOM_FAILURES_META, 0)))
        except (TypeError, ValueError):
            return 0

    def _reply_poll_order(self, lead: Lead) -> tuple:
        polled = _meta_time(lead.meta.get("client_replies_polled_at"))
        sent_at = (
            _as_utc(lead.sent_at) if lead.sent_at else datetime.min.replace(tzinfo=UTC)
        )
        if polled is None:
            return (0, datetime.min.replace(tzinfo=UTC), sent_at)
        return (1, polled, sent_at)

    async def poll_client_replies(
        self, *, force: bool = False, only: Collection[str] | None = None
    ) -> int:
        """Revisa las salas de propuestas enviadas y avisa respuestas nuevas.

        Nunca escribe en el portal. Devuelve cuántos leads recibieron tarjeta.
        """
        if not self.settings.client_replies_enabled:
            return 0
        now = self.clock()
        interval = timedelta(minutes=self.settings.client_replies_poll_minutes)
        last_poll = _meta_time(self.db.get_kv(_CLIENT_REPLIES_LAST_POLL))
        if not force and last_poll is not None and now - last_poll < interval:
            return 0
        cutoff = now - timedelta(days=_CLIENT_REPLY_MAX_AGE_DAYS)
        names = self.portals.names_with(Capability.REPLIES)
        candidates: list[Lead] = []
        for lead in self.db.list_leads(status="sent"):
            if lead.source not in names or lead.sent_at is None:
                continue
            if _as_utc(lead.sent_at) < cutoff:
                continue
            if not (lead.meta.get("proposal_id") or lead.meta.get("room_id")):
                continue
            candidates.append(lead)
        candidates.sort(key=self._reply_poll_order)
        candidates = [
            lead
            for lead in candidates
            if self._room_failures(lead) < SEARCH_ROOM_MAX_FAILURES
        ]
        waiting = candidates
        if only is not None:
            candidates = [lead for lead in candidates if lead.source in only]
        cap = self.settings.client_replies_max_rooms_per_tick
        carded = 0
        polled: list[str] = []
        answered: set[str] = set()
        problems: dict[str, Exception] = {}
        for lead in candidates:
            if lead.source in problems:
                continue
            if len(polled) >= cap:
                break
            polled.append(lead.source)
            failures = self._room_failures(lead)
            try:
                messages = await portal_call(
                    partial(self._portal(lead.source).replies, lead)
                )
            except Exception as exc:  # noqa: BLE001
                if not isinstance(exc, PortalError) or isinstance(
                    exc, (PortalAuthNeeded, PortalRateLimited)
                ):
                    # No es de esta sala: ese portal espera a la próxima corrida.
                    problems[lead.source] = exc
                    continue
                failures += 1
                lead.meta[SEARCH_ROOM_FAILURES_META] = failures
                logger.info(
                    "sala de propuesta no disponible lead=%s tipo=%s fallos=%d",
                    lead.id,
                    type(exc).__name__,
                    failures,
                )
                if failures >= SEARCH_ROOM_MAX_FAILURES:
                    logger.info(
                        "sala de propuesta no disponible lead=%s; se deja de "
                        "reintentar tras %d fallos",
                        lead.id,
                        failures,
                    )
                lead.meta["client_replies_polled_at"] = now.isoformat()
                self.db.update_lead(lead)
                continue
            answered.add(lead.source)
            lead.meta.pop(SEARCH_ROOM_FAILURES_META, None)
            lead.meta["client_replies_polled_at"] = now.isoformat()
            self.db.update_lead(lead)
            if not messages:
                continue
            ordered = self._timed_reply_messages(lead, messages)
            if not ordered:
                continue
            high, seen = self._reply_seen_state(lead)
            own = self._own_identities(lead, ordered)
            if not own:
                self._log_missing_identity(lead, ordered)
                continue
            new_messages = self._client_reply_candidates(lead, ordered, own, high, seen)
            if not new_messages:
                self._advance_reply_seen(lead, ordered, high, seen)
                continue
            await self._notify_client_reply(lead, new_messages[-1])
            carded += 1
            self._advance_reply_seen(lead, ordered, high, seen)
        self._portals_recovered("replies", answered - problems.keys())
        # Si solo falló, o si quedó fuera otro portal, la próxima corrida insiste
        # sin esperar el intervalo.
        whole = len(candidates) == len(waiting)
        if whole and (not problems or set(polled) - set(problems)):
            self.db.set_kv(_CLIENT_REPLIES_LAST_POLL, now.isoformat())
        await self._raise_portal_problems(problems, scheduled="replies")
        return carded
