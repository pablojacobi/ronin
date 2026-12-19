from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "spike" / "find_jobs_probe.py"
spec = importlib.util.spec_from_file_location("find_jobs_probe", SCRIPT)
probe = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = probe
spec.loader.exec_module(probe)


def test_allowlist_accepts_only_read_only_calls():
    assert probe.check_call("list_tools")[0] is True
    assert probe.check_call("list_accounts")[0] is True
    assert probe.check_call("find_jobs", "search")[0] is True
    assert probe.check_call("find_jobs", "get")[0] is True
    assert probe.check_call("find_jobs", "smart_search")[0] is True
    assert probe.check_call("list_freelancer_proposals", "list")[0] is True
    assert probe.check_call("list_freelancer_proposals", "get_room")[0] is True

    for tool, action in (
        ("find_jobs", "delete"),
        ("find_jobs", None),
        ("manage_proposals", "create"),
        ("confirm_preview", "confirm"),
        ("list_freelancer_proposals", "send_message"),
        ("list_freelancer_proposals", "accept"),
        ("list_freelancer_proposals", None),
        ("manage_proposals", None),
    ):
        allowed, reason = probe.check_call(tool, action)
        assert allowed is False, (tool, action)
        assert "allowlist" in reason


def test_summary_reports_keys_without_job_values():
    payload = {
        "jobs": [
            {
                "id": "123",
                "title": "Secret title",
                "description_snippet": "Secret description",
                "client": {"country": "Chile", "total_hires": 7},
            }
        ],
        "pageInfo": {"endCursor": "SENTINEL-CURSOR", "hasNextPage": True},
    }

    summary = probe.summarize_search(payload)
    printed = json.dumps(summary)

    assert summary["row_count"] == 1
    assert summary["row_keys"] == [
        "client",
        "description_snippet",
        "id",
        "title",
    ]
    assert summary["response_keys"] == ["jobs", "pageInfo"]
    assert summary["nested_keys"] == {
        "pageInfo": ["endCursor", "hasNextPage"],
    }
    assert summary["page_info_keys"] == ["endCursor", "hasNextPage"]
    assert "Secret title" not in printed
    assert "Secret description" not in printed
    assert "Chile" not in printed
    assert "SENTINEL-CURSOR" not in printed


def test_summary_walks_nested_lists_and_tolerates_missing_rows():
    payload = {"data": {"results": [{"id": "1", "budget": "$500"}]}}

    assert probe.summarize_search(payload) == {
        "row_count": 1,
        "row_keys": ["budget", "id"],
        "response_keys": ["data"],
        "nested_keys": {"data": ["results"]},
        "page_info_keys": [],
    }
    assert probe.summarize_search({}) == {
        "row_count": 0,
        "row_keys": [],
        "response_keys": [],
        "nested_keys": {},
        "page_info_keys": [],
    }


def test_nested_keys_expose_a_cursor_container_without_values():
    payload = {
        "jobs": [],
        "pagination": {"next_cursor": "SENTINEL-CURSOR"},
    }

    summary = probe.summarize_search(payload)
    printed = json.dumps(summary)

    assert summary["nested_keys"] == {"pagination": ["next_cursor"]}
    assert "SENTINEL-CURSOR" not in printed


def test_nested_keys_caps_at_twenty_and_reports_omitted():
    payload = {"jobs": {f"k{index:02d}": index for index in range(25)}}

    keys = probe.nested_keys(payload)["jobs"]

    assert keys[:20] == [f"k{index:02d}" for index in range(20)]
    assert "k20" not in keys
    assert keys[-1] == "... (5 omitted)"


def test_find_tool_matches_plain_and_namespaced_names():
    tools = [
        {"name": "list_accounts"},
        {"name": "upwork__find_jobs", "inputSchema": {"type": "object"}},
    ]

    assert probe.find_tool(tools, "find_jobs") is tools[1]
    assert probe.find_tool([{"name": "find_jobs"}], "find_jobs") == {
        "name": "find_jobs"
    }
    assert probe.find_tool(tools, "missing") is None


def test_main_refuses_when_oauth_file_is_missing(tmp_path, monkeypatch, capsys) -> None:
    from types import SimpleNamespace

    oauth_path = tmp_path / "oauth.json"

    class FakeSettings:
        @staticmethod
        def load():
            return SimpleNamespace(oauth_path=oauth_path)

    monkeypatch.setattr(probe, "Settings", FakeSettings)

    assert probe.main(["--org-uid", "uid"]) == 2
    error = capsys.readouterr().err
    assert "docker compose run" in error
    assert not oauth_path.exists()


def test_key_shape_reports_keys_and_list_lengths_only():
    payload = {
        "messages": [
            {
                "message_id": "SENTINEL-ID-VALUE",
                "body": "SENTINEL-BODY-VALUE",
                "createdAt": 1760000000123,
            }
        ]
    }

    shape = probe.key_shape(payload)
    printed = json.dumps(shape)

    assert shape["messages"]["$list_len"] == 1
    assert set(shape["messages"]["$first"]) == {"message_id", "body", "createdAt"}
    assert shape["messages"]["$first"]["createdAt"] == "int"
    assert "SENTINEL" not in printed
    assert "1760000000123" not in printed


def test_summarize_room_reports_lookup_keys_type_and_counts_without_values():
    payload = {
        "room": {
            "messages": [
                {
                    "message_id": "SENTINEL-ID-VALUE",
                    "author": {"id": "SENTINEL-SENDER-VALUE"},
                    "createdAt": 1760000000123,
                    "body": "SENTINEL-BODY-VALUE",
                    "type": "MESSAGE",
                },
                {"createdAt": "2026-01-02T03:04:05Z", "sender": "SENTINEL-SENDER"},
            ]
        }
    }

    summary = probe.summarize_room(payload)
    printed = json.dumps(summary)

    assert summary["parsed_counts"] == {
        "messages": 1,
        "with_sender": 1,
        "with_timestamp": 1,
        "with_text": 1,
    }
    first, second = summary["message_like"]
    assert first["keys_present"]["id"] == ["message_id"]
    assert first["keys_present"]["timestamp"] == ["createdAt"]
    assert first["keys_present"]["text"] == ["body"]
    assert first["keys_present"]["sender"] == ["author"]
    assert first["keys_present"]["kind"] == ["type"]
    assert first["timestamp_type"] == "int"
    assert first["timestamp_digits"] == 13
    assert second["timestamp_type"] == "str"
    assert second["timestamp_digits"] is None
    assert "SENTINEL" not in printed
    assert "1760000000123" not in printed


def test_probe_prints_proposal_schema_room_shape_and_counts_without_values(monkeypatch):
    sentinels = {
        "job": "SENTINEL-JOB-TITLE",
        "client": "SENTINEL-CLIENT-COUNTRY",
        "amount": "SENTINEL-AMOUNT",
        "proposal": "SENTINEL-PROPOSAL-ID",
        "status": "SENTINEL-STATUS-LABEL",
        "message": "SENTINEL-MESSAGE-BODY",
        "sender": "SENTINEL-SENDER-ID",
        "message_id": "SENTINEL-MESSAGE-ID",
    }
    tools = [
        {
            "name": "upwork__find_jobs",
            "inputSchema": {"type": "object", "title": "find-jobs-schema"},
        },
        {
            "name": "upwork__list_freelancer_proposals",
            "inputSchema": {"type": "object", "title": "proposal-schema"},
        },
    ]
    responses = {
        "search": lambda arguments: {
            "jobs": [{"id": "SENTINEL-JOB-ID", "title": sentinels["job"]}],
            "pageInfo": {"endCursor": "SENTINEL-CURSOR", "hasNextPage": True},
        },
        "smart_search": lambda arguments: {
            "recommendations": [{"id": "SENTINEL-JOB-ID", "title": sentinels["job"]}]
        },
        "list": lambda arguments: (
            {"proposals": []}
            if arguments["params"]["status"] == "Accepted"
            else {
                "proposals": [
                    {
                        "id": sentinels["proposal"],
                        "status": {"status_label": sentinels["status"]},
                        "amount": sentinels["amount"],
                    }
                ]
            }
        ),
        "get_room": lambda arguments: {
            "room": {
                "messages": [
                    {
                        "message_id": sentinels["message_id"],
                        "author": {"id": sentinels["sender"]},
                        "createdAt": 1760000000123,
                        "body": sentinels["message"],
                        "type": "MESSAGE",
                    }
                ]
            }
        },
    }
    captured: dict = {}

    class FakeTransport:
        def __init__(self, oauth_path):
            self.oauth_path = oauth_path
            self.calls: list[tuple[str, dict]] = []
            captured["transport"] = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def list_tools(self):
            return tools

        async def call_json(self, tool, arguments):
            self.calls.append((tool, arguments))
            response = responses[arguments["action"]]
            return response(arguments) if callable(response) else response

    oauth_path = Path("/tmp/oauth.json")
    monkeypatch.setattr(probe, "McpTransport", FakeTransport)
    out = io.StringIO()

    assert asyncio.run(probe.probe(oauth_path, "uid", out=out)) == 0

    printed = out.getvalue()
    for sentinel in sentinels.values():
        assert sentinel not in printed
    assert "SENTINEL-JOB-ID" not in printed
    assert "SENTINEL-CURSOR" not in printed
    assert "1760000000123" not in printed
    assert "find-jobs-schema" in printed
    assert "proposal-schema" in printed
    assert '"item_shape"' in printed
    assert '"response_keys"' in printed
    assert '"page_info_keys"' in printed
    assert '"smart_search"' in printed
    assert '{"item_count": 0, "status": "Accepted"}' in printed
    assert '{"item_count": 1, "status": "Pending"}' in printed
    assert '"message_like"' in printed
    assert '"timestamp_digits": 13' in printed
    assert '"with_sender": 1' in printed
    assert '"with_text": 1' in printed

    calls = captured["transport"].calls
    actions = [arguments["action"] for _, arguments in calls]
    assert actions == [
        "search",
        "search",
        "search",
        "smart_search",
        "smart_search",
        "list",
        "list",
        "get_room",
    ]
    assert all(arguments["org_uid"] == "uid" for _, arguments in calls)
    assert calls[3][1]["params"] == {"mode": "best_match", "limit": 3}
    assert calls[4][1]["params"] == {"mode": "most_recent", "limit": 3}
    assert calls[5][1]["params"] == {"status": "Accepted", "limit": 3}
    assert calls[6][1]["params"] == {"status": "Pending", "limit": 3}
    assert calls[7][1]["params"] == {"id": sentinels["proposal"]}


def test_key_shape_hides_ids_emails_and_long_digit_keys():
    payload = {
        "123456": {"value": "SENTINEL-NUMERIC"},
        "user@example.com": {"value": "SENTINEL-EMAIL"},
        "user1234": {"value": "SENTINEL-DIGITS"},
        "a123": {"value": "SENTINEL-SHORT"},
        "createdAt": 1760000000123,
    }

    shape = probe.key_shape(payload)
    printed = json.dumps(shape)

    assert "<dynamic-key>" in shape
    assert shape["a123"] == {"value": "str"}
    assert shape["createdAt"] == "int"
    assert "123456" not in printed
    assert "user@example.com" not in printed
    assert "user1234" not in printed
    assert "SENTINEL" not in printed
    assert "1760000000123" not in printed


def test_key_shape_collapses_repeated_dynamic_keys():
    payload = {"100001": {"first": 1}, "100002": {"second": 2}, "safe": 3}

    assert probe.key_shape(payload) == {
        "<dynamic-key>": {"first": "int"},
        "safe": "int",
    }


def test_probe_skips_room_when_every_status_filter_is_empty(monkeypatch):
    tools = [
        {"name": "find_jobs", "inputSchema": {"type": "object"}},
        {
            "name": "list_freelancer_proposals",
            "inputSchema": {"type": "object"},
        },
    ]
    captured: dict = {}

    class FakeTransport:
        def __init__(self, oauth_path):
            self.calls: list[tuple[str, dict]] = []
            captured["transport"] = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def list_tools(self):
            return tools

        async def call_json(self, tool, arguments):
            self.calls.append((tool, arguments))
            if arguments["action"] == "search":
                return {"jobs": []}
            return {"proposals": []}

    monkeypatch.setattr(probe, "McpTransport", FakeTransport)
    out = io.StringIO()

    assert asyncio.run(probe.probe(Path("/tmp/oauth.json"), "uid", out=out)) == 0

    assert '"room": "skipped"' in out.getvalue()
    actions = [arguments["action"] for _, arguments in captured["transport"].calls]
    assert actions == [
        "search",
        "search",
        "search",
        "smart_search",
        "smart_search",
        *["list"] * 7,
    ]


def test_probe_resolves_talent_org_uid_without_printing_it(monkeypatch):
    uid = "SENTINEL-ORG-UID"
    tools = [
        {"name": "list_accounts"},
        {"name": "find_jobs", "inputSchema": {"type": "object"}},
        {
            "name": "list_freelancer_proposals",
            "inputSchema": {"type": "object"},
        },
    ]
    captured: dict = {}

    class FakeTransport:
        def __init__(self, oauth_path):
            self.calls: list[tuple[str, dict]] = []
            captured["transport"] = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def list_tools(self):
            return tools

        async def call_json(self, tool, arguments):
            self.calls.append((tool, arguments))
            if tool == "list_accounts":
                return {
                    "accounts": [
                        {"role": "CLIENT", "org_uid": "SENTINEL-OTHER"},
                        {"role": "TALENT", "org_uid": uid},
                    ]
                }
            if arguments["action"] in {"search", "smart_search"}:
                return {"jobs": []}
            return {"proposals": []}

    monkeypatch.setattr(probe, "McpTransport", FakeTransport)
    out = io.StringIO()

    assert asyncio.run(probe.probe(Path("/tmp/oauth.json"), None, out=out)) == 0

    printed = out.getvalue()
    assert uid not in printed
    assert "SENTINEL-OTHER" not in printed
    calls = captured["transport"].calls
    assert calls[0] == ("list_accounts", {})
    assert all(arguments["org_uid"] == uid for _, arguments in calls[1:])


def test_talent_org_uid_rejects_missing_or_multiple_talents():
    assert probe.talent_org_uid({}) is None
    assert probe.talent_org_uid({"accounts": []}) is None
    assert (
        probe.talent_org_uid(
            {
                "accounts": [
                    {"role": "TALENT", "org_uid": "a"},
                    {"role": "TALENT", "org_uid": "b"},
                ]
            }
        )
        is None
    )
    assert (
        probe.talent_org_uid({"accounts": [{"role": "TALENT", "org_uid": "only"}]})
        == "only"
    )
