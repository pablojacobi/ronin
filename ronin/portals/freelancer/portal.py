"""Freelancer.com: búsqueda y bids por su API oficial."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...errors import BilingualText, english
from ...http import TIMEOUT_SECONDS, HttpError
from ...models import Lead
from ..base import (
    Capability,
    Portal,
    PortalAuthNeeded,
    PortalInfo,
    PortalRejected,
    PortalResultUnknown,
    SubmitInfo,
)
from .client import (
    FreelancerAmbiguousError,
    FreelancerApiError,
    FreelancerAuthError,
    FreelancerClient,
    FreelancerError,
    bid_amount,
    bid_description,
    bid_period_days,
    fetch_freelancer,
)

_TOKEN_REJECTED = ("Freelancer rechazó el token", "Freelancer rejected the token")
_KEYS_HELP = (
    "queries, limit, min_fixed_usd, min_hourly_usd, max_bids, "
    "bids_enabled, bids_per_day, bids_per_month"
)
_BIDDER_ID = "bidder_id"
_LIMIT_SECONDS = 9 * TIMEOUT_SECONDS
"""Tope de la consulta previa y del bid, por encima de su peor caso.

El tope de httpx vale para cada paso. El bid tiene seis (conexión, TLS, envío y lectura
de cabeceras y cuerpo); la consulta, siete, porque reintenta una vez la conexión.
Cortar antes un bid que aún puede terminar lo dejaría en `send_unknown`.
"""


class Freelancer(Portal):
    info = PortalInfo(
        name="freelancer",
        label="Freelancer.com",
        homepage="https://www.freelancer.com",
        hosts=("freelancer.com",),
        capabilities=frozenset({Capability.SEARCH, Capability.SUBMIT}),
        config_help=BilingualText(
            f"{_KEYS_HELP} (el token solo hace falta para postular)",
            f"{_KEYS_HELP} (the token is only needed to send bids)",
        ),
        config_keys={
            "queries": "texts",
            "limit": "number",
            "min_fixed_usd": "number",
            "min_hourly_usd": "number",
            "max_bids": "number",
        },
        secrets=("FREELANCER_TOKEN",),
        submit=SubmitInfo(
            name="Freelancer",
            noun="bid",
            noun_en="bid",
            masculine=True,
            enabled_key="bids_enabled",
            per_day_key="bids_per_day",
            per_month_key="bids_per_month",
            receipt_key="freelancer_bid",
            prepare_seconds=_LIMIT_SECONDS,
            confirm_seconds=_LIMIT_SECONDS,
        ),
    )

    @classmethod
    def amount(
        cls,
        job: Mapping[str, Any],
        estimated_hours: float | None,
        pricing: Mapping[str, Any],
        *,
        rate_min: float,
        llm_amount: float | None = None,
        language: str = "es",
        lane: bool = False,
    ) -> tuple[int, str, bool]:
        return bid_amount(
            job,
            estimated_hours,
            pricing,
            rate_min=rate_min,
            llm_amount=llm_amount,
            language=language,
        )

    @classmethod
    def draft_meta(
        cls, job: Mapping[str, Any], estimated_hours: float | None
    ) -> dict[str, Any]:
        return {
            "period_days": bid_period_days(estimated_hours, job.get("bid_period")),
            "bid_count": job.get("bid_count"),
            "currency": job.get("currency"),
        }

    async def fetch(self) -> list[dict[str, Any]]:
        return await fetch_freelancer(
            self.ctx.http,
            self.ctx.config,
            token=self.ctx.secrets.get("FREELANCER_TOKEN"),
        )

    async def prepare(self, lead: Lead, draft: str) -> dict[str, Any]:
        return {
            "amount": lead.charged_amount or 0,
            "period_days": int(lead.meta.get("period_days") or bid_period_days(None)),
            "description": bid_description(draft),
            "url": lead.url,
        }

    @classmethod
    def preview_lines(cls, preview: Mapping[str, Any], language: str) -> list[str]:
        if language == "en":
            return ["Initial milestone: 100%"]
        return ["Hito inicial: 100%"]

    def key_parts(self, lead: Lead, preview: Mapping[str, Any]) -> tuple[Any, ...]:
        return self._terms(lead, preview)

    async def before_confirm(self, lead: Lead, preview: Mapping[str, Any]) -> None:
        if self._stored_bidder_id() is not None:
            return
        try:
            value = await self._client().bidder_id()
        except FreelancerAuthError as exc:
            raise PortalAuthNeeded(*_TOKEN_REJECTED) from exc
        except (FreelancerError, HttpError) as exc:
            raise PortalRejected(
                f"no pude leer usuario de Freelancer: {exc}",
                f"could not read the Freelancer user: {english(exc)}",
                notice=BilingualText(
                    f"No pude consultar tu usuario en Freelancer: {exc}. "
                    "No se envió nada.",
                    f"I could not look up your Freelancer user: {english(exc)}. "
                    "Nothing was sent.",
                ),
            ) from exc
        self.ctx.store.set(_BIDDER_ID, str(value))

    async def confirm(self, lead: Lead, preview: Mapping[str, Any]) -> dict[str, Any]:
        amount, period = self._terms(lead, preview)
        bidder = self._stored_bidder_id()
        if bidder is None:
            raise PortalRejected(
                "falta el usuario de Freelancer", "the Freelancer user is missing"
            )
        try:
            result = await self._client().place_bid(
                project_id=int(lead.job_id),
                bidder_id=bidder,
                amount=float(amount or 0),
                period=period,
                description=bid_description(lead.cover_letter),
            )
        except FreelancerAuthError as exc:
            raise PortalAuthNeeded(*_TOKEN_REJECTED) from exc
        except FreelancerAmbiguousError as exc:
            raise PortalResultUnknown(
                f"bid ambiguo: {exc}", f"ambiguous bid: {english(exc)}"
            ) from exc
        except FreelancerApiError as exc:
            raise PortalRejected(str(exc), exc.en, code=exc.code) from exc
        except FreelancerError as exc:
            raise PortalResultUnknown(
                f"error al enviar bid: {exc}", f"error sending the bid: {english(exc)}"
            ) from exc
        return {
            "id": result.get("id"),
            "status": result.get("status") or result.get("bid_status"),
            "amount": amount,
            "period_days": period,
        }

    def _client(self) -> FreelancerClient:
        return FreelancerClient(
            token=self.ctx.secrets.get("FREELANCER_TOKEN"), http=self.ctx.http
        )

    def _stored_bidder_id(self) -> int | None:
        try:
            return int(self.ctx.store.get(_BIDDER_ID) or "")
        except ValueError:
            return None

    @staticmethod
    def _terms(
        lead: Lead, preview: Mapping[str, Any]
    ) -> tuple[int | float | None, int]:
        amount = preview.get("amount")
        if not isinstance(amount, (int, float)):
            amount = lead.charged_amount
        period = int(
            preview.get("period_days")
            or lead.meta.get("period_days")
            or bid_period_days(None)
        )
        return amount, period
