from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from factory_sop_rag.ecn_invalidation_gate.contracts import (
    CacheLookupResult,
    InvalidationCheckResult,
    SessionCitationRef,
)
from factory_sop_rag.fab_clearance_matrix.contracts import ClearanceDecision
from factory_sop_rag.fab_qa_audit_store.contracts import (
    AuditExportReceipt,
    FabQaAuditRecord,
    StaleAuditRevisionError,
)
from factory_sop_rag.step_citation_composer.contracts import ComposedAnswer


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FabQaAuditStoreService:
    """SQLite WAL QA audit ledger bound to clearance version and ECN epoch with atomic JSON export."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS qa_audit_ledger (
                    audit_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    engineer_id TEXT NOT NULL,
                    fab_line TEXT NOT NULL,
                    clearance_level TEXT NOT NULL,
                    clearance_version INTEGER NOT NULL,
                    ecn_epoch_digest TEXT NOT NULL,
                    cache_key_digest TEXT NOT NULL,
                    cache_status TEXT NOT NULL,
                    original_utterance TEXT NOT NULL,
                    rewritten_query TEXT NOT NULL,
                    answer_status TEXT NOT NULL,
                    calibrated_confidence REAL NOT NULL,
                    energy_score REAL NOT NULL,
                    cited_clauses_json TEXT NOT NULL,
                    invalidated_clause_ids_json TEXT NOT NULL,
                    abstain_reason TEXT NOT NULL,
                    review_note TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_qa_audit_session
                ON qa_audit_ledger (session_id, created_at);
                """
            )

    def record_turn(
        self,
        session_id: str,
        clearance: ClearanceDecision,
        ecn_epoch_digest: str,
        cache_lookup: CacheLookupResult,
        original_utterance: str,
        rewritten_query: str,
        answer: ComposedAnswer,
        invalidation: InvalidationCheckResult | None = None,
    ) -> FabQaAuditRecord:
        audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        created_at = _utc_now_iso()
        cited_payload = tuple(
            {
                "clause_id": step.clause_id,
                "doc_id": step.doc_ref.split("#", 1)[0],
                "rev": step.doc_ref.split("#", 1)[1] if "#" in step.doc_ref else "R1",
                "ecn_id": step.ecn_id,
            }
            for step in answer.steps
        )
        invalidated_ids = tuple(
            item.clause_id
            for item in (invalidation.invalidated_items if invalidation else ())
        )
        record = FabQaAuditRecord(
            audit_id=audit_id,
            session_id=session_id.strip(),
            engineer_id=clearance.engineer_id,
            fab_line=clearance.fab_line,
            clearance_level=clearance.clearance_level,
            clearance_version=clearance.grant_version,
            ecn_epoch_digest=ecn_epoch_digest,
            cache_key_digest=cache_lookup.cache_key.composite_digest,
            cache_status=cache_lookup.cache_status,
            original_utterance=original_utterance,
            rewritten_query=rewritten_query,
            answer_status=answer.status,
            calibrated_confidence=answer.calibration.calibrated_confidence,
            energy_score=answer.calibration.energy_score,
            cited_clauses=cited_payload,
            invalidated_clause_ids=invalidated_ids,
            abstain_reason=answer.abstain_reason,
            review_note="",
            revision=1,
            created_at=created_at,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO qa_audit_ledger (
                    audit_id, session_id, engineer_id, fab_line,
                    clearance_level, clearance_version, ecn_epoch_digest,
                    cache_key_digest, cache_status, original_utterance,
                    rewritten_query, answer_status, calibrated_confidence,
                    energy_score, cited_clauses_json, invalidated_clause_ids_json,
                    abstain_reason, review_note, revision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.audit_id,
                    record.session_id,
                    record.engineer_id,
                    record.fab_line,
                    record.clearance_level,
                    record.clearance_version,
                    record.ecn_epoch_digest,
                    record.cache_key_digest,
                    record.cache_status,
                    record.original_utterance,
                    record.rewritten_query,
                    record.answer_status,
                    record.calibrated_confidence,
                    record.energy_score,
                    json.dumps(list(record.cited_clauses), ensure_ascii=False),
                    json.dumps(list(record.invalidated_clause_ids), ensure_ascii=False),
                    record.abstain_reason,
                    record.review_note,
                    record.revision,
                    record.created_at,
                ),
            )
        return record

    def append_review_note(
        self,
        audit_id: str,
        review_note: str,
        expected_revision: int,
    ) -> FabQaAuditRecord:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM qa_audit_ledger WHERE audit_id = ?", (audit_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Audit record not found: {audit_id}")
            current_rev = int(row["revision"])
            if int(expected_revision) != current_rev:
                raise StaleAuditRevisionError(
                    audit_id=audit_id,
                    expected_revision=int(expected_revision),
                    current_revision=current_rev,
                )
            next_rev = current_rev + 1
            cursor = conn.execute(
                """
                UPDATE qa_audit_ledger
                SET review_note = ?, revision = ?
                WHERE audit_id = ? AND revision = ?
                """,
                (review_note.strip(), next_rev, audit_id, current_rev),
            )
            if cursor.rowcount != 1:
                raise StaleAuditRevisionError(
                    audit_id=audit_id,
                    expected_revision=int(expected_revision),
                    current_revision=current_rev,
                )
            updated_row = conn.execute(
                "SELECT * FROM qa_audit_ledger WHERE audit_id = ?", (audit_id,)
            ).fetchone()
        assert updated_row is not None
        return self._row_to_record(updated_row)

    def get_record(self, audit_id: str) -> FabQaAuditRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM qa_audit_ledger WHERE audit_id = ?", (audit_id,)
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_records(self, session_id: str | None = None) -> list[FabQaAuditRecord]:
        with self._connect() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM qa_audit_ledger WHERE session_id = ? ORDER BY rowid ASC",
                    (session_id.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM qa_audit_ledger ORDER BY rowid ASC"
                ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def get_latest_session_citations(self, session_id: str) -> list[SessionCitationRef]:
        records = self.list_records(session_id=session_id)
        for record in reversed(records):
            if record.cited_clauses:
                return [
                    SessionCitationRef(
                        clause_id=str(item["clause_id"]),
                        doc_id=str(item["doc_id"]),
                        rev=str(item["rev"]),
                        ecn_id=str(item["ecn_id"]),
                    )
                    for item in record.cited_clauses
                ]
        return []

    def export_atomic_json(
        self,
        output_path: str | Path,
        session_id: str | None = None,
        extra_sections: Mapping[str, Any] | None = None,
    ) -> AuditExportReceipt:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        records = self.list_records(session_id=session_id)
        exported_at = _utc_now_iso()
        payload: dict[str, Any] = {
            "exported_at": exported_at,
            "session_filter": session_id,
            "record_count": len(records),
            "records": [item.to_dict() for item in records],
        }
        if extra_sections:
            for section_key, section_value in extra_sections.items():
                payload[str(section_key)] = section_value
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        return AuditExportReceipt(
            output_path=str(target),
            record_count=len(records),
            sha256=digest,
            exported_at=exported_at,
        )

    def _row_to_record(self, row: sqlite3.Row) -> FabQaAuditRecord:
        return FabQaAuditRecord(
            audit_id=str(row["audit_id"]),
            session_id=str(row["session_id"]),
            engineer_id=str(row["engineer_id"]),
            fab_line=str(row["fab_line"]),
            clearance_level=str(row["clearance_level"]),
            clearance_version=int(row["clearance_version"]),
            ecn_epoch_digest=str(row["ecn_epoch_digest"]),
            cache_key_digest=str(row["cache_key_digest"]),
            cache_status=str(row["cache_status"]),
            original_utterance=str(row["original_utterance"]),
            rewritten_query=str(row["rewritten_query"]),
            answer_status=str(row["answer_status"]),
            calibrated_confidence=float(row["calibrated_confidence"]),
            energy_score=float(row["energy_score"]),
            cited_clauses=tuple(json.loads(str(row["cited_clauses_json"]))),
            invalidated_clause_ids=tuple(json.loads(str(row["invalidated_clause_ids_json"]))),
            abstain_reason=str(row["abstain_reason"]),
            review_note=str(row["review_note"]),
            revision=int(row["revision"]),
            created_at=str(row["created_at"]),
        )
