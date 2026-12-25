from __future__ import annotations

import stat
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ronin.crypto import Crypto, MissingKeyError
from ronin.db import SCHEMA, Database, DuplicateLead
from ronin.models import Lead, StateError, check_transition
from tests.conftest import make_sent


def test_invalid_transition_raises() -> None:
    check_transition("new", "scored")
    with pytest.raises(StateError):
        check_transition("sent", "sending")
    with pytest.raises(StateError):
        check_transition("nope", "new")


def test_duplicate_lead_raises(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.add_lead(Lead(id=None, source="upwork", job_id="1"))
    with pytest.raises(DuplicateLead):
        db.add_lead(Lead(id=None, source="upwork", job_id="1"))


def test_recover_sending(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = Lead(id=None, source="upwork", job_id="1", status="sending")
    db.add_lead(lead)
    recovered = db.recover_sending()
    assert [item.id for item in recovered] == [lead.id]
    assert db.get_lead(lead.id).status == "send_unknown"


def test_daily_and_monthly_counters(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    make_sent(db, "a", connects=10)
    make_sent(db, "b", connects=20)
    make_sent(db, "c", connects=30, sent_at=now - timedelta(days=60))
    assert db.sent_count_on(now) == 2
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    assert db.connects_used_between(start, now + timedelta(seconds=5)) == 30


def test_claim_preview_is_atomic(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = Lead(id=None, source="upwork", job_id="claim", status="preview_ready")
    db.add_lead(lead)
    assert db.claim_for_sending(lead.id, "key-1", datetime.now(UTC)) is True
    assert db.claim_for_sending(lead.id, "key-2", datetime.now(UTC)) is False
    assert db.get_lead(lead.id).status == "sending"


def test_daily_counter_uses_the_given_timezone_day(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    make_sent(db, "late-local", sent_at=datetime(2026, 1, 2, 2, 0, tzinfo=UTC))
    local_day = datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo("Etc/GMT+3"))
    assert db.sent_count_on(local_day) == 1


def test_unresolved_sends_count_toward_limits(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.add_lead(Lead(id=None, source="upwork", job_id="s1", status="sending"))
    db.add_lead(Lead(id=None, source="upwork", job_id="u1", status="send_unknown"))
    now = datetime.now(UTC)
    assert db.sent_count_on(now) == 2
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    assert db.connects_used_between(start, now) == 0
    sends = {lead.job_id for lead in db.list_leads() if lead.status in db.SENT_STATUSES}
    assert sends == {"s1", "u1"}


def test_migration_adds_contact_email_to_old_database(tmp_path) -> None:
    import sqlite3

    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA.replace("    contact_email TEXT,\n", ""))
    connection.commit()
    connection.close()

    db = Database(path)
    columns = {row["name"] for row in db.connection.execute("PRAGMA table_info(leads)")}
    assert "contact_email" in columns


def test_sent_by_source_and_recent_recipient(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    email = Lead(
        id=None,
        source="hn",
        job_id="hn-1",
        contact_email="jobs@example.test",
    )
    db.add_lead(email)
    email.status = "sent"
    email.sent_at = now
    db.update_lead(email)
    make_sent(db, "up-1")

    assert db.sent_by_source_on(now) == {"hn": 1, "upwork": 1}
    found = db.recent_recipient_send("jobs@example.test", now - timedelta(days=30))
    assert found is not None
    assert found.id == email.id
    assert (
        db.recent_recipient_send("other@example.test", now - timedelta(days=30)) is None
    )


def test_crypto_requires_and_creates_private_key(tmp_path) -> None:
    key = tmp_path / "data.key"
    with pytest.raises(MissingKeyError):
        Crypto(key)
    Crypto.create_key(key)
    with pytest.raises(FileExistsError):
        Crypto.create_key(key)
    mode = stat.S_IMODE(key.stat().st_mode)
    assert mode == 0o600
    crypto = Crypto(key)
    assert crypto.decrypt(crypto.encrypt("hola")) == "hola"
    again = Crypto(key)
    assert again.decrypt(crypto.encrypt("mundo")) == "mundo"


def test_purge_only_old_rows(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = Lead(id=None, source="upwork", job_id="1")
    db.add_lead(lead)
    now = datetime.now(UTC)
    db.store_raw(lead.id, b"x", now - timedelta(hours=30))
    other = Lead(id=None, source="upwork", job_id="2")
    db.add_lead(other)
    db.store_raw(other.id, b"y", now)
    assert db.purge_raw(now - timedelta(hours=24)) == 1
    assert db.get_raw(lead.id) is None
    assert db.get_raw(other.id) is not None


def test_rejected_drafts_store_filter_and_purge(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = Lead(id=None, source="upwork", job_id="1")
    db.add_lead(lead)
    other = Lead(id=None, source="upwork", job_id="2")
    db.add_lead(other)
    now = datetime.now(UTC)
    db.store_rejected_draft(
        lead.id,
        1,
        "phone",
        "el borrador contiene un teléfono",
        "+56 9 1234 5678",
        b"blob-1",
        now - timedelta(days=31),
    )
    db.store_rejected_draft(
        lead.id, 2, "validation", "falta cover_letter", None, b"blob-2", now
    )
    db.store_rejected_draft(other.id, 1, "unexpected", "boom", None, b"blob-3", now)

    rows = db.list_rejected_drafts()
    assert [row.attempt for row in rows] == [1, 2, 1]
    assert rows[0].lead_id == other.id
    mine = db.list_rejected_drafts(lead_id=lead.id)
    assert [row.attempt for row in mine] == [2, 1]
    assert mine[0].kind == "validation"
    assert mine[1].fragment == "+56 9 1234 5678"
    assert mine[1].draft_blob == b"blob-1"
    limited = db.list_rejected_drafts(limit=1)
    assert len(limited) == 1
    assert db.purge_rejected_drafts(now - timedelta(days=30)) == 1
    assert len(db.list_rejected_drafts()) == 2


def test_cards_since_counts_distinct_leads(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = Lead(id=None, source="upwork", job_id="card-job")
    db.add_lead(lead)
    now = datetime.now(UTC)
    db.record_message(1, lead.id, now)
    db.record_message(2, lead.id, now)

    assert db.cards_since(now - timedelta(minutes=1)) == 1


def _set_dates(db: Database, lead: Lead, *, updated_at: datetime) -> None:
    """Deja la fila como la guardaba la versión anterior: sin fecha de envío."""
    db.connection.execute(
        "UPDATE leads SET sent_at=NULL, updated_at=? WHERE id=?",
        (updated_at.isoformat(), lead.id),
    )
    db.connection.commit()


def _counts(db: Database, day: datetime) -> tuple[int, dict[str, int], int, int]:
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return (
        db.sent_count_on(day),
        db.sent_by_source_on(day),
        db.sent_by_source_between("upwork", start, end),
        db.connects_used_between(start, end),
    )


def test_unknown_send_from_an_installed_database_counts_on_its_day(tmp_path) -> None:
    path = tmp_path / "db.sqlite3"
    now = datetime.now(UTC)
    old = now - timedelta(days=70)
    db = Database(path)
    lead = db.add_lead(
        Lead(
            id=None,
            source="upwork",
            job_id="old",
            status="send_unknown",
            connects_cost=8,
        )
    )
    _set_dates(db, lead, updated_at=old)
    db.close()

    db = Database(path)

    assert _counts(db, now) == (0, {}, 0, 0)
    assert _counts(db, old) == (1, {"upwork": 1}, 1, 8)
    # Editar el lead mueve `updated_at`, no el día del intento.
    db.update_lead(db.get_lead(lead.id))
    assert _counts(db, now) == (0, {}, 0, 0)
    assert _counts(db, old) == (1, {"upwork": 1}, 1, 8)


def test_unknown_send_of_today_counts_today(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = db.add_lead(
        Lead(id=None, source="upwork", job_id="u", status="sending", connects_cost=8)
    )
    db.set_status(lead, "send_unknown")
    now = datetime.now(UTC)
    # Con la hora del intento: a medianoche `now` ya podría ser otro día.
    assert _counts(db, lead.sent_at) == (1, {"upwork": 1}, 1, 8)
    assert now - lead.sent_at < timedelta(minutes=5)


def test_a_send_in_progress_counts_whatever_its_date(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    now = datetime.now(UTC)
    lead = db.add_lead(
        Lead(id=None, source="upwork", job_id="s", status="sending", connects_cost=8)
    )
    _set_dates(db, lead, updated_at=now - timedelta(days=70))
    assert _counts(db, now) == (1, {"upwork": 1}, 1, 8)


def test_recovered_send_keeps_the_time_it_was_claimed(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = db.add_lead(
        Lead(id=None, source="upwork", job_id="r", status="preview_ready")
    )
    claimed = datetime.now(UTC) - timedelta(days=3)
    assert db.claim_for_sending(lead.id, "key", claimed)
    db.recover_sending()
    assert db.get_lead(lead.id).sent_at == claimed


def test_a_failed_send_forgets_the_attempt_date(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = db.add_lead(Lead(id=None, source="upwork", job_id="f", status="sending"))
    db.set_status(lead, "send_unknown")
    db.set_status(lead, "failed")
    assert db.get_lead(lead.id).sent_at is None
