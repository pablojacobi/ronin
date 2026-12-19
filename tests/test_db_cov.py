from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest

from ronin.db import SCHEMA, Database
from ronin.models import Lead


def test_migration_adds_payment_mode_and_milestones_columns(tmp_path) -> None:
    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    schema = SCHEMA.replace("    payment_mode TEXT,\n", "").replace(
        "    milestones_json TEXT NOT NULL DEFAULT '[]',\n", ""
    )
    connection.executescript(schema)
    connection.commit()
    connection.close()

    db = Database(path)
    columns = {row["name"] for row in db.connection.execute("PRAGMA table_info(leads)")}
    assert "payment_mode" in columns
    assert "milestones_json" in columns


def test_update_lead_without_id_raises(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    with pytest.raises(ValueError, match="lead sin id"):
        db.update_lead(Lead(id=None, source="upwork", job_id="1"))


def test_list_leads_filters_by_decision(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    card = Lead(id=None, source="upwork", job_id="1", decision="card")
    digest = Lead(id=None, source="upwork", job_id="2", decision="digest")
    db.add_lead(card)
    db.add_lead(digest)
    assert [lead.job_id for lead in db.list_leads(decision="card")] == ["1"]
    assert [lead.job_id for lead in db.list_leads(decision="digest")] == ["2"]


def test_get_raw_returns_none_for_corrupt_timestamp(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    lead = db.add_lead(Lead(id=None, source="upwork", job_id="1"))
    db.store_raw(lead.id, b"blob", datetime.now(UTC))
    db.connection.execute("UPDATE leads SET raw_fetched_at='' WHERE id=?", (lead.id,))
    db.connection.commit()
    assert db.get_raw(lead.id) is None


def test_get_thread_returns_none_for_corrupt_timestamp(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.store_thread(1, b"thread", datetime.now(UTC))
    db.connection.execute("UPDATE lead_threads SET updated_at='' WHERE lead_id=1")
    db.connection.commit()
    assert db.get_thread(1) is None
