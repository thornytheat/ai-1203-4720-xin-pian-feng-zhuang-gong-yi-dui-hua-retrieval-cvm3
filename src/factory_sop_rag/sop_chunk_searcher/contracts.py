from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from factory_sop_rag.ecn_document_ledger.contracts import ClauseRecord


@dataclass(frozen=True)
class ChannelScoreBreakdown:
    bm25_raw: float
    tfidf_cosine_raw: float
    entity_exact_raw: float
    bm25_rank: int
    tfidf_rank: int
    entity_rank: int
    calibrated_fusion: float
    ips_propensity: float
    ips_weight: float
    final_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "bm25_raw": round(self.bm25_raw, 6),
            "tfidf_cosine_raw": round(self.tfidf_cosine_raw, 6),
            "entity_exact_raw": round(self.entity_exact_raw, 6),
            "bm25_rank": self.bm25_rank,
            "tfidf_rank": self.tfidf_rank,
            "entity_rank": self.entity_rank,
            "calibrated_fusion": round(self.calibrated_fusion, 6),
            "ips_propensity": round(self.ips_propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "final_score": round(self.final_score, 6),
        }


@dataclass(frozen=True)
class SearchHit:
    clause: ClauseRecord
    rank: int
    raw_logit: float
    scores: ChannelScoreBreakdown

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "raw_logit": round(self.raw_logit, 6),
            "clause": self.clause.to_dict(),
            "scores": self.scores.to_dict(),
        }


@dataclass(frozen=True)
class SearchResult:
    status: str
    query_fingerprint: str
    authorized_pool_size: int
    blocked_by_clearance_count: int
    filtered_superseded_count: int
    hits: tuple[SearchHit, ...] = field(default_factory=tuple)
    blocked_clause_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "query_fingerprint": self.query_fingerprint,
            "authorized_pool_size": self.authorized_pool_size,
            "blocked_by_clearance_count": self.blocked_by_clearance_count,
            "filtered_superseded_count": self.filtered_superseded_count,
            "hits": [item.to_dict() for item in self.hits],
            "blocked_clause_ids": list(self.blocked_clause_ids),
        }


@dataclass(frozen=True)
class QueryJudgment:
    query_id: str
    ranked_ids: tuple[str, ...]
    ranked_scores: tuple[float, ...]
    relevant_ids: frozenset[str]
    score_threshold: float = 0.5


@dataclass(frozen=True)
class RetrievalEvalReport:
    status: str
    total_queries: int
    non_empty_positive_queries: int
    empty_positive_queries: int
    ndcg_at_k: float | None
    map_score: float | None
    pr_auc: float | None
    macro_f1: float | None
    micro_f1: float | None
    true_positives: int
    false_positives: int
    false_negatives: int
    true_negatives: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "total_queries": self.total_queries,
            "non_empty_positive_queries": self.non_empty_positive_queries,
            "empty_positive_queries": self.empty_positive_queries,
            "ndcg_at_k": None if self.ndcg_at_k is None else round(self.ndcg_at_k, 6),
            "map_score": None if self.map_score is None else round(self.map_score, 6),
            "pr_auc": None if self.pr_auc is None else round(self.pr_auc, 6),
            "macro_f1": None if self.macro_f1 is None else round(self.macro_f1, 6),
            "micro_f1": None if self.micro_f1 is None else round(self.micro_f1, 6),
            "true_positives": self.true_positives,
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "true_negatives": self.true_negatives,
        }
