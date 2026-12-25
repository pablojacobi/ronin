"""The smallest useful portal: it reads postings and never sends anything."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from ronin.portals.base import Capability, Portal, PortalError, PortalInfo
from ronin.portals.parsing import external_job, parse_iso_time, pay_terms

API_URL = "https://board.example/api/jobs"


class ExampleBoard(Portal):
    info = PortalInfo(
        name="exampleboard",
        label="Example Board",
        homepage="https://board.example",
        hosts=("board.example",),
        attribution="Source: Example Board (board.example)",
        capabilities=frozenset({Capability.SEARCH}),
        config_help="queries (required)",
        config_keys={"queries": "texts"},
    )

    @classmethod
    def validate_config(cls, raw: Mapping[str, Any]) -> list[str]:
        """No network: `uv run ronin check` calls it with the owner's section."""
        return [] if raw.get("queries") else ["queries is missing"]

    async def fetch(self) -> list[dict[str, Any]]:
        jobs: dict[str, dict[str, Any]] = {}
        for query in self.ctx.config["queries"]:
            url = f"{API_URL}?{urlencode({'q': query})}"
            for job in parse_jobs(await self.ctx.http.get_text(url)):
                jobs.setdefault(job["id"], job)
        return list(jobs.values())


def parse_jobs(text: str) -> list[dict[str, Any]]:
    """Kept out of the class so a test can call it with a saved answer."""
    try:
        rows = json.loads(text)["jobs"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PortalError("the answer is not the expected JSON") from exc
    jobs = []
    for row in rows:
        job = external_job(
            job_id=str(row.get("id") or ""),
            title=row.get("title"),
            url=row.get("url"),
            description=row.get("html"),
            created=parse_iso_time(row.get("published")),
            pay=pay_terms(
                row.get("currency"), row.get("min"), row.get("max"), row.get("per")
            ),
        )
        # None: the row has no id or no link, so it is of no use.
        if job is not None:
            jobs.append(job)
    return jobs
