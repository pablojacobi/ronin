"""Contracts Finder: licitaciones públicas del Reino Unido, de cualquier oficio.

La API es abierta y los datos van con la Open Government Licence v3.0, que pide decir
de dónde salen. Tras un 403 no acepta otra consulta hasta 5 minutos después.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from ..contacts import hide_emails
from ..errors import BilingualText
from ..pricing import amount_text
from .base import Capability, Portal, PortalError, PortalInfo
from .parsing import external_job, get_politely, html_to_text, parse_iso_time

CONTRACTSFINDER_URL = (
    "https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search"
    "?stages=tender&limit=100"
)
CONTRACTSFINDER_MAX_VALUE = 50000
_NOTICE = "https://www.contractsfinder.service.gov.uk/Notice/"
_NOTICE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_LIMIT_WAIT_SECONDS = 300.0


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if value else []


def _value(tender: dict[str, Any]) -> tuple[float, str] | None:
    """Monto y moneda. Un 0 o un 1 es lo que se escribe para no decir el monto."""
    raw = _dict(tender.get("value"))
    amount = raw.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 1:
        return None
    return amount, str(raw.get("currency") or "GBP")


def _notice_url(release: dict[str, Any], tender: dict[str, Any]) -> str:
    for document in _rows(tender.get("documents")):
        url = str(document.get("url") or "")
        if document.get("documentType") == "tenderNotice" and url.startswith(_NOTICE):
            return url
    found = _NOTICE_ID.match(str(release.get("id") or ""))
    return _NOTICE + found.group(0) if found else ""


def _keyword_pattern(keywords: list[str] | None) -> re.Pattern[str] | None:
    """Vale desde el inicio de una palabra: «art» no está en «part»."""
    phrases = [
        r"\s+".join(re.escape(word) for word in words)
        for item in keywords or []
        if (words := str(item).split())
    ]
    if not phrases:
        return None
    return re.compile(rf"(?<!\w)(?:{'|'.join(phrases)})", re.IGNORECASE)


def _description(
    release: dict[str, Any],
    tender: dict[str, Any],
    value: tuple[float, str] | None,
    deadline: datetime | None,
    language: str,
) -> str:
    en = language == "en"
    buyer = _dict(release.get("buyer")).get("name")
    facts = (
        ("Buyer" if en else "Organismo", str(buyer or "").strip()),
        (
            "Total value" if en else "Valor total",
            f"{value[1]} {amount_text(value[0])}" if value else "",
        ),
        (
            "Closing date" if en else "Cierre",
            deadline.date().isoformat() if deadline else "",
        ),
    )
    parts = [
        "\n".join(f"{name}: {text}" for name, text in facts if text),
        html_to_text(str(tender.get("description") or "")),
    ]
    mark = "[see the notice]" if en else "[ver en el aviso]"
    return hide_emails("\n\n".join(part for part in parts if part), mark)


def parse_contractsfinder(
    text: str,
    *,
    now: datetime,
    keywords: list[str] | None = None,
    max_value_gbp: float = CONTRACTSFINDER_MAX_VALUE,
    language: str = "es",
) -> list[dict[str, Any]]:
    """Servicios abiertos que podría tomar una persona, sin repetir los corregidos."""
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise _unexpected() from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("releases"), list):
        raise _unexpected()
    wanted = _keyword_pattern(keywords)
    jobs: dict[str, dict[str, Any]] = {}
    for release in _rows(payload["releases"]):
        tender = _dict(release.get("tender"))
        if tender.get("mainProcurementCategory") != "services":
            continue
        if tender.get("status") not in (None, "active"):
            continue
        # El organismo marca si le sirve una empresa pequeña.
        if _dict(tender.get("suitability")).get("sme") is False:
            continue
        deadline = parse_iso_time(_dict(tender.get("tenderPeriod")).get("endDate"))
        if deadline is not None and deadline <= now:
            continue
        value = _value(tender)
        if value and value[1] == "GBP" and 0 < max_value_gbp < value[0]:
            continue
        said = f"{tender.get('title') or ''}\n{tender.get('description') or ''}"
        if wanted and not wanted.search(said):
            continue
        published = tender.get("datePublished") or release.get("date")
        job = external_job(
            job_id=str(release.get("ocid") or ""),
            title=html_to_text(str(tender.get("title") or "")),
            url=_notice_url(release, tender),
            # Ya es texto: un «<» de aquí no abre una etiqueta.
            description=None,
            created=parse_iso_time(published),
        )
        if job is None:
            continue
        job["description"] = _description(release, tender, value, deadline, language)
        jobs.setdefault(job["id"], job)
    return list(jobs.values())


def _unexpected() -> PortalError:
    return PortalError(
        "Contracts Finder respondió algo que no es su lista de avisos",
        "Contracts Finder answered something that is not its list of notices",
        code="unexpected_answer",
    )


class ContractsFinder(Portal):
    info = PortalInfo(
        name="contractsfinder",
        label="Contracts Finder",
        homepage="https://www.contractsfinder.service.gov.uk",
        hosts=("contractsfinder.service.gov.uk",),
        attribution=BilingualText(
            "Fuente: Contracts Finder (contractsfinder.service.gov.uk). Contiene "
            "información del sector público con licencia Open Government Licence v3.0",
            "Source: Contracts Finder (contractsfinder.service.gov.uk). Contains "
            "public sector information licensed under the Open Government Licence v3.0",
        ),
        capabilities=frozenset({Capability.SEARCH}),
        config_help=BilingualText(
            "contratos públicos del Reino Unido: keywords, max_value_gbp",
            "UK public contracts: keywords, max_value_gbp",
        ),
        config_keys={"keywords": "texts", "max_value_gbp": "number"},
        card_only=True,
    )

    async def fetch(self) -> list[dict[str, Any]]:
        config = self.ctx.config
        text = await get_politely(
            self.ctx,
            CONTRACTSFINDER_URL,
            self.info.label,
            limit_statuses=(403, 429),
            default_wait=_LIMIT_WAIT_SECONDS,
        )
        return parse_contractsfinder(
            text,
            now=self.ctx.clock(),
            keywords=config.get("keywords"),
            max_value_gbp=config.get("max_value_gbp", CONTRACTSFINDER_MAX_VALUE) or 0,
            language=self.ctx.language,
        )
