from __future__ import annotations

import pytest

from ronin.db import Database
from ronin.portals.upwork.client import (
    NETWORK_BACKOFF_SECONDS,
    OrgUidError,
    UpworkAuthError,
    UpworkClient,
    UpworkError,
    UpworkPolicyError,
    UpworkRateLimit,
)
from ronin.portals.upwork.oauth import CredentialsError, McpToolError
from ronin.portals.upwork.ratelimit import LocalRateLimit, RateLimiter
from tests.conftest import FakeMcp, nested_task_group


def make_client(tmp_path, mcp: FakeMcp, limiter=None, sleep=None) -> UpworkClient:
    db = Database(tmp_path / "db.sqlite3")
    return UpworkClient(
        db=db,
        oauth_path=tmp_path / "oauth.json",
        org_uid="ORG",
        mcp=mcp,
        limiter=limiter,
        sleep=sleep,
    )


async def test_tool_outside_allowlist_raises(tmp_path) -> None:
    client = make_client(tmp_path, FakeMcp())
    with pytest.raises(UpworkPolicyError):
        await client._call("update_profile", "x", {})
    with pytest.raises(UpworkPolicyError):
        await client._call("find_jobs", "delete", {})
    with pytest.raises(UpworkPolicyError):
        await client._call("respond_to_offer", "accept", {})


async def test_forbidden_params_raise(tmp_path) -> None:
    client = make_client(tmp_path, FakeMcp())
    with pytest.raises(UpworkPolicyError):
        await client._call(
            "manage_proposals",
            "create",
            {
                "job_reference": "1",
                "cover_letter": "x",
                "charged_amount": 10,
                "boost_connects": 2,
            },
        )
    with pytest.raises(UpworkPolicyError):
        await client._call(
            "manage_proposals",
            "create",
            {
                "job_reference": "1",
                "cover_letter": "x",
                "charged_amount": 10,
                "attachments": ["f"],
            },
        )


async def test_create_preview_keeps_top_level_id_and_expiry(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("manage_proposals", "create")] = {
        "status": "preview",
        "type": "proposal",
        "preview_id": "6f1c0e2a-4b7d-4e1a-9c2f-111111111111",
        "expires_at": "2026-12-13T18:18:26Z",
        "ttl_seconds": 899,
        "supersedes_previous_preview": True,
        "trace_id": "trace-1",
        "message": "preview listo",
        "params": {"cover_letter": "CARTA SECRETA"},
        "review_fields": {},
        "preview": {
            "preview_id": "id-anidado",
            "connects_cost": 18,
            "connects_balance": 164,
            "charged_amount": 50,
            "can_apply": True,
            "boost": {},
            "preview_text": "texto",
        },
    }
    client = make_client(tmp_path, mcp)
    preview = await client.create_proposal_preview(
        job_reference="123",
        cover_letter="hola",
        charged_amount=50,
        answers=[],
    )
    assert preview["preview_id"] == "6f1c0e2a-4b7d-4e1a-9c2f-111111111111"
    assert preview["expires_at"] == "2026-12-13T18:18:26Z"
    assert preview["connects_cost"] == 18
    assert "CARTA SECRETA" not in str(preview)


async def test_create_preview_keeps_nested_id(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("manage_proposals", "create")] = {
        "preview": {
            "preview_id": "pv-nested",
            "expires_at": "2099-01-01T00:00:00Z",
            "connects_cost": 4,
        }
    }
    client = make_client(tmp_path, mcp)
    preview = await client.create_proposal_preview(
        job_reference="123",
        cover_letter="hola",
        charged_amount=50,
        answers=[],
    )
    assert preview["preview_id"] == "pv-nested"
    assert preview["expires_at"] == "2099-01-01T00:00:00Z"
    assert preview["connects_cost"] == 4


async def test_confirm_requires_approval_and_proposal_type(tmp_path) -> None:
    client = make_client(tmp_path, FakeMcp())
    with pytest.raises(UpworkPolicyError):
        await client._call(
            "confirm_preview",
            "confirm",
            {"type": "proposal", "preview_id": "p"},
        )
    with pytest.raises(UpworkPolicyError):
        await client._call(
            "confirm_preview",
            "confirm",
            {"type": "job_posting", "preview_id": "p"},
            approved=True,
        )


async def test_rate_limit_error_carries_retry_after(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = McpToolError(
        {
            "error_code": "SENSITIVE_RATE_LIMIT_EXCEEDED",
            "retry_after_seconds": 42,
        }
    )
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkRateLimit) as error:
        await client.search_jobs({"query": "python"})
    assert error.value.retry_after == 42
    outcomes = {row["outcome"] for row in client.db.audit_rows()}
    assert any(outcome.startswith("rate_limit") for outcome in outcomes)


async def test_other_upwork_error(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = McpToolError(
        {"error_code": "BAD_REQUEST", "message": "nope"}
    )
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError) as error:
        await client.search_jobs({"query": "python"})
    assert isinstance(error.value, UpworkError)
    assert not isinstance(error.value, UpworkRateLimit)


_JOB_GONE = {
    "error_code": "CLIENT",
    "reason": "Proposal submission failed: JOB_IS_NO_LONGER_AVAILABLE",
    "status": "error",
    "trace_id": "trace-job-gone",
}


async def test_nested_group_tool_error_keeps_upwork_reason(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = nested_task_group(McpToolError(_JOB_GONE))
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError) as error:
        await client.search_jobs({"query": "python"})
    assert error.value.code == "CLIENT"
    assert "Proposal submission failed: JOB_IS_NO_LONGER_AVAILABLE" in str(error.value)
    assert "trace-job-gone" not in str(error.value)
    outcomes = {row["outcome"] for row in client.db.audit_rows()}
    assert "error:CLIENT" in outcomes
    assert "network_error" not in outcomes


async def test_nested_group_uses_first_tool_error_among_leaves(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [
            ExceptionGroup(
                "unhandled errors in a TaskGroup",
                [McpToolError(_JOB_GONE), TimeoutError("timed out")],
            )
        ],
    )
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError) as error:
        await client.search_jobs({"query": "python"})
    assert error.value.code == "CLIENT"
    assert "JOB_IS_NO_LONGER_AVAILABLE" in str(error.value)
    assert "network_error" not in {row["outcome"] for row in client.db.audit_rows()}


def _no_network_wait(monkeypatch) -> list[float]:
    from ronin.portals.upwork import client as client_mod

    delays: list[float] = []

    async def record(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(client_mod.asyncio, "sleep", record)
    return delays


async def test_nested_group_network_error_stays_network(tmp_path, monkeypatch) -> None:
    delays = _no_network_wait(monkeypatch)
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = nested_task_group(
        TimeoutError("timed out")
    )
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError) as error:
        await client.search_jobs({"query": "python"})
    assert error.value.code is None
    assert "fallo de red" in str(error.value)
    assert "timed out" in str(error.value)
    assert delays == list(NETWORK_BACKOFF_SECONDS)
    assert mcp.count("find_jobs") == 1 + len(delays)
    outcomes = [row["outcome"] for row in client.db.audit_rows()]
    assert outcomes.count("network_error") == len(delays) + 1


async def test_read_retries_a_network_blip_then_returns(tmp_path, monkeypatch) -> None:
    delays = _no_network_wait(monkeypatch)
    mcp = FakeMcp()
    state = {"n": 0}

    def respond(_arguments: dict) -> dict:
        state["n"] += 1
        if state["n"] <= len(NETWORK_BACKOFF_SECONDS):
            raise TimeoutError("timed out")
        return {"jobs": [{"id": "1"}]}

    mcp.responses[("find_jobs", "search")] = respond
    client = make_client(tmp_path, mcp)
    jobs = await client.search_jobs({"query": "python"})
    assert [job["id"] for job in jobs] == ["1"]
    assert delays == list(NETWORK_BACKOFF_SECONDS)
    outcomes = [row["outcome"] for row in client.db.audit_rows()]
    assert outcomes.count("network_error") == len(NETWORK_BACKOFF_SECONDS)
    assert outcomes[-1] == "ok"


async def test_confirm_network_error_is_not_retried(tmp_path, monkeypatch) -> None:
    delays = _no_network_wait(monkeypatch)
    mcp = FakeMcp()
    mcp.responses[("confirm_preview", "confirm")] = TimeoutError("timed out")
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError) as error:
        await client.confirm_proposal(preview_id="pv-1", telegram_user_id=7)
    assert "fallo de red" in str(error.value)
    assert delays == []
    assert mcp.count("confirm_preview") == 1
    assert [row["outcome"] for row in client.db.audit_rows()] == ["network_error"]


async def test_nested_group_credentials_stay_auth_error(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = nested_task_group(
        CredentialsError("expired")
    )
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkAuthError):
        await client.search_jobs({"query": "python"})
    assert any(row["outcome"] == "auth_error" for row in client.db.audit_rows())


async def test_expired_credentials_become_auth_error(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = CredentialsError("expired")
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkAuthError):
        await client.search_jobs({"query": "python"})
    assert any(row["outcome"] == "auth_error" for row in client.db.audit_rows())


async def test_local_rate_limiter_blocks(tmp_path) -> None:
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = {"jobs": []}
    client = make_client(tmp_path, mcp, limiter=limiter)
    for _ in range(15):
        await client.search_jobs({"query": "python"})
    with pytest.raises(LocalRateLimit) as error:
        await client.search_jobs({"query": "python"})
    assert error.value.retry_after > 0
    now[0] += 61
    await client.search_jobs({"query": "python"})


async def test_paced_limiter_finishes_across_windows() -> None:
    now = [0.0]
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    for _ in range(40):
        await limiter.wait("search")
    assert now[0] >= 120
    assert waits
    assert all(value > 0 for value in waits)


async def test_paced_client_waits_instead_of_raising(tmp_path) -> None:
    now = [0.0]
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(clock=lambda: now[0], sleep=fake_sleep)
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = {"jobs": []}
    client = make_client(tmp_path, mcp, limiter=limiter)
    for _ in range(20):
        await client.search_jobs({"query": "python"}, paced=True)
    assert mcp.count("find_jobs") == 20
    assert now[0] >= 60


async def test_org_uid_loaded_from_list_accounts(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    mcp = FakeMcp()
    mcp.responses[("list_accounts", None)] = {
        "accounts": [
            {"name": "Owner", "org_uid": "CLIENT-X", "role": "CLIENT"},
            {"name": "Owner", "org_uid": "ORG-X", "role": "TALENT"},
        ],
        "trace_id": "t",
    }
    mcp.responses[("find_jobs", "search")] = {"jobs": []}
    client = UpworkClient(db=db, oauth_path=tmp_path / "o.json", mcp=mcp)
    await client.search_jobs({"query": "python"})
    account_call = next(
        args for tool, args in mcp.calls if tool == "upwork__list_accounts"
    )
    assert account_call == {}
    search = next(args for tool, args in mcp.calls if tool == "upwork__find_jobs")
    assert search["org_uid"] == "ORG-X"


async def test_org_uid_requires_exactly_one_talent_account(tmp_path) -> None:
    for accounts, expected in (
        ([{"org_uid": "C", "role": "CLIENT"}], "TALENT"),
        (
            [
                {"org_uid": "A", "role": "TALENT"},
                {"org_uid": "B", "role": "TALENT"},
            ],
            "TALENT",
        ),
    ):
        mcp = FakeMcp()
        mcp.responses[("list_accounts", None)] = {"accounts": accounts}
        mcp.responses[("find_jobs", "search")] = {"jobs": []}
        client = UpworkClient(
            db=Database(tmp_path / "db.sqlite3"),
            oauth_path=tmp_path / "o.json",
            mcp=mcp,
        )
        with pytest.raises(OrgUidError) as error:
            await client.search_jobs({"query": "python"})
        assert expected in str(error.value)
        assert "ORG" not in str(error.value)


async def test_configured_org_uid_skips_list_accounts(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = {"jobs": []}
    client = make_client(tmp_path, mcp)
    await client.search_jobs({"query": "python"})
    assert mcp.count("list_accounts") == 0


async def test_create_validates_duration_and_method(tmp_path) -> None:
    client = make_client(tmp_path, FakeMcp())
    base = {
        "job_reference": "1",
        "cover_letter": "x",
        "charged_amount": 10,
    }
    with pytest.raises(UpworkPolicyError):
        await client._call(
            "manage_proposals", "create", {**base, "estimated_duration": "forever"}
        )
    with pytest.raises(UpworkPolicyError):
        await client._call(
            "manage_proposals", "create", {**base, "application_method": "ai_interview"}
        )
    with pytest.raises(UpworkPolicyError):
        await client._call("manage_proposals", "create", {**base, "milestones": []})


async def test_create_accepts_payment_terms(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("manage_proposals", "create")] = {
        "preview": {"preview_id": "pv-1", "connects_cost": 8}
    }
    client = make_client(tmp_path, mcp)
    preview = await client.create_proposal_preview(
        job_reference="123",
        cover_letter="hola",
        charged_amount=200,
        answers=[],
        estimated_duration="less_than_1_month",
        payment_mode="by_milestone",
        milestones=[
            {"description": "Primero", "amount": 60},
            {"description": "Segundo", "amount": 140},
        ],
    )
    assert preview["preview_id"] == "pv-1"
    _, arguments = mcp.calls[-1]
    params = arguments["params"]
    assert params["payment_mode"] == "by_milestone"
    assert params["milestones"][0]["amount"] == 60


@pytest.mark.parametrize(
    "extra",
    [
        {"payment_mode": "by_hour"},
        {
            "payment_mode": "by_project",
            "milestones": [{"description": "a", "amount": 10}],
        },
        {
            "payment_mode": "by_milestone",
            "milestones": [{"description": "a", "amount": 5}],
        },
        {"milestones": [{"description": "a", "amount": 10}]},
    ],
)
async def test_create_rejects_invalid_payment_terms(tmp_path, extra) -> None:
    client = make_client(tmp_path, FakeMcp())
    base = {
        "job_reference": "1",
        "cover_letter": "x",
        "charged_amount": 10,
    }
    with pytest.raises(UpworkPolicyError):
        await client.create_proposal_preview(
            job_reference=base["job_reference"],
            cover_letter=base["cover_letter"],
            charged_amount=base["charged_amount"],
            answers=[],
            **extra,
        )


async def test_create_retries_transient_try_again_with_backoff(
    tmp_path, monkeypatch
) -> None:
    delays = _no_network_wait(monkeypatch)
    mcp = FakeMcp()
    state = {"n": 0}

    def respond(_arguments: dict) -> dict:
        state["n"] += 1
        if state["n"] <= len(NETWORK_BACKOFF_SECONDS):
            raise McpToolError(
                {"error_code": "SERVER_ERROR", "reason": "Try again later"}
            )
        return {"preview": {"preview_id": "pv-1"}}

    mcp.responses[("manage_proposals", "create")] = respond
    client = make_client(tmp_path, mcp)
    preview = await client.create_proposal_preview(
        job_reference="1", cover_letter="x", charged_amount=10, answers=[]
    )
    assert preview["preview_id"] == "pv-1"
    assert delays == list(NETWORK_BACKOFF_SECONDS)
    assert NETWORK_BACKOFF_SECONDS == (2.0, 4.0, 8.0)
    assert mcp.count("manage_proposals") == 1 + len(NETWORK_BACKOFF_SECONDS)


@pytest.mark.parametrize(
    "error",
    [
        McpToolError({"reason": "Try again in a moment"}),
        McpToolError({"error_code": "HTTP_503", "reason": "Service unavailable"}),
        McpToolError({"error_code": "SERVER_ERROR", "status": 500}),
        TimeoutError("timed out"),
    ],
)
async def test_transient_errors_retry_three_times_on_create(
    tmp_path, monkeypatch, error
) -> None:
    delays = _no_network_wait(monkeypatch)
    mcp = FakeMcp()
    mcp.responses[("manage_proposals", "create")] = error
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError):
        await client.create_proposal_preview(
            job_reference="1", cover_letter="x", charged_amount=10, answers=[]
        )
    assert delays == list(NETWORK_BACKOFF_SECONDS)
    assert mcp.count("manage_proposals") == 1 + len(NETWORK_BACKOFF_SECONDS)


async def test_injected_sleep_handles_backoff(tmp_path) -> None:
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    mcp = FakeMcp()
    state = {"n": 0}

    def respond(_arguments: dict) -> dict:
        state["n"] += 1
        if state["n"] == 1:
            raise TimeoutError("timed out")
        return {"jobs": [{"id": "1"}]}

    mcp.responses[("find_jobs", "search")] = respond
    client = make_client(tmp_path, mcp, sleep=fake_sleep)
    jobs = await client.search_jobs({"query": "python"})
    assert [job["id"] for job in jobs] == ["1"]
    assert delays == [NETWORK_BACKOFF_SECONDS[0]]


async def test_permission_and_closed_job_errors_are_not_retried(
    tmp_path, monkeypatch
) -> None:
    from ronin.portals.upwork.client import (
        is_job_closed_or_private,
        is_transient_upwork_error,
    )

    delays = _no_network_wait(monkeypatch)
    mcp = FakeMcp()
    error = McpToolError(
        {
            "error_code": "PERMISSION",
            "reason": (
                "This job can't be opened right now. It may be private or "
                "invite-only, or jobs are being opened too quickly. Slow down "
                "and try again later, and don't retry the same job repeatedly."
            ),
        }
    )
    mcp.responses[("manage_proposals", "create")] = error
    mcp.responses[("find_jobs", "get")] = error
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError) as raised:
        await client.create_proposal_preview(
            job_reference="1", cover_letter="x", charged_amount=10, answers=[]
        )
    assert delays == []
    assert mcp.count("manage_proposals") == 1
    assert is_job_closed_or_private(raised.value)
    assert not is_transient_upwork_error(raised.value)

    with pytest.raises(UpworkError) as got:
        await client.get_job("123")
    assert delays == []
    assert mcp.count("find_jobs") == 1
    assert is_job_closed_or_private(got.value)
    assert not is_transient_upwork_error(got.value)


@pytest.mark.parametrize("code", ["CLIENT", "PERMISSION"])
async def test_payment_terms_error_is_transient_and_retried_then_succeeds(
    tmp_path, monkeypatch, code: str
) -> None:
    from ronin.portals.upwork.client import (
        is_job_closed_or_private,
        is_transient_upwork_error,
    )

    delays = _no_network_wait(monkeypatch)
    mcp = FakeMcp()
    state = {"n": 0}

    def respond(_arguments: dict) -> dict:
        state["n"] += 1
        if state["n"] <= len(NETWORK_BACKOFF_SECONDS):
            raise McpToolError(
                {
                    "error_code": code,
                    "reason": "Could not read this job's payment terms. Try again.",
                }
            )
        return {"preview": {"preview_id": "pv-1"}}

    mcp.responses[("manage_proposals", "create")] = respond
    client = make_client(tmp_path, mcp)
    preview = await client.create_proposal_preview(
        job_reference="1", cover_letter="x", charged_amount=10, answers=[]
    )
    assert preview["preview_id"] == "pv-1"
    assert delays == list(NETWORK_BACKOFF_SECONDS)
    assert mcp.count("manage_proposals") == 1 + len(NETWORK_BACKOFF_SECONDS)
    error = UpworkError(
        "Could not read this job's payment terms. Try again.", code=code
    )
    assert not is_job_closed_or_private(error)
    assert is_transient_upwork_error(error)


async def test_smart_search_returns_rows_from_recommendations(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "recommendations": [{"id": "1", "title": "x"}]
    }
    client = make_client(tmp_path, mcp)

    rows = await client.smart_search({"mode": "best_match", "limit": 3})

    assert [row["id"] for row in rows] == ["1"]
    tool, arguments = mcp.calls[0]
    assert tool == "upwork__find_jobs"
    assert arguments["action"] == "smart_search"
    assert arguments["org_uid"] == "ORG"
    assert arguments["params"] == {"mode": "best_match", "limit": 3}


async def test_smart_search_tolerates_unknown_shape(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "data": {"customFeed": [{"id": "2", "title": "y"}]}
    }
    client = make_client(tmp_path, mcp)

    rows = await client.smart_search({"mode": "most_recent"})

    assert [row["id"] for row in rows] == ["2"]


async def test_smart_search_warns_with_keys_only_when_nothing_parses(
    tmp_path, caplog
) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "mystery": [{"weird": "SENTINEL-VALUE"}]
    }
    client = make_client(tmp_path, mcp)

    with caplog.at_level("WARNING"):
        rows = await client.smart_search({"mode": "best_match"})

    assert rows == []
    assert "mystery" in caplog.text
    assert "SENTINEL-VALUE" not in caplog.text


async def test_search_page_reports_cursor_and_next_flag(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = {
        "jobs": [{"id": "1"}],
        "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
    }
    client = make_client(tmp_path, mcp)
    rows, cursor = await client.search_jobs_page({"query": "python"})
    assert [row["id"] for row in rows] == ["1"]
    assert cursor == "cursor-1"

    mcp.responses[("find_jobs", "search")] = {
        "jobs": [{"id": "2"}],
        "pageInfo": {"hasNextPage": False, "endCursor": "cursor-1"},
    }
    _, cursor = await client.search_jobs_page({"query": "python", "cursor": "cursor-1"})
    assert cursor is None


async def test_smart_search_normalizes_job_id_and_ignores_uid_or_key(
    tmp_path, caplog
) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "recommendations": [
            {"jobId": "2", "title": "y"},
            {"uid": "u", "title": "z"},
            {"key": "k", "title": "q"},
        ]
    }
    client = make_client(tmp_path, mcp)

    with caplog.at_level("INFO"):
        rows = await client.smart_search({"mode": "best_match"})

    assert rows == [{"jobId": "2", "title": "y", "id": "2"}]
    assert "claves_fila" not in caplog.text


async def test_smart_search_warns_when_only_unusable_ids_remain(
    tmp_path, caplog
) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "recommendations": [{"uid": "u", "title": "z"}, {"key": "k", "title": "q"}]
    }
    client = make_client(tmp_path, mcp)

    with caplog.at_level("WARNING"):
        rows = await client.smart_search({"mode": "best_match"})

    assert rows == []
    assert "claves_fila" in caplog.text


async def test_smart_search_unwraps_edges_node_before_nested_attachment_lists(
    tmp_path,
) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "edges": [
            {
                "node": {
                    "id": "job-1",
                    "title": "Real job",
                    "attachments": [{"id": "att-1"}],
                }
            }
        ]
    }
    client = make_client(tmp_path, mcp)

    rows = await client.smart_search({"mode": "most_recent"})

    assert rows == [
        {
            "id": "job-1",
            "title": "Real job",
            "attachments": [{"id": "att-1"}],
        }
    ]


async def test_smart_search_rejects_lists_without_a_job_like_key(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "smart_search")] = {
        "data": {"attachments": [{"id": "att-1"}]}
    }
    client = make_client(tmp_path, mcp)

    rows = await client.smart_search({"mode": "most_recent"})

    assert rows == []


async def test_search_page_logs_missing_cursor_keys_once(tmp_path, caplog) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "search")] = {
        "jobs": [{"id": "1", "title": "Secret title"}]
    }
    client = make_client(tmp_path, mcp)

    with caplog.at_level("INFO"):
        rows, cursor = await client.search_jobs_page({}, expect_cursor=True)

    assert rows == [{"id": "1", "title": "Secret title"}]
    assert cursor is None
    assert caplog.text.count("sin cursor") == 1
    assert "claves=jobs" in caplog.text
    assert "Secret title" not in caplog.text

    caplog.clear()
    with caplog.at_level("INFO"):
        await client.search_jobs_page({}, expect_cursor=False)
    assert "sin cursor" not in caplog.text


def test_proposal_nodes_unwraps_vendor_edges_and_accepts_flat_shapes() -> None:
    from ronin.portals.upwork.client import _page_info, _proposal_nodes

    node = {"id": "p1", "status": {"status": "Accepted"}}
    payload = {
        "data": {
            "vendorProposals": {
                "edges": [{"node": node}],
                "pageInfo": {"endCursor": "c1", "hasNextPage": True},
            }
        }
    }
    assert _proposal_nodes(payload) == [node]
    assert _page_info(payload) == {"endCursor": "c1", "hasNextPage": True}

    flat = {"proposals": [{"id": "p2"}]}
    assert _proposal_nodes(flat) == [{"id": "p2"}]
    assert _proposal_nodes({"data": {"vendorProposals": {"edges": []}}}) == []


async def test_list_proposals_reads_the_nested_vendor_shape(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("list_freelancer_proposals", "list")] = {
        "data": {
            "vendorProposals": {
                "edges": [
                    {
                        "node": {
                            "id": "p1",
                            "status": {
                                "status": "Accepted",
                                "status_label": "Submitted",
                            },
                            "marketplaceJobPosting": {"id": "~abc"},
                        }
                    }
                ],
                "pageInfo": {"endCursor": None, "hasNextPage": False},
            }
        }
    }
    client = make_client(tmp_path, mcp)

    proposals = await client.list_proposals()

    assert proposals[0]["id"] == "p1"
    assert proposals[0]["marketplaceJobPosting"]["id"] == "~abc"
