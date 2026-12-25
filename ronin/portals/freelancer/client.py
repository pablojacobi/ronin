"""Fuente Freelancer.com: proyectos por API oficial y bids por POST."""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import Any

import httpx

from ...errors import BilingualError
from ...http import Http, HttpError
from ...i18n import Language, tr
from ...pricing import amount_text, decide_amount, not_below
from ..parsing import html_to_text

logger = logging.getLogger(__name__)

API_BASE = "https://www.freelancer.com/api"
PROJECTS_URL = f"{API_BASE}/projects/0.1/projects/active/"
SELF_URL = f"{API_BASE}/users/0.1/self"
BIDS_URL = f"{API_BASE}/projects/0.1/bids/"
TOKEN_HEADER = "freelancer-oauth-v1"

DEFAULT_QUERIES = ["python", "fastapi", "django", "typescript", "llm"]
MIN_FIXED_USD = 500.0
MIN_HOURLY_USD = 45.0
MAX_BIDS = 40
MILESTONE_PERCENTAGE = 100
MAX_BID_DESCRIPTION = 1500
DEFAULT_PERIOD_DAYS = 7
HOURS_PER_DAY = 8.0


class FreelancerError(BilingualError):
    pass


class FreelancerAuthError(FreelancerError):
    """El token falta, venció o no tiene permiso."""


class FreelancerApiError(FreelancerError):
    def __init__(self, message: str, en: str = "", *, code: str | None = None) -> None:
        super().__init__(message, en)
        self.code = code


class FreelancerAmbiguousError(FreelancerError):
    """El POST pudo alcanzar a crear el bid; nunca se reintenta."""


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _epoch(value: Any) -> datetime | None:
    number = _number(value)
    if number is None:
        return None
    if number > 1e12:
        number /= 1000.0
    return datetime.fromtimestamp(number, UTC)


def _currency_code(project: dict) -> str | None:
    currency = project.get("currency")
    if isinstance(currency, dict):
        code = currency.get("code")
        if isinstance(code, str) and code.strip():
            return code.strip().upper()
    if isinstance(currency, str) and currency.strip():
        return currency.strip().upper()
    return None


def _budget(project: dict) -> tuple[float | None, float | None]:
    budget = project.get("budget")
    if not isinstance(budget, dict):
        return None, None
    return _number(budget.get("minimum")), _number(budget.get("maximum"))


def _project_type(project: dict) -> str | None:
    kind = str(project.get("type") or "").strip().lower()
    if kind in {"fixed", "hourly"}:
        return kind
    return None


def _owner_from_users(project: dict, users: dict | None) -> dict | None:
    if not isinstance(users, dict):
        return None
    owner_id = project.get("owner_id")
    if owner_id is None:
        return None
    owner = users.get(str(owner_id))
    return owner if isinstance(owner, dict) else None


def _owner_country(project: dict, users: dict | None = None) -> str | None:
    for source in (project.get("owner_info"), _owner_from_users(project, users)):
        if not isinstance(source, dict):
            continue
        country = source.get("country")
        if isinstance(country, dict):
            name = country.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
        elif isinstance(country, str) and country.strip():
            return country.strip()
        location = source.get("location")
        if isinstance(location, dict):
            loc_country = location.get("country")
            if isinstance(loc_country, dict):
                name = loc_country.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
            elif isinstance(loc_country, str) and loc_country.strip():
                return loc_country.strip()
            name = location.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    location = project.get("location")
    if isinstance(location, dict):
        country = location.get("country")
        if isinstance(country, dict):
            name = country.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return None


def _owner_verification(project: dict, users: dict | None = None) -> dict[str, Any]:
    for source in (project.get("owner_info"), _owner_from_users(project, users)):
        if not isinstance(source, dict):
            continue
        status = source.get("status")
        if not isinstance(status, dict):
            continue
        record: dict[str, Any] = {}
        for key in (
            "payment_verified",
            "email_verified",
            "deposit_made",
            "identity_verified",
        ):
            if isinstance(status.get(key), bool):
                record[key] = status[key]
        if record:
            return record
    return {}


def _skills(project: dict) -> list[str]:
    jobs = project.get("jobs")
    if not isinstance(jobs, list):
        return []
    names: list[str] = []
    for job in jobs:
        if isinstance(job, dict):
            name = job.get("name")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return names


def project_url(project: dict) -> str | None:
    seo = project.get("seo_url")
    if isinstance(seo, str) and seo.strip():
        return f"https://www.freelancer.com/projects/{seo.strip().lstrip('/')}"
    return None


def project_bid_count(project: dict) -> int | None:
    stats = project.get("bid_stats")
    if not isinstance(stats, dict):
        return None
    count = stats.get("bid_count")
    if isinstance(count, bool) or not isinstance(count, (int, float)):
        return None
    return int(count)


def project_rejection(project: dict, config: dict | None = None) -> str | None:
    """Motivo por el que el proyecto no pasa los filtros duros, o None."""
    config = config or {}
    kind = _project_type(project)
    if kind is None:
        return "tipo de proyecto desconocido"
    code = _currency_code(project)
    if code != "USD":
        return f"moneda {code or 'desconocida'} distinta de USD"
    low, high = _budget(project)
    if kind == "fixed":
        minimum = _number(config.get("min_fixed_usd"))
        minimum = MIN_FIXED_USD if minimum is None else minimum
        if high is None:
            return "presupuesto fijo máximo desconocido"
        if high < minimum:
            return (
                f"presupuesto máximo {amount_text(high)} < {amount_text(minimum)} USD"
            )
    else:
        minimum = _number(config.get("min_hourly_usd"))
        minimum = MIN_HOURLY_USD if minimum is None else minimum
        if high is None:
            return "tarifa horaria máxima desconocida"
        if high < minimum:
            return f"tarifa máxima {amount_text(high)} < {amount_text(minimum)} USD/h"
    max_bids = _number(config.get("max_bids"))
    max_bids = MAX_BIDS if max_bids is None else max_bids
    count = project_bid_count(project)
    if count is not None and count > max_bids:
        return f"{count} bids > {max_bids:g}"
    return None


def project_to_raw(project: dict, *, users: dict | None = None) -> dict | None:
    """Traduce un proyecto de la API al dict crudo que entiende normalize_job."""
    project_id = project.get("id")
    if project_id is None:
        return None
    kind = _project_type(project)
    if kind is None:
        return None
    title = str(project.get("title") or "").strip()
    url = project_url(project)
    if not title or not url:
        return None
    code = _currency_code(project) or "?"
    low, high = _budget(project)
    if low is None and high is None:
        budget_text = None
    else:
        amount = (
            f"{amount_text(low)}-{amount_text(high)}"
            if low is not None and high is not None
            else amount_text(low if low is not None else high)
        )
        budget_text = f"{code} {amount}" + ("/hr" if kind == "hourly" else "")
    description = html_to_text(
        project.get("description") or project.get("preview_description")
    )
    published = _epoch(project.get("time_submitted") or project.get("submitdate"))
    raw: dict[str, Any] = {
        "id": str(project_id),
        "title": title[:120],
        "url": url,
        "job_type": kind,
        "description": description,
        "created_date": published.isoformat() if published else None,
        "published_date": published.isoformat() if published else None,
        "skills": _skills(project),
        "currency": code,
        "budget_min": low,
        "budget_max": high,
        "bid_count": project_bid_count(project),
        "bid_period": _period_from_project(project),
    }
    if budget_text:
        raw["budget"] = budget_text
    country = _owner_country(project, users)
    if country:
        raw["client"] = {"country": country}
    verification = _owner_verification(project, users)
    if verification:
        raw["client_record"] = verification
    return raw


def _period_from_project(project: dict) -> int | None:
    period = project.get("bidperiod")
    if isinstance(period, bool) or not isinstance(period, (int, float)):
        return None
    return int(period) if period > 0 else None


def parse_projects(payload: dict, config: dict | None = None) -> list[dict[str, Any]]:
    """Mapea la respuesta de búsqueda y aplica los filtros duros de Freelancer."""
    result = payload.get("result") if isinstance(payload, dict) else None
    projects = result.get("projects") if isinstance(result, dict) else None
    if not isinstance(projects, list):
        return []
    users = result.get("users") if isinstance(result, dict) else None
    if not isinstance(users, dict):
        users = None
    jobs: list[dict[str, Any]] = []
    for project in projects:
        if not isinstance(project, dict):
            continue
        if project_rejection(project, config) is not None:
            continue
        raw = project_to_raw(project, users=users)
        if raw is not None:
            jobs.append(raw)
    return jobs


def bid_amount(
    job: dict,
    estimated_hours: float | None,
    pricing: dict,
    *,
    rate_min: float,
    llm_amount: float | None = None,
    language: str = "es",
) -> tuple[int, str, bool]:
    """Calcula el monto del bid dentro del rango del cliente usando pricing.py."""
    if job.get("job_type") == "hourly":
        return decide_amount(
            job,
            estimated_hours,
            pricing,
            rate_min=rate_min,
            llm_amount=llm_amount,
            language=language,
        )
    owner = Language(language)
    floor = float(pricing["floor_hourly"])
    fixed_max_small = float(pricing["small_fixed_budget_max"])
    low = _number(job.get("budget_min"))
    high = _number(job.get("budget_max"))
    if high is None:
        high = _number(job.get("fixed_amount"))
    hours = _number(estimated_hours)
    if hours is not None and hours > 0 and (low is not None or high is not None):
        # Con una tarifa entera el redondeo es el de siempre.
        least = hours * floor if floor % 1 else 0.0
        amount = float(round(not_below(hours * floor, least)))
        if low is not None and amount < low:
            amount = low
            reason = tr(
                owner,
                "Precio fijo ajustado al mínimo del cliente "
                f"({amount_text(amount)} USD) para {hours:g} h estimadas.",
                "Fixed price raised to the client's minimum "
                f"({amount_text(amount)} USD) for an estimated {hours:g} h.",
            )
        elif high is not None and amount > high:
            amount = not_below(high, least)
            reason = tr(
                owner,
                f"Precio fijo al máximo del cliente ({amount_text(amount)} USD) "
                f"para {hours:g} h estimadas.",
                f"Fixed price at the client's maximum ({amount_text(amount)} USD) "
                f"for an estimated {hours:g} h.",
            )
        else:
            reason = tr(
                owner,
                f"Precio fijo en rango del cliente ({amount_text(amount)} USD para "
                f"{hours:g} h a {amount_text(floor)} USD/h).",
                f"Fixed price within the client's range ({amount_text(amount)} USD "
                f"for {hours:g} h at {amount_text(floor)} USD/h).",
            )
        return round(amount), reason, amount <= fixed_max_small
    amount_int, reason, small = decide_amount(
        job,
        estimated_hours,
        pricing,
        rate_min=rate_min,
        llm_amount=llm_amount,
        language=language,
    )
    if low is not None and amount_int < low:
        amount_int = round(low)
        reason = tr(
            owner,
            f"Precio fijo ajustado al mínimo del cliente "
            f"({amount_text(amount_int)} USD).",
            f"Fixed price raised to the client's minimum "
            f"({amount_text(amount_int)} USD).",
        )
        small = amount_int <= fixed_max_small
    if high is not None and amount_int > high:
        amount_int = round(high)
        reason = tr(
            owner,
            f"Precio fijo ajustado al máximo del cliente "
            f"({amount_text(amount_int)} USD).",
            f"Fixed price lowered to the client's maximum "
            f"({amount_text(amount_int)} USD).",
        )
        small = amount_int <= fixed_max_small
    return amount_int, reason, small


def bid_period_days(estimated_hours: Any, fallback: Any = None) -> int:
    hours = _number(estimated_hours)
    if hours is not None and hours > 0:
        return max(1, math.ceil(hours / HOURS_PER_DAY))
    days = _number(fallback)
    if days is not None and days > 0:
        return max(1, int(days))
    return DEFAULT_PERIOD_DAYS


def bid_description(cover_letter: str | None) -> str:
    text = (cover_letter or "").strip()
    if len(text) <= MAX_BID_DESCRIPTION:
        return text
    cut = text[: MAX_BID_DESCRIPTION - 1]
    space = cut.rfind(" ")
    # En japonés o chino el último espacio puede estar muy atrás.
    if space > len(cut) // 2:
        cut = cut[:space]
    return cut.rstrip() + "…"


class FreelancerClient:
    """Cliente HTTP mínimo de la API oficial; nunca reintenta el POST de bids."""

    def __init__(
        self,
        *,
        token: str | None = None,
        http: Http | None = None,
    ) -> None:
        self.token = token
        self.http = http or Http()

    def _headers(self) -> dict[str, str]:
        headers = {"User-Agent": self.http.user_agent}
        if self.token:
            headers[TOKEN_HEADER] = self.token
        return headers

    async def _get_json(self, url: str, params: dict | None = None) -> dict:
        headers = self._headers()
        async with httpx.AsyncClient(
            transport=self.http.transport,
            timeout=self.http.timeout,
            headers=headers,
            follow_redirects=True,
        ) as client:
            try:
                response = await client.get(url, params=params)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                try:
                    response = await client.get(url, params=params)
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    raise HttpError(
                        f"no se pudo conectar: {type(exc).__name__}",
                        f"could not connect: {type(exc).__name__}",
                    ) from exc
            except httpx.HTTPError as exc:
                raise HttpError(
                    f"error HTTP: {type(exc).__name__}",
                    f"HTTP error: {type(exc).__name__}",
                ) from exc
        if len(response.content) > self.http.max_bytes:
            raise HttpError(
                f"respuesta mayor a {self.http.max_bytes} bytes",
                f"response larger than {self.http.max_bytes} bytes",
            )
        if response.status_code in {401, 403}:
            raise FreelancerAuthError(
                "Freelancer rechazó el token", "Freelancer rejected the token"
            )
        if response.status_code >= 400:
            raise FreelancerApiError(
                f"Freelancer respondió {response.status_code}",
                f"Freelancer responded {response.status_code}",
                code=_error_code(response),
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise FreelancerApiError(
                "respuesta de Freelancer no es JSON",
                "the Freelancer response is not JSON",
            ) from exc
        if not isinstance(data, dict):
            raise FreelancerApiError(
                "respuesta de Freelancer inesperada", "unexpected Freelancer response"
            )
        return data

    async def search_projects(
        self,
        queries: list[str],
        *,
        limit: int = 20,
        config: dict | None = None,
    ) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        seen: set[str] = set()
        failures: list[Exception] = []
        for query in queries:
            params = {
                "query": str(query),
                "limit": int(limit),
                "full_description": "true",
                "job_details": "true",
                "user_details": "true",
                "sort": "time_updated",
                "order": "desc",
            }
            try:
                payload = await self._get_json(PROJECTS_URL, params)
            except FreelancerAuthError:
                logger.info("Freelancer no autoriza la lectura; se omite la fuente")
                return []
            except (HttpError, FreelancerApiError) as exc:
                logger.warning("búsqueda Freelancer falló: %s", type(exc).__name__)
                failures.append(exc)
                continue
            for raw in parse_projects(payload, config):
                if raw["id"] in seen:
                    continue
                seen.add(raw["id"])
                jobs.append(raw)
        if failures and len(failures) == len(queries):
            raise failures[-1]
        return jobs

    async def bidder_id(self) -> int:
        payload = await self._get_json(SELF_URL)
        result = payload.get("result")
        if isinstance(result, dict):
            value = result.get("id")
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        raise FreelancerAuthError(
            "Freelancer no devolvió el id del usuario",
            "Freelancer did not return the user id",
        )

    async def place_bid(
        self,
        *,
        project_id: int,
        bidder_id: int,
        amount: float,
        period: int,
        milestone_percentage: int = MILESTONE_PERCENTAGE,
        description: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {
            "project_id": int(project_id),
            "bidder_id": int(bidder_id),
            "amount": float(amount),
            "period": int(period),
            "milestone_percentage": int(milestone_percentage),
        }
        if description:
            body["description"] = description
        async with httpx.AsyncClient(
            transport=self.http.transport,
            timeout=self.http.timeout,
            headers=self._headers(),
            follow_redirects=True,
        ) as client:
            try:
                response = await client.post(
                    BIDS_URL, params={"compact": "true"}, json=body
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                raise FreelancerAmbiguousError(
                    f"sin respuesta de Freelancer: {type(exc).__name__}",
                    f"no response from Freelancer: {type(exc).__name__}",
                ) from exc
        if len(response.content) > self.http.max_bytes:
            raise FreelancerAmbiguousError(
                "respuesta de Freelancer demasiado grande",
                "the Freelancer response is too large",
            )
        if response.status_code >= 500:
            raise FreelancerAmbiguousError(
                f"Freelancer respondió {response.status_code}",
                f"Freelancer responded {response.status_code}",
            )
        if response.status_code in {401, 403}:
            raise FreelancerAuthError(
                "Freelancer rechazó el token", "Freelancer rejected the token"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise FreelancerAmbiguousError(
                "respuesta de Freelancer no es JSON",
                "the Freelancer response is not JSON",
            ) from exc
        if not isinstance(data, dict):
            if response.status_code >= 400:
                raise FreelancerApiError(
                    f"respuesta de Freelancer inesperada (HTTP {response.status_code})",
                    f"unexpected Freelancer response (HTTP {response.status_code})",
                )
            raise FreelancerAmbiguousError(
                "respuesta de Freelancer inesperada; no sé si la oferta quedó enviada",
                "unexpected Freelancer response; I do not know whether the bid "
                "was sent",
            )
        if response.status_code >= 400 or str(data.get("status")) != "success":
            raise FreelancerApiError(
                _error_message(data) or f"Freelancer respondió {response.status_code}",
                _error_message(data) or f"Freelancer responded {response.status_code}",
                code=_error_code_from_payload(data),
            )
        result = data.get("result")
        return result if isinstance(result, dict) else data


async def fetch_freelancer(
    http: Http,
    config: dict,
    *,
    token: str | None = None,
) -> list[dict[str, Any]]:
    queries = config.get("queries") or DEFAULT_QUERIES
    limit = int(config.get("limit") or 20)
    client = FreelancerClient(token=token, http=http)
    return await client.search_projects(
        [str(query) for query in queries], limit=limit, config=config
    )


def _error_code(response: httpx.Response) -> str | None:
    try:
        return _error_code_from_payload(response.json())
    except ValueError:
        return None


def _error_code_from_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    code = data.get("code") or data.get("error_code")
    if isinstance(code, str) and code.strip():
        return code.strip()
    error = data.get("error")
    if isinstance(error, dict):
        code = error.get("code") or error.get("error_code")
        if isinstance(code, str) and code.strip():
            return code.strip()
    return None


def _error_message(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in ("message", "error_description", "detail"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


__all__ = [
    "BIDS_URL",
    "DEFAULT_QUERIES",
    "DEFAULT_PERIOD_DAYS",
    "FreelancerAmbiguousError",
    "FreelancerApiError",
    "FreelancerAuthError",
    "FreelancerClient",
    "FreelancerError",
    "MAX_BID_DESCRIPTION",
    "MILESTONE_PERCENTAGE",
    "PROJECTS_URL",
    "SELF_URL",
    "TOKEN_HEADER",
    "bid_amount",
    "bid_description",
    "bid_period_days",
    "fetch_freelancer",
    "parse_projects",
    "project_bid_count",
    "project_rejection",
    "project_to_raw",
    "project_url",
]
