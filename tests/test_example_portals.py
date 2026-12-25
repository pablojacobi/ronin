"""Los portales de examples/portals cumplen el contrato y funcionan instalados."""

from __future__ import annotations

import json
import tomllib
from datetime import UTC, datetime
from importlib.metadata import EntryPoint
from pathlib import Path

import httpx
import pytest
import yaml

from ronin.http import Http
from ronin.models import Lead
from ronin.portals.base import (
    PortalAuthNeeded,
    PortalError,
    PortalJobClosed,
    PortalRateLimited,
    PortalRejected,
    PortalResultUnknown,
)
from ronin.portals.testing import contract_problems, make_context
from ronin.service import RoninService
from tests.conftest import build_env, score_payload

PACKAGE = Path(__file__).resolve().parents[1] / "examples" / "portals"
TOKEN = "token-de-prueba"


@pytest.fixture
def points(monkeypatch) -> dict[str, EntryPoint]:
    """Los entry points que declara el pyproject del ejemplo, sin instalarlo."""
    monkeypatch.syspath_prepend(str(PACKAGE))
    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))
    declared = project["project"]["entry-points"]["ronin.portals"]
    return {
        name: EntryPoint(name, value, "ronin.portals")
        for name, value in declared.items()
    }


@pytest.fixture
def board(points):
    return points["exampleboard"].load()


@pytest.fixture
def bids(points):
    return points["examplebids"].load()


def _rows(site: str) -> str:
    row = {
        "id": 7,
        "title": "Catalogue a photo archive",
        "url": f"https://{site}/jobs/7",
        "html": "<p>Remote contract.</p>",
        "published": datetime.now(UTC).isoformat(),
        "currency": "USD",
        "min": 40,
        "max": 60,
        "per": "hour",
    }
    return json.dumps({"jobs": [row, {"title": "sin id ni enlace"}]})


def test_contract(points) -> None:
    for name, point in points.items():
        portal = point.load()
        assert portal.info.name == name
        assert contract_problems(portal) == []


async def test_board_reads_each_query_once_per_job(board) -> None:
    urls: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(200, text=_rows("board.example"))

    ctx = make_context(
        board,
        config={"queries": ["photo archive", "maps"]},
        transport=httpx.MockTransport(answer),
    )
    jobs = await board(ctx).fetch()

    assert urls == [
        "https://board.example/api/jobs?q=photo+archive",
        "https://board.example/api/jobs?q=maps",
    ]
    assert [job["id"] for job in jobs] == ["7"]
    assert "Remote contract." in jobs[0]["description"]
    assert board.validate_config({}) == ["queries is missing"]
    assert board.validate_config({"queries": ["maps"]}) == []


async def test_board_reports_an_unexpected_answer(board) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text="[]"))
    ctx = make_context(board, config={"queries": ["x"]}, transport=transport)
    with pytest.raises(PortalError, match="expected JSON"):
        await board(ctx).fetch()


def _env(tmp_path, install_portals, points, name: str, answer, **section):
    install_portals(*points.values())
    env = build_env(tmp_path, mode="live")
    config = env.settings.config_dir
    (config / "searches.yaml").write_text(
        yaml.safe_dump(
            {"searches": [], "sources": {name: {"enabled": True, **section}}}
        ),
        encoding="utf-8",
    )
    (config / "examplebids.env").write_text(
        f"EXAMPLEBIDS_TOKEN={TOKEN}\n", encoding="utf-8"
    )
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    parts = ("settings", "db", "rubric", "upwork", "llm", "notifier", "crypto")
    service = RoninService(
        **{part: getattr(env.service, part) for part in parts},
        http=Http(transport=httpx.MockTransport(answer)),
    )
    return env, service


async def test_board_installed_ends_in_a_card(
    tmp_path, install_portals, points
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_rows("board.example"))

    env, service = _env(
        tmp_path, install_portals, points, "exampleboard", answer, queries=["maps"]
    )
    leads, stats = await service.run_enabled_sources()

    assert [(item.label, item.errors, item.carded) for item in stats] == [
        ("Example Board", 0, 1)
    ]
    card = next(text for text in env.notifier.messages if leads[0].title in text)
    assert "Source: Example Board (board.example)" in card
    assert "https://board.example/jobs/7" in card


async def test_bids_installed_sends_once(tmp_path, install_portals, points) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=_rows("bids.example"))
        sent.append(request)
        return httpx.Response(201, json={"id": 99})

    env, service = _env(
        tmp_path, install_portals, points, "examplebids", answer, send_enabled=True
    )
    leads, _ = await service.run_enabled_sources()
    lead = await service.prepare(leads[0].id, 1)
    assert lead.status == "preview_ready"
    assert sent == []

    await service.confirm(lead.id, 1)
    again = await service.confirm(lead.id, 1)

    assert again.status == "sent"
    assert len(sent) == 1
    assert sent[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(sent[0].content)["text"] == lead.cover_letter
    assert env.db.get_lead(lead.id).meta["receipt"] == {"id": "99"}


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (httpx.Response(401), PortalAuthNeeded),
        (httpx.Response(410), PortalJobClosed),
        (httpx.Response(422), PortalRejected),
        (httpx.Response(429), PortalRateLimited),
        (httpx.Response(500), PortalResultUnknown),
        (httpx.ConnectError("x"), PortalRejected),
        (httpx.ReadTimeout("x"), PortalResultUnknown),
    ],
)
async def test_bids_only_promises_what_it_knows(bids, answer, error) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    ctx = make_context(
        bids,
        secrets={"EXAMPLEBIDS_TOKEN": TOKEN},
        transport=httpx.MockTransport(respond),
    )
    lead = Lead(id=1, source="examplebids", job_id="7")
    with pytest.raises(PortalError) as caught:
        await bids(ctx).confirm(lead, {"description": "Hello"})
    assert type(caught.value) is error


async def test_a_created_bid_without_a_readable_receipt_is_sent(bids) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(201, text="ok"))
    ctx = make_context(bids, secrets={"EXAMPLEBIDS_TOKEN": TOKEN}, transport=transport)
    lead = Lead(id=1, source="examplebids", job_id="7")
    assert await bids(ctx).confirm(lead, {"description": "Hello"}) == {}
