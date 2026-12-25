"""Contracts Finder: lectura de la API con licitaciones inventadas."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ronin.contacts import find_application_email
from ronin.http import HttpError
from ronin.jobs import normalize_job
from ronin.portals.base import PortalError, PortalRateLimited
from ronin.portals.contractsfinder import (
    CONTRACTSFINDER_URL,
    ContractsFinder,
    parse_contractsfinder,
)
from ronin.portals.testing import contract_problems, make_context
from tests.conftest import json_too_deep

TEXT = (Path(__file__).parent / "fixtures" / "contractsfinder.json").read_text("utf-8")
BASE = json.loads(TEXT)["releases"][0]
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
SITE = "https://www.contractsfinder.service.gov.uk/Notice/"
FIRST, SECOND, TRAMS = (f"ocds-inventado-{number}" for number in (1, 2, 3))


def _answer(*releases: object) -> str:
    return json.dumps({"releases": list(releases)})


def _release(ocid: str = "ocds-x", **tender: object) -> dict:
    release = copy.deepcopy(BASE)
    release["ocid"] = ocid
    release["tender"].update(tender)
    return release


def _ids(text: str, **kwargs) -> list[str]:
    return [job["id"] for job in parse_contractsfinder(text, now=NOW, **kwargs)]


def _portal(answer, *, clock=lambda: NOW, **kwargs) -> ContractsFinder:
    transport = httpx.MockTransport(answer)
    return ContractsFinder(
        make_context(ContractsFinder, transport=transport, clock=clock, **kwargs)
    )


def test_contract() -> None:
    assert contract_problems(ContractsFinder) == []
    assert ContractsFinder.info.card_only


async def test_fetch_makes_one_request_and_keeps_small_open_services() -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text=TEXT)

    jobs = await _portal(answer).fetch()

    assert seen == [CONTRACTSFINDER_URL]
    assert [job["id"] for job in jobs] == [FIRST, SECOND]
    job = jobs[0]
    assert job["title"] == "Translation of lighthouse leaflets"
    assert job["url"] == SITE + "00000001-aaaa-4bbb-8ccc-000000000001"
    assert job["created_at"] == "2026-12-21T10:00:00+00:00"
    assert "job_type" not in job
    assert job["description"] == (
        "Organismo: Invented Council\nValor total: GBP 18000\nCierre: 2027-01-15\n\n"
        "Twelve leaflets into three languages.\n"
        "Ask at [ver en el aviso] before the closing date."
    )
    # Un valor de 1 libra es un relleno.
    assert "Valor" not in jobs[1]["description"]


def test_english_text() -> None:
    [job, _] = parse_contractsfinder(TEXT, now=NOW, language="en")
    assert job["description"].startswith(
        "Buyer: Invented Council\nTotal value: GBP 18000\nClosing date: 2027-01-15\n"
    )
    assert "[see the notice]" in job["description"]


async def test_config_sets_the_maximum_and_the_words() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=TEXT)

    async def ids(**config) -> list[str]:
        return [job["id"] for job in await _portal(answer, config=config).fetch()]

    assert await ids(max_value_gbp=0) == [FIRST, SECOND, TRAMS]
    assert await ids(max_value_gbp=None) == [FIRST, SECOND, TRAMS]
    assert await ids(max_value_gbp=10000) == [SECOND]
    assert await ids(keywords=["PHOTOGRAPH", " "]) == [SECOND]
    assert await ids(keywords=["accordion"]) == []


@pytest.mark.parametrize(
    ("keyword", "found"),
    [
        ("translat", True),
        ("TRANSLATION", True),
        ("leaflets", True),
        ("art", False),
        ("lation", False),
        ("cultural  part", True),
        ("ultural part", False),
        ("part cultural", False),
        ("c++", True),
        ("c.+", False),
        ("none", False),
    ],
)
def test_a_keyword_counts_from_the_start_of_a_word(keyword, found) -> None:
    release = _release(
        title="(Translation) of leaflets", description="A cultural\npart, in C++"
    )
    text = _answer(release, _release("ocds-y", title="Tea", description=None))
    expected = ["ocds-x"] if found else []
    assert _ids(text, keywords=[keyword]) == expected
    assert _ids(text, keywords=["accordion", keyword]) == expected


def test_no_email_reaches_the_lead() -> None:
    for job in parse_contractsfinder(TEXT, now=NOW, max_value_gbp=0):
        assert find_application_email(job["description"]) is None
        assert "council.test" not in json.dumps(job)


def test_an_email_written_in_words_is_hidden_too() -> None:
    release = _release(description="Write to leaflets [at] council [dot] test today")
    [job] = parse_contractsfinder(_answer(release), now=NOW)
    assert job["description"].endswith("Write to [ver en el aviso] today")


def test_empty_answer_is_not_an_error() -> None:
    assert _ids(_answer()) == []


@pytest.mark.parametrize(
    "text",
    ["", "null", "[]", "{}", '{"releases": {}}', "<html></html>", "[[["],
)
def test_malformed_answer_is_reported(text: str) -> None:
    with pytest.raises(PortalError) as caught:
        _ids(text)
    assert caught.value.code == "unexpected_answer"


def test_deeply_nested_answer_is_reported(monkeypatch) -> None:
    json_too_deep(monkeypatch, "[[[]]]")
    with pytest.raises(PortalError) as caught:
        _ids("[[[]]]")
    assert caught.value.code == "unexpected_answer"
    assert isinstance(caught.value.__cause__, RecursionError)


def test_odd_rows_are_skipped() -> None:
    no_id = _release()
    del no_id["ocid"]
    no_url = _release(documents=None)
    no_url["id"] = "x"
    odd = {"tender": "texto"}
    assert _ids(_answer(None, "x", {}, odd, no_id, no_url)) == []
    assert _ids(_answer(_release(status="cancelled"))) == []


def test_missing_date_value_and_deadline() -> None:
    release = _release(
        datePublished=None, value=None, tenderPeriod=None, description=None
    )
    del release["date"]
    del release["buyer"]
    [job] = parse_contractsfinder(_answer(release), now=NOW)
    assert job["created_at"] is None
    assert job["description"] == ""
    assert normalize_job(job)["title"] == "Translation of lighthouse leaflets"


@pytest.mark.parametrize("amount", [None, True, "18000", 0, 0.01, 1])
def test_a_value_that_says_nothing_is_not_shown(amount) -> None:
    value = {"amount": amount, "currency": "GBP"}
    [job] = parse_contractsfinder(_answer(_release(value=value)), now=NOW)
    assert "Valor" not in job["description"]


def test_the_maximum_is_only_for_pounds() -> None:
    value = {"amount": 60000, "currency": "EUR"}
    [job] = parse_contractsfinder(_answer(_release(value=value)), now=NOW)
    assert "Valor total: EUR 60000" in job["description"]


def test_the_link_comes_from_the_id_if_the_notice_is_not_listed() -> None:
    documents = [
        {"documentType": "biddingDocuments", "url": SITE + "otro"},
        {"documentType": "tenderNotice", "url": "https://otro.test/x"},
    ]
    [job] = parse_contractsfinder(_answer(_release(documents=documents)), now=NOW)
    assert job["url"] == SITE + "00000001-aaaa-4bbb-8ccc-000000000001"


def test_html_in_fields_becomes_text() -> None:
    release = _release(title="<b>Uno</b> &amp; dos", description="<p>A</p><p>B</p>")
    [job] = parse_contractsfinder(_answer(release), now=NOW)
    assert job["title"] == "Uno & dos"
    assert job["description"].endswith("A\nB")


async def test_wrong_encoding_does_not_break_the_answer() -> None:
    releases = [_release(title="Café")]
    body = json.dumps({"releases": releases}, ensure_ascii=False).encode("latin-1")

    def answer(request: httpx.Request) -> httpx.Response:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        return httpx.Response(200, content=body, headers=headers)

    [job] = await _portal(answer).fetch()
    assert job["title"] == "Caf\ufffd"


def test_an_answer_with_500_entries() -> None:
    releases = [_release(f"ocds-{number}") for number in range(500)]
    assert len(_ids(_answer(*releases, _release("ocds-7")))) == 500


@pytest.mark.parametrize(
    ("status", "headers", "wait"),
    [
        (403, {}, 300),
        (429, {"Retry-After": "60"}, 60),
        (429, {"Retry-After": "Wed, 30 Dec 2026"}, 300),
        (429, {"Retry-After": "9999999999"}, 86400),
    ],
)
async def test_the_limit_stops_the_requests(status, headers, wait) -> None:
    now = [NOW]
    calls: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(status, headers=headers)
        return httpx.Response(200, text=_answer())

    portal = _portal(answer, clock=lambda: now[0])
    with pytest.raises(PortalRateLimited) as caught:
        await portal.fetch()
    assert (caught.value.wait_seconds, caught.value.local) == (wait, False)
    now[0] += timedelta(seconds=wait - 1)
    with pytest.raises(PortalRateLimited) as caught:
        await portal.fetch()
    assert (caught.value.wait_seconds, caught.value.local) == (1, True)
    assert len(calls) == 1
    now[0] += timedelta(seconds=1)
    assert await portal.fetch() == []


async def test_other_http_errors_are_not_a_rate_limit() -> None:
    with pytest.raises(HttpError):
        await _portal(lambda request: httpx.Response(500)).fetch()
