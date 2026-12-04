from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any, Sequence

from factory_sop_rag.ecn_document_ledger.contracts import ClauseRecord
from factory_sop_rag.ecn_invalidation_gate.contracts import (
    CacheLookupResult,
    InvalidatedCitationItem,
    InvalidationCheckResult,
    PipelineCacheKey,
    PipelineCycleError,
    SessionCitationRef,
)
from factory_sop_rag.sop_chunk_searcher.contracts import SearchResult

DEFAULT_PIPELINE_DAG: dict[str, tuple[str, ...]] = {
    "query_rewrite": (),
    "acl_filter": ("query_rewrite",),
    "multi_recall": ("acl_filter",),
    "ips_rerank": ("multi_recall",),
    "answer_compose": ("ips_rerank",),
}


def compute_config_hash(config_payload: dict[str, Any]) -> str:
    serialized = json.dumps(config_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


def validate_pipeline_dag(stage_dependencies: dict[str, Sequence[str]]) -> list[str]:
    """Validate multi-stage cache dependency graph and return topological execution order."""
    color: dict[str, int] = {}
    stack: list[str] = []
    topo_order: list[str] = []

    all_nodes: set[str] = set(stage_dependencies.keys())
    for deps in stage_dependencies.values():
        all_nodes.update(deps)

    def dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for dep in stage_dependencies.get(node, ()):
            if dep == node:
                raise PipelineCycleError([node, node])
            state = color.get(dep, 0)
            if state == 1:
                idx = stack.index(dep)
                raise PipelineCycleError(stack[idx:] + [dep])
            if state == 0:
                dfs(dep)
        stack.pop()
        color[node] = 2
        topo_order.append(node)

    for node in sorted(all_nodes):
        if color.get(node, 0) == 0:
            dfs(node)
    return topo_order


class EcnInvalidationGateService:
    """Detect superseded session citations and enforce version-bound multi-stage cache invalidation."""

    def __init__(
        self,
        code_version: str = "0.1.0",
        max_entries: int = 256,
        ttl_seconds: int = 3600,
        stage_dependencies: dict[str, Sequence[str]] | None = None,
    ) -> None:
        self.code_version = code_version.strip()
        self.max_entries = max(8, int(max_entries))
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.stage_dependencies: dict[str, tuple[str, ...]] = {
            stage: tuple(deps)
            for stage, deps in (stage_dependencies or DEFAULT_PIPELINE_DAG).items()
        }
        self.stage_order: tuple[str, ...] = tuple(validate_pipeline_dag(self.stage_dependencies))
        self._cache_slots: OrderedDict[str, tuple[PipelineCacheKey, SearchResult, float]] = OrderedDict()

    def update_pipeline_dag(self, stage_dependencies: dict[str, Sequence[str]]) -> tuple[str, ...]:
        order = validate_pipeline_dag(stage_dependencies)
        self.stage_dependencies = {
            stage: tuple(deps) for stage, deps in stage_dependencies.items()
        }
        self.stage_order = tuple(order)
        self._cache_slots.clear()
        return self.stage_order

    def build_cache_key(
        self,
        config_payload: dict[str, Any],
        clearance_epoch: str,
        ecn_epoch_digest: str,
        query_fingerprint: str,
        upstream_stage_digests: dict[str, str] | None = None,
    ) -> PipelineCacheKey:
        config_hash = compute_config_hash(config_payload)
        dag_payload = {
            "order": list(self.stage_order),
            "deps": {stage: list(deps) for stage, deps in sorted(self.stage_dependencies.items())},
            "upstream": dict(sorted((upstream_stage_digests or {}).items())),
        }
        upstream_digest = compute_config_hash(dag_payload)
        composite_seed = "|".join(
            [
                self.code_version,
                config_hash,
                clearance_epoch,
                ecn_epoch_digest,
                upstream_digest,
                query_fingerprint,
            ]
        )
        composite_digest = hashlib.sha256(composite_seed.encode("utf-8")).hexdigest()[:24]
        return PipelineCacheKey(
            code_version=self.code_version,
            config_hash=config_hash,
            clearance_epoch=clearance_epoch,
            ecn_epoch_digest=ecn_epoch_digest,
            upstream_digest=upstream_digest,
            query_fingerprint=query_fingerprint,
            composite_digest=composite_digest,
        )

    def _slot_id(self, engineer_id: str, fab_line: str, query_fingerprint: str) -> str:
        return f"{engineer_id.strip().upper()}::{fab_line.strip().upper()}::{query_fingerprint}"

    def _diff_cache_keys(
        self,
        stored: PipelineCacheKey,
        current: PipelineCacheKey,
    ) -> list[str]:
        reasons: list[str] = []
        if stored.code_version != current.code_version:
            reasons.append(f"code_version:{stored.code_version}->{current.code_version}")
        if stored.config_hash != current.config_hash:
            reasons.append(f"config_hash:{stored.config_hash}->{current.config_hash}")
        if stored.clearance_epoch != current.clearance_epoch:
            reasons.append(f"clearance_epoch:{stored.clearance_epoch}->{current.clearance_epoch}")
        if stored.ecn_epoch_digest != current.ecn_epoch_digest:
            reasons.append(f"ecn_epoch:{stored.ecn_epoch_digest}->{current.ecn_epoch_digest}")
        if stored.upstream_digest != current.upstream_digest:
            reasons.append(f"upstream_digest:{stored.upstream_digest}->{current.upstream_digest}")
        return reasons

    def lookup_cache(
        self,
        engineer_id: str,
        fab_line: str,
        cache_key: PipelineCacheKey,
        now_ts: float | None = None,
    ) -> CacheLookupResult:
        current_ts = time.time() if now_ts is None else now_ts
        slot = self._slot_id(engineer_id, fab_line, cache_key.query_fingerprint)
        entry = self._cache_slots.get(slot)
        if entry is None:
            return CacheLookupResult(cache_status="MISS", cache_key=cache_key)

        stored_key, stored_result, stored_ts = entry
        if (current_ts - stored_ts) > self.ttl_seconds:
            self._cache_slots.pop(slot, None)
            return CacheLookupResult(
                cache_status="INVALIDATED_TTL",
                cache_key=cache_key,
                invalidation_reasons=("ttl_expired",),
            )

        if stored_key.composite_digest != cache_key.composite_digest:
            reasons = self._diff_cache_keys(stored_key, cache_key)
            self._cache_slots.pop(slot, None)
            return CacheLookupResult(
                cache_status="INVALIDATED_STALE",
                cache_key=cache_key,
                invalidation_reasons=tuple(reasons or ["composite_digest_changed"]),
            )

        self._cache_slots.move_to_end(slot)
        return CacheLookupResult(
            cache_status="HIT",
            cache_key=cache_key,
            cached_result=stored_result,
        )

    def store_cache(
        self,
        engineer_id: str,
        fab_line: str,
        cache_key: PipelineCacheKey,
        result: SearchResult,
        now_ts: float | None = None,
    ) -> None:
        current_ts = time.time() if now_ts is None else now_ts
        slot = self._slot_id(engineer_id, fab_line, cache_key.query_fingerprint)
        self._cache_slots[slot] = (cache_key, result, current_ts)
        self._cache_slots.move_to_end(slot)
        while len(self._cache_slots) > self.max_entries:
            self._cache_slots.popitem(last=False)

    def inspect_session_citations(
        self,
        prior_citations: Sequence[SessionCitationRef],
        all_clauses: Sequence[ClauseRecord],
        ecn_epoch_digest: str,
    ) -> InvalidationCheckResult:
        if not prior_citations:
            return InvalidationCheckResult(
                status="NO_PRIOR_CITATIONS",
                requires_re_retrieval=False,
                ecn_epoch_digest=ecn_epoch_digest,
                checked_count=0,
            )

        clause_by_id = {item.clause_id: item for item in all_clauses}
        active_by_doc: dict[str, list[ClauseRecord]] = {}
        for clause in all_clauses:
            if clause.status == "ACTIVE":
                active_by_doc.setdefault(clause.doc_id, []).append(clause)

        invalidated: list[InvalidatedCitationItem] = []
        for ref in prior_citations:
            live_clause = clause_by_id.get(ref.clause_id)
            replacements = tuple(
                sorted(item.clause_id for item in active_by_doc.get(ref.doc_id, []))
            )
            if live_clause is None:
                invalidated.append(
                    InvalidatedCitationItem(
                        clause_id=ref.clause_id,
                        doc_ref=ref.doc_ref,
                        previous_ecn_id=ref.ecn_id,
                        current_status="MISSING",
                        replacement_clause_ids=replacements,
                        reason="历史引用条款已从台账移除，须基于现行版本重检",
                    )
                )
            elif live_clause.status != "ACTIVE":
                invalidated.append(
                    InvalidatedCitationItem(
                        clause_id=ref.clause_id,
                        doc_ref=ref.doc_ref,
                        previous_ecn_id=ref.ecn_id,
                        current_status=live_clause.status,
                        replacement_clause_ids=replacements,
                        reason=(
                            f"条款 {ref.clause_id} 当前状态为 {live_clause.status}，"
                            f"已失效并须切换至现行替代条款 {list(replacements)}"
                        ),
                    )
                )
            elif live_clause.ecn_id != ref.ecn_id:
                invalidated.append(
                    InvalidatedCitationItem(
                        clause_id=ref.clause_id,
                        doc_ref=ref.doc_ref,
                        previous_ecn_id=ref.ecn_id,
                        current_status="ECN_UPDATED",
                        replacement_clause_ids=replacements,
                        reason=(
                            f"条款 {ref.clause_id} 绑定 ECN 已由 {ref.ecn_id} "
                            f"变更为 {live_clause.ecn_id}"
                        ),
                    )
                )

        if invalidated:
            return InvalidationCheckResult(
                status="STALE_CITATION_DETECTED",
                requires_re_retrieval=True,
                ecn_epoch_digest=ecn_epoch_digest,
                checked_count=len(prior_citations),
                invalidated_items=tuple(invalidated),
            )

        return InvalidationCheckResult(
            status="CITATIONS_VALID",
            requires_re_retrieval=False,
            ecn_epoch_digest=ecn_epoch_digest,
            checked_count=len(prior_citations),
        )
