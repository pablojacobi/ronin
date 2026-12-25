from __future__ import annotations

import asyncio

import pytest

from ronin.db import Database
from ronin.portals.upwork.client import (
    OrgUidError,
    ProposalRequirementError,
    UpworkAuthError,
    UpworkClient,
    UpworkError,
    UpworkPolicyError,
    UpworkRateLimit,
    _call_json,
    _list_at,
    _meaningful_leaf,
    _requirement_reason,
    _walk_error,
    is_job_closed_or_private,
    is_transient_upwork_error,
)
from tests.conftest import FakeMcp


def make_client(tmp_path, mcp: FakeMcp, org_uid: str | None = "ORG") -> UpworkClient:
    return UpworkClient(
        db=Database(tmp_path / "db.sqlite3"),
        oauth_path=tmp_path / "oauth.json",
        org_uid=org_uid,
        mcp=mcp,
    )


def test_closed_and_transient_error_classification() -> None:
    assert is_job_closed_or_private(UpworkError("This job cannot be opened right now"))
    assert not is_transient_upwork_error(UpworkError("nope", code="PERMISSION"))
    assert not is_transient_upwork_error(UpworkAuthError("expired"))
    assert not is_transient_upwork_error(UpworkRateLimit("slow"))
    assert not is_transient_upwork_error(OrgUidError("ambiguous"))
    assert not is_transient_upwork_error(UpworkPolicyError("nope"))
    assert not is_transient_upwork_error(
        UpworkError("This job can't be opened right now")
    )
    assert is_transient_upwork_error(
        UpworkError("Could not read this job's payment terms")
    )
    assert is_transient_upwork_error(UpworkError("HTTP 502"))
    assert not is_transient_upwork_error(UpworkError("plain failure"))


def test_walk_error_extracts_code_message_and_retry() -> None:
    code, message, retry = _walk_error(
        {"error_code": "E1", "reason": "explained", "retry_after_seconds": "5"}
    )
    assert (code, message, retry) == ("E1", "explained", 5.0)
    assert _walk_error({"error_code": "E1", "retry_after_seconds": "bad"})[2] is None
    code, message, _ = _walk_error({"reason": "explained"})
    assert message == "explained"
    assert _walk_error([{"error_code": "E1"}])[0] == "E1"
    assert (
        _walk_error({"first": {"error_code": "E1"}, "second": {"code": "E2"}})[0]
        == "E2"
    )
    assert _walk_error("plain text") == (None, "plain text", None)
    assert _walk_error({"errors": [{"reason": "nested"}]})[1] == "nested"


def test_meaningful_leaf_and_call_json() -> None:
    plain = ValueError("boom")
    assert _meaningful_leaf(plain) is plain
    only_cancel = BaseExceptionGroup("g", [asyncio.CancelledError()])
    assert _meaningful_leaf(only_cancel) is only_cancel

    class Fake:
        def __init__(self, error):
            self.error = error

        async def call_json(self, tool, arguments):
            raise self.error

    with pytest.raises(BaseExceptionGroup):
        asyncio.run(_call_json(Fake(only_cancel), "t", {}))

    leaf = ValueError("leaf")
    group = ExceptionGroup("g", [leaf])
    with pytest.raises(ValueError):
        asyncio.run(_call_json(Fake(group), "t", {}))


def test_list_at_shapes() -> None:
    assert _list_at([1, 2], "jobs") == [1, 2]
    assert _list_at("nope", "jobs") == []
    assert _list_at({"data": {"jobs": [{"id": 1}]}}, "jobs", "data") == [{"id": 1}]
    assert _list_at({"jobs": "bad"}, "jobs") == []


def test_requirement_reason_variants() -> None:
    assert _requirement_reason({"application_methods": "bad"}) is None
    assert _requirement_reason({"application_methods": ["ai_interview"]}) == (
        "el job solo admite entrevista con IA"
    )
    assert _requirement_reason({"application_method": "ai_interview"}) == (
        "el job solo admite entrevista con IA"
    )
    assert (
        _requirement_reason(
            {
                "application_method": "ai_interview",
                "application_methods": ["cover_letter"],
            }
        )
        is None
    )
    assert _requirement_reason({"requires_milestones": True}) == (
        "el job exige milestones"
    )
    assert _requirement_reason({"payment_mode_required": "by_milestone"}) == (
        "el job exige milestones"
    )


async def test_policy_rejections_for_confirm_and_create(tmp_path) -> None:
    client = make_client(tmp_path, FakeMcp())
    with pytest.raises(UpworkPolicyError, match="parámetros extra"):
        await client._call(
            "confirm_preview",
            "confirm",
            {"type": "proposal", "preview_id": "p", "extra": 1},
            approved=True,
        )
    with pytest.raises(UpworkPolicyError, match="aprobación solo válida"):
        await client._call("find_jobs", "search", {}, approved=True)
    base = {
        "job_reference": "1",
        "cover_letter": "x",
        "charged_amount": 10,
    }
    with pytest.raises(UpworkPolicyError, match="parámetros no permitidos"):
        await client._call("manage_proposals", "create", {**base, "unknown": 1})
    with pytest.raises(UpworkPolicyError, match="falta cover_letter"):
        await client._call(
            "manage_proposals",
            "create",
            {"job_reference": "1", "charged_amount": 10},
        )
    with pytest.raises(UpworkPolicyError, match="answers debe ser una lista"):
        await client._call("manage_proposals", "create", {**base, "answers": "nope"})
    with pytest.raises(UpworkPolicyError, match="faltan milestones"):
        await client._call(
            "manage_proposals",
            "create",
            {**base, "payment_mode": "by_milestone"},
        )


async def test_org_uid_property_and_missing_uid_error(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("list_accounts", None)] = {
        "accounts": [{"role": "TALENT", "name": "No uid"}]
    }
    client = make_client(tmp_path, mcp, org_uid=None)
    assert client.org_uid is None
    with pytest.raises(OrgUidError, match="no trae org_uid"):
        await client.search_jobs({"query": "python"})


async def test_get_job_unwraps_and_falls_back_to_payload(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", "get")] = {"job": {"id": "1"}}
    client = make_client(tmp_path, mcp)
    assert await client.get_job("1") == {"id": "1"}
    mcp.responses[("find_jobs", "get")] = {"status": "ok"}
    assert await client.get_job("1") == {"status": "ok"}


async def test_list_invitations_with_and_without_job_posting(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("list_freelancer_proposals", "invitations")] = {
        "invitations": [{"id": "inv-1"}]
    }
    client = make_client(tmp_path, mcp)
    assert await client.list_invitations() == [{"id": "inv-1"}]
    first = mcp.calls[-1][1]["params"]
    assert "job_posting_id" not in first
    assert await client.list_invitations("job-9") == [{"id": "inv-1"}]
    second = mcp.calls[-1][1]["params"]
    assert second["job_posting_id"] == "job-9"


async def test_create_passes_application_method(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("manage_proposals", "create")] = {"preview": {"preview_id": "pv-1"}}
    client = make_client(tmp_path, mcp)
    await client.create_proposal_preview(
        job_reference="1",
        cover_letter="x",
        charged_amount=10,
        answers=[],
        application_method="cover_letter",
    )
    assert mcp.calls[-1][1]["params"]["application_method"] == "cover_letter"


async def test_create_retries_with_application_method_then_rejects(tmp_path) -> None:
    mcp = FakeMcp()
    calls = {"n": 0}

    def respond(arguments: dict) -> dict:
        calls["n"] += 1
        if "application_method" not in arguments["params"]:
            return {
                "preview": {"application_methods": ["cover_letter", "ai_interview"]}
            }
        return {"preview": {"ai_interview_only": True}}

    mcp.responses[("manage_proposals", "create")] = respond
    client = make_client(tmp_path, mcp)
    with pytest.raises(ProposalRequirementError, match="entrevista"):
        await client.create_proposal_preview(
            job_reference="1", cover_letter="x", charged_amount=10, answers=[]
        )
    assert calls["n"] == 2


async def test_get_preview_unwraps_and_falls_back(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("get_preview", "get")] = {"preview": {"id": "pv-1"}}
    client = make_client(tmp_path, mcp)
    assert await client.get_preview("proposal", "pv-1") == {"id": "pv-1"}
    mcp.responses[("get_preview", "get")] = {"id": "pv-2"}
    assert await client.get_preview("proposal", "pv-2") == {"id": "pv-2"}


async def test_network_failure_without_retry_raises_upwork_error(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("confirm_preview", "confirm")] = TimeoutError("slow")
    client = make_client(tmp_path, mcp)
    with pytest.raises(UpworkError, match="fallo de red"):
        await client.confirm_proposal(preview_id="p", telegram_user_id=None)


def test_walk_error_skips_retry_when_already_set() -> None:
    code, _message, retry = _walk_error({"retry_after": 5, "nested": {"code": "E"}})
    assert retry == 5.0
    assert code == "E"


def test_list_at_continues_after_empty_nested_mapping() -> None:
    payload = {"jobs": {"jobs": []}, "results": [{"id": 1}]}
    assert _list_at(payload, "jobs", "results") == [{"id": 1}]


async def test_invoke_without_action_or_org_uid_builds_minimal_params(tmp_path) -> None:
    mcp = FakeMcp()
    mcp.responses[("find_jobs", None)] = {"jobs": []}
    client = make_client(tmp_path, mcp, org_uid=None)
    payload = await client._invoke(
        "find_jobs",
        None,
        {},
        telegram_user_id=None,
        lead_id=None,
        paced=False,
    )
    assert payload == {"jobs": []}
    tool, arguments = mcp.calls[-1]
    assert tool == "upwork__find_jobs"
    assert "action" not in arguments
    assert "org_uid" not in arguments
