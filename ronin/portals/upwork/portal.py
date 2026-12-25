"""Upwork: búsquedas guardadas, invitaciones, resultados y respuestas por su MCP.

El envío todavía está en `service/prepare.py` y `service/confirm.py`, que usan el
mismo cliente. Por eso el portal no declara SUBMIT.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import httpx2

from ...i18n import Language, command
from ...models import Lead
from ..base import (
    AUTH_NOTIFIED_KEY,
    Capability,
    Notice,
    Portal,
    PortalAuthNeeded,
    PortalError,
    PortalInfo,
    PortalJobClosed,
    RawJob,
    SearchBatch,
)
from .client import (
    LocalRateLimit,
    OrgUidError,
    UpworkClient,
    UpworkError,
    _meaningful_leaf,
    is_job_closed_or_private,
)
from .oauth import (
    CallbackPortError,
    login,
    stored_access_token,
    token_status_line,
)
from .records import invitation_pages, invited_job, other_job_ids, outcome_pages
from .searches import (
    DAILY_BUDGET,
    PAGE_LIMIT,
    PAUSE_MAX_WAIT_SECONDS,
    QUOTA_PAUSED_KEY,
    SavedSearches,
    proposals_limit,
)


class Upwork(Portal):
    info = PortalInfo(
        name="upwork",
        label="Upwork",
        homepage="https://www.upwork.com",
        hosts=("upwork.com",),
        capabilities=frozenset(
            {
                Capability.SAVED_SEARCHES,
                Capability.QUERY,
                Capability.FETCH_JOB,
                Capability.INVITATIONS,
                Capability.OUTCOMES,
                Capability.REPLIES,
                Capability.LOGIN,
            }
        ),
        posting_rules=True,
        max_words=110,
        client_signals=True,
        proposal_extras=True,
        auto_prepare=True,
        daily_searches=DAILY_BUDGET,
        letter_hosts=("upwork.com",),
        research_blocked_hosts=(
            "upwork.com",
            "www.upwork.com",
            "community.upwork.com",
            "support.upwork.com",
        ),
    )

    @classmethod
    def starter_searches(cls, keywords: Sequence[str]) -> dict[str, Any]:
        return {
            "defaults": {"verified_payment_only": True, "proposals_max": 30},
            "searches": [
                {"name": word, "query": word, "sort": "recency", "limit": 10}
                for word in keywords
            ],
        }

    @classmethod
    def session_status(cls, session_path: Path) -> tuple[bool, str, str]:
        line = token_status_line(session_path)
        if command("login upwork") in line:
            return False, line, "upwork: no refresh token"
        return True, line, "upwork: session saved"

    @classmethod
    def other_job_ids(cls, job_id: str) -> Sequence[str]:
        return other_job_ids(job_id)

    @property
    def client(self) -> UpworkClient:
        if self.ctx.client is None:
            raise PortalError(
                "falta el cliente de Upwork en el contexto",
                "the Upwork client is missing from the context",
            )
        return self.ctx.client

    def notice(self, exc: PortalError) -> Notice | None:
        if isinstance(exc, LocalRateLimit):
            if exc.category != "search" or exc.retry_after <= PAUSE_MAX_WAIT_SECONDS:
                return None
            return Notice(
                QUOTA_PAUSED_KEY,
                "Upwork en pausa hasta {until} por cuota local de búsquedas",
                "Upwork paused until {until} due to the local search quota",
            )
        if isinstance(exc, OrgUidError):
            return Notice(
                "org_uid_notified",
                "No pude elegir una única cuenta TALENT en Upwork. Define "
                "upwork.org_uid en ronin.yaml y vuelvo a intentarlo.",
                "I could not pick a single TALENT account on Upwork. Set "
                "upwork.org_uid in ronin.yaml and I will try again.",
            )
        if isinstance(exc, PortalAuthNeeded):
            path = self.ctx.session_path
            if path is not None and stored_access_token(path) is None:
                # Nunca se inició sesión, o el archivo no sirve: no es que venciera.
                return Notice(
                    AUTH_NOTIFIED_KEY,
                    "No hay una sesión de Upwork que se pueda usar. "
                    f"Inicia sesión con `{command('login upwork')}`. "
                    "Mientras tanto no busco ni envío nada en Upwork.",
                    "There is no usable Upwork session. "
                    f"Sign in with `{command('login upwork')}`. "
                    "Until then I will not search or send anything on Upwork.",
                )
            return Notice(
                AUTH_NOTIFIED_KEY,
                "La sesión de Upwork venció y no se pudo renovar sola. "
                f"Hay que volver a iniciar sesión con `{command('login upwork')}`. "
                "Mientras tanto no busco ni envío nada en Upwork.",
                "The Upwork session expired and could not renew itself. "
                f"Sign in again with `{command('login upwork')}`. "
                "Until then I will not search or send anything on Upwork.",
            )
        return None

    def search_run(
        self, *, manual: bool = False, resume: bool = False
    ) -> SavedSearches:
        return SavedSearches(self.ctx, self.client, manual=manual, resume=resume)

    async def query(self, text: str) -> SearchBatch:
        defaults = self.ctx.config.get("defaults") or {}
        params = {**defaults, "query": text, "limit": PAGE_LIMIT}
        return SearchBatch(
            label=text,
            rows=await self.client.search_jobs(params, paced=self.ctx.paced),
            payment_verified=bool(params.get("verified_payment_only")),
            proposals_max=proposals_limit(params),
        )

    def job_id_from_url(self, url: str) -> str | None:
        # find_jobs acepta el enlace completo en lugar del id.
        return url

    async def get_job(self, job_id: str) -> RawJob:
        try:
            return await self.client.get_job(job_id, paced=self.ctx.paced)
        except UpworkError as exc:
            if not is_job_closed_or_private(exc):
                raise
            closed = PortalJobClosed(str(exc), exc.en)
            closed.portal = self.info.name
            raise closed from exc

    async def invitations(self) -> AsyncIterator[list[RawJob]]:
        async for page in invitation_pages(self.client, paced=self.ctx.paced):
            yield [invited_job(item) for item in page["items"]]

    def outcomes(self) -> AsyncIterator[list[dict[str, Any]]]:
        return outcome_pages(self.client)

    async def replies(self, lead: Lead) -> list[dict[str, Any]]:
        room = lead.meta.get("proposal_id") or lead.meta.get("room_id")
        if not room:
            return []
        messages = await self.client.get_room(str(room))
        mine = str(getattr(self.client, "org_uid", None) or "").strip().casefold()
        if not mine:
            return messages
        return [
            {**message, "own": True}
            if str(message.get("sender") or "").strip().casefold() == mine
            else message
            for message in messages
        ]

    async def login(self) -> None:
        if self.ctx.session_path is None:
            raise PortalError(
                "falta la ruta de la sesión de Upwork en el contexto",
                "the Upwork session path is missing from the context",
            )
        try:
            await login(self.ctx.session_path, Language(self.ctx.language))
        except CallbackPortError as exc:
            raise PortalError(str(exc), exc.en) from exc
        except (httpx2.TransportError, BaseExceptionGroup) as exc:
            # El cliente MCP corre en un grupo de tareas: el fallo llega envuelto.
            leaf = _meaningful_leaf(exc)
            if not isinstance(leaf, httpx2.TransportError):
                raise
            kind = type(leaf).__name__
            raise PortalError(
                f"No hay conexión con Upwork ({kind}). Revisa la red y repite.",
                f"Upwork cannot be reached ({kind}). Check the network and try again.",
            ) from exc
