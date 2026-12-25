"""Working Nomads: fechas, formas de payload y opciones mal escritas."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ronin.http import Http
from ronin.portals.workingnomads import fetch_workingnomads, parse_workingnomads


def row(slug: str, **extra) -> dict:
    return {
        "url": f"https://example.com/{slug}",
        "title": f"Contract {slug}",
        "company_name": "Acme",
        **extra,
    }


def http_returning(payload) -> Http:
    return Http(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )


def test_object_payload_reads_the_jobs_key() -> None:
    [job] = parse_workingnomads({"jobs": [row("a")]})

    assert job["url"] == "https://example.com/a"


@pytest.mark.parametrize("payload", ["nope", None, 3])
def test_unknown_payload_shape_yields_nothing(payload) -> None:
    assert parse_workingnomads(payload) == []


@pytest.mark.parametrize("dates", [{}, {"pub_date": "soon"}])
def test_job_without_a_readable_date_is_kept_undated(dates) -> None:
    [job] = parse_workingnomads([row("a", **dates)], max_age_hours=1)

    assert job["created_at"] is None


def test_epoch_written_as_text_is_read() -> None:
    [job] = parse_workingnomads([row("a", pub_date="1700000000")])

    assert job["created_at"] == datetime.fromtimestamp(1_700_000_000, UTC).isoformat()


async def test_invalid_company_cap_falls_back_to_two(caplog) -> None:
    payload = [row("a"), row("b"), row("c")]

    jobs = await fetch_workingnomads(
        http_returning(payload), {"max_per_company": "lots"}
    )

    assert len(jobs) == 2
    assert "max_per_company inválido" in caplog.text


async def test_empty_company_cap_means_two() -> None:
    payload = [row("a"), row("b"), row("c")]

    jobs = await fetch_workingnomads(http_returning(payload), {"max_per_company": None})

    assert len(jobs) == 2


@pytest.mark.parametrize(
    ("max_age", "kept"),
    [("24", ["new"]), ("yesterday", ["new", "old"])],
)
async def test_max_age_from_config(max_age, kept, caplog) -> None:
    now = datetime.now(UTC)
    payload = [
        row("new", pub_date=(now - timedelta(hours=1)).isoformat()),
        row("old", pub_date=(now - timedelta(days=5)).isoformat()),
    ]
    caplog.set_level(logging.WARNING, logger="ronin.portals")

    jobs = await fetch_workingnomads(
        http_returning(payload), {"max_age_hours": max_age}
    )

    assert [job["url"].rsplit("/", 1)[-1] for job in jobs] == kept
    assert ("max_age_hours inválido" in caplog.text) == (max_age == "yesterday")
