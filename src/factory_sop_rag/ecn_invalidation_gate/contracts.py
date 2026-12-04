from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from factory_sop_rag.sop_chunk_searcher.contracts import SearchResult


class PipelineCycleError(ValueError):
    def __init__(self, cycle_path: list[str]) -> None:
        self.cycle_path = list(cycle_path)
        super().__init__(
            "Multi-stage retrieval cache graph contains a cycle: "
            + " -> ".join(self.cycle_path)
        )


@dataclass(frozen=True)
class SessionCitationRef:
    clause_id: str
    doc_id: str
    rev: str
    ecn_id: str

    @property
    def doc_ref(self) -> str:
        return f"{self.doc_id}#{self.rev}"

    def to_dict(self) -> dict[str, str]:
        return {
            "clause_id": self.clause_id,
            "doc_id": self.doc_id,
            "rev": self.rev,
            "doc_ref": self.doc_ref,
            "ecn_id": self.ecn_id,
        }


@dataclass(frozen=True)
class InvalidatedCitationItem:
    clause_id: str
    doc_ref: str
    previous_ecn_id: str
    current_status: str
    replacement_clause_ids: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "doc_ref": self.doc_ref,
            "previous_ecn_id": self.previous_ecn_id,
            "current_status": self.current_status,
            "replacement_clause_ids": list(self.replacement_clause_ids),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class InvalidationCheckResult:
    status: str
    requires_re_retrieval: bool
    ecn_epoch_digest: str
    checked_count: int
    invalidated_items: tuple[InvalidatedCitationItem, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "requires_re_retrieval": self.requires_re_retrieval,
            "ecn_epoch_digest": self.ecn_epoch_digest,
            "checked_count": self.checked_count,
            "invalidated_items": [item.to_dict() for item in self.invalidated_items],
        }


@dataclass(frozen=True)
class PipelineCacheKey:
    code_version: str
    config_hash: str
    clearance_epoch: str
    ecn_epoch_digest: str
    upstream_digest: str
    query_fingerprint: str
    composite_digest: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "clearance_epoch": self.clearance_epoch,
            "ecn_epoch_digest": self.ecn_epoch_digest,
            "upstream_digest": self.upstream_digest,
            "query_fingerprint": self.query_fingerprint,
            "composite_digest": self.composite_digest,
        }


@dataclass(frozen=True)
class CacheLookupResult:
    cache_status: str
    cache_key: PipelineCacheKey
    cached_result: SearchResult | None = None
    invalidation_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_status": self.cache_status,
            "cache_key": self.cache_key.to_dict(),
            "hit": self.cached_result is not None,
            "invalidation_reasons": list(self.invalidation_reasons),
        }
