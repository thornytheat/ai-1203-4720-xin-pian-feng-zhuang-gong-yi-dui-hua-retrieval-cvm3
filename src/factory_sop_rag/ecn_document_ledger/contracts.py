from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_DOC_STATUSES = {"DRAFT", "ACTIVE", "SUPERSEDED", "REVOKED"}
VALID_ECN_STATUSES = {"DRAFT", "ACTIVE", "SUPERSEDED", "REVOKED"}


class DependencyCycleError(ValueError):
    def __init__(self, cycle_path: list[str], detail: str = "") -> None:
        self.cycle_path = list(cycle_path)
        cycle_text = " -> ".join(self.cycle_path)
        message = f"ECN/SOP reference cycle detected: {cycle_text}"
        if detail:
            message = f"{message} ({detail})"
        super().__init__(message)


@dataclass(frozen=True)
class ClauseRecord:
    clause_id: str
    doc_id: str
    rev: str
    ecn_id: str
    status: str
    station: str
    fab_lines: tuple[str, ...]
    clearance_level: str
    step_phase: str
    title: str
    content: str
    historical_rank: int = 1
    exposure_count: int = 1

    @property
    def doc_ref(self) -> str:
        return f"{self.doc_id}#{self.rev}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "doc_id": self.doc_id,
            "rev": self.rev,
            "doc_ref": self.doc_ref,
            "ecn_id": self.ecn_id,
            "status": self.status,
            "station": self.station,
            "fab_lines": list(self.fab_lines),
            "clearance_level": self.clearance_level,
            "step_phase": self.step_phase,
            "title": self.title,
            "content": self.content,
            "historical_rank": self.historical_rank,
            "exposure_count": self.exposure_count,
        }


@dataclass(frozen=True)
class SopDocumentVersion:
    doc_id: str
    rev: str
    title: str
    ecn_id: str
    status: str
    station: str
    fab_lines: tuple[str, ...]
    clearance_level: str
    clauses: tuple[ClauseRecord, ...] = field(default_factory=tuple)
    references_doc_refs: tuple[str, ...] = field(default_factory=tuple)

    @property
    def doc_ref(self) -> str:
        return f"{self.doc_id}#{self.rev}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "rev": self.rev,
            "doc_ref": self.doc_ref,
            "title": self.title,
            "ecn_id": self.ecn_id,
            "status": self.status,
            "station": self.station,
            "fab_lines": list(self.fab_lines),
            "clearance_level": self.clearance_level,
            "references_doc_refs": list(self.references_doc_refs),
            "clauses": [item.to_dict() for item in self.clauses],
        }


@dataclass(frozen=True)
class EcnRecord:
    ecn_id: str
    title: str
    status: str
    effective_at: str
    affected_stations: tuple[str, ...]
    supersedes_doc_refs: tuple[str, ...] = field(default_factory=tuple)
    depends_on_ecn_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ecn_id": self.ecn_id,
            "title": self.title,
            "status": self.status,
            "effective_at": self.effective_at,
            "affected_stations": list(self.affected_stations),
            "supersedes_doc_refs": list(self.supersedes_doc_refs),
            "depends_on_ecn_ids": list(self.depends_on_ecn_ids),
        }


@dataclass(frozen=True)
class EcnActivationResult:
    ecn_id: str
    superseded_doc_refs: tuple[str, ...]
    activated_doc_refs: tuple[str, ...]
    ecn_epoch_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ecn_id": self.ecn_id,
            "superseded_doc_refs": list(self.superseded_doc_refs),
            "activated_doc_refs": list(self.activated_doc_refs),
            "ecn_epoch_digest": self.ecn_epoch_digest,
        }


@dataclass(frozen=True)
class LedgerSnapshot:
    ecn_epoch_digest: str
    active_ecn_ids: tuple[str, ...]
    active_doc_refs: tuple[str, ...]
    superseded_doc_refs: tuple[str, ...]
    total_clauses: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ecn_epoch_digest": self.ecn_epoch_digest,
            "active_ecn_ids": list(self.active_ecn_ids),
            "active_doc_refs": list(self.active_doc_refs),
            "superseded_doc_refs": list(self.superseded_doc_refs),
            "total_clauses": self.total_clauses,
        }
