from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

import httpx

from ronin.http import Http, HttpError
from ronin.jobs import normalize_job
from ronin.portals.himalayas import fetch_himalayas, parse_himalayas
from ronin.portals.hn import fetch_hn, parse_hn_thread, prefilter_hn
from ronin.portals.jobicy import fetch_jobicy, parse_jobicy
from ronin.portals.parsing import html_to_text
from ronin.portals.pythonorg import fetch_pythonorg, parse_pythonorg_feed
from ronin.portals.workingnomads import fetch_workingnomads, parse_workingnomads
from ronin.portals.wwr import fetch_wwr, parse_wwr_feed

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


FREELANCER_THREAD = {
    "children": [
        {
            "id": 101,
            "created_at": "2026-12-02T10:00:00.000Z",
            "text": (
                "<p>SEEKING FREELANCER | Remote | Python</p>"
                "<p>Contact me@example.com</p>"
            ),
        },
        {
            "id": 102,
            "created_at": "2026-12-02T11:00:00.000Z",
            "text": "<p>SEEKING WORK | Remote | Rails</p>",
        },
        {
            "id": 103,
            "created_at": "2026-12-02T12:00:00.000Z",
            "children": [{"id": 999, "text": "SEEKING FREELANCER nested"}],
        },
    ]
}

HIRING_THREAD = {
    "children": [
        {
            "id": 201,
            "created_at": "2026-12-03T10:00:00.000Z",
            "text": "<p>Acme | Backend Engineer | REMOTE | Contract, 20 h/week</p>",
        },
        {
            "id": 202,
            "created_at": "2026-12-03T11:00:00.000Z",
            "text": "<p>Beta | Onsite only | Full-time, no remote</p>",
        },
        {
            "id": 203,
            "created_at": "2026-12-03T12:00:00.000Z",
            "text": "<p>Gamma | Part-time | Remote</p>",
        },
        {
            "id": 204,
            "created_at": "2026-12-03T13:00:00.000Z",
            "text": "<p>SEEKING WORK | Remote | Contract | Rails</p>",
        },
        {
            "id": 205,
            "created_at": "2026-12-03T14:00:00.000Z",
            "text": (
                "<p>Location: Berlin</p><p>Remote: Yes</p>"
                "<p>Willing to relocate: No</p><p>Contract or part-time</p>"
            ),
        },
    ]
}


def test_parse_hn_returns_all_top_level_comments() -> None:
    freelancer = parse_hn_thread(FREELANCER_THREAD, "freelancer")
    hiring = parse_hn_thread(HIRING_THREAD, "hiring")
    assert [job["id"] for job in freelancer] == ["101", "102"]
    assert [job["id"] for job in hiring] == ["201", "202", "203", "204", "205"]
    assert freelancer[0]["url"] == "https://news.ycombinator.com/item?id=101"
    assert freelancer[0]["created_at"] == "2026-12-02T10:00:00.000Z"
    assert "me@example.com" in freelancer[0]["description"]
    assert freelancer[0]["title"] == "Remote"


def test_prefilter_freelancer_keeps_only_seeking_freelancer() -> None:
    jobs = parse_hn_thread(FREELANCER_THREAD, "freelancer")
    kept, dropped = prefilter_hn(jobs)
    assert [job["id"] for job in kept] == ["101"]
    assert dropped == 1


def test_prefilter_hiring_keeps_contract_mentions() -> None:
    jobs = parse_hn_thread(HIRING_THREAD, "hiring")
    kept, dropped = prefilter_hn(jobs, contract_only=True)
    assert [job["id"] for job in kept] == ["201", "203"]
    assert dropped == 3
    assert kept[0]["title"] == "Acme"


def test_prefilter_hiring_without_contract_only_keeps_full_time() -> None:
    jobs = parse_hn_thread(HIRING_THREAD, "hiring")
    kept, dropped = prefilter_hn(jobs, contract_only=False)
    assert [job["id"] for job in kept] == ["201", "202", "203"]
    assert dropped == 2


def test_contract_terms_cover_hourly_and_rates() -> None:
    def keep(text: str) -> bool:
        jobs = [
            {
                "id": "1",
                "kind": "hiring",
                "title": "x",
                "url": "https://example.test/1",
                "description": text,
            }
        ]
        return bool(prefilter_hn(jobs)[0])

    assert keep("We offer $80/h")
    assert keep("paid per hour")
    assert keep("hourly rate")
    assert keep("Contractor wanted")
    assert not keep("Full-time onsite role")


def test_html_to_text_converts_entities_and_breaks() -> None:
    text = html_to_text("<p>Hola &amp; chau</p><p>línea 2</p>")
    assert text == "Hola & chau\nlínea 2"


def _hn_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search_by_date"):
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "objectID": "900",
                            "title": (
                                "Ask HN: Freelancer? Seeking freelancer? (Dec 2026)"
                            ),
                            "created_at": "2026-12-01T16:00:00Z",
                        },
                        {
                            "objectID": "901",
                            "title": "Ask HN: Who is hiring? (Dec 2026)",
                            "created_at": "2026-12-01T16:00:00Z",
                        },
                        {
                            "objectID": "800",
                            "title": "Ask HN: Who is hiring? (Nov 2026)",
                            "created_at": "2026-11-01T16:00:00Z",
                        },
                    ]
                },
            )
        if request.url.path.endswith("/items/900"):
            return httpx.Response(200, json=FREELANCER_THREAD)
        if request.url.path.endswith("/items/901"):
            return httpx.Response(200, json=HIRING_THREAD)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def test_fetch_hn_discovers_newest_threads_and_parses() -> None:
    http = Http(transport=_hn_transport())
    jobs = await fetch_hn(http, {"threads": ["freelancer", "hiring"]})
    assert [job["id"] for job in jobs] == [
        "101",
        "102",
        "201",
        "202",
        "203",
        "204",
        "205",
    ]


def test_fetch_hn_uses_user_agent_and_retries_connect_once() -> None:
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers.get("user-agent"))
        if len(calls) == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={"hits": []})

    import asyncio

    http = Http(transport=httpx.MockTransport(handler))
    body = asyncio.run(http.get_text("https://example.test"))
    assert json.loads(body) == {"hits": []}
    assert calls == ["Ronin/0.1 (personal job alerts)"] * 2


def test_http_caps_response_size() -> None:
    import asyncio

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"x" * 200)
    )
    http = Http(transport=transport, max_bytes=50)
    try:
        asyncio.run(http.get_text("https://example.test"))
    except HttpError as exc:
        assert "50" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("debía fallar por tamaño")


async def test_http_default_cap_fits_large_wwr_feeds() -> None:
    mb = 1024 * 1024

    def respond(size: int) -> httpx.MockTransport:
        return httpx.MockTransport(
            lambda request: httpx.Response(200, content=b"x" * size)
        )

    text = await Http(transport=respond(5 * mb)).get_text("https://example.test")
    assert len(text) == 5 * mb
    try:
        await Http(transport=respond(9 * mb)).get_text("https://example.test")
    except HttpError:
        pass
    else:  # pragma: no cover
        raise AssertionError("debía fallar por tamaño")


WWR_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Acme: Python Engineer</title>
      <type>Contract</type>
      <link>https://weworkremotely.com/remote-jobs/acme-python</link>
      <guid>https://weworkremotely.com/remote-jobs/acme-python</guid>
      <pubDate>Wed, 18 Nov 2026 00:12:31 +0000</pubDate>
      <description>&lt;p&gt;Build &amp;amp; ship with Python.&lt;/p&gt;</description>
    </item>
    <item>
      <title>Beta: Full-time Rails</title>
      <type>Full-Time</type>
      <link>https://weworkremotely.com/remote-jobs/beta-rails</link>
      <guid>https://weworkremotely.com/remote-jobs/beta-rails</guid>
      <pubDate>Thu, 19 Nov 2026 00:12:31 +0000</pubDate>
      <description>&lt;p&gt;Office role.&lt;/p&gt;</description>
    </item>
    <item>
      <title>Gamma: Freelance DevOps</title>
      <link>https://weworkremotely.com/remote-jobs/gamma-devops</link>
      <guid>https://weworkremotely.com/remote-jobs/gamma-devops</guid>
      <pubDate>Fri, 20 Nov 2026 00:12:31 +0000</pubDate>
      <description>&lt;p&gt;Short freelance gig.&lt;/p&gt;</description>
    </item>
  </channel>
</rss>
"""


def test_parse_wwr_contract_only() -> None:
    jobs = parse_wwr_feed(WWR_FEED, contract_only=True)
    assert [job["id"].rsplit("/", 1)[-1] for job in jobs] == [
        "acme-python",
        "gamma-devops",
    ]
    assert jobs[0]["url"] == "https://weworkremotely.com/remote-jobs/acme-python"
    assert jobs[0]["created_at"].startswith("2026-11-18")
    assert jobs[0]["description"] == "Build & ship with Python."


def test_wwr_pubdate_maps_to_published_at() -> None:
    from ronin.jobs import normalize_job

    job = normalize_job(parse_wwr_feed(WWR_FEED, contract_only=True)[0])
    assert job["published_at"] is not None
    assert job["published_at"].year == 2026


def test_parse_wwr_keeps_all_when_not_contract_only() -> None:
    jobs = parse_wwr_feed(WWR_FEED, contract_only=False)
    assert len(jobs) == 3


async def test_fetch_wwr_reads_each_feed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=WWR_FEED)

    jobs = await fetch_wwr(
        Http(transport=httpx.MockTransport(handler)),
        {
            "feeds": ["https://a.test/feed", "https://b.test/feed"],
            "contract_only": True,
        },
    )
    assert [job["id"].rsplit("/", 1)[-1] for job in jobs] == [
        "acme-python",
        "gamma-devops",
    ]


WWR_FEEDS = [
    "https://a.test/categories/remote-back-end-programming-jobs.rss",
    "https://b.test/categories/remote-full-stack-programming-jobs.rss",
    "https://c.test/categories/remote-devops-sysadmin-jobs.rss",
]


def _wwr_transport(broken: set[str]) -> httpx.MockTransport:
    other = WWR_FEED.replace("acme-python", "delta-python").replace(
        "gamma-devops", "epsilon-devops"
    )
    feeds = {"a.test": WWR_FEED, "c.test": other}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host in broken:
            if host == "b.test":
                return httpx.Response(200, text="<rss><channel>")
            return httpx.Response(503)
        return httpx.Response(200, text=feeds[host])

    return httpx.MockTransport(handler)


async def test_fetch_wwr_one_feed_failing_keeps_the_others(caplog) -> None:
    http = Http(transport=_wwr_transport({"b.test"}))
    with caplog.at_level("WARNING", logger="ronin.portals.wwr"):
        jobs = await fetch_wwr(http, {"feeds": WWR_FEEDS, "contract_only": True})
    assert [job["id"].rsplit("/", 1)[-1] for job in jobs] == [
        "acme-python",
        "gamma-devops",
        "delta-python",
        "epsilon-devops",
    ]
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "remote-full-stack-programming-jobs" in message
    assert "ParseError" in message
    assert "b.test" not in message


async def test_fetch_wwr_all_feeds_failing_raises() -> None:
    http = Http(transport=_wwr_transport({"a.test", "b.test", "c.test"}))
    try:
        await fetch_wwr(http, {"feeds": WWR_FEEDS, "contract_only": True})
    except (HttpError, ElementTree.ParseError):
        pass
    else:  # pragma: no cover
        raise AssertionError("debía fallar si todos los feeds fallan")


def test_parse_himalayas_hourly_rate_and_application_link() -> None:
    jobs = parse_himalayas(_fixture("himalayas.json"))
    assert [job["id"] for job in jobs] == [
        "https://himalayas.app/companies/example-library/jobs/"
        "catalogue-developer-remote",
        "https://himalayas.app/companies/example-greenhouses/jobs/"
        "firmware-engineer-sensors",
    ]
    hourly = jobs[0]
    assert hourly["url"] == (
        "https://himalayas.app/companies/example-library/jobs/"
        "catalogue-developer-remote?utm_source=api"
    )
    assert hourly["job_type"] == "hourly"
    assert hourly["budget"] == "55-95 USD/hr"
    assert "55-95" in hourly["description"]
    assert hourly["created_at"].startswith("2026-")
    normalized = normalize_job(hourly)
    assert normalized["hourly_min"] == 55
    assert normalized["hourly_max"] == 95


def test_parse_himalayas_annual_salary_is_not_a_rate() -> None:
    jobs = parse_himalayas(_fixture("himalayas.json"))
    salary = jobs[1]
    assert "job_type" not in salary
    assert "budget" not in salary
    assert "42000-58000" in salary["description"]
    normalized = normalize_job(salary)
    assert normalized["fixed_amount"] is None
    assert normalized["hourly_min"] is None
    assert normalized["hourly_max"] is None


def test_parse_jobicy_keeps_contract_and_maps_hourly_rate() -> None:
    payload = _fixture("jobicy.json")
    payload["jobs"].append(
        {
            "id": 1,
            "url": "https://jobicy.com/jobs/1-full-time",
            "jobTitle": "Full time role",
            "jobType": ["Full-Time"],
            "jobTypeSlugs": ["full-time"],
            "jobDescription": "<p>Full time only</p>",
            "pubDate": "2026-12-15T00:00:00+00:00",
        }
    )
    jobs = parse_jobicy(payload)
    assert [job["id"] for job in jobs] == ["900101", "900102"]
    hourly = jobs[0]
    assert hourly["url"] == (
        "https://jobicy.com/jobs/900101-recipe-translator-tooling-developer"
    )
    assert hourly["job_type"] == "hourly"
    assert "USD 70-85/hora" in hourly["description"]
    assert normalize_job(hourly)["hourly_min"] == 70
    yearly = jobs[1]
    assert "job_type" not in yearly
    assert "48000-54000" in yearly["description"]
    assert normalize_job(yearly)["fixed_amount"] is None


async def test_fetch_himalayas_dedupes_across_queries() -> None:
    payload = _fixture("himalayas.json")
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.params.get("q", ""))
        return httpx.Response(200, json=payload)

    http = Http(transport=httpx.MockTransport(handler))
    jobs = await fetch_himalayas(http, {"queries": ["python", "fastapi"]})
    assert requested == ["python", "fastapi"]
    assert len(jobs) == 2


async def test_fetch_himalayas_one_query_failing_keeps_the_other(caplog) -> None:
    payload = _fixture("himalayas.json")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("q") == "python":
            return httpx.Response(503)
        return httpx.Response(200, json=payload)

    http = Http(transport=httpx.MockTransport(handler))
    with caplog.at_level("WARNING", logger="ronin.portals.himalayas"):
        jobs = await fetch_himalayas(http, {"queries": ["python", "fastapi"]})
    assert len(jobs) == 2
    assert "HttpError" in caplog.text


def test_parse_workingnomads_keeps_matching_category_and_contract() -> None:
    jobs = parse_workingnomads(
        _fixture("workingnomads.json"), categories=["development"]
    )
    assert [job["id"] for job in jobs] == [
        "https://www.workingnomads.com/job/go/202",
        "https://www.workingnomads.com/job/go/201",
        "https://www.workingnomads.com/job/go/204",
        "https://www.workingnomads.com/job/go/207",
    ]
    job = next(
        item
        for item in jobs
        if item["id"] == "https://www.workingnomads.com/job/go/201"
    )
    assert job["title"] == "Senior Python Developer"
    assert job["url"] == "https://www.workingnomads.com/job/go/201"
    assert job["created_at"] == "2026-12-15T09:30:00-05:00"
    assert job["description"].startswith("Example Crew matches programmers")


def test_parse_workingnomads_uses_normalized_url_as_id() -> None:
    jobs = parse_workingnomads(
        [
            {
                "title": "Contract role",
                "company_name": "Acme",
                "category_name": "Development",
                "description": "<p>Contract work</p>",
                "url": "https://x.test/job/go/9/?utm_source=feed&ref=1",
                "pub_date": "2026-12-17T04:16:56-05:00",
            }
        ],
        categories=["development"],
    )
    assert [job["id"] for job in jobs] == ["https://x.test/job/go/9"]
    assert jobs[0]["url"] == "https://x.test/job/go/9"
    assert jobs[0]["created_at"] == "2026-12-17T04:16:56-05:00"


def test_parse_workingnomads_category_filter_is_case_insensitive() -> None:
    jobs = parse_workingnomads(
        _fixture("workingnomads.json"), categories=["DEVELOPMENT"]
    )
    assert "https://www.workingnomads.com/job/go/205" not in [job["id"] for job in jobs]
    jobs = parse_workingnomads(_fixture("workingnomads.json"), categories=["marketing"])
    assert [job["id"] for job in jobs] == ["https://www.workingnomads.com/job/go/205"]


def test_parse_workingnomads_contract_only_skips_full_time() -> None:
    jobs = parse_workingnomads(
        _fixture("workingnomads.json"), categories=["development"], contract_only=True
    )
    assert "https://www.workingnomads.com/job/go/206" not in [job["id"] for job in jobs]
    jobs = parse_workingnomads(
        _fixture("workingnomads.json"),
        categories=["development"],
        contract_only=False,
    )
    assert "https://www.workingnomads.com/job/go/206" in [job["id"] for job in jobs]


def test_parse_workingnomads_dedupes_and_skips_missing_url() -> None:
    jobs = parse_workingnomads(
        _fixture("workingnomads.json"), categories=["development"]
    )
    ids = [job["id"] for job in jobs]
    assert ids.count("https://www.workingnomads.com/job/go/204") == 1
    assert not any("?" in job_id or job_id.endswith("/") for job_id in ids)


def test_parse_workingnomads_caps_posts_per_company() -> None:
    payload = _fixture("workingnomads.json")
    ids = [
        job["id"]
        for job in parse_workingnomads(
            payload, categories=["development"], max_per_company=1
        )
    ]
    assert ids == [
        "https://www.workingnomads.com/job/go/202",
        "https://www.workingnomads.com/job/go/204",
        "https://www.workingnomads.com/job/go/207",
    ]
    ids = [
        job["id"]
        for job in parse_workingnomads(
            payload, categories=["development"], max_per_company=0
        )
    ]
    assert "https://www.workingnomads.com/job/go/203" in ids


def test_parse_workingnomads_fresh_post_beats_older_same_company() -> None:
    payload = [
        {
            "title": "Old contract role",
            "company_name": "Acme",
            "category_name": "Development",
            "description": "Contract work",
            "url": "https://x.test/old-1",
            "pub_date": "2026-12-01T00:00:00+00:00",
        },
        {
            "title": "Older contract role",
            "company_name": "Acme",
            "category_name": "Development",
            "description": "Contract work",
            "url": "https://x.test/old-2",
            "pub_date": "2026-12-02T00:00:00+00:00",
        },
        {
            "title": "Fresh contract role",
            "company_name": "Acme",
            "category_name": "Development",
            "description": "Contract work",
            "url": "https://x.test/fresh",
            "pub_date": "2026-12-17T00:00:00+00:00",
        },
    ]
    ids = [
        job["id"]
        for job in parse_workingnomads(
            payload, categories=["development"], max_per_company=2
        )
    ]
    assert ids == ["https://x.test/fresh", "https://x.test/old-2"]


def test_parse_workingnomads_age_filter_runs_before_company_cap() -> None:
    payload = [
        {
            "title": f"Old contract role {index}",
            "company_name": "Acme",
            "category_name": "Development",
            "description": "Contract work",
            "url": f"https://x.test/old-{index}",
            "pub_date": "2026-01-01T00:00:00+00:00",
        }
        for index in range(2)
    ] + [
        {
            "title": f"Fresh contract role {index}",
            "company_name": "Acme",
            "category_name": "Development",
            "description": "Contract work",
            "url": f"https://x.test/fresh-{index}",
            "pub_date": f"2026-12-1{index + 6}T00:00:00+00:00",
        }
        for index in range(2)
    ]
    now = datetime(2026, 12, 18, tzinfo=UTC)
    ids = [
        job["id"]
        for job in parse_workingnomads(
            payload,
            categories=["development"],
            max_per_company=2,
            max_age_hours=72,
            now=now,
        )
    ]
    assert ids == ["https://x.test/fresh-1", "https://x.test/fresh-0"]
    ids = [
        job["id"]
        for job in parse_workingnomads(
            payload,
            categories=["development"],
            max_per_company=2,
            max_age_hours=None,
            now=now,
        )
    ]
    assert "https://x.test/fresh-1" in ids
    assert "https://x.test/fresh-0" in ids


def test_parse_workingnomads_rejects_non_list_payload() -> None:
    for payload in ("texto", 42, 3.5, None, True):
        assert parse_workingnomads(payload, categories=["development"]) == []


async def test_fetch_workingnomads_null_max_per_company_uses_default() -> None:
    payload = _fixture("workingnomads.json")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    http = Http(transport=httpx.MockTransport(handler))
    jobs = await fetch_workingnomads(
        http,
        {"categories": ["development"], "max_per_company": None},
    )
    assert [job["id"] for job in jobs] == [
        "https://www.workingnomads.com/job/go/202",
        "https://www.workingnomads.com/job/go/201",
        "https://www.workingnomads.com/job/go/204",
        "https://www.workingnomads.com/job/go/207",
    ]


def test_parse_workingnomads_tolerates_alternate_fields() -> None:
    jobs = parse_workingnomads(
        [
            "bad",
            {"title": "No id or url", "category": "Development"},
            {
                "job_title": "Contract role",
                "apply_url": "https://x.test/7/?utm_source=feed",
                "job_description": "<p>Contract work</p>",
                "category": "Development",
                "date": 1797249833,
            },
        ],
        categories=["development"],
    )
    assert [job["id"] for job in jobs] == ["https://x.test/7"]
    assert jobs[0]["title"] == "Contract role"
    assert jobs[0]["url"] == "https://x.test/7"
    assert jobs[0]["created_at"] is not None


async def test_fetch_workingnomads_uses_config_and_filters() -> None:
    payload = _fixture("workingnomads.json")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=payload)

    http = Http(transport=httpx.MockTransport(handler))
    jobs = await fetch_workingnomads(
        http,
        {"categories": ["development"], "contract_only": True, "max_per_company": 1},
    )
    assert seen == ["https://www.workingnomads.com/api/exposed_jobs/"]
    assert [job["id"] for job in jobs] == [
        "https://www.workingnomads.com/job/go/202",
        "https://www.workingnomads.com/job/go/204",
        "https://www.workingnomads.com/job/go/207",
    ]


async def test_fetch_jobicy_uses_configured_url() -> None:
    payload = _fixture("jobicy.json")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=payload)

    http = Http(transport=httpx.MockTransport(handler))
    jobs = await fetch_jobicy(http, {})
    assert seen == ["https://jobicy.com/api/jobs?count=100&type=contract"]
    assert [job["id"] for job in jobs] == ["900101", "900102"]


def test_parse_pythonorg_keeps_remote_contract() -> None:
    jobs = parse_pythonorg_feed(_fixture_text("pythonorg.xml"), contract_only=True)
    assert [job["id"] for job in jobs] == [
        "https://www.python.org/jobs/900002/",
        "https://www.python.org/jobs/900001/",
    ]
    assert all(job["created_at"] is None for job in jobs)
    assert jobs[0]["url"] == "https://www.python.org/jobs/900002/"
    assert "contract" in jobs[0]["description"]
    assert "jobs@example.test" in jobs[1]["description"]


def test_parse_pythonorg_contract_only_false_keeps_remote_roles() -> None:
    jobs = parse_pythonorg_feed(_fixture_text("pythonorg.xml"), contract_only=False)
    assert [job["id"] for job in jobs] == [
        "https://www.python.org/jobs/900004/",
        "https://www.python.org/jobs/900002/",
        "https://www.python.org/jobs/900001/",
    ]
    assert "https://www.python.org/jobs/900003/" not in {job["id"] for job in jobs}


async def test_fetch_pythonorg_reads_the_public_feed() -> None:
    xml = _fixture_text("pythonorg.xml")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text=xml)

    http = Http(transport=httpx.MockTransport(handler))
    jobs = await fetch_pythonorg(http, {})
    assert seen == ["https://www.python.org/jobs/feed/rss/"]
    assert [job["id"] for job in jobs] == [
        "https://www.python.org/jobs/900002/",
        "https://www.python.org/jobs/900001/",
    ]


async def test_fetch_hn_reads_both_threads_dedupes_and_filters_freelancers() -> None:
    freelancer_thread = {
        "children": [
            {
                "id": 301,
                "created_at": "2026-12-04T10:00:00.000Z",
                "text": "<p>SEEKING FREELANCER | Remote | Python</p><p>$60/h</p>",
            },
            {
                "id": 302,
                "created_at": "2026-12-04T11:00:00.000Z",
                "text": "<p>SEEKING WORK | Remote | Rails</p>",
            },
            {
                "id": 303,
                "created_at": "2026-12-04T12:00:00.000Z",
                "text": "<p>SEEKING FREELANCER | Contract | API</p>",
            },
        ]
    }
    hiring_thread = {
        "children": [
            {
                "id": 301,
                "created_at": "2026-12-05T10:00:00.000Z",
                "text": "<p>Duplicate id | Contract | Remote</p>",
            },
            {
                "id": 401,
                "created_at": "2026-12-05T11:00:00.000Z",
                "text": "<p>Acme | Backend | Contract, part-time</p>",
            },
            {
                "id": 402,
                "created_at": "2026-12-05T12:00:00.000Z",
                "text": "<p>Onsite | Full-time only</p>",
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search_by_date"):
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "objectID": "950",
                            "title": "Ask HN: Who is hiring? (Dec 2026)",
                            "created_at": "2026-12-01T16:00:00Z",
                        },
                        {
                            "objectID": "951",
                            "title": (
                                "Ask HN: Freelancer? Seeking freelancer? (Dec 2026)"
                            ),
                            "created_at": "2026-12-01T16:00:00Z",
                        },
                    ]
                },
            )
        if request.url.path.endswith("/items/950"):
            return httpx.Response(200, json=hiring_thread)
        if request.url.path.endswith("/items/951"):
            return httpx.Response(200, json=freelancer_thread)
        return httpx.Response(404)

    http = Http(transport=httpx.MockTransport(handler))
    jobs = await fetch_hn(http, {"threads": ["freelancer", "hiring"]})

    ids = [job["id"] for job in jobs]
    assert ids == ["301", "302", "303", "401", "402"]
    assert len(ids) == len(set(ids))
    kept, dropped = prefilter_hn(jobs)
    freelancer_ids = [job["id"] for job in kept if job["kind"] == "freelancer"]
    assert freelancer_ids == ["301", "303"]
    assert dropped == 2
