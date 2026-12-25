from __future__ import annotations

from datetime import UTC, datetime

from ronin.jobs import (
    parse_budget,
    parse_get,
    parse_search,
    proposal_lower_bound,
)


def test_parse_search_accepts_string_booleans_and_numeric_dates() -> None:
    job = parse_search(
        {
            "id": "42",
            "job_type": "fixed_price",
            "budget": "$300",
            "applied": "yes",
            "can_apply": "no",
            "published_date": 1_700_000_000,
            "connect_price": "7",
            "screening_questions": [
                {"question": " ¿Cuándo? "},
                {"text": "Experiencia"},
                {"note": "sin pregunta"},
                "  ",
                123,
            ],
            "description_snippet": "snippet",
            "budget_min": "100",
            "budget_max": "bad",
            "bid_count": "3",
        }
    )
    assert job["job_id"] == "42"
    assert job["job_type"] == "fixed"
    assert job["fixed_amount"] == 300
    assert job["applied"] is True
    assert job["can_apply"] is False
    assert job["published_at"] == datetime.fromtimestamp(1_700_000_000, UTC)
    assert job["connects_cost"] == 7
    assert job["screening_questions"] == ["¿Cuándo?", "Experiencia"]
    assert job["description"] == "snippet"
    assert job["budget_min"] == 100
    assert job["budget_max"] is None
    assert job["bid_count"] == 3


def test_parse_search_millisecond_timestamp_and_naive_iso_date() -> None:
    millis = parse_search({"published_date": 1_700_000_000_000})
    naive = parse_search({"created_at": "2026-01-02T03:04:05"})
    assert millis["published_at"] == datetime.fromtimestamp(1_700_000_000, UTC)
    assert naive["published_at"] == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_parse_search_ignores_invalid_and_unexpected_dates() -> None:
    assert parse_search({"published_date": "not a date"})["published_at"] is None
    assert parse_search({"published_date": ["2026"]})["published_at"] is None
    assert parse_search({"applied": "maybe", "can_apply": 1})["applied"] is None
    assert parse_search({"job_type": 7})["job_type"] is None


def test_parse_search_accepts_false_string_booleans() -> None:
    job = parse_search({"applied": "0", "can_apply": "FALSE", "skills": "python"})
    assert job["applied"] is False
    assert job["can_apply"] is False
    assert job["skills"] == []


def test_parse_search_descriptions_fallbacks_and_country_dict() -> None:
    from_description = parse_search({"job_description": "full body"})
    from_client = parse_search({"client": {"country": {"country": "Argentina"}}})
    assert from_description["description"] == "full body"
    assert from_client["client_country"] == "Argentina"


def test_parse_search_handles_bad_numeric_strings() -> None:
    job = parse_search(
        {
            "connects_cost": "abc",
            "bid_period": object(),
            "budget_min": True,
            "applied": "true",
        }
    )
    assert job["connects_cost"] is None
    assert job["bid_period"] is None
    assert job["budget_min"] is None


def test_parse_budget_variants() -> None:
    assert parse_budget("", "fixed") == (None, None, None)
    assert parse_budget(None, "hourly") == (None, None, None)
    assert parse_budget(250, "hourly") == (None, None, 250)
    assert parse_budget("$1,000-$2,000", "hourly") == (None, 1000, 2000)
    assert parse_budget("Up to $30/hr", None) == (None, None, 30)
    assert parse_budget("$40+/hr", "hourly") == (None, 40, None)
    assert parse_budget("hourly $50", None) == (None, 50, 50)
    assert parse_budget("$100-$200 budget", None) == (200, None, None)


def test_parse_get_hourly_terms_from_various_fields() -> None:
    detail = parse_get(
        {
            "data": {
                "marketplaceJobPosting": {
                    "id": "9",
                    "contractTerms": {
                        "contractType": "HOURLY",
                        "hourlyContractTerms": {"min": "30", "max": "60"},
                    },
                }
            }
        }
    )
    assert detail["job_type"] == "hourly"
    assert detail["hourly_min"] == 30
    assert detail["hourly_max"] == 60


def test_parse_get_hourly_terms_amount_raw_value() -> None:
    detail = parse_get(
        {
            "data": {
                "marketplaceJobPosting": {
                    "contractTerms": {
                        "contractType": "HOURLY",
                        "hourlyTerms": {
                            "amount": {"rawValue": None},
                            "rate": {"rawValue": "45"},
                        },
                    }
                }
            }
        }
    )
    assert detail["hourly_min"] == 45
    assert detail["hourly_max"] == 45


def test_parse_get_hourly_falls_back_to_detail_rates() -> None:
    detail = parse_get(
        {
            "data": {
                "marketplaceJobPosting": {
                    "contractTerms": {
                        "contractType": "HOURLY",
                        "hourly": "not-a-dict",
                        "hourlyTerms": {"min": "bad"},
                    }
                }
            },
            "hourly_rate_min": "20",
            "hourly_rate_max": "40",
        }
    )
    assert detail["hourly_min"] == 20
    assert detail["hourly_max"] == 40


def test_parse_get_without_rates_omits_hourly_fields() -> None:
    detail = parse_get(
        {
            "data": {
                "marketplaceJobPosting": {
                    "contractTerms": {
                        "contractType": "HOURLY",
                        "hourlyTerms": {"minRate": "bad"},
                    }
                }
            }
        }
    )
    assert "hourly_min" not in detail
    assert "hourly_max" not in detail


def test_parse_get_hourly_only_high_rate() -> None:
    detail = parse_get(
        {
            "data": {
                "marketplaceJobPosting": {
                    "contractTerms": {
                        "contractType": "HOURLY",
                        "hourlyTerms": {"maxRate": 55},
                    }
                }
            }
        }
    )
    assert "hourly_min" not in detail
    assert detail["hourly_max"] == 55


def test_parse_get_rejects_non_dict_and_unknown_contract() -> None:
    assert parse_get("nope") == {}
    detail = parse_get(
        {
            "data": {
                "marketplaceJobPosting": {"contractTerms": {"contractType": "OTHER"}}
            }
        }
    )
    assert "job_type" not in detail


def test_parse_get_falls_back_to_detail_country_and_proposals() -> None:
    detail = parse_get(
        {
            "client": {"country": {"name": "Peru"}},
            "connects_cost": "4",
            "proposals_tier": "5 to 10",
            "applied": "true",
            "client_record": {"hire_rate_percent": 50},
            "screening_questions": [{"text": "¿Inglés?"}],
        }
    )
    assert detail["client_country"] == "Peru"
    assert detail["connects_cost"] == 4
    assert detail["proposals_tier"] == "5 to 10"
    assert detail["applied"] is True
    assert detail["client_record"] == {"hire_rate_percent": 50}
    assert detail["screening_questions"] == ["¿Inglés?"]


def test_proposal_lower_bound_int_and_unknown_text() -> None:
    assert proposal_lower_bound(12) == 12
    assert proposal_lower_bound("many") is None
    assert proposal_lower_bound(3.5) is None


def test_parse_get_fixed_without_amount_falls_through_to_country() -> None:
    detail = parse_get(
        {
            "data": {
                "marketplaceJobPosting": {
                    "clientCompanyPublic": {"country": "Freedonia"},
                    "contractTerms": {
                        "contractType": "FIXED",
                        "fixedPriceContractTerms": {"amount": {"rawValue": None}},
                    },
                }
            }
        }
    )
    assert detail["job_type"] == "fixed"
    assert "fixed_amount" not in detail
    assert detail["client_country"] == "Freedonia"
