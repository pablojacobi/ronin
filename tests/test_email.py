from __future__ import annotations

import asyncio
import smtplib
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ronin.llm import LlmError
from ronin.models import Lead
from ronin.rubric import RubricError, validate_email_draft
from ronin.service import EXTERNAL_SOURCES
from tests.conftest import build_env, email_draft_payload, job_raw, score_payload

AI_LINE = (
    "P.S. I use AI tools in my workflow, including to draft this note. "
    "I review everything myself, and it's part of how I deliver fast."
)
BODY = "Hello, I can build this with Python and FastAPI.\n\nAlex Rivera"


def _write_smtp(env, *, password: str = "s3cret") -> None:
    path = env.settings.smtp_env_path
    path.write_text(
        "SMTP_HOST=smtp.example.com\n"
        "SMTP_PORT=587\n"
        "SMTP_USER=owner@example.com\n"
        f"SMTP_PASSWORD={password}\n"
        "SMTP_FROM=owner@example.com\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


def _email_lead(
    env, *, subject: str = "Python automation", recipient: str | None = None
):
    lead = Lead(
        id=None,
        source="hn",
        job_id="comment-1",
        status="carded",
        title="Acme backend",
        url="https://news.ycombinator.com/item?id=1",
        contact_email=recipient or "jobs@acme.test",
        cover_letter=f"{BODY}\n\n{env.settings.ai_line.strip()}",
    )
    lead.meta = {"email_subject": subject}
    env.db.add_lead(lead)
    lead = env.db.get_lead(lead.id)
    return lead


class FakeSmtp:
    instances: list[FakeSmtp] = []

    def __init__(self, host, port, timeout=None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sent: list = []
        self.quit_called = False
        FakeSmtp.instances.append(self)

    def ehlo(self) -> None:
        pass

    def starttls(self) -> None:
        pass

    def login(self, user, password) -> None:
        pass

    def send_message(self, message) -> None:
        self.sent.append(message)

    def quit(self) -> None:
        self.quit_called = True

    def close(self) -> None:
        pass


class AuthFailSmtp(FakeSmtp):
    def login(self, user, password) -> None:
        raise smtplib.SMTPAuthenticationError(535, b"bad credentials")


class RefusedSmtp(FakeSmtp):
    def send_message(self, message) -> None:
        raise smtplib.SMTPRecipientsRefused({"jobs@acme.test": (550, b"no")})


class DataFailSmtp(FakeSmtp):
    def send_message(self, message) -> None:
        raise smtplib.SMTPServerDisconnected("se cayó durante DATA")


@pytest.fixture(autouse=True)
def _clear_smtp() -> None:
    FakeSmtp.instances.clear()


def test_validate_email_draft_appends_ai_line() -> None:
    result = validate_email_draft(email_draft_payload(), AI_LINE)
    assert result["subject"] == "Python automation for your team"
    assert result["body"].endswith(BODY + "\n\n" + AI_LINE.strip())


def test_validate_email_draft_rejects_long_body() -> None:
    with pytest.raises(RubricError):
        validate_email_draft({"subject": "x", "body": "a" * 1501}, AI_LINE)


@pytest.mark.parametrize("field", ["subject", "body"])
def test_validate_email_draft_rejects_contact(field: str) -> None:
    payload = email_draft_payload(**{field: "Escribe a otro@example.com"})
    with pytest.raises(RubricError):
        validate_email_draft(payload, AI_LINE)


async def test_external_job_stores_contact_and_uses_email_draft(monkeypatch) -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 15}}
    job = {
        "id": "c1",
        "title": "Acme backend",
        "url": "https://news.ycombinator.com/item?id=1",
        "description": "SEEKING FREELANCER. Remote contract. Write to jobs@acme.test",
        "created_at": datetime.now(UTC).isoformat(),
    }

    async def fake_fetch(http, config):
        return [job]

    monkeypatch.setattr("ronin.service.fetch_hn", fake_fetch)
    leads = await env.service.run_source_now("hn")
    assert len(leads) == 1
    assert leads[0].contact_email == "jobs@acme.test"
    assert env.llm.email_draft_calls == 1
    assert leads[0].meta["email_subject"] == "Python automation for your team"
    assert leads[0].status == "carded"


async def test_email_draft_receives_allowed_links(monkeypatch) -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    env.settings.email_allowed_links = ["https://github.com/owner"]
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 15}}
    job = {
        "id": "c3",
        "title": "Acme backend",
        "url": "https://news.ycombinator.com/item?id=3",
        "description": "SEEKING FREELANCER. Write to jobs@acme.test",
        "created_at": datetime.now(UTC).isoformat(),
    }

    async def fake_fetch(http, config):
        return [job]

    monkeypatch.setattr("ronin.service.fetch_hn", fake_fetch)
    await env.service.run_source_now("hn")

    assert env.llm.email_draft_links == [["https://github.com/owner"]]


async def test_manual_flow_without_email(monkeypatch) -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 15}}
    job = {
        "id": "c2",
        "title": "Acme backend",
        "url": "https://news.ycombinator.com/item?id=2",
        "description": "SEEKING FREELANCER. Remote contract. No email here.",
        "created_at": datetime.now(UTC).isoformat(),
    }

    async def fake_fetch(http, config):
        return [job]

    monkeypatch.setattr("ronin.service.fetch_hn", fake_fetch)
    lead = (await env.service.run_source_now("hn"))[0]
    assert lead.contact_email is None
    prepared = await env.service.prepare(lead.id, 1)
    assert prepared.preview["manual"] is True
    assert "https://news.ycombinator.com/item?id=2" in env.notifier.messages[-1]
    await env.service.confirm(lead.id, 1)
    assert "Copia y pega" in env.notifier.messages[-1]
    assert "news.ycombinator.com/item?id=2" in env.notifier.messages[-1]


async def test_dry_run_confirm_never_opens_smtp() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    lead = _email_lead(env)
    await env.service.prepare(lead.id, 1)
    assert "DRY RUN" in env.notifier.messages[-1]
    assert "Para: jobs@acme.test" in env.notifier.messages[-1]
    await env.service.confirm(lead.id, 1)
    assert FakeSmtp.instances == []
    assert "DRY RUN: no enviado" in env.notifier.messages[-1]
    assert "jobs@acme.test" in env.notifier.messages[-1]


async def test_missing_smtp_returns_text_to_copy() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    lead = _email_lead(env)
    await env.service.prepare(lead.id, 1)
    await env.service.confirm(lead.id, 1)
    message = env.notifier.messages[-1]
    assert "No hay correo configurado" in message
    assert "jobs@acme.test" in message
    assert BODY in message


async def test_live_send_success() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    lead = _email_lead(env)
    await env.service.prepare(lead.id, 1)
    confirmed = await env.service.confirm(lead.id, 1)
    assert confirmed.status == "sent"
    assert len(FakeSmtp.instances) == 1
    smtp = FakeSmtp.instances[0]
    assert smtp.host == "smtp.example.com"
    assert len(smtp.sent) == 1
    message = smtp.sent[0]
    assert message["To"] == "jobs@acme.test"
    assert message["Message-ID"]
    assert "No hay" not in env.notifier.messages[-1]


async def test_live_auth_failure_is_failed_without_retry() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = AuthFailSmtp
    lead = _email_lead(env)
    await env.service.prepare(lead.id, 1)
    confirmed = await env.service.confirm(lead.id, 1)
    assert confirmed.status == "failed"
    assert len(AuthFailSmtp.instances) == 1
    await env.service.confirm(lead.id, 1)
    assert len(AuthFailSmtp.instances) == 1


async def test_live_refused_recipient_is_failed() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = RefusedSmtp
    lead = _email_lead(env)
    await env.service.prepare(lead.id, 1)
    confirmed = await env.service.confirm(lead.id, 1)
    assert confirmed.status == "failed"
    assert "destinatario" in (confirmed.last_error or "")


async def test_live_error_after_data_is_send_unknown() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = DataFailSmtp
    lead = _email_lead(env)
    await env.service.prepare(lead.id, 1)
    confirmed = await env.service.confirm(lead.id, 1)
    assert confirmed.status == "send_unknown"
    assert len(DataFailSmtp.instances) == 1


async def test_duplicate_recipient_refused() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    first = _email_lead(env, recipient="same@acme.test")
    await env.service.prepare(first.id, 1)
    await env.service.confirm(first.id, 1)
    second = Lead(
        id=None,
        source="wwr",
        job_id="job-2",
        status="carded",
        title="Other",
        contact_email="same@acme.test",
        cover_letter=BODY,
    )
    env.db.add_lead(second)
    second = env.db.get_lead(second.id)
    await env.service.prepare(second.id, 1)
    result = await env.service.confirm(second.id, 1)
    assert result.status == "preview_ready"
    assert "últimos 30 días" in env.notifier.messages[-1]
    assert len(FakeSmtp.instances) == 1


async def test_daily_cap_is_shared_across_sources() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    env.service.rubric.raw["limits"]["proposals_per_day"] = 1
    first = _email_lead(env, recipient="one@acme.test")
    await env.service.prepare(first.id, 1)
    await env.service.confirm(first.id, 1)
    second = Lead(
        id=None,
        source="wwr",
        job_id="job-3",
        status="carded",
        title="Other",
        contact_email="two@acme.test",
        cover_letter=BODY,
    )
    env.db.add_lead(second)
    second = env.db.get_lead(second.id)
    await env.service.prepare(second.id, 1)
    from ronin.service import LimitRefused

    with pytest.raises(LimitRefused):
        await env.service.confirm(second.id, 1)
    assert len(FakeSmtp.instances) == 1


async def test_logs_do_not_leak_email_subject_body_or_password(
    caplog,
) -> None:
    import logging

    caplog.set_level(logging.INFO)
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env, password="super-secreto")
    env.service.smtp_factory = FakeSmtp
    lead = _email_lead(env, subject="Asunto confidencial")
    await env.service.prepare(lead.id, 1)
    await env.service.confirm(lead.id, 1)
    text = caplog.text
    assert "jobs@acme.test" not in text
    assert "acme.test" in text
    assert "Asunto confidencial" not in text
    assert "super-secreto" not in text
    assert "Alex Rivera" not in text


def test_external_sources_constant() -> None:
    assert {"hn", "wwr", "himalayas", "jobicy", "pythonorg", "workingnomads"} == (
        EXTERNAL_SOURCES
    )


@pytest.mark.parametrize("source", ["hn", "wwr", "pythonorg"])
async def test_priority_external_email_sends_itself(source: str) -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp

    lead = await env.service.ingest_job(
        job_raw(
            id=f"{source}-1",
            description="Remote contract. Apply at jobs@acme.test",
        ),
        source=source,
        apply_filters=False,
    )

    assert lead.status == "sent"
    assert lead.score == 77
    assert len(FakeSmtp.instances) == 1
    assert FakeSmtp.instances[0].sent[0]["To"] == "jobs@acme.test"
    notice = env.notifier.messages[-1]
    assert notice.startswith("Enviada sola · 77/100")
    assert "jobs@acme.test" in notice
    assert env.notifier.buttons[-1] is None


async def test_external_below_priority_waits_for_confirmation() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=25, fit=20)
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp

    lead = await env.service.ingest_job(
        job_raw(id="hn-low", description="Remote contract. Apply at jobs@acme.test"),
        source="hn",
        apply_filters=False,
    )

    assert lead.score == 74
    assert lead.status == "carded"
    assert FakeSmtp.instances == []
    assert env.notifier.buttons[-1][0][0][1] == f"prepare:{lead.id}"


async def test_external_auto_send_respects_pause_and_dry_run() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    env.settings.auto_send = True
    env.llm.score_data = score_payload(autonomy=28, fit=20)
    env.service.set_paused(True)
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp

    paused = await env.service.ingest_job(
        job_raw(id="paused", description="Remote contract. Apply at jobs@acme.test"),
        source="wwr",
        apply_filters=False,
    )

    assert paused.status == "carded"
    assert FakeSmtp.instances == []
    assert any("pausa" in message for message in env.notifier.messages)

    env.service.set_paused(False)
    env.settings.mode = "dry_run"
    dry = await env.service.ingest_job(
        job_raw(id="dry", description="Remote contract. Apply at jobs@acme.test"),
        source="hn",
        apply_filters=False,
    )
    assert dry.status == "carded"
    assert FakeSmtp.instances == []


async def test_duplicate_recipient_refused_ignoring_case() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    first = _email_lead(env, recipient="Jobs@Acme.com")
    await env.service.prepare(first.id, 1)
    await env.service.confirm(first.id, 1)
    second = Lead(
        id=None,
        source="wwr",
        job_id="job-2",
        status="carded",
        title="Other",
        contact_email="jobs@acme.com",
        cover_letter=BODY,
    )
    env.db.add_lead(second)
    second = env.db.get_lead(second.id)
    await env.service.prepare(second.id, 1)
    result = await env.service.confirm(second.id, 1)
    assert result.status == "preview_ready"
    assert "últimos 30 días" in env.notifier.messages[-1]
    assert len(FakeSmtp.instances) == 1


def test_validate_email_draft_keeps_only_whitelisted_links() -> None:
    payload = email_draft_payload(
        subject="Work sample at https://github.com/owner",
        body=(
            "You can see the project at https://github.com/owner/repo and the "
            "rest at https://evil.example/work.\n\nAlex Rivera"
        ),
    )
    result = validate_email_draft(
        payload,
        "P.S. AI line.",
        allowed_links=["https://github.com/owner", "https://github.com/owner/repo"],
    )
    assert "https://github.com/owner/repo" in result["body"]
    assert "https://github.com/owner" in result["subject"]
    assert "evil.example" not in result["body"]


def test_validate_email_draft_removes_all_links_without_whitelist() -> None:
    payload = email_draft_payload(
        body="See https://github.com/owner/repo for details.\n\nAlex Rivera"
    )
    result = validate_email_draft(payload, "P.S. AI line.")
    assert "http" not in result["body"]
    assert "github.com" not in result["body"]


def _sent_email_lead(
    env,
    *,
    job_id: str,
    days: int,
    outcome: str = "none",
    meta: dict | None = None,
) -> Lead:
    lead = Lead(
        id=None,
        source="hn",
        job_id=job_id,
        status="sent",
        title="Acme backend",
        contact_email=f"jobs-{job_id}@acme.test",
        cover_letter=f"{BODY}\n\n{env.settings.ai_line.strip()}",
        sent_at=datetime.now(UTC) - timedelta(days=days),
    )
    lead.outcome = outcome
    lead.meta = {
        "email_subject": "First email",
        "job": {"job_id": job_id, "title": "Acme backend"},
    }
    if meta:
        lead.meta.update(meta)
    env.db.add_lead(lead)
    return env.db.get_lead(lead.id)


async def test_follow_up_offered_once_at_day_four_and_never_auto_sent() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    lead = _sent_email_lead(env, job_id="follow-1", days=4)

    prepared = await env.service.prepare_followups()

    assert [item.id for item in prepared] == [lead.id]
    assert env.llm.email_followup_calls == 1
    stored = env.db.get_lead(lead.id)
    assert stored.status == "sent"
    assert stored.meta["follow_up"]["body"].endswith(env.settings.ai_line.strip())
    assert stored.meta["follow_up"]["sent_at"] is None
    assert FakeSmtp.instances == []
    assert env.notifier.buttons[-1] == [
        [
            ("Confirmar", f"followup:{lead.id}"),
            ("Cancelar", f"followup_cancel:{lead.id}"),
        ]
    ]
    assert "Seguimiento de correo" in env.notifier.messages[-1]

    again = await env.service.prepare_followups()
    assert again == []
    assert env.llm.email_followup_calls == 1


async def test_follow_up_not_offered_before_the_day() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    _sent_email_lead(env, job_id="follow-2", days=3)

    assert await env.service.prepare_followups() == []
    assert env.llm.email_followup_calls == 0


async def test_follow_up_not_offered_after_reply() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    _sent_email_lead(env, job_id="follow-3", days=6, outcome="replied")

    assert await env.service.prepare_followups() == []
    assert env.llm.email_followup_calls == 0


async def test_follow_up_not_offered_twice() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    _sent_email_lead(
        env,
        job_id="follow-4",
        days=6,
        meta={
            "follow_up": {
                "offered_at": "2026-01-01",
                "sent_at": None,
                "state": "offered",
                "subject": "Old",
                "body": "Old body",
            }
        },
    )

    assert await env.service.prepare_followups() == []
    assert env.llm.email_followup_calls == 0


async def test_follow_up_confirm_sends_once_and_records_it() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    lead = _sent_email_lead(env, job_id="follow-5", days=4)
    await env.service.prepare_followups()
    assert FakeSmtp.instances == []

    confirmed = await env.service.confirm_followup(lead.id, 1)

    assert confirmed.id == lead.id
    assert len(FakeSmtp.instances) == 1
    assert FakeSmtp.instances[0].sent[0]["To"] == lead.contact_email
    stored = env.db.get_lead(lead.id)
    assert stored.meta["follow_up"]["sent_at"]
    assert stored.status == "sent"

    await env.service.confirm_followup(lead.id, 1)
    assert len(FakeSmtp.instances) == 1
    assert "ya se envió" in env.notifier.messages[-1]


async def test_follow_up_dry_run_never_opens_smtp() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    lead = _sent_email_lead(env, job_id="follow-6", days=4)
    await env.service.prepare_followups()

    await env.service.confirm_followup(lead.id, 1)

    assert FakeSmtp.instances == []
    assert "DRY RUN: no enviado" in env.notifier.messages[-1]


async def test_follow_up_status_texts_follow_ui_language() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    env.settings.ui_language = "en"
    lead = _sent_email_lead(env, job_id="follow-en", days=4)
    await env.service.prepare_followups()

    await env.service.cancel_followup(lead.id)

    assert env.notifier.messages[-1] == "Follow-up cancelled."


async def test_email_and_follow_up_sent_texts_follow_ui_language() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    env.settings.ui_language = "en"
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp

    email = _email_lead(env)
    await env.service.prepare(email.id, 1)
    await env.service.confirm(email.id, 1)
    assert env.notifier.messages[-1] == "Email sent to jobs@acme.test."

    follow = _sent_email_lead(env, job_id="follow-sent-en", days=4)
    await env.service.prepare_followups()
    await env.service.confirm_followup(follow.id, 1)
    assert env.notifier.messages[-1] == (f"Follow-up sent to {follow.contact_email}.")


async def test_email_preview_buttons_follow_ui_language() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    env.settings.ui_language = "en"
    lead = _email_lead(env)

    await env.service.prepare(lead.id, 1)

    assert env.notifier.buttons[-1] == [
        [("Confirm", f"confirm:{lead.id}"), ("Cancel", f"cancel:{lead.id}")]
    ]


async def test_follow_up_cancel_keeps_it_from_being_prepared_again() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    lead = _sent_email_lead(env, job_id="follow-7", days=4)
    await env.service.prepare_followups()

    await env.service.cancel_followup(lead.id)

    assert "Seguimiento cancelado" in env.notifier.messages[-1]
    assert await env.service.prepare_followups() == []
    assert env.llm.email_followup_calls == 1


def test_validate_email_draft_removes_scheme_less_bare_and_markdown_links() -> None:
    payload = email_draft_payload(
        body=(
            "See evil.example/tools and www.x.com and [the demo](https://evil.example/x)."
            "\n\nAlex Rivera"
        )
    )
    result = validate_email_draft(payload, "P.S. AI line.")
    assert "evil.example" not in result["body"]
    assert "www.x.com" not in result["body"]
    assert "the demo" in result["body"]
    assert result["removed_links"] is True


def test_validate_email_draft_normalises_allowed_links_and_punctuation() -> None:
    payload = email_draft_payload(
        body=(
            "Code at HTTPS://WWW.GitHub.com/Owner/Repo, more at "
            "http://www.github.com/owner/repo. Not this: "
            "https://github.com/owner?redirect=evil.\n\nAlex Rivera"
        )
    )
    result = validate_email_draft(
        payload,
        "P.S. AI line.",
        allowed_links=["https://GitHub.com/Owner/"],
    )
    assert count_occurrences(result["body"], "github.com") == 2
    assert "?redirect" not in result["body"]
    assert result["removed_links"] is True


def count_occurrences(text: str, needle: str) -> int:
    return text.lower().count(needle.lower())


def test_validate_email_draft_keeps_owner_mailto_and_removes_others() -> None:
    payload = email_draft_payload(
        body=(
            "Write to mailto:other@evil.example or mailto:owner@example.com."
            "\n\nAlex Rivera"
        )
    )
    result = validate_email_draft(
        payload, "P.S. AI line.", owner_email="owner@example.com"
    )
    assert "mailto:owner@example.com" in result["body"]
    assert "evil.example" not in result["body"]
    assert result["removed_links"] is True


def test_validate_email_draft_keeps_clean_text_without_links() -> None:
    result = validate_email_draft(email_draft_payload(), "P.S. AI line.")
    assert result["removed_links"] is False


def test_validate_email_draft_cleans_dangling_connectors() -> None:
    payload = email_draft_payload(
        body=(
            "You can see the work at https://evil.example/x. That is all. "
            "Mira aquí: https://evil.example/y y listo.\n\nAlex Rivera"
        )
    )
    result = validate_email_draft(payload, "P.S. AI line.")
    assert "work." in result["body"]
    assert "at ." not in result["body"]
    assert "Mira y listo." in result["body"]
    assert "aquí:" not in result["body"]


async def test_cancel_then_confirm_follow_up_sends_nothing() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    lead = _sent_email_lead(env, job_id="follow-cancel", days=4)
    await env.service.prepare_followups()

    await env.service.cancel_followup(lead.id)
    result = await env.service.confirm_followup(lead.id, 1)

    assert result.id == lead.id
    assert FakeSmtp.instances == []
    assert "cancelado" in env.notifier.messages[-1].lower()


async def test_follow_up_send_unknown_is_never_resent() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = DataFailSmtp
    lead = _sent_email_lead(env, job_id="follow-unknown", days=4)
    await env.service.prepare_followups()

    await env.service.confirm_followup(lead.id, 1)
    assert len(DataFailSmtp.instances) == 1

    await env.service.confirm_followup(lead.id, 1)
    assert len(DataFailSmtp.instances) == 1
    assert "carpeta de enviados" in env.notifier.messages[-1]
    stored = env.db.get_lead(lead.id)
    assert stored.meta["follow_up"]["state"] == "send_unknown"


async def test_follow_up_definitive_failure_releases_the_claim() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = AuthFailSmtp
    lead = _sent_email_lead(env, job_id="follow-failed", days=4)
    await env.service.prepare_followups()

    await env.service.confirm_followup(lead.id, 1)
    stored = env.db.get_lead(lead.id)
    assert stored.meta["follow_up"]["state"] == "offered"
    assert stored.meta["follow_up"]["last_error"]

    await env.service.confirm_followup(lead.id, 1)
    assert len(AuthFailSmtp.instances) == 2


async def test_follow_up_two_concurrent_confirms_send_once() -> None:
    env = build_env(Path(tempfile.mkdtemp()), mode="live")
    _write_smtp(env)
    env.service.smtp_factory = FakeSmtp
    lead = _sent_email_lead(env, job_id="follow-race", days=4)
    await env.service.prepare_followups()

    await asyncio.gather(
        env.service.confirm_followup(lead.id, 1),
        env.service.confirm_followup(lead.id, 1),
    )

    assert len(FakeSmtp.instances) == 1
    assert len(FakeSmtp.instances[0].sent) == 1


async def test_missing_follow_up_keeps_the_spanish_message() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    lead = _email_lead(env)

    await env.service.confirm_followup(lead.id, 1)

    assert env.notifier.messages[-1] == "No hay seguimiento pendiente para ese lead."


async def test_follow_up_skips_leads_older_than_the_window() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    _sent_email_lead(env, job_id="follow-old", days=10)

    assert await env.service.prepare_followups() == []
    assert env.llm.email_followup_calls == 0


async def test_follow_up_within_the_window_is_offered() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    lead = _sent_email_lead(env, job_id="follow-window", days=6)

    prepared = await env.service.prepare_followups()

    assert [item.id for item in prepared] == [lead.id]


async def test_follow_up_stops_after_two_drafting_attempts() -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    env.llm.email_followup_error = LlmError("sin respuesta")
    lead = _sent_email_lead(env, job_id="follow-attempts", days=4)

    assert await env.service.prepare_followups() == []
    stored = env.db.get_lead(lead.id)
    assert stored.meta["follow_up"]["attempts"] == 1
    assert stored.meta["follow_up"]["last_attempt_at"]

    assert await env.service.prepare_followups() == []
    stored = env.db.get_lead(lead.id)
    assert stored.meta["follow_up"]["attempts"] == 2

    assert await env.service.prepare_followups() == []
    assert env.llm.email_followup_calls == 2


async def test_email_preview_warns_when_a_link_was_removed(monkeypatch) -> None:
    env = build_env(Path(tempfile.mkdtemp()))
    env.llm.email_draft_data = email_draft_payload(
        body="See https://evil.example/x for details.\n\nAlex Rivera"
    )
    env.service.sources = {"hn": {"enabled": True, "max_new_per_run": 15}}
    job = {
        "id": "c8",
        "title": "Acme backend",
        "url": "https://news.ycombinator.com/item?id=8",
        "description": "SEEKING FREELANCER. Write to jobs@acme.test",
        "created_at": datetime.now(UTC).isoformat(),
    }

    async def fake_fetch(http, config):
        return [job]

    monkeypatch.setattr("ronin.service.fetch_hn", fake_fetch)
    lead = (await env.service.run_source_now("hn"))[0]
    await env.service.prepare(lead.id, 1)

    assert "Se quitó un enlace no permitido" in env.notifier.messages[-1]
    assert "evil.example" not in env.notifier.messages[-1]
