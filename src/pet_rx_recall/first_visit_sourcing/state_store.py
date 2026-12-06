"""SQLite persistence for M8: campus repurchase records, group popularity epochs,
immutable prescription recommendation snapshots, and delivery/replay events."""

from __future__ import annotations

import json
from typing import Any, Sequence

from pet_rx_recall.core.vet_store_db import VetStoreDB
from pet_rx_recall.first_visit_sourcing.contracts import (
    ClinicRepurchaseRecord,
    GroupPopularityEpoch,
    GroupPopularitySignal,
)


class FirstVisitStateStore:
    """Owns the M8 tables inside the shared VetStoreDB WAL database."""

    SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS campus_repurchase_records (
        record_id TEXT PRIMARY KEY,
        clinic_id TEXT NOT NULL,
        species TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        repurchase_count INTEGER NOT NULL,
        order_count INTEGER NOT NULL,
        event_time TEXT NOT NULL,
        ingested_at TEXT NOT NULL,
        source_batch TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        raw_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_campus_repurchase_lookup
        ON campus_repurchase_records(clinic_id, species, ingested_at);

    CREATE TABLE IF NOT EXISTS group_popularity_epochs (
        epoch_id TEXT PRIMARY KEY,
        published_at TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        payload_json TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS prescription_recommendation_snapshots (
        prescription_id TEXT PRIMARY KEY,
        clinic_id TEXT NOT NULL,
        species TEXT NOT NULL,
        source_mode TEXT NOT NULL,
        snapshot_hash TEXT NOT NULL,
        input_state_hash TEXT NOT NULL,
        ledger_run_id TEXT,
        ledger_hash TEXT,
        payload_json TEXT NOT NULL,
        delivered_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS prescription_delivery_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        prescription_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX IF NOT EXISTS idx_prescription_events
        ON prescription_delivery_events(prescription_id, event_id);
    """

    def __init__(self, store: VetStoreDB) -> None:
        self._store = store
        with store.transaction() as conn:
            conn.executescript(self.SCHEMA_SQL)

    # -- group shared popularity epochs -------------------------------------

    def replace_group_popularity_epoch(self, epoch: GroupPopularityEpoch) -> GroupPopularityEpoch:
        """Persist a popularity epoch and mark prior epochs inactive (content is versioned)."""
        payload = epoch.to_dict()
        with self._store.transaction() as conn:
            conn.execute("UPDATE group_popularity_epochs SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                """
                INSERT INTO group_popularity_epochs (
                    epoch_id, published_at, content_hash, is_active, payload_json
                ) VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(epoch_id) DO UPDATE SET
                    published_at=excluded.published_at,
                    content_hash=excluded.content_hash,
                    is_active=1,
                    payload_json=excluded.payload_json
                """,
                (epoch.epoch_id, epoch.published_at, epoch.content_hash, json.dumps(payload, ensure_ascii=False)),
            )
        return epoch

    def get_active_group_popularity(self) -> GroupPopularityEpoch | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                """
                SELECT payload_json FROM group_popularity_epochs
                WHERE is_active = 1 ORDER BY published_at DESC, epoch_id DESC LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return GroupPopularityEpoch.from_dict(json.loads(str(row["payload_json"])))

    # -- campus own repurchase records --------------------------------------

    def insert_repurchase_records(
        self, records: Sequence[ClinicRepurchaseRecord]
    ) -> tuple[int, int]:
        """Insert records idempotently by record_id; return (inserted, skipped_duplicate)."""
        inserted = 0
        skipped = 0
        with self._store.transaction() as conn:
            for rec in records:
                existing = conn.execute(
                    "SELECT 1 FROM campus_repurchase_records WHERE record_id = ?",
                    (rec.record_id,),
                ).fetchone()
                if existing is not None:
                    skipped += 1
                    continue
                conn.execute(
                    """
                    INSERT INTO campus_repurchase_records (
                        record_id, clinic_id, species, sku_id, repurchase_count,
                        order_count, event_time, ingested_at, source_batch, note, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.record_id,
                        rec.clinic_id,
                        rec.species,
                        rec.sku_id,
                        rec.repurchase_count,
                        rec.order_count,
                        rec.event_time,
                        rec.ingested_at,
                        rec.source_batch,
                        rec.note,
                        json.dumps(rec.to_dict(), ensure_ascii=False),
                    ),
                )
                inserted += 1
        return inserted, skipped

    def list_repurchase_records(
        self,
        clinic_id: str | None = None,
        species: str | None = None,
        ingested_before: str | None = None,
    ) -> list[ClinicRepurchaseRecord]:
        """List repurchase records, optionally restricted to those ingested by an ISO timestamp.

        The ingestion cutoff is what makes late backfill invisible to earlier prescriptions:
        a record ingested at 09:30 cannot influence an order submitted at 08:30.
        """
        sql = "SELECT raw_json FROM campus_repurchase_records WHERE 1=1"
        params: list[Any] = []
        if clinic_id is not None:
            sql += " AND clinic_id = ?"
            params.append(clinic_id)
        if species is not None:
            sql += " AND species = ?"
            params.append(species.lower().strip())
        if ingested_before is not None:
            sql += " AND ingested_at <= ?"
            params.append(ingested_before)
        sql += " ORDER BY ingested_at ASC, record_id ASC"
        with self._store.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [ClinicRepurchaseRecord.from_dict(json.loads(str(row["raw_json"]))) for row in rows]

    def count_repurchase_records(self) -> int:
        with self._store.transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM campus_repurchase_records").fetchone()
        return int(row["n"]) if row else 0

    # -- immutable prescription snapshots ----------------------------------

    def save_snapshot(
        self,
        *,
        prescription_id: str,
        clinic_id: str,
        species: str,
        source_mode: str,
        snapshot_hash: str,
        input_state_hash: str,
        ledger_run_id: str | None,
        ledger_hash: str | None,
        payload: dict[str, Any],
        delivered_at: str,
        created_at: str,
    ) -> bool:
        """Insert the immutable snapshot. Returns False if a concurrent delivery already won."""
        with self._store.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO prescription_recommendation_snapshots (
                    prescription_id, clinic_id, species, source_mode, snapshot_hash,
                    input_state_hash, ledger_run_id, ledger_hash, payload_json,
                    delivered_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prescription_id,
                    clinic_id,
                    species,
                    source_mode,
                    snapshot_hash,
                    input_state_hash,
                    ledger_run_id,
                    ledger_hash,
                    json.dumps(payload, ensure_ascii=False),
                    delivered_at,
                    created_at,
                ),
            )
            return int(cur.rowcount or 0) > 0

    def get_snapshot(self, prescription_id: str) -> dict[str, Any] | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                """
                SELECT payload_json, snapshot_hash, ledger_run_id, ledger_hash
                FROM prescription_recommendation_snapshots
                WHERE prescription_id = ?
                """,
                (prescription_id,),
            ).fetchone()
        if row is None:
            return None
        payload = dict(json.loads(str(row["payload_json"])))
        payload["_stored_snapshot_hash"] = str(row["snapshot_hash"])
        payload["_stored_ledger_run_id"] = row["ledger_run_id"]
        payload["_stored_ledger_hash"] = row["ledger_hash"]
        return payload

    def snapshot_exists(self, prescription_id: str) -> bool:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM prescription_recommendation_snapshots WHERE prescription_id = ?",
                (prescription_id,),
            ).fetchone()
        return row is not None

    # -- delivery events (operational replay log, never the reconciliation ledger) --

    def add_delivery_event(
        self,
        prescription_id: str,
        event_type: str,
        occurred_at: str,
        detail: dict[str, Any] | None = None,
    ) -> int:
        with self._store.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO prescription_delivery_events (
                    prescription_id, event_type, occurred_at, detail_json
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    prescription_id,
                    event_type,
                    occurred_at,
                    json.dumps(detail or {}, ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_delivery_events(self, prescription_id: str) -> list[dict[str, Any]]:
        with self._store.transaction() as conn:
            rows = conn.execute(
                """
                SELECT event_type, occurred_at, detail_json
                FROM prescription_delivery_events
                WHERE prescription_id = ? ORDER BY event_id ASC
                """,
                (prescription_id,),
            ).fetchall()
        return [
            {
                "event_type": str(row["event_type"]),
                "occurred_at": str(row["occurred_at"]),
                "detail": dict(json.loads(str(row["detail_json"]))),
            }
            for row in rows
        ]

    def count_audit_ledger_rows(self) -> int:
        """Count M7 reconciliation ledger rows (used by idempotency assertions)."""
        with self._store.transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM vet_audit_ledger").fetchone()
        return int(row["n"]) if row else 0
