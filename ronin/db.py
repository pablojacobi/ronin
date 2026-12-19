"""SQLite: leads, auditoría y consultas de límites."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import (
    OUTCOMES,
    Lead,
    check_transition,
    outcome_rank,
    utcnow,
)

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    job_id TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    url TEXT,
    score INTEGER,
    decision TEXT,
    discard_reason TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    cover_letter TEXT,
    charged_amount REAL,
    payment_mode TEXT,
    milestones_json TEXT NOT NULL DEFAULT '[]',
    screening_answers_json TEXT NOT NULL DEFAULT '[]',
    idempotency_key TEXT,
    preview_id TEXT,
    preview_json TEXT NOT NULL DEFAULT '{}',
    last_error TEXT,
    connects_cost INTEGER,
    contact_email TEXT,
    raw_blob BLOB,
    raw_fetched_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT,
    outcome TEXT NOT NULL DEFAULT 'none',
    outcome_at TEXT,
    outcome_source TEXT,
    UNIQUE(source, job_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_leads_idempotency
    ON leads(idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    tool TEXT NOT NULL,
    action TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    outcome TEXT NOT NULL,
    telegram_user_id INTEGER,
    lead_id INTEGER
);

CREATE TABLE IF NOT EXISTS lead_messages (
    message_id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lead_threads (
    lead_id INTEGER PRIMARY KEY,
    thread_blob BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rejected_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT,
    fragment TEXT,
    draft_blob BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rejected_drafts_lead
    ON rejected_drafts(lead_id, created_at);
"""


@dataclass(slots=True)
class RejectedDraft:
    id: int
    lead_id: int
    attempt: int
    created_at: datetime
    kind: str
    reason: str | None
    fragment: str | None
    draft_blob: bytes


class DuplicateLead(RuntimeError):
    pass


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _row_to_lead(row: sqlite3.Row) -> Lead:
    return Lead(
        id=row["id"],
        source=row["source"],
        job_id=row["job_id"],
        status=row["status"],
        title=row["title"],
        url=row["url"],
        score=row["score"],
        decision=row["decision"],
        discard_reason=row["discard_reason"],
        meta=json.loads(row["meta_json"] or "{}"),
        cover_letter=row["cover_letter"],
        charged_amount=row["charged_amount"],
        payment_mode=row["payment_mode"],
        milestones=json.loads(row["milestones_json"] or "[]"),
        screening_answers=json.loads(row["screening_answers_json"] or "[]"),
        idempotency_key=row["idempotency_key"],
        preview_id=row["preview_id"],
        preview=json.loads(row["preview_json"] or "{}"),
        last_error=row["last_error"],
        connects_cost=row["connects_cost"],
        contact_email=row["contact_email"],
        created_at=_parse(row["created_at"]),
        updated_at=_parse(row["updated_at"]),
        sent_at=_parse(row["sent_at"]),
        outcome=row["outcome"] or "none",
        outcome_at=_parse(row["outcome_at"]),
        outcome_source=row["outcome_source"],
    )


class Database:
    SENT_STATUSES = ("sent", "sending", "send_unknown")

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA)
        self._migrate()
        self.connection.commit()

    def _migrate(self) -> None:
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(leads)").fetchall()
        }
        if "contact_email" not in columns:
            self.connection.execute("ALTER TABLE leads ADD COLUMN contact_email TEXT")
        if "payment_mode" not in columns:
            self.connection.execute("ALTER TABLE leads ADD COLUMN payment_mode TEXT")
        if "milestones_json" not in columns:
            self.connection.execute(
                "ALTER TABLE leads ADD COLUMN milestones_json "
                "TEXT NOT NULL DEFAULT '[]'"
            )
        if "outcome" not in columns:
            self.connection.execute(
                "ALTER TABLE leads ADD COLUMN outcome TEXT NOT NULL DEFAULT 'none'"
            )
        if "outcome_at" not in columns:
            self.connection.execute("ALTER TABLE leads ADD COLUMN outcome_at TEXT")
        if "outcome_source" not in columns:
            self.connection.execute("ALTER TABLE leads ADD COLUMN outcome_source TEXT")

    def close(self) -> None:
        self.connection.close()

    def add_lead(self, lead: Lead) -> Lead:
        now = utcnow()
        lead.created_at = lead.created_at or now
        lead.updated_at = now
        try:
            cursor = self.connection.execute(
                """
                INSERT INTO leads (source, job_id, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    lead.source,
                    lead.job_id,
                    lead.status,
                    lead.created_at.isoformat(),
                    now.isoformat(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateLead(f"{lead.source}:{lead.job_id}") from exc
        lead.id = int(cursor.lastrowid)
        self.update_lead(lead)
        self.connection.commit()
        return lead

    def update_lead(self, lead: Lead) -> None:
        if lead.id is None:
            raise ValueError("lead sin id")
        lead.updated_at = utcnow()
        self.connection.execute(
            """
            UPDATE leads SET
                title=?, url=?, score=?, decision=?, discard_reason=?,
                meta_json=?, cover_letter=?, charged_amount=?,
                payment_mode=?, milestones_json=?,
                screening_answers_json=?, idempotency_key=?, preview_id=?,
                preview_json=?, last_error=?, connects_cost=?, contact_email=?,
                updated_at=?, sent_at=?, status=?,
                outcome=?, outcome_at=?, outcome_source=?
            WHERE id=?
            """,
            (
                lead.title,
                lead.url,
                lead.score,
                lead.decision,
                lead.discard_reason,
                json.dumps(lead.meta, ensure_ascii=False),
                lead.cover_letter,
                lead.charged_amount,
                lead.payment_mode,
                json.dumps(lead.milestones, ensure_ascii=False),
                json.dumps(lead.screening_answers, ensure_ascii=False),
                lead.idempotency_key,
                lead.preview_id,
                json.dumps(lead.preview, ensure_ascii=False),
                lead.last_error,
                lead.connects_cost,
                lead.contact_email,
                lead.updated_at.isoformat(),
                _iso(lead.sent_at),
                lead.status,
                lead.outcome,
                _iso(lead.outcome_at),
                lead.outcome_source,
                lead.id,
            ),
        )
        self.connection.commit()

    def set_status(self, lead: Lead, new_status: str) -> Lead:
        check_transition(lead.status, new_status)
        logger.info(
            "lead=%s job=%s estado %s -> %s",
            lead.id,
            lead.job_id,
            lead.status,
            new_status,
        )
        if new_status == "sent" and lead.sent_at is None:
            lead.sent_at = utcnow()
        lead.status = new_status
        self.update_lead(lead)
        return lead

    def set_outcome(
        self,
        lead: Lead,
        outcome: str,
        *,
        source: str,
        when: datetime | None = None,
    ) -> bool:
        """Guarda un resultado sin retroceder. Devuelve True si cambió."""
        if outcome not in OUTCOMES:
            raise ValueError(f"resultado desconocido: {outcome}")
        if outcome != "none" and lead.status != "sent":
            raise ValueError("solo un lead enviado puede tener resultado")
        if outcome_rank(outcome) <= outcome_rank(lead.outcome):
            return False
        lead.outcome = outcome
        lead.outcome_at = when or utcnow()
        lead.outcome_source = source
        self.update_lead(lead)
        return True

    def sent_leads_between(self, start: datetime, end: datetime) -> list[Lead]:
        rows = self.connection.execute(
            """
            SELECT * FROM leads
            WHERE status IN ('sent', 'sending', 'send_unknown')
              AND COALESCE(sent_at, updated_at) >= ?
              AND COALESCE(sent_at, updated_at) < ?
            ORDER BY id
            """,
            (
                start.astimezone(UTC).isoformat(),
                end.astimezone(UTC).isoformat(),
            ),
        ).fetchall()
        return [_row_to_lead(row) for row in rows]

    def get_lead(self, lead_id: int) -> Lead | None:
        row = self.connection.execute(
            "SELECT * FROM leads WHERE id=?", (lead_id,)
        ).fetchone()
        return _row_to_lead(row) if row else None

    def find_lead(self, source: str, job_id: str) -> Lead | None:
        row = self.connection.execute(
            "SELECT * FROM leads WHERE source=? AND job_id=?",
            (source, job_id),
        ).fetchone()
        return _row_to_lead(row) if row else None

    def list_leads(
        self, status: str | None = None, decision: str | None = None
    ) -> list[Lead]:
        query = "SELECT * FROM leads"
        conditions: list[str] = []
        params: list[Any] = []
        if status is not None:
            conditions.append("status=?")
            params.append(status)
        if decision is not None:
            conditions.append("decision=?")
            params.append(decision)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY id"
        rows = self.connection.execute(query, params).fetchall()
        return [_row_to_lead(row) for row in rows]

    def store_raw(self, lead_id: int, blob: bytes, when: datetime) -> None:
        self.connection.execute(
            "UPDATE leads SET raw_blob=?, raw_fetched_at=? WHERE id=?",
            (blob, when.isoformat(), lead_id),
        )
        self.connection.commit()

    def get_raw(self, lead_id: int) -> tuple[bytes, datetime] | None:
        row = self.connection.execute(
            "SELECT raw_blob, raw_fetched_at FROM leads WHERE id=?",
            (lead_id,),
        ).fetchone()
        if not row or row["raw_blob"] is None:
            return None
        fetched = _parse(row["raw_fetched_at"])
        if fetched is None:
            return None
        return (row["raw_blob"], fetched)

    def purge_raw(self, cutoff: datetime) -> int:
        cursor = self.connection.execute(
            """
            UPDATE leads SET raw_blob=NULL, raw_fetched_at=NULL
            WHERE raw_blob IS NOT NULL AND raw_fetched_at < ?
            """,
            (cutoff.isoformat(),),
        )
        self.connection.commit()
        return cursor.rowcount

    def purge_derived(self, cutoff: datetime) -> int:
        """Deja solo lo propio: ids, estado, puntajes, decisiones y propuesta."""
        rows = self.connection.execute(
            """
            SELECT id, meta_json FROM leads
            WHERE (raw_fetched_at IS NOT NULL AND raw_fetched_at < ?)
               OR created_at < ?
            """,
            (cutoff.isoformat(), cutoff.isoformat()),
        ).fetchall()
        allowed_meta = {
            "breakdown",
            "bonus",
            "risks",
            "autonomy_notes",
            "estimated_hours",
            "amount_reason",
            "digested_on",
            "payment_verified",
            "competition_band",
            "viewed_by_client",
            "search_name",
            "job_kind",
            "lane",
            "hours_band",
        }
        for row in rows:
            meta = json.loads(row["meta_json"] or "{}")
            kept = {key: meta[key] for key in allowed_meta if key in meta}
            self.connection.execute(
                """
                UPDATE leads SET
                    title='', meta_json=?, preview_json='{}',
                    raw_blob=NULL, raw_fetched_at=NULL
                WHERE id=?
                """,
                (json.dumps(kept, ensure_ascii=False), row["id"]),
            )
        self.connection.commit()
        return len(rows)

    def purge_threads(self, cutoff: datetime) -> int:
        cursor = self.connection.execute(
            """
            DELETE FROM lead_threads
            WHERE lead_id IN (
                SELECT id FROM leads
                WHERE (raw_fetched_at IS NOT NULL AND raw_fetched_at < ?)
                   OR created_at < ?
            )
            """,
            (cutoff.isoformat(), cutoff.isoformat()),
        )
        self.connection.commit()
        return cursor.rowcount

    def store_rejected_draft(
        self,
        lead_id: int,
        attempt: int,
        kind: str,
        reason: str | None,
        fragment: str | None,
        blob: bytes,
        when: datetime,
    ) -> int:
        cursor = self.connection.execute(
            """
            INSERT INTO rejected_drafts
                (lead_id, attempt, created_at, kind, reason, fragment, draft_blob)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(lead_id),
                int(attempt),
                when.isoformat(),
                kind,
                reason,
                fragment,
                blob,
            ),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def list_rejected_drafts(
        self, lead_id: int | None = None, limit: int | None = None
    ) -> list[RejectedDraft]:
        query = "SELECT * FROM rejected_drafts"
        params: list[Any] = []
        if lead_id is not None:
            query += " WHERE lead_id=?"
            params.append(int(lead_id))
        query += " ORDER BY created_at DESC, id DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        rows = self.connection.execute(query, params).fetchall()
        return [
            RejectedDraft(
                id=int(row["id"]),
                lead_id=int(row["lead_id"]),
                attempt=int(row["attempt"]),
                created_at=_parse(row["created_at"]) or utcnow(),
                kind=str(row["kind"]),
                reason=row["reason"],
                fragment=row["fragment"],
                draft_blob=bytes(row["draft_blob"]),
            )
            for row in rows
        ]

    def purge_rejected_drafts(self, cutoff: datetime) -> int:
        cursor = self.connection.execute(
            "DELETE FROM rejected_drafts WHERE created_at < ?",
            (cutoff.isoformat(),),
        )
        self.connection.commit()
        return cursor.rowcount

    def record_message(self, message_id: int, lead_id: int, when: datetime) -> None:
        self.connection.execute(
            "INSERT INTO lead_messages(message_id, lead_id, created_at) "
            "VALUES(?, ?, ?) ON CONFLICT(message_id) DO UPDATE SET "
            "lead_id=excluded.lead_id, created_at=excluded.created_at",
            (int(message_id), int(lead_id), when.isoformat()),
        )
        self.connection.commit()

    def lead_for_message(self, message_id: int) -> int | None:
        row = self.connection.execute(
            "SELECT lead_id FROM lead_messages WHERE message_id=?",
            (int(message_id),),
        ).fetchone()
        return int(row["lead_id"]) if row else None

    def lead_has_message(self, lead_id: int) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM lead_messages WHERE lead_id=? LIMIT 1",
            (int(lead_id),),
        ).fetchone()
        return row is not None

    def latest_message_lead(self) -> int | None:
        row = self.connection.execute(
            "SELECT lead_id FROM lead_messages "
            "ORDER BY created_at DESC, message_id DESC LIMIT 1"
        ).fetchone()
        return int(row["lead_id"]) if row else None

    def carded_leads_without_message(
        self, since: datetime, until: datetime | None = None
    ) -> list[Lead]:
        query = "SELECT * FROM leads WHERE status='carded' AND updated_at >= ? "
        params: list[Any] = [since.astimezone(UTC).isoformat()]
        if until is not None:
            query += "AND updated_at <= ? "
            params.append(until.astimezone(UTC).isoformat())
        query += (
            "AND (id NOT IN (SELECT lead_id FROM lead_messages) "
            "OR json_extract(meta_json, '$.invite_card_pending') = 1) "
            "ORDER BY updated_at, id"
        )
        rows = self.connection.execute(query, params).fetchall()
        return [_row_to_lead(row) for row in rows]

    def store_thread(self, lead_id: int, blob: bytes, when: datetime) -> None:
        self.connection.execute(
            "INSERT INTO lead_threads(lead_id, thread_blob, updated_at) "
            "VALUES(?, ?, ?) ON CONFLICT(lead_id) DO UPDATE SET "
            "thread_blob=excluded.thread_blob, updated_at=excluded.updated_at",
            (int(lead_id), blob, when.isoformat()),
        )
        self.connection.commit()

    def get_thread(self, lead_id: int) -> tuple[bytes, datetime] | None:
        row = self.connection.execute(
            "SELECT thread_blob, updated_at FROM lead_threads WHERE lead_id=?",
            (int(lead_id),),
        ).fetchone()
        if not row:
            return None
        when = _parse(row["updated_at"])
        if when is None:
            return None
        return (row["thread_blob"], when)

    def add_note(self, text: str, when: datetime) -> int:
        cursor = self.connection.execute(
            "INSERT INTO notas(ts, text) VALUES(?, ?)",
            (when.isoformat(), text),
        )
        self.connection.commit()
        return int(cursor.lastrowid)

    def list_notes(self) -> list[dict[str, str]]:
        rows = self.connection.execute(
            "SELECT ts, text FROM notas ORDER BY id"
        ).fetchall()
        return [{"ts": row["ts"], "text": row["text"]} for row in rows]

    def recover_sending(self) -> list[Lead]:
        rows = self.connection.execute(
            "SELECT * FROM leads WHERE status='sending'"
        ).fetchall()
        recovered: list[Lead] = []
        for row in rows:
            lead = _row_to_lead(row)
            lead.status = "send_unknown"
            self.update_lead(lead)
            recovered.append(lead)
        return recovered

    def claim_for_sending(
        self, lead_id: int, idempotency_key: str, now: datetime
    ) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE leads SET status='sending', idempotency_key=?, updated_at=?
            WHERE id=? AND status='preview_ready'
            """,
            (idempotency_key, now.isoformat(), lead_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def claim_followup_send(self, lead_id: int, now: datetime) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE leads SET
                meta_json = json_set(
                    meta_json,
                    '$.follow_up.state', 'sending',
                    '$.follow_up.claimed_at', ?
                ),
                updated_at = ?
            WHERE id=?
              AND json_extract(meta_json, '$.follow_up.body') IS NOT NULL
              AND json_extract(meta_json, '$.follow_up.sent_at') IS NULL
              AND json_extract(meta_json, '$.follow_up.cancelled_at') IS NULL
              AND COALESCE(
                    json_extract(meta_json, '$.follow_up.state'), 'offered'
                  ) = 'offered'
            """,
            (now.isoformat(), now.isoformat(), lead_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def sent_count_on(self, day: datetime) -> int:
        start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS n FROM leads
            WHERE status IN ('sending', 'send_unknown')
               OR (status='sent' AND sent_at >= ? AND sent_at < ?)
            """,
            (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()),
        ).fetchone()
        return int(row["n"])

    def sent_by_source_on(self, day: datetime) -> dict[str, int]:
        start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        rows = self.connection.execute(
            """
            SELECT source, COUNT(*) AS n FROM leads
            WHERE status IN ('sending', 'send_unknown')
               OR (status='sent' AND sent_at >= ? AND sent_at < ?)
            GROUP BY source ORDER BY source
            """,
            (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()),
        ).fetchall()
        return {str(row["source"]): int(row["n"]) for row in rows}

    def sent_by_source_between(
        self, source: str, start: datetime, end: datetime
    ) -> int:
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS n FROM leads
            WHERE source=?
              AND (
                    status IN ('sending', 'send_unknown')
                    OR (status='sent' AND sent_at >= ? AND sent_at < ?)
                  )
            """,
            (
                source,
                start.astimezone(UTC).isoformat(),
                end.astimezone(UTC).isoformat(),
            ),
        ).fetchone()
        return int(row["n"])

    def recent_recipient_send(self, recipient: str, since: datetime) -> Lead | None:
        row = self.connection.execute(
            """
            SELECT * FROM leads
            WHERE LOWER(contact_email)=LOWER(?)
              AND status IN ('sending', 'sent', 'send_unknown')
              AND COALESCE(sent_at, updated_at) >= ?
            ORDER BY COALESCE(sent_at, updated_at) DESC
            LIMIT 1
            """,
            (recipient, since.astimezone(UTC).isoformat()),
        ).fetchone()
        return _row_to_lead(row) if row else None

    def connects_used_between(self, start: datetime, end: datetime) -> int:
        row = self.connection.execute(
            """
            SELECT COALESCE(SUM(connects_cost), 0) AS n FROM leads
            WHERE status IN ('sending', 'send_unknown')
               OR (status='sent' AND sent_at >= ? AND sent_at <= ?)
            """,
            (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()),
        ).fetchone()
        return int(row["n"])

    def proposal_count(self) -> int:
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS n FROM leads
            WHERE status IN ('sent', 'sending', 'send_unknown')
            """
        ).fetchone()
        return int(row["n"])

    def audit(
        self,
        *,
        tool: str,
        action: str,
        args_hash: str,
        outcome: str,
        telegram_user_id: int | None = None,
        lead_id: int | None = None,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO audit
                (ts, tool, action, args_hash, outcome, telegram_user_id, lead_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utcnow().isoformat(),
                tool,
                action,
                args_hash,
                outcome,
                telegram_user_id,
                lead_id,
            ),
        )
        self.connection.commit()

    def audit_rows(self) -> list[sqlite3.Row]:
        return self.connection.execute("SELECT * FROM audit ORDER BY id").fetchall()

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM kv WHERE key=?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.connection.commit()
