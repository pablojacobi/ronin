from __future__ import annotations

import httpx

from ronin.http import Http
from ronin.sources import (
    _epoch_time,
    _find_thread,
    _first_line,
    _parse_iso_time,
    _parse_rss_time,
    _pay,
    fetch_himalayas,
    fetch_hn,
    parse_himalayas,
    parse_jobicy,
    parse_pythonorg_feed,
    parse_wwr_feed,
    prefilter_hn,
)

SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"


def _search_transport(hits: list[dict], items: dict[str, dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search_by_date"):
            return httpx.Response(200, json={"hits": hits})
        item_id = request.url.path.rsplit("/", 1)[-1]
        if item_id in items:
            return httpx.Response(200, json=items[item_id])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_first_line_skips_blank_lines_and_handles_empty() -> None:
    assert _first_line("\n   \n  Hola mundo  \n") == "Hola mundo"
    assert _first_line(" \n ") == ""


def test_prefilter_drops_freelancer_without_seeking_header() -> None:
    jobs = [
        {
            "id": "1",
            "kind": "freelancer",
            "description": "Contract Python developer available",
        }
    ]
    kept, dropped = prefilter_hn(jobs)
    assert kept == []
    assert dropped == 1


def test_parse_hn_skips_non_dict_and_missing_id() -> None:
    payload = {"children": ["bad", {"text": "<p>Hello</p>"}, {"id": 5}]}
    from ronin.sources import parse_hn_thread

    assert parse_hn_thread(payload, "hiring") == []


def test_fetch_hn_skips_unknown_kind_and_missing_thread() -> None:
    transport = _search_transport([], {})
    import asyncio

    jobs = asyncio.run(
        fetch_hn(Http(transport=transport), {"threads": ["unknown", "hiring"]})
    )
    assert jobs == []


def test_fetch_hn_dedupes_jobs_matching_two_threads() -> None:
    hits = [
        {
            "objectID": "901",
            "title": "Ask HN: Who is hiring? Freelancer? Seeking freelancer?",
            "created_at": "2026-12-01T16:00:00Z",
        }
    ]
    transport = _search_transport(
        hits,
        {
            "901": {
                "children": [
                    {"id": 1, "text": "<p>Contract role remote</p>"},
                ]
            }
        },
    )
    import asyncio

    jobs = asyncio.run(
        fetch_hn(Http(transport=transport), {"threads": ["hiring", "freelancer"]})
    )
    assert [job["id"] for job in jobs] == ["1"]


def test_fetch_hn_ignores_thread_with_invalid_time_and_no_id() -> None:
    hits = [
        {"title": "Who is hiring?", "created_at": "nope", "objectID": ""},
        {"title": "Who is hiring?", "created_at": 123, "id": "77"},
    ]
    transport = _search_transport(hits, {"77": {"children": []}})
    import asyncio

    assert asyncio.run(fetch_hn(Http(transport=transport), {})) == []


async def test_find_thread_without_needle_fetches_nothing_else() -> None:
    transport = _search_transport([], {})
    assert await _find_thread(Http(transport=transport), "other") is None


def test_parse_rss_times_handle_empty_and_bad_values() -> None:
    assert _parse_rss_time(None) is None
    assert _parse_rss_time("   ") is None
    assert _parse_rss_time("not a date") is None


def test_parse_wwr_skips_items_without_id_and_missing_pubdate() -> None:
    xml = """<?xml version="1.0"?><rss><channel>
    <item><title>No id</title><type>Contract</type></item>
    <item><title>Good</title><type>Contract</type>
      <link>https://x.test/1</link></item>
    </channel></rss>"""
    jobs = parse_wwr_feed(xml, contract_only=True)
    assert [job["id"] for job in jobs] == ["https://x.test/1"]
    assert jobs[0]["created_at"] is None


def test_epoch_time_handles_bad_inputs_and_millis() -> None:
    assert _epoch_time(None) is None
    assert _epoch_time(True) is None
    assert _epoch_time("bad") is None
    assert _epoch_time(1_700_000_000_000) is not None
    assert _epoch_time(1_700_000_000) is not None


def test_pay_variants() -> None:
    assert _pay("USD", True, False, "hourly") == (None, None, None)
    assert _pay("USD", "bad", "also bad", "hourly") == (None, None, None)
    assert _pay(None, None, 50, "weekly") == (
        None,
        None,
        "Pago publicado: ? 50.",
    )
    assert _pay("USD", None, 50, "hourly") == (
        "hourly",
        "50 USD/hr",
        "Pago publicado: USD 50/hora.",
    )
    assert _pay("EUR", 10, None, "hourly") == (
        None,
        None,
        "Pago publicado: EUR 10/hora.",
    )


def test_parse_himalayas_skips_bad_and_incomplete_rows() -> None:
    jobs = parse_himalayas(
        {
            "jobs": [
                "not a dict",
                {"guid": "no-link"},
                {"applicationLink": "https://x.test/no-id"},
                {
                    "guid": "ok",
                    "title": "Role",
                    "applicationLink": "https://x.test/ok",
                    "description": "<p>Body</p>",
                    "pubDate": True,
                },
            ]
        }
    )
    assert [job["id"] for job in jobs] == ["ok"]
    assert jobs[0]["created_at"] is None


async def test_fetch_himalayas_raises_when_every_query_fails() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    http = Http(transport=httpx.MockTransport(handler))
    import pytest

    from ronin.http import HttpError

    with pytest.raises(HttpError):
        await fetch_himalayas(http, {"queries": ["python", "django"]})


def test_parse_iso_time_handles_bad_inputs() -> None:
    assert _parse_iso_time(None) is None
    assert _parse_iso_time(123) is None
    assert _parse_iso_time("not-a-date") is None
    assert _parse_iso_time("2026-01-01T00:00:00") is not None


def test_parse_jobicy_skips_non_dict_and_incomplete_and_keeps_non_contract() -> None:
    payload = {
        "jobs": [
            "bad",
            {"id": 1, "jobTitle": "No url", "jobType": ["Contract"]},
            {
                "url": "https://x.test/2",
                "jobTitle": "Missing id fields",
                "jobType": ["Contract"],
            },
            {
                "jobSlug": "slug-3",
                "url": "https://x.test/3",
                "jobTitle": "Full time",
                "jobType": ["Full-Time"],
                "jobDescription": "<p>Body</p>",
                "pubDate": "bad-date",
            },
        ]
    }
    jobs = parse_jobicy(payload)
    assert jobs == []
    kept = parse_jobicy(payload, contract_only=False)
    ids = [job["id"] for job in kept]
    assert "slug-3" in ids
    assert "bad" not in ids


def test_parse_pythonorg_skips_item_without_link_or_guid() -> None:
    xml = """<?xml version="1.0"?><rss><channel>
    <item><title>Remote contract</title></item>
    <item><title>Remote contract</title><link>https://x.test/1</link></item>
    </channel></rss>"""
    jobs = parse_pythonorg_feed(xml, contract_only=True)
    assert [job["id"] for job in jobs] == ["https://x.test/1"]
