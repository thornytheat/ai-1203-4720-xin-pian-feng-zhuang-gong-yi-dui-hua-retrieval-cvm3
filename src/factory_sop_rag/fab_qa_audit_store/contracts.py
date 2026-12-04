from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class StaleAuditRevisionError(RuntimeError):
    def __init__(self, audit_id: str, expected_revision: int, current_revision: int) -> None:
        self.audit_id = audit_id
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        super().__init__(
            f"Stale audit review update rejected for {audit_id}: "
            f"expected_revision={expected_revision}, current_revision={current_revision}"
        )


@dataclass(frozen=True)
class FabQaAuditRecord:
    audit_id: str
    session_id: str
    engineer_id: str
    fab_line: str
    clearance_level: str
    clearance_version: int
    ecn_epoch_digest: str
    cache_key_digest: str
    cache_status: str
    original_utterance: str
    rewritten_query: str
    answer_status: str
    calibrated_confidence: float
    energy_score: float
    cited_clauses: tuple[dict[str, str], ...] = field(default_factory=tuple)
    invalidated_clause_ids: tuple[str, ...] = field(default_factory=tuple)
    abstain_reason: str = ""
    review_note: str = ""
    revision: int = 1
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "session_id": self.session_id,
            "engineer_id": self.engineer_id,
            "fab_line": self.fab_line,
            "clearance_level": self.clearance_level,
            "clearance_version": self.clearance_version,
            "ecn_epoch_digest": self.ecn_epoch_digest,
            "cache_key_digest": self.cache_key_digest,
            "cache_status": self.cache_status,
            "original_utterance": self.original_utterance,
            "rewritten_query": self.rewritten_query,
            "answer_status": self.answer_status,
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "energy_score": round(self.energy_score, 6),
            "cited_clauses": list(self.cited_clauses),
            "invalidated_clause_ids": list(self.invalidated_clause_ids),
            "abstain_reason": self.abstain_reason,
            "review_note": self.review_note,
            "revision": self.revision,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class AuditExportReceipt:
    output_path: str
    record_count: int
    sha256: str
    exported_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "record_count": self.record_count,
            "sha256": self.sha256,
            "exported_at": self.exported_at,
        }
