from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from ronin.config import Rubric
from ronin.http import Http, HttpError
from ronin.portals.freelancer.client import (
    DEFAULT_QUERIES,
    TOKEN_HEADER,
    FreelancerAmbiguousError,
    FreelancerApiError,
    FreelancerAuthError,
    FreelancerClient,
    _budget,
    _currency_code,
    _epoch,
    _error_code,
    _error_code_from_payload,
    _error_message,
    _number,
    _owner_country,
    _owner_from_users,
    _owner_verification,
    _period_from_project,
    _project_type,
    _skills,
    bid_amount,
    bid_description,
    bid_period_days,
    fetch_freelancer,
    parse_projects,
    project_bid_count,
    project_rejection,
    project_to_raw,
    project_url,
)
from tests.conftest import REPO

FIXTURES = REPO / "tests" / "fixtures"


def _project(**overrides: object) -> dict:
    base: dict = {
        "id": 1,
        "type": "fixed",
        "currency": {"code": "USD"},
        "budget": {"minimum": 600.0, "maximum": 1000.0},
        "seo_url": "python/Some-Job",
        "title": "Some Job",
        "description": "Build things.",
        "bid_stats": {"bid_count": 3},
        "time_submitted": 1797506500,
        "bidperiod": 7,
    }
    base.update(overrides)
    return base


def _payload(*projects: dict) -> dict:
    return {"status": "success", "result": {"projects": list(projects)}}


def test_number_epoch_currency_budget_type_helpers() -> None:
    assert _number(None) is None
    assert _number(True) is None
    assert _number("not-a-number") is None
    assert _number("12.5") == 12.5
    assert _number(7) == 7.0

    assert _epoch(None) is None
    assert _epoch("bad") is None
    seconds = _epoch(1797506500)
    millis = _epoch(1797506500000)
    assert seconds == datetime(2026, 12, 17, 11, 21, 40, tzinfo=UTC)
    assert millis == seconds

    assert _currency_code({"currency": {"code": " eur "}}) == "EUR"
    assert _currency_code({"currency": {"code": "   "}}) is None
    assert _currency_code({"currency": {"code": 1}}) is None
    assert _currency_code({"currency": " gbp "}) == "GBP"
    assert _currency_code({"currency": "  "}) is None
    assert _currency_code({}) is None

    assert _budget({"budget": "nope"}) == (None, None)
    assert _budget({"budget": {"minimum": "100", "maximum": "bad"}}) == (100.0, None)
    assert _budget({}) == (None, None)

    assert _project_type({"type": " FIXED "}) == "fixed"
    assert _project_type({"type": "other"}) is None
    assert _project_type({}) is None


def test_owner_from_users_and_country_variants() -> None:
    assert _owner_from_users({"owner_id": 1}, None) is None
    assert _owner_from_users({"owner_id": 1}, {"1": "not-a-dict"}) is None
    assert _owner_from_users({"owner_id": None}, {"1": {"id": 1}}) is None
    assert _owner_from_users({"owner_id": 1}, {"1": {"id": 1}}) == {"id": 1}

    assert _owner_country({"owner_info": {"country": {"name": " Spain "}}}) == "Spain"
    assert _owner_country({"owner_info": {"country": " France "}}) == "France"
    assert (
        _owner_country({"owner_info": {"location": {"country": {"name": "Italy"}}}})
        == "Italy"
    )
    assert (
        _owner_country({"owner_info": {"location": {"country": "Germany"}}})
        == "Germany"
    )
    assert _owner_country({"owner_info": {"location": {"name": "Berlin"}}}) == "Berlin"
    assert (
        _owner_country({"owner_info": {"location": {"country": {}, "name": "Rome"}}})
        == "Rome"
    )
    assert (
        _owner_country({"owner_info": {"country": {}, "location": {"name": "  "}}})
        is None
    )
    assert (
        _owner_country(
            {"owner_id": 1}, {"1": {"location": {"country": {"name": "Canada"}}}}
        )
        == "Canada"
    )
    assert _owner_country({"owner_info": {"country": {"name": " "}}}) is None
    assert _owner_country({"owner_info": {"location": "nope"}}) is None
    assert _owner_country({"location": {"country": {"name": "Brazil"}}}) == "Brazil"
    assert _owner_country({"location": {"country": {"name": ""}}}) is None
    assert _owner_country({"location": {"country": "Brazil"}}) is None
    assert _owner_country({}) is None


def test_owner_verification_and_skills_variants() -> None:
    project = {"owner_info": {"status": "bad"}}
    assert _owner_verification(project) == {}

    project = {
        "owner_info": {"status": {"payment_verified": True, "email_verified": "no"}},
        "owner_id": 2,
    }
    users = {"2": {"status": {"identity_verified": False}}}
    assert _owner_verification(project, users) == {"payment_verified": True}

    assert _owner_verification({"owner_info": {"status": {"deposit_made": True}}}) == {
        "deposit_made": True
    }
    assert _owner_verification({"owner_info": {"status": {}}}) == {}
    assert (
        _owner_verification({"owner_info": {"status": {"payment_verified": "no"}}})
        == {}
    )
    assert _owner_verification(
        {"owner_id": 2}, {"2": {"status": {"email_verified": True}}}
    ) == {"email_verified": True}
    assert _owner_verification({}) == {}

    assert _skills({"jobs": "nope"}) == []
    assert _skills(
        {"jobs": [{"name": "Python"}, "bad", {"name": " "}, {"name": "Go"}]}
    ) == [
        "Python",
        "Go",
    ]
    assert _skills({}) == []


def test_url_bid_count_and_period_variants() -> None:
    assert project_url({"seo_url": "/python/Job"}) == (
        "https://www.freelancer.com/projects/python/Job"
    )
    assert project_url({"seo_url": "  "}) is None
    assert project_url({"seo_url": 123}) is None
    assert project_url({}) is None

    assert project_bid_count({"bid_stats": "x"}) is None
    assert project_bid_count({"bid_stats": {"bid_count": True}}) is None
    assert project_bid_count({"bid_stats": {"bid_count": "4"}}) is None
    assert project_bid_count({"bid_stats": {"bid_count": 3.9}}) == 3
    assert project_bid_count({}) is None

    assert _period_from_project({"bidperiod": True}) is None
    assert _period_from_project({"bidperiod": "7"}) is None
    assert _period_from_project({"bidperiod": 0}) is None
    assert _period_from_project({"bidperiod": 5.9}) == 5
    assert _period_from_project({}) is None


def test_project_rejection_unknown_and_missing_fields() -> None:
    base = _project()
    assert project_rejection(base) is None
    assert "tipo" in (project_rejection({**base, "type": "weird"}) or "")
    assert "desconocida" in (project_rejection({**base, "currency": {}}) or "")
    assert "máximo desconocido" in (
        project_rejection({**base, "budget": {"minimum": 600.0}}) or ""
    )
    assert "máxima desconocida" in (
        project_rejection(
            {
                **base,
                "type": "hourly",
                "budget": {"minimum": 50.0},
            }
        )
        or ""
    )
    # No hay bid_stats -> no se rechaza por bids
    assert project_rejection({**base, "bid_stats": None}) is None
    # Configuración explícita de mínimos
    low_fixed = {**base, "budget": {"minimum": 100.0, "maximum": 250.0}}
    assert project_rejection(low_fixed) is not None
    assert project_rejection(low_fixed, {"min_fixed_usd": 200}) is None
    low_hourly = {
        **base,
        "type": "hourly",
        "budget": {"minimum": 20.0, "maximum": 30.0},
    }
    assert project_rejection(low_hourly) is not None
    assert project_rejection(low_hourly, {"min_hourly_usd": 25}) is None


def test_project_to_raw_branch_variants() -> None:
    assert project_to_raw({"title": "X"}) is None
    assert project_to_raw({**_project(), "type": "weird"}) is None
    assert project_to_raw({**_project(), "title": ""}) is None
    assert project_to_raw({**_project(), "seo_url": None}) is None

    # Sin presupuesto ni moneda: no incluye budget y usa "?"
    minimal = project_to_raw(
        {
            "id": 9,
            "type": "fixed",
            "seo_url": "python/No-Budget",
            "title": "No Budget",
        }
    )
    assert minimal is not None
    assert "budget" not in minimal
    assert minimal["currency"] == "?"
    assert minimal["budget_min"] is None
    assert minimal["budget_max"] is None
    assert minimal["created_date"] is None
    assert minimal["published_date"] is None
    assert "client" not in minimal
    assert "client_record" not in minimal

    # Solo mínimo y por hora -> texto con /hr
    hourly = project_to_raw(
        {
            "id": 10,
            "type": "hourly",
            "currency": "USD",
            "budget": {"minimum": 50},
            "seo_url": "python/Hourly",
            "title": "Hourly Job",
            "preview_description": "<b>Short</b> text",
            "bidperiod": "bad",
            "bid_stats": {"bid_count": "bad"},
        }
    )
    assert hourly is not None
    assert hourly["budget"] == "USD 50/hr"
    assert hourly["description"] == "Short text"
    assert hourly["bid_period"] is None
    assert hourly["bid_count"] is None

    # Timestamp en milisegundos con descripción y cliente/verificación
    rich = project_to_raw(
        {
            **_project(id=11),
            "time_submitted": None,
            "submitdate": 1797506500000,
            "owner_info": {
                "country": {"name": "Spain"},
                "status": {"payment_verified": True},
            },
        }
    )
    assert rich is not None
    assert rich["created_date"] == "2026-12-17T11:21:40+00:00"
    assert rich["client"] == {"country": "Spain"}
    assert rich["client_record"] == {"payment_verified": True}
    assert rich["url"] == "https://www.freelancer.com/projects/python/Some-Job"


def test_parse_projects_malformed_shapes() -> None:
    assert parse_projects("nope") == []
    assert parse_projects({"result": "nope"}) == []
    assert parse_projects({"result": {"projects": "nope"}}) == []
    assert parse_projects({"result": {"projects": [], "users": "bad"}}) == []
    valid = _project(id=5)
    jobs = parse_projects(
        {
            "result": {
                "projects": [
                    "junk",
                    {**valid, "id": 6, "seo_url": None},
                    valid,
                ],
                "users": ["not-a-dict"],
            }
        }
    )
    assert [job["id"] for job in jobs] == ["5"]


def test_bid_amount_extra_fixed_branches() -> None:
    rubric = Rubric.load(REPO / "config" / "rubric.yaml")
    pricing = rubric.pricing
    rate_min = float(rubric.filters.get("hourly_rate_min", 25))

    # Sin budget_max pero con fixed_amount: usa fixed_amount como tope
    job = {
        "job_type": "fixed",
        "budget_min": None,
        "budget_max": None,
        "fixed_amount": 1200.0,
    }
    amount, reason, small = bid_amount(job, 10, pricing, rate_min=rate_min)
    assert amount == 450
    assert "en rango" in reason
    assert small is True

    # Sin horas: decide_amount devuelve fixed_amount y se ajusta al mínimo
    below = {
        "job_type": "fixed",
        "budget_min": 500.0,
        "budget_max": 1500.0,
        "fixed_amount": 300.0,
    }
    amount, reason, small = bid_amount(below, None, pricing, rate_min=rate_min)
    assert amount == 500
    assert "mínimo" in reason
    assert small is True

    # Sin horas: decide_amount devuelve fixed_amount y se ajusta al máximo
    above = {
        "job_type": "fixed",
        "budget_min": 500.0,
        "budget_max": 1500.0,
        "fixed_amount": 2000.0,
    }
    amount, reason, small = bid_amount(above, None, pricing, rate_min=rate_min)
    assert amount == 1500
    assert "máximo" in reason
    assert small is False

    # Fallback de días inválido
    assert bid_period_days(None, fallback="bad") == 7
    assert bid_period_days("bad", fallback="bad") == 7

    # Descripción larga sin espacios en el corte
    cut = bid_description("a" * 1600)
    assert len(cut) == 1500
    assert cut.endswith("…")


async def test_get_json_connect_retry_and_errors() -> None:
    calls = 0

    def retry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={"ok": True})

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(retry_handler))
    )
    assert await client._get_json("https://example.invalid/x") == {"ok": True}
    assert calls == 2

    def connect_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = FreelancerClient(
        token=None, http=Http(transport=httpx.MockTransport(connect_fail))
    )
    with pytest.raises(HttpError, match="no se pudo conectar"):
        await client._get_json("https://example.invalid/x")

    def read_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("bad", request=request)

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(read_error))
    )
    with pytest.raises(HttpError, match="error HTTP"):
        await client._get_json("https://example.invalid/x")

    def too_large(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"1234567890")

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(too_large), max_bytes=5)
    )
    with pytest.raises(HttpError, match="mayor a 5 bytes"):
        await client._get_json("https://example.invalid/x")

    def forbidden(request: httpx.Request) -> httpx.Response:
        assert request.headers.get(TOKEN_HEADER) is None
        return httpx.Response(403, json={"status": "error"})

    client = FreelancerClient(
        token=None, http=Http(transport=httpx.MockTransport(forbidden))
    )
    with pytest.raises(FreelancerAuthError):
        await client._get_json("https://example.invalid/x")

    def api_error_code(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error_code": " E1 "})

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(api_error_code))
    )
    with pytest.raises(FreelancerApiError) as exc_info:
        await client._get_json("https://example.invalid/x")
    assert exc_info.value.code == "E1"
    assert "400" in str(exc_info.value)

    def api_error_non_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad")

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(api_error_non_json))
    )
    with pytest.raises(FreelancerApiError) as exc_info:
        await client._get_json("https://example.invalid/x")
    assert exc_info.value.code is None

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(bad_json))
    )
    with pytest.raises(FreelancerApiError, match="no es JSON"):
        await client._get_json("https://example.invalid/x")

    def unexpected_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2, 3])

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(unexpected_json))
    )
    with pytest.raises(FreelancerApiError, match="inesperada"):
        await client._get_json("https://example.invalid/x")


async def test_search_projects_partial_and_total_failure() -> None:
    def partial_handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query")
        if query == "bad":
            return httpx.Response(500, json={"status": "error"})
        return httpx.Response(200, json=_payload(_project(id=1)))

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(partial_handler))
    )
    jobs = await client.search_projects(["bad", "python", "python"])
    assert [job["id"] for job in jobs] == ["1"]

    def all_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"status": "error", "message": "down"})

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(all_fail))
    )
    with pytest.raises(FreelancerApiError, match="500"):
        await client.search_projects(["a", "b"])

    def auth_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"status": "error"})

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(auth_handler))
    )
    assert await client.search_projects(["a"]) == []


async def test_search_projects_default_queries_via_fetch() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("query"))
        return httpx.Response(200, json=_payload())

    http = Http(transport=httpx.MockTransport(handler))
    assert await fetch_freelancer(http, {}, token="tok") == []
    assert seen == DEFAULT_QUERIES


async def test_bidder_id_invalid_payloads() -> None:
    for payload in (
        {"result": None},
        {"result": {}},
        {"result": {"id": "123"}},
        {"result": {"id": True}},
    ):

        def handler(request: httpx.Request, payload: dict = payload) -> httpx.Response:
            return httpx.Response(200, json=payload)

        client = FreelancerClient(
            token="tok", http=Http(transport=httpx.MockTransport(handler))
        )
        with pytest.raises(FreelancerAuthError):
            await client.bidder_id()


async def test_place_bid_success_without_description_and_fallback_result() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        bodies.append(json.loads(request.content.decode("utf-8")))
        assert request.url.params.get("compact") == "true"
        return httpx.Response(200, json={"status": "success", "result": "ok"})

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(handler))
    )
    result = await client.place_bid(project_id=1, bidder_id=2, amount=100.5, period=3)
    assert result == {"status": "success", "result": "ok"}
    assert bodies == [
        {
            "project_id": 1,
            "bidder_id": 2,
            "amount": 100.5,
            "period": 3,
            "milestone_percentage": 100,
        }
    ]


async def test_place_bid_size_auth_json_and_api_errors() -> None:
    def too_large(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"1234567890")

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(too_large), max_bytes=5)
    )
    with pytest.raises(FreelancerAmbiguousError, match="demasiado grande"):
        await client.place_bid(project_id=1, bidder_id=2, amount=1, period=1)

    def forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="no")

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(forbidden))
    )
    with pytest.raises(FreelancerAuthError):
        await client.place_bid(project_id=1, bidder_id=2, amount=1, period=1)

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(bad_json))
    )
    with pytest.raises(FreelancerAmbiguousError, match="no es JSON"):
        await client.place_bid(project_id=1, bidder_id=2, amount=1, period=1)

    def status_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": "error",
                "message": " Algo falló ",
                "error": {"error_code": "NESTED"},
            },
        )

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(status_error))
    )
    with pytest.raises(FreelancerApiError) as exc_info:
        await client.place_bid(project_id=1, bidder_id=2, amount=1, period=1)
    assert str(exc_info.value) == "Algo falló"
    assert exc_info.value.code == "NESTED"

    def status_error_without_message(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "error"})

    client = FreelancerClient(
        token="tok",
        http=Http(transport=httpx.MockTransport(status_error_without_message)),
    )
    with pytest.raises(FreelancerApiError) as exc_info:
        await client.place_bid(project_id=1, bidder_id=2, amount=1, period=1)
    assert "200" in str(exc_info.value)
    assert exc_info.value.code is None


def test_error_code_and_message_helpers() -> None:
    assert _error_code_from_payload("nope") is None
    assert _error_code_from_payload(None) is None
    assert _error_code_from_payload({"code": " C1 "}) == "C1"
    assert _error_code_from_payload({"error_code": "TOP"}) == "TOP"
    assert (
        _error_code_from_payload({"code": "  ", "error": {"code": "NESTED"}})
        == "NESTED"
    )
    assert _error_code_from_payload({"error": {"error_code": "E2"}}) == "E2"
    assert _error_code_from_payload({"error": {"code": "  "}}) is None
    assert _error_code_from_payload({"error": "string"}) is None
    assert _error_code_from_payload({}) is None

    assert _error_message("nope") is None
    assert _error_message(None) is None
    assert _error_message({"message": " hola "}) == "hola"
    assert _error_message({"message": "  ", "error_description": " desc "}) == "desc"
    assert _error_message({"detail": "detalle"}) == "detalle"
    assert _error_message({"message": 123, "detail": "detalle"}) == "detalle"
    assert _error_message({"message": 123}) is None
    assert _error_message({}) is None

    assert _error_code(httpx.Response(400, json={"code": "X"})) == "X"
    assert _error_code(httpx.Response(500, text="bad")) is None


async def test_place_bid_non_object_json_on_2xx_is_ambiguous() -> None:
    def list_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2])

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(list_json))
    )
    with pytest.raises(FreelancerAmbiguousError):
        await client.place_bid(project_id=1, bidder_id=2, amount=1, period=1)


async def test_place_bid_non_object_json_on_4xx_is_api_error() -> None:
    def list_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json=[1, 2])

    client = FreelancerClient(
        token="tok", http=Http(transport=httpx.MockTransport(list_json))
    )
    with pytest.raises(FreelancerApiError) as exc_info:
        await client.place_bid(project_id=1, bidder_id=2, amount=1, period=1)
    assert "422" in str(exc_info.value)
