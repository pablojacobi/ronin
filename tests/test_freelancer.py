from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ronin.config import Rubric, load_sources
from ronin.freelancer import (
    BIDS_URL,
    MAX_BID_DESCRIPTION,
    MILESTONE_PERCENTAGE,
    SELF_URL,
    TOKEN_HEADER,
    FreelancerAmbiguousError,
    FreelancerApiError,
    FreelancerClient,
    bid_amount,
    bid_description,
    bid_period_days,
    fetch_freelancer,
    parse_projects,
    project_rejection,
)
from ronin.http import Http
from ronin.jobs import normalize_job
from ronin.service import LimitRefused, ServiceError
from ronin.telegram_bot import build_application
from tests.conftest import REPO, build_env, make_settings, score_payload

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _write_token(settings, token: str = "fln-secret-token-xyz") -> None:
    settings.freelancer_env_path.write_text(
        f"FREELANCER_TOKEN={token}\n", encoding="utf-8"
    )
    settings.freelancer_env_path.chmod(0o600)


def _freelancer_raw(
    job_id: str = "40872001",
    *,
    job_type: str = "fixed",
    low: float = 750.0,
    high: float = 1500.0,
    bid_count: int = 12,
    bid_period: int = 10,
) -> dict:
    now = datetime.now(UTC) - timedelta(hours=1)
    suffix = "/hr" if job_type == "hourly" else ""
    return {
        "id": job_id,
        "title": "FastAPI Backend & PostgreSQL Pipeline",
        "url": "https://www.freelancer.com/projects/python/FastAPI-Backend",
        "job_type": job_type,
        "budget": f"USD {low:g}-{high:g}{suffix}",
        "currency": "USD",
        "budget_min": low,
        "budget_max": high,
        "bid_count": bid_count,
        "bid_period": bid_period,
        "description": "Senior Python + FastAPI + PostgreSQL backend.",
        "created_date": now.isoformat(),
        "published_date": now.isoformat(),
        "skills": ["Python", "PostgreSQL"],
        "client": {"country": "United States"},
        "client_record": {"payment_verified": True},
    }


def test_parse_projects_fixture_filters_and_maps() -> None:
    payload = _fixture("freelancer_projects.json")
    jobs = parse_projects(payload)
    assert [job["id"] for job in jobs] == ["40872001", "40872002"]

    fixed = normalize_job(jobs[0])
    assert fixed["job_type"] == "fixed"
    assert fixed["fixed_amount"] == 1500.0
    assert fixed["budget_min"] == 750.0
    assert fixed["budget_max"] == 1500.0
    assert fixed["currency"] == "USD"
    assert fixed["bid_count"] == 12
    assert fixed["bid_period"] == 10
    assert fixed["url"] == (
        "https://www.freelancer.com/projects/python/FastAPI-Backend-PostgreSQL-Pipeline"
    )
    assert fixed["client_country"] == "United States"
    assert fixed["client_record"]["payment_verified"] is True
    assert "FastAPI" in fixed["description"]
    assert fixed["skills"] == ["Python", "PostgreSQL"]

    hourly = normalize_job(jobs[1])
    assert hourly["job_type"] == "hourly"
    assert hourly["hourly_min"] == 45.0
    assert hourly["hourly_max"] == 70.0
    assert hourly["bid_count"] == 8
    assert hourly["client_country"] == "Canada"
    assert hourly["client_record"]["payment_verified"] is False


def test_project_rejection_rules() -> None:
    base = {
        "id": 1,
        "type": "fixed",
        "currency": {"code": "USD"},
        "budget": {"minimum": 500, "maximum": 1000},
        "bid_stats": {"bid_count": 10},
    }
    assert project_rejection(base) is None
    assert project_rejection({**base, "currency": {"code": "EUR"}}) is not None
    assert (
        project_rejection({**base, "budget": {"minimum": 100, "maximum": 400}})
        is not None
    )
    assert (
        project_rejection(
            {
                **base,
                "type": "hourly",
                "budget": {"minimum": 20, "maximum": 40},
            }
        )
        is not None
    )
    assert (
        project_rejection(
            {
                **base,
                "type": "hourly",
                "budget": {"minimum": 30, "maximum": 45},
            }
        )
        is None
    )
    assert project_rejection({**base, "bid_stats": {"bid_count": 41}}) is not None
    assert (
        project_rejection({**base, "bid_stats": {"bid_count": 50}}, {"max_bids": 60})
        is None
    )


def test_bid_amount_fixed_and_hourly_and_period() -> None:
    rubric = Rubric.load(REPO / "config" / "rubric.yaml")
    pricing = rubric.pricing
    rate_min = float(rubric.filters.get("hourly_rate_min", 25))

    fixed_job = {
        "job_type": "fixed",
        "budget_min": 500.0,
        "budget_max": 1500.0,
        "fixed_amount": 1500.0,
    }
    # 20 h * 45 USD/h = 900 -> dentro del rango [500, 1500]
    amount, _reason, small = bid_amount(fixed_job, 20, pricing, rate_min=rate_min)
    assert amount == 900
    assert small is False
    # 5 h * 45 = 225 -> nunca bajo el mínimo del cliente (500)
    amount, _reason, _small = bid_amount(fixed_job, 5, pricing, rate_min=rate_min)
    assert amount == 500
    # 50 h * 45 = 2250 -> tope en el máximo del cliente (1500)
    amount, _reason, _small = bid_amount(fixed_job, 50, pricing, rate_min=rate_min)
    assert amount == 1500
    # Sin horas estimadas -> usa decide_amount dentro del rango
    amount, _reason, _small = bid_amount(fixed_job, None, pricing, rate_min=rate_min)
    assert amount == 1500

    hourly_job = {"job_type": "hourly", "hourly_min": 40.0, "hourly_max": 60.0}
    amount, _reason, _small = bid_amount(hourly_job, 20, pricing, rate_min=rate_min)
    assert amount == 45

    hourly_small = {"job_type": "hourly", "hourly_min": 30.0, "hourly_max": 40.0}
    amount, _reason, small = bid_amount(hourly_small, 6, pricing, rate_min=rate_min)
    assert amount == 40
    assert small is True

    assert bid_period_days(20) == 3
    assert bid_period_days(1) == 1
    assert bid_period_days(None, fallback=14) == 14
    assert bid_period_days(None) == 7


def test_bid_description_truncates_cleanly() -> None:
    long_text = ("hola mundo " * 200).strip()
    cut = bid_description(long_text)
    assert len(cut) <= MAX_BID_DESCRIPTION
    assert cut.endswith("…")


async def test_fetch_freelancer_dedupes_and_handles_auth(caplog) -> None:
    payload = _fixture("freelancer_projects.json")
    seen_queries: list[str] = []
    seen_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/projects/0.1/projects/active/")
        seen_queries.append(request.url.params.get("query") or "")
        seen_headers.append(request.headers.get(TOKEN_HEADER))
        assert request.url.params.get("full_description") == "true"
        assert request.url.params.get("job_details") == "true"
        return httpx.Response(200, json=payload)

    http = Http(transport=httpx.MockTransport(handler))
    secret = "super-secret-pat-999"
    with caplog.at_level(logging.DEBUG):
        jobs = await fetch_freelancer(
            http, {"queries": ["python", "fastapi"], "limit": 20}, token=secret
        )
    assert seen_queries == ["python", "fastapi"]
    assert seen_headers == [secret, secret]
    assert [job["id"] for job in jobs] == ["40872001", "40872002"]
    assert secret not in caplog.text

    # Si la lectura exige token y devuelve 401, omite la fuente en silencio
    def unauth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"status": "error"})

    jobs_unauth = await fetch_freelancer(
        Http(transport=httpx.MockTransport(unauth)),
        {"queries": ["python"]},
        token=None,
    )
    assert jobs_unauth == []


async def test_freelancer_post_never_retries_on_ambiguous_or_api_error() -> None:
    calls = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timeout", request=request)

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(timeout_handler))
    )
    with pytest.raises(FreelancerAmbiguousError):
        await client.place_bid(
            project_id=40872001,
            bidder_id=9876543,
            amount=900,
            period=3,
            description="Propuesta",
        )
    assert calls == 1

    calls = 0

    def error_502(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(502, text="bad gateway")

    client_502 = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(error_502))
    )
    with pytest.raises(FreelancerAmbiguousError):
        await client_502.place_bid(
            project_id=40872001, bidder_id=9876543, amount=900, period=3
        )
    assert calls == 1

    calls = 0

    def error_400(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={
                "status": "error",
                "message": "Already bid",
                "error_code": "DUPLICATE",
            },
        )

    client_400 = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(error_400))
    )
    with pytest.raises(FreelancerApiError) as exc_info:
        await client_400.place_bid(
            project_id=40872001, bidder_id=9876543, amount=900, period=3
        )
    assert calls == 1
    assert exc_info.value.code == "DUPLICATE"


def _score(*, priority: bool = True, estimated_hours: float = 20) -> dict:
    if priority:
        data = score_payload(autonomy=30, fit=20, recurring=5, spanish=5)
    else:
        data = score_payload(autonomy=20, fit=20)
    data["estimated_hours"] = estimated_hours
    return data


async def test_bids_disabled_sends_card_not_bid(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    env.service.sources["freelancer"] = {"enabled": True, "bids_enabled": False}
    _write_token(env.settings)
    env.llm.score_data = _score(priority=True, estimated_hours=20)

    post_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        post_calls.append(f"{request.method} {request.url}")
        return httpx.Response(500)

    env.service.http = Http(transport=httpx.MockTransport(handler))
    lead = await env.service.ingest_job(_freelancer_raw(), source="freelancer")
    assert lead.status == "carded"
    assert lead.charged_amount == 900
    assert lead.meta["period_days"] == 3
    assert post_calls == []
    card_text = env.notifier.messages[-1]
    assert "Plazo sugerido: 3 días" in card_text
    assert (
        "Proyecto: https://www.freelancer.com/projects/python/FastAPI-Backend"
        in card_text
    )
    assert "Pago verificado" in card_text

    # Preparar a mano tampoco envía ni cambia estado
    prepared = await env.service.prepare(lead.id, 123)
    assert prepared.status == "carded"
    assert "apagados" in env.notifier.messages[-1].lower()
    assert post_calls == []


async def test_missing_token_refuses_send_clearly(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    env.service.sources["freelancer"] = {"enabled": True, "bids_enabled": True}
    env.llm.score_data = _score(priority=True, estimated_hours=20)

    # Sin freelancer.env: auto-send se rechaza con aviso en español y queda tarjeta
    lead = await env.service.ingest_job(_freelancer_raw(), source="freelancer")
    assert lead.status == "carded"
    assert any("FREELANCER_TOKEN" in text for text in env.notifier.messages)

    # Preparar a mano también rechaza con mensaje claro
    with pytest.raises(ServiceError, match="FREELANCER_TOKEN"):
        await env.service.prepare(lead.id, 123)


async def test_live_auto_send_places_bid_caches_bidder_and_notifies(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    env.service.sources["freelancer"] = {
        "enabled": True,
        "bids_enabled": True,
        "bids_per_day": 2,
        "bids_per_month": 6,
    }
    _write_token(env.settings, "tok-live-123")
    env.llm.score_data = _score(priority=True, estimated_hours=20)

    self_payload = _fixture("freelancer_self.json")
    requests_made: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get(TOKEN_HEADER) == "tok-live-123"
        if str(request.url).startswith(SELF_URL):
            requests_made.append(("GET", "self", None))
            return httpx.Response(200, json=self_payload)
        if str(request.url).startswith(BIDS_URL):
            body = json.loads(request.content.decode("utf-8"))
            requests_made.append(("POST", "bids", body))
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "result": {"id": 777001, "status": "active"},
                },
            )
        raise AssertionError(f"URL inesperada: {request.url}")

    env.service.http = Http(transport=httpx.MockTransport(handler))
    lead = await env.service.ingest_job(
        _freelancer_raw("40872001"), source="freelancer"
    )
    assert lead.status == "sent"
    assert lead.meta["freelancer_bid"] == {
        "id": 777001,
        "status": "active",
        "amount": 900,
        "period_days": 3,
    }
    assert env.db.get_kv("freelancer_bidder_id") == "9876543"
    assert len(requests_made) == 2
    assert requests_made[0] == ("GET", "self", None)
    post_body = requests_made[1][2]
    assert post_body is not None
    assert post_body["project_id"] == 40872001
    assert post_body["bidder_id"] == 9876543
    assert post_body["amount"] == 900.0
    assert post_body["period"] == 3
    assert post_body["milestone_percentage"] == MILESTONE_PERCENTAGE
    assert post_body["description"]

    sent_notice = env.notifier.messages[-1]
    assert "Enviada sola" in sent_notice
    assert "Freelancer" in sent_notice
    assert "Plazo: 3 días" in sent_notice

    # Segundo bid usa bidder_id cacheado y no vuelve a llamar GET /users/0.1/self
    lead2 = await env.service.ingest_job(
        _freelancer_raw("40872002"), source="freelancer"
    )
    assert lead2.status == "sent"
    assert [r[1] for r in requests_made] == ["self", "bids", "bids"]


async def test_caps_daily_and_monthly_fall_back_to_card(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    env.settings.auto_send = True
    env.service.sources["freelancer"] = {
        "enabled": True,
        "bids_enabled": True,
        "bids_per_day": 1,
        "bids_per_month": 6,
    }
    _write_token(env.settings)
    env.db.set_kv("freelancer_bidder_id", "9876543")
    env.llm.score_data = _score(priority=True, estimated_hours=20)

    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        return httpx.Response(
            200,
            json={
                "status": "success",
                "result": {"id": 888000 + posts, "status": "active"},
            },
        )

    env.service.http = Http(transport=httpx.MockTransport(handler))
    first = await env.service.ingest_job(_freelancer_raw("5001"), source="freelancer")
    assert first.status == "sent"
    assert posts == 1

    # Segundo del día supera bids_per_day=1 -> tarjeta + aviso, sin POST
    second = await env.service.ingest_job(_freelancer_raw("5002"), source="freelancer")
    assert second.status == "carded"
    assert posts == 1
    assert any(
        "límite diario de bids de Freelancer" in t for t in env.notifier.messages
    )
    with pytest.raises(LimitRefused, match="diario"):
        await env.service.prepare(second.id, 123)

    # Tope mensual alcanzado -> tarjeta + aviso
    env.service.sources["freelancer"]["bids_per_day"] = 10
    env.service.sources["freelancer"]["bids_per_month"] = 1
    third = await env.service.ingest_job(_freelancer_raw("5003"), source="freelancer")
    assert third.status == "carded"
    assert posts == 1
    assert any(
        "cuota mensual de bids de Freelancer" in t for t in env.notifier.messages
    )


async def test_confirm_post_ambiguous_sets_send_unknown_without_retry(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    env.service.sources["freelancer"] = {"enabled": True, "bids_enabled": True}
    _write_token(env.settings)
    env.db.set_kv("freelancer_bidder_id", "9876543")
    env.llm.score_data = _score(priority=False, estimated_hours=20)

    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        posts += 1
        raise httpx.ReadTimeout("timeout", request=request)

    env.service.http = Http(transport=httpx.MockTransport(handler))
    lead = await env.service.ingest_job(_freelancer_raw("6001"), source="freelancer")
    assert lead.status == "carded"

    prepared = await env.service.prepare(lead.id, 123)
    assert prepared.status == "preview_ready"
    confirmed = await env.service.confirm(lead.id, 123)
    assert confirmed.status == "send_unknown"
    assert posts == 1
    assert "No reintento" in env.notifier.messages[-1]


async def test_fixed_rate_min_discards_low_effective_rate_freelancer(tmp_path) -> None:
    env = build_env(tmp_path, mode="dry_run")
    # 600 USD / 40 h = 15 USD/h < 25 USD/h (filters.fixed_rate_min)
    env.llm.score_data = _score(priority=True, estimated_hours=40)
    lead = await env.service.ingest_job(
        _freelancer_raw("7001", low=300.0, high=600.0), source="freelancer"
    )
    assert lead.status == "discarded"
    assert lead.discard_reason is not None
    assert "tarifa estimada" in lead.discard_reason


async def test_recover_sending_freelancer_does_not_call_upwork(tmp_path) -> None:
    env = build_env(tmp_path, mode="live")
    env.llm.score_data = _score(priority=False, estimated_hours=20)
    lead = await env.service.ingest_job(_freelancer_raw("8001"), source="freelancer")
    env.db.set_status(lead, "preview_ready")
    env.db.set_status(lead, "sending")

    recovered = await env.service.recover_sending()
    assert len(recovered) == 1
    assert env.db.get_lead(lead.id).status == "send_unknown"
    assert env.mcp.calls == []


def test_config_and_telegram_freelancer_wiring(tmp_path) -> None:
    sources = load_sources(REPO / "config" / "searches.yaml")
    fln = sources["freelancer"]
    assert fln["enabled"] is True
    assert fln["bids_enabled"] is False
    assert fln["bids_per_day"] == 2
    assert fln["bids_per_month"] == 6

    settings = make_settings(tmp_path)
    assert settings.load_freelancer_token() is None
    _write_token(settings, "abc-123")
    assert settings.load_freelancer_token() == "abc-123"

    settings.telegram_bot_token = "123456:test"
    settings.telegram_chat_id = 123
    app = build_application(settings, build_env(tmp_path).service)
    commands = {
        cmd
        for group in app.handlers.values()
        for handler in group
        for cmd in (getattr(handler, "commands", None) or ())
    }
    assert "freelancer" in commands
