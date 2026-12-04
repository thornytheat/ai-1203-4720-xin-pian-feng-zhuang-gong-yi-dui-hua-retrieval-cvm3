from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Sequence

from factory_sop_rag.ecn_document_ledger.contracts import (
    VALID_DOC_STATUSES,
    VALID_ECN_STATUSES,
    ClauseRecord,
    DependencyCycleError,
    EcnActivationResult,
    EcnRecord,
    LedgerSnapshot,
    SopDocumentVersion,
)


def _normalize_str_tuple(items: Sequence[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for item in items:
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return tuple(seen)


def detect_dependency_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """Three-color DFS cycle detector returning exact cycle path including self-loops."""
    color: dict[str, int] = {}
    path_stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = 1
        path_stack.append(node)
        for neighbor in graph.get(node, []):
            if neighbor == node:
                return [node, node]
            state = color.get(neighbor, 0)
            if state == 1:
                start_idx = path_stack.index(neighbor)
                return path_stack[start_idx:] + [neighbor]
            if state == 0:
                found = visit(neighbor)
                if found is not None:
                    return found
        path_stack.pop()
        color[node] = 2
        return None

    for node in sorted(graph.keys()):
        if color.get(node, 0) == 0:
            cycle = visit(node)
            if cycle is not None:
                return cycle
    return None


class EcnDocumentLedgerService:
    """ECN & SOP version ledger with SQLite WAL persistence and cycle rejection."""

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
                CREATE TABLE IF NOT EXISTS ecn_records (
                    ecn_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    effective_at TEXT NOT NULL,
                    affected_stations_json TEXT NOT NULL,
                    supersedes_doc_refs_json TEXT NOT NULL,
                    depends_on_ecn_ids_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sop_documents (
                    doc_ref TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL,
                    rev TEXT NOT NULL,
                    title TEXT NOT NULL,
                    ecn_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    station TEXT NOT NULL,
                    fab_lines_json TEXT NOT NULL,
                    clearance_level TEXT NOT NULL,
                    references_doc_refs_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sop_clauses (
                    clause_id TEXT PRIMARY KEY,
                    doc_ref TEXT NOT NULL,
                    doc_id TEXT NOT NULL,
                    rev TEXT NOT NULL,
                    ecn_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    station TEXT NOT NULL,
                    fab_lines_json TEXT NOT NULL,
                    clearance_level TEXT NOT NULL,
                    step_phase TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    historical_rank INTEGER NOT NULL DEFAULT 1,
                    exposure_count INTEGER NOT NULL DEFAULT 1
                );
                """
            )

    def _load_ecn_graph(self) -> dict[str, list[str]]:
        graph: dict[str, list[str]] = {}
        for record in self.list_ecns():
            graph[record.ecn_id] = list(record.depends_on_ecn_ids)
        return graph

    def _load_doc_graph(self) -> dict[str, list[str]]:
        graph: dict[str, list[str]] = {}
        for doc in self.list_documents():
            graph[doc.doc_ref] = list(doc.references_doc_refs)
        return graph

    def validate_ecn_batch_acyclic(
        self, incoming_ecns: Sequence[EcnRecord | dict[str, Any]]
    ) -> None:
        graph = self._load_ecn_graph()
        for raw in incoming_ecns:
            record = self._normalize_ecn(raw)
            graph[record.ecn_id] = list(record.depends_on_ecn_ids)
        cycle = detect_dependency_cycle(graph)
        if cycle is not None:
            raise DependencyCycleError(cycle, detail="ECN depends_on graph contains a cycle")

    def _normalize_ecn(self, raw: EcnRecord | dict[str, Any]) -> EcnRecord:
        if isinstance(raw, EcnRecord):
            status = raw.status.strip().upper()
            if status not in VALID_ECN_STATUSES:
                raise ValueError(f"Unsupported ECN status: {raw.status}")
            return EcnRecord(
                ecn_id=raw.ecn_id.strip().upper(),
                title=raw.title.strip(),
                status=status,
                effective_at=raw.effective_at.strip(),
                affected_stations=_normalize_str_tuple(
                    [item.upper() for item in raw.affected_stations]
                ),
                supersedes_doc_refs=_normalize_str_tuple(raw.supersedes_doc_refs),
                depends_on_ecn_ids=_normalize_str_tuple(
                    [item.upper() for item in raw.depends_on_ecn_ids]
                ),
            )
        status = str(raw.get("status", "ACTIVE")).strip().upper()
        if status not in VALID_ECN_STATUSES:
            raise ValueError(f"Unsupported ECN status: {status}")
        return EcnRecord(
            ecn_id=str(raw["ecn_id"]).strip().upper(),
            title=str(raw["title"]).strip(),
            status=status,
            effective_at=str(raw["effective_at"]).strip(),
            affected_stations=_normalize_str_tuple(
                [str(item).upper() for item in raw.get("affected_stations", ())]
            ),
            supersedes_doc_refs=_normalize_str_tuple(raw.get("supersedes_doc_refs", ())),
            depends_on_ecn_ids=_normalize_str_tuple(
                [str(item).upper() for item in raw.get("depends_on_ecn_ids", ())]
            ),
        )

    def _normalize_document(
        self, raw: SopDocumentVersion | dict[str, Any]
    ) -> SopDocumentVersion:
        if isinstance(raw, SopDocumentVersion):
            status = raw.status.strip().upper()
            if status not in VALID_DOC_STATUSES:
                raise ValueError(f"Unsupported SOP document status: {raw.status}")
            return raw
        status = str(raw.get("status", "ACTIVE")).strip().upper()
        if status not in VALID_DOC_STATUSES:
            raise ValueError(f"Unsupported SOP document status: {status}")
        doc_id = str(raw["doc_id"]).strip().upper()
        rev = str(raw["rev"]).strip().upper()
        ecn_id = str(raw["ecn_id"]).strip().upper()
        station = str(raw["station"]).strip().upper()
        fab_lines = _normalize_str_tuple([str(item).upper() for item in raw.get("fab_lines", ())])
        clearance_level = str(raw["clearance_level"]).strip().upper()
        references_doc_refs = _normalize_str_tuple(raw.get("references_doc_refs", ()))
        clauses: list[ClauseRecord] = []
        for clause_raw in raw.get("clauses", ()):
            clauses.append(
                ClauseRecord(
                    clause_id=str(clause_raw["clause_id"]).strip(),
                    doc_id=doc_id,
                    rev=rev,
                    ecn_id=ecn_id,
                    status=status,
                    station=station,
                    fab_lines=fab_lines,
                    clearance_level=clearance_level,
                    step_phase=str(clause_raw.get("step_phase", "parameter_limit")).strip(),
                    title=str(clause_raw["title"]).strip(),
                    content=str(clause_raw["content"]).strip(),
                    historical_rank=max(1, int(clause_raw.get("historical_rank", 1))),
                    exposure_count=max(1, int(clause_raw.get("exposure_count", 1))),
                )
            )
        return SopDocumentVersion(
            doc_id=doc_id,
            rev=rev,
            title=str(raw["title"]).strip(),
            ecn_id=ecn_id,
            status=status,
            station=station,
            fab_lines=fab_lines,
            clearance_level=clearance_level,
            clauses=tuple(clauses),
            references_doc_refs=references_doc_refs,
        )

    def register_ecns(self, raw_ecns: Sequence[EcnRecord | dict[str, Any]]) -> list[EcnRecord]:
        normalized = [self._normalize_ecn(item) for item in raw_ecns]
        self.validate_ecn_batch_acyclic(normalized)
        with self._connect() as conn:
            for record in normalized:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ecn_records (
                        ecn_id, title, status, effective_at,
                        affected_stations_json, supersedes_doc_refs_json,
                        depends_on_ecn_ids_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.ecn_id,
                        record.title,
                        record.status,
                        record.effective_at,
                        json.dumps(list(record.affected_stations), ensure_ascii=False),
                        json.dumps(list(record.supersedes_doc_refs), ensure_ascii=False),
                        json.dumps(list(record.depends_on_ecn_ids), ensure_ascii=False),
                    ),
                )
        return normalized

    def register_documents(
        self, raw_documents: Sequence[SopDocumentVersion | dict[str, Any]]
    ) -> list[SopDocumentVersion]:
        normalized = [self._normalize_document(item) for item in raw_documents]
        graph = self._load_doc_graph()
        for doc in normalized:
            graph[doc.doc_ref] = list(doc.references_doc_refs)
        cycle = detect_dependency_cycle(graph)
        if cycle is not None:
            raise DependencyCycleError(cycle, detail="SOP document cross-reference cycle")

        with self._connect() as conn:
            for doc in normalized:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sop_documents (
                        doc_ref, doc_id, rev, title, ecn_id, status,
                        station, fab_lines_json, clearance_level,
                        references_doc_refs_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc.doc_ref,
                        doc.doc_id,
                        doc.rev,
                        doc.title,
                        doc.ecn_id,
                        doc.status,
                        doc.station,
                        json.dumps(list(doc.fab_lines), ensure_ascii=False),
                        doc.clearance_level,
                        json.dumps(list(doc.references_doc_refs), ensure_ascii=False),
                    ),
                )
                conn.execute("DELETE FROM sop_clauses WHERE doc_ref = ?", (doc.doc_ref,))
                for clause in doc.clauses:
                    conn.execute(
                        """
                        INSERT INTO sop_clauses (
                            clause_id, doc_ref, doc_id, rev, ecn_id, status,
                            station, fab_lines_json, clearance_level, step_phase,
                            title, content, historical_rank, exposure_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clause.clause_id,
                            doc.doc_ref,
                            clause.doc_id,
                            clause.rev,
                            clause.ecn_id,
                            doc.status,
                            clause.station,
                            json.dumps(list(clause.fab_lines), ensure_ascii=False),
                            clause.clearance_level,
                            clause.step_phase,
                            clause.title,
                            clause.content,
                            clause.historical_rank,
                            clause.exposure_count,
                        ),
                    )
        return normalized

    def activate_ecn(
        self,
        ecn_payload: EcnRecord | dict[str, Any],
        replacement_documents: Sequence[SopDocumentVersion | dict[str, Any]] = (),
    ) -> EcnActivationResult:
        ecn_record = self._normalize_ecn(ecn_payload)
        if ecn_record.status != "ACTIVE":
            ecn_record = EcnRecord(
                ecn_id=ecn_record.ecn_id,
                title=ecn_record.title,
                status="ACTIVE",
                effective_at=ecn_record.effective_at,
                affected_stations=ecn_record.affected_stations,
                supersedes_doc_refs=ecn_record.supersedes_doc_refs,
                depends_on_ecn_ids=ecn_record.depends_on_ecn_ids,
            )
        self.register_ecns([ecn_record])
        activated_docs = self.register_documents(replacement_documents)

        superseded_applied: list[str] = []
        with self._connect() as conn:
            for old_doc_ref in ecn_record.supersedes_doc_refs:
                cursor = conn.execute(
                    "UPDATE sop_documents SET status = 'SUPERSEDED' WHERE doc_ref = ?",
                    (old_doc_ref,),
                )
                conn.execute(
                    "UPDATE sop_clauses SET status = 'SUPERSEDED' WHERE doc_ref = ?",
                    (old_doc_ref,),
                )
                if cursor.rowcount > 0:
                    superseded_applied.append(old_doc_ref)

        return EcnActivationResult(
            ecn_id=ecn_record.ecn_id,
            superseded_doc_refs=tuple(superseded_applied),
            activated_doc_refs=tuple(doc.doc_ref for doc in activated_docs),
            ecn_epoch_digest=self.compute_ecn_epoch_digest(),
        )

    def list_ecns(self) -> list[EcnRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM ecn_records ORDER BY ecn_id ASC").fetchall()
        return [
            EcnRecord(
                ecn_id=str(row["ecn_id"]),
                title=str(row["title"]),
                status=str(row["status"]),
                effective_at=str(row["effective_at"]),
                affected_stations=tuple(json.loads(str(row["affected_stations_json"]))),
                supersedes_doc_refs=tuple(json.loads(str(row["supersedes_doc_refs_json"]))),
                depends_on_ecn_ids=tuple(json.loads(str(row["depends_on_ecn_ids_json"]))),
            )
            for row in rows
        ]

    def list_documents(self, status: str | None = None) -> list[SopDocumentVersion]:
        with self._connect() as conn:
            if status:
                doc_rows = conn.execute(
                    "SELECT * FROM sop_documents WHERE status = ? ORDER BY doc_ref ASC",
                    (status.upper(),),
                ).fetchall()
            else:
                doc_rows = conn.execute(
                    "SELECT * FROM sop_documents ORDER BY doc_ref ASC"
                ).fetchall()
            result: list[SopDocumentVersion] = []
            for doc_row in doc_rows:
                clause_rows = conn.execute(
                    "SELECT * FROM sop_clauses WHERE doc_ref = ? ORDER BY clause_id ASC",
                    (doc_row["doc_ref"],),
                ).fetchall()
                clauses = tuple(self._row_to_clause(item) for item in clause_rows)
                result.append(
                    SopDocumentVersion(
                        doc_id=str(doc_row["doc_id"]),
                        rev=str(doc_row["rev"]),
                        title=str(doc_row["title"]),
                        ecn_id=str(doc_row["ecn_id"]),
                        status=str(doc_row["status"]),
                        station=str(doc_row["station"]),
                        fab_lines=tuple(json.loads(str(doc_row["fab_lines_json"]))),
                        clearance_level=str(doc_row["clearance_level"]),
                        clauses=clauses,
                        references_doc_refs=tuple(
                            json.loads(str(doc_row["references_doc_refs_json"]))
                        ),
                    )
                )
        return result

    def list_clauses(self, only_active: bool = True) -> list[ClauseRecord]:
        with self._connect() as conn:
            if only_active:
                rows = conn.execute(
                    "SELECT * FROM sop_clauses WHERE status = 'ACTIVE' ORDER BY clause_id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM sop_clauses ORDER BY clause_id ASC"
                ).fetchall()
        return [self._row_to_clause(row) for row in rows]

    def get_clause(self, clause_id: str) -> ClauseRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sop_clauses WHERE clause_id = ?", (clause_id,)
            ).fetchone()
        return self._row_to_clause(row) if row is not None else None

    def find_active_replacement_clauses(self, doc_id: str) -> list[ClauseRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sop_clauses WHERE doc_id = ? AND status = 'ACTIVE' ORDER BY clause_id ASC",
                (doc_id.strip().upper(),),
            ).fetchall()
        return [self._row_to_clause(row) for row in rows]

    def compute_ecn_epoch_digest(self) -> str:
        ecns = self.list_ecns()
        docs = self.list_documents()
        lines = [
            f"ECN:{item.ecn_id}:{item.status}:{','.join(item.supersedes_doc_refs)}"
            for item in ecns
        ] + [
            f"DOC:{doc.doc_ref}:{doc.status}:{doc.ecn_id}:{len(doc.clauses)}"
            for doc in docs
        ]
        raw = "\n".join(lines).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:20]

    def snapshot(self) -> LedgerSnapshot:
        ecns = self.list_ecns()
        docs = self.list_documents()
        clauses = self.list_clauses(only_active=False)
        return LedgerSnapshot(
            ecn_epoch_digest=self.compute_ecn_epoch_digest(),
            active_ecn_ids=tuple(item.ecn_id for item in ecns if item.status == "ACTIVE"),
            active_doc_refs=tuple(doc.doc_ref for doc in docs if doc.status == "ACTIVE"),
            superseded_doc_refs=tuple(
                doc.doc_ref for doc in docs if doc.status in {"SUPERSEDED", "REVOKED"}
            ),
            total_clauses=len(clauses),
        )

    def _row_to_clause(self, row: sqlite3.Row) -> ClauseRecord:
        return ClauseRecord(
            clause_id=str(row["clause_id"]),
            doc_id=str(row["doc_id"]),
            rev=str(row["rev"]),
            ecn_id=str(row["ecn_id"]),
            status=str(row["status"]),
            station=str(row["station"]),
            fab_lines=tuple(json.loads(str(row["fab_lines_json"]))),
            clearance_level=str(row["clearance_level"]),
            step_phase=str(row["step_phase"]),
            title=str(row["title"]),
            content=str(row["content"]),
            historical_rank=int(row["historical_rank"]),
            exposure_count=int(row["exposure_count"]),
        )
