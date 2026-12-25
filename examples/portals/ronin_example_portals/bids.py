"""A portal that also sends: preview first, then one request, never a retry."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from ronin.models import Lead
from ronin.portals.base import (
    Capability,
    Portal,
    PortalAuthNeeded,
    PortalInfo,
    PortalJobClosed,
    PortalRateLimited,
    PortalRejected,
    PortalResultUnknown,
    SubmitInfo,
)

from .board import parse_jobs

API_URL = "https://bids.example/api"
TOKEN = "EXAMPLEBIDS_TOKEN"


class ExampleBids(Portal):
    info = PortalInfo(
        name="examplebids",
        label="Example Bids",
        homepage="https://bids.example",
        hosts=("bids.example",),
        capabilities=frozenset({Capability.SEARCH, Capability.SUBMIT}),
        config_help="send_enabled, send_per_day, send_per_month",
        secrets=(TOKEN,),
        submit=SubmitInfo(per_day=2, per_month=6),
    )

    async def fetch(self) -> list[dict[str, Any]]:
        return parse_jobs(await self.ctx.http.get_text(f"{API_URL}/jobs"))

    async def prepare(self, lead: Lead, draft: str) -> dict[str, Any]:
        """What the owner sees and confirms. It must not send anything."""
        preview: dict[str, Any] = {"description": draft, "url": lead.url}
        if lead.charged_amount:
            preview["amount"] = lead.charged_amount
        return preview

    def key_parts(self, lead: Lead, preview: Mapping[str, Any]) -> tuple[Any, ...]:
        return (preview.get("amount"),)

    async def confirm(self, lead: Lead, preview: Mapping[str, Any]) -> dict[str, Any]:
        """One request. Only an error that proves nothing was sent may say so."""
        body = {
            "job": lead.job_id,
            "text": preview["description"],
            "amount": preview.get("amount"),
        }
        async with httpx.AsyncClient(
            transport=self.ctx.http.transport,
            timeout=self.ctx.http.timeout,
            headers={"Authorization": f"Bearer {self.ctx.secrets[TOKEN]}"},
        ) as client:
            try:
                response = await client.post(f"{API_URL}/bids", json=body)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # There was no connection, so the request never left.
                raise PortalRejected("could not connect") from exc
            except httpx.HTTPError as exc:
                raise PortalResultUnknown(
                    f"no answer after sending: {type(exc).__name__}"
                ) from exc
        return _receipt(response)


def _receipt(response: httpx.Response) -> dict[str, Any]:
    status = response.status_code
    if status in {401, 403}:
        raise PortalAuthNeeded("the token was refused")
    if status in {404, 410}:
        raise PortalJobClosed("the job is closed")
    if status == 429:
        # This site documents that a 429 is answered before the bid is read.
        raise PortalRateLimited("too many requests", wait_seconds=60)
    if status in {400, 422}:
        raise PortalRejected("the site refused the bid", code=str(status))
    if status != 201:
        raise PortalResultUnknown(f"unexpected answer: HTTP {status}")
    try:
        return {"id": str(response.json()["id"])}
    except (ValueError, KeyError, TypeError):
        # 201 means it was created; only the receipt cannot be read.
        return {}
