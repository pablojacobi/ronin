"""Borradores de seguimiento y respuesta, y el payload de un job pegado."""

from __future__ import annotations

import json
import subprocess

import pytest

from ronin.config import Settings
from ronin.jobs import has_job_payload
from ronin.llm import LlmClient


@pytest.fixture
def cli_calls(monkeypatch) -> list[tuple[list[str], str]]:
    calls: list[tuple[list[str], str]] = []

    def fake_run(command, *, input, **kwargs):
        calls.append((command, input))
        stdout = json.dumps({"structured_output": {"ok": True}})
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def schema_of(command: list[str]) -> dict:
    return json.loads(command[command.index("--json-schema") + 1])


def test_email_followup_sends_the_first_email_and_uses_the_draft_step(
    tmp_path, cli_calls
) -> None:
    settings = Settings(config_dir=tmp_path, data_dir=tmp_path)

    result = LlmClient(settings).draft_email_followup(
        "perfil-x",
        {"title": "trabajo-x"},
        {"fit": "razon-x"},
        {"subject": "asunto-x", "body": "cuerpo-x"},
        allowed_links=["https://example.com/x"],
    )

    assert result == {"ok": True}
    [(command, prompt)] = cli_calls
    for text in ("perfil-x", "trabajo-x", "razon-x", "asunto-x", "example.com/x"):
        assert text in prompt
    assert schema_of(command)["required"] == ["subject", "body"]
    assert command[command.index("--model") + 1] == settings.steps["draft"].model


def test_reply_draft_sends_the_client_message(tmp_path, cli_calls) -> None:
    settings = Settings(config_dir=tmp_path, data_dir=tmp_path)

    result = LlmClient(settings).draft_reply(
        "perfil-x", {"title": "trabajo-x"}, "mensaje-del-cliente"
    )

    assert result == {"ok": True}
    [(command, prompt)] = cli_calls
    assert "mensaje-del-cliente" in prompt
    assert schema_of(command)["required"] == ["reply"]


@pytest.mark.parametrize("raw", [None, "1234", ["1234"]])
def test_non_object_is_not_a_job_payload(raw) -> None:
    assert has_job_payload(raw) is False
