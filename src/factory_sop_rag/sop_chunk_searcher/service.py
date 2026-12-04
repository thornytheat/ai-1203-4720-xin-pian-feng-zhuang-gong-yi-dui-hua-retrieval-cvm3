from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from typing import Sequence

from factory_sop_rag.ecn_document_ledger.contracts import ClauseRecord
from factory_sop_rag.fab_clearance_matrix.contracts import ClearanceDecision, clearance_rank_of
from factory_sop_rag.shift_dialog_rewriter.contracts import RewrittenShiftQuery
from factory_sop_rag.sop_chunk_searcher.contracts import (
    ChannelScoreBreakdown,
    QueryJudgment,
    RetrievalEvalReport,
    SearchHit,
    SearchResult,
)

_ASCII_TERM_RE = re.compile(r"[a-z0-9][a-z0-9_#-]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def extract_search_terms(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).lower()
    terms: list[str] = []
    for match in _ASCII_TERM_RE.finditer(normalized):
        terms.append(match.group(0))
    for match in _CJK_RUN_RE.finditer(normalized):
        segment = match.group(0)
        if len(segment) == 1:
            terms.append(segment)
        else:
            for idx in range(len(segment) - 1):
                terms.append(segment[idx : idx + 2])
            for idx in range(len(segment)):
                terms.append(segment[idx])
    return terms


def _assign_dense_ranks(scores_by_id: dict[str, float]) -> dict[str, int]:
    ordered = sorted(scores_by_id.items(), key=lambda pair: (-pair[1], pair[0]))
    ranks: dict[str, int] = {}
    for rank_idx, (clause_id, _) in enumerate(ordered, start=1):
        ranks[clause_id] = rank_idx
    return ranks


def _compute_pr_auc(scored_labels: Sequence[tuple[float, int]]) -> float | None:
    total_positives = sum(label for _, label in scored_labels)
    if total_positives == 0:
        return None
    ordered = sorted(scored_labels, key=lambda pair: -pair[0])
    tp_running = 0
    fp_running = 0
    prev_recall = 0.0
    area = 0.0
    for _, label in ordered:
        if label == 1:
            tp_running += 1
        else:
            fp_running += 1
        recall = tp_running / total_positives
        precision = tp_running / (tp_running + fp_running)
        if label == 1:
            area += (recall - prev_recall) * precision
            prev_recall = recall
    return area


def evaluate_retrieval_metrics(
    judgments: Sequence[QueryJudgment],
    top_k: int = 5,
) -> RetrievalEvalReport:
    """Zero-division-safe evaluator with explicit empty-positive semantics."""
    if not judgments:
        return RetrievalEvalReport(
            status="EMPTY_EVAL_SET",
            total_queries=0,
            non_empty_positive_queries=0,
            empty_positive_queries=0,
            ndcg_at_k=None,
            map_score=None,
            pr_auc=None,
            macro_f1=None,
            micro_f1=None,
            true_positives=0,
            false_positives=0,
            false_negatives=0,
            true_negatives=0,
        )

    ndcg_values: list[float] = []
    ap_values: list[float] = []
    query_f1_values: list[float] = []
    all_scored_labels: list[tuple[float, int]] = []

    total_tp = 0
    total_fp = 0
    total_fn = 0
    total_tn = 0
    empty_positive_queries = 0

    for judgment in judgments:
        relevant = judgment.relevant_ids
        scored_pairs = list(zip(judgment.ranked_ids, judgment.ranked_scores))
        for item_id, score in scored_pairs:
            is_rel = 1 if item_id in relevant else 0
            is_pred = 1 if score >= judgment.score_threshold else 0
            all_scored_labels.append((score, is_rel))
            if is_rel == 1 and is_pred == 1:
                total_tp += 1
            elif is_rel == 0 and is_pred == 1:
                total_fp += 1
            elif is_rel == 1 and is_pred == 0:
                total_fn += 1
            else:
                total_tn += 1

        if not relevant:
            empty_positive_queries += 1
            continue

        dcg = 0.0
        for rank_idx, (item_id, _) in enumerate(scored_pairs[:top_k], start=1):
            if item_id in relevant:
                dcg += 1.0 / math.log2(rank_idx + 1.0)
        ideal_hits = min(len(relevant), top_k)
        idcg = sum(1.0 / math.log2(rank_idx + 1.0) for rank_idx in range(1, ideal_hits + 1))
        ndcg_values.append(dcg / idcg if idcg > 0.0 else 0.0)

        hit_count = 0
        precision_sum = 0.0
        for rank_idx, (item_id, _) in enumerate(scored_pairs, start=1):
            if item_id in relevant:
                hit_count += 1
                precision_sum += hit_count / rank_idx
        ap_values.append(precision_sum / len(relevant))

        q_tp = sum(
            1
            for item_id, score in scored_pairs
            if item_id in relevant and score >= judgment.score_threshold
        )
        q_fp = sum(
            1
            for item_id, score in scored_pairs
            if item_id not in relevant and score >= judgment.score_threshold
        )
        q_fn = len(relevant) - q_tp
        denom = 2 * q_tp + q_fp + q_fn
        query_f1_values.append((2.0 * q_tp / denom) if denom > 0 else 0.0)

    non_empty = len(judgments) - empty_positive_queries
    if non_empty == 0:
        return RetrievalEvalReport(
            status="EMPTY_POSITIVE_BUCKET",
            total_queries=len(judgments),
            non_empty_positive_queries=0,
            empty_positive_queries=empty_positive_queries,
            ndcg_at_k=None,
            map_score=None,
            pr_auc=None,
            macro_f1=None,
            micro_f1=None,
            true_positives=total_tp,
            false_positives=total_fp,
            false_negatives=total_fn,
            true_negatives=total_tn,
        )

    micro_denom = 2 * total_tp + total_fp + total_fn
    micro_f1 = (2.0 * total_tp / micro_denom) if micro_denom > 0 else 0.0
    status = "PARTIAL_EMPTY_POSITIVES" if empty_positive_queries > 0 else "OK"
    return RetrievalEvalReport(
        status=status,
        total_queries=len(judgments),
        non_empty_positive_queries=non_empty,
        empty_positive_queries=empty_positive_queries,
        ndcg_at_k=sum(ndcg_values) / len(ndcg_values),
        map_score=sum(ap_values) / len(ap_values),
        pr_auc=_compute_pr_auc(all_scored_labels),
        macro_f1=sum(query_f1_values) / len(query_f1_values),
        micro_f1=micro_f1,
        true_positives=total_tp,
        false_positives=total_fp,
        false_negatives=total_fn,
        true_negatives=total_tn,
    )


class SopChunkSearcherService:
    """Pre-filtered multi-channel SOP retriever with scale-invariant RRF/quantile fusion and IPS debiasing."""

    def __init__(
        self,
        rrf_k: int = 45,
        bm25_k1: float = 1.35,
        bm25_b: float = 0.72,
        channel_weights: dict[str, float] | None = None,
        ips_position_gamma: float = 0.65,
        ips_min_propensity: float = 0.12,
        min_authorized_score: float = 0.08,
    ) -> None:
        self.rrf_k = max(1, int(rrf_k))
        self.bm25_k1 = float(bm25_k1)
        self.bm25_b = float(bm25_b)
        self.channel_weights = dict(
            channel_weights
            or {"bm25": 0.40, "tfidf_cosine": 0.35, "entity_exact": 0.25}
        )
        self.ips_position_gamma = float(ips_position_gamma)
        self.ips_min_propensity = max(0.01, float(ips_min_propensity))
        self.min_authorized_score = float(min_authorized_score)

    def filter_authorized_active_clauses(
        self,
        all_clauses: Sequence[ClauseRecord],
        clearance: ClearanceDecision,
    ) -> tuple[list[ClauseRecord], list[str], int]:
        if not clearance.authorized:
            active_ids = [item.clause_id for item in all_clauses if item.status == "ACTIVE"]
            superseded_count = sum(1 for item in all_clauses if item.status != "ACTIVE")
            return [], active_ids, superseded_count

        authorized: list[ClauseRecord] = []
        blocked_ids: list[str] = []
        superseded_count = 0

        for clause in all_clauses:
            if clause.status != "ACTIVE":
                superseded_count += 1
                continue
            clause_rank = clearance_rank_of(clause.clearance_level)
            line_ok = (not clause.fab_lines) or (clearance.fab_line in clause.fab_lines)
            station_ok = clause.station in clearance.allowed_stations
            level_ok = clearance.clearance_rank >= clause_rank
            if line_ok and station_ok and level_ok:
                authorized.append(clause)
            else:
                blocked_ids.append(clause.clause_id)

        return authorized, blocked_ids, superseded_count

    def _score_bm25(
        self,
        query_terms: Sequence[str],
        docs_terms: dict[str, list[str]],
        scale_factor: float = 1.0,
    ) -> dict[str, float]:
        doc_count = len(docs_terms)
        if doc_count == 0 or not query_terms:
            return {clause_id: 0.0 for clause_id in docs_terms}
        avg_len = sum(len(terms) for terms in docs_terms.values()) / max(1, doc_count)
        df_counter: Counter[str] = Counter()
        for terms in docs_terms.values():
            for term in set(terms):
                df_counter[term] += 1

        query_unique = list(dict.fromkeys(query_terms))
        scores: dict[str, float] = {}
        for clause_id, terms in docs_terms.items():
            tf_counter = Counter(terms)
            doc_len = max(1, len(terms))
            total = 0.0
            for term in query_unique:
                tf = tf_counter.get(term, 0)
                if tf == 0:
                    continue
                df = df_counter.get(term, 0)
                idf = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
                numerator = tf * (self.bm25_k1 + 1.0)
                denom = tf + self.bm25_k1 * (
                    1.0 - self.bm25_b + self.bm25_b * (doc_len / max(1.0, avg_len))
                )
                total += idf * (numerator / denom)
            scores[clause_id] = total * scale_factor
        return scores

    def _score_tfidf_cosine(
        self,
        query_terms: Sequence[str],
        docs_terms: dict[str, list[str]],
        scale_factor: float = 1.0,
    ) -> dict[str, float]:
        doc_count = len(docs_terms)
        if doc_count == 0 or not query_terms:
            return {clause_id: 0.0 for clause_id in docs_terms}
        df_counter: Counter[str] = Counter()
        for terms in docs_terms.values():
            for term in set(terms):
                df_counter[term] += 1

        def build_vec(terms: Sequence[str]) -> dict[str, float]:
            counts = Counter(terms)
            vec: dict[str, float] = {}
            for term, freq in counts.items():
                idf = math.log((doc_count + 1.0) / (df_counter.get(term, 0) + 1.0)) + 1.0
                vec[term] = (1.0 + math.log(freq)) * idf
            return vec

        query_vec = build_vec(query_terms)
        query_norm = math.sqrt(sum(val * val for val in query_vec.values()))
        if query_norm <= 0.0:
            return {clause_id: 0.0 for clause_id in docs_terms}

        scores: dict[str, float] = {}
        for clause_id, terms in docs_terms.items():
            doc_vec = build_vec(terms)
            doc_norm = math.sqrt(sum(val * val for val in doc_vec.values()))
            if doc_norm <= 0.0:
                scores[clause_id] = 0.0
                continue
            dot = sum(
                q_val * doc_vec.get(term, 0.0) for term, q_val in query_vec.items()
            )
            scores[clause_id] = (dot / (query_norm * doc_norm)) * scale_factor
        return scores

    def _score_entity_exact(
        self,
        rewritten: RewrittenShiftQuery,
        clauses: Sequence[ClauseRecord],
        scale_factor: float = 1.0,
    ) -> dict[str, float]:
        scores: dict[str, float] = {}
        for clause in clauses:
            body_upper = f"{clause.title} {clause.content} {clause.doc_ref} {clause.ecn_id}".upper()
            points = 0.0
            if clause.doc_id in rewritten.inferred_doc_ids:
                points += 45.0
            if clause.station in rewritten.inferred_stations:
                points += 20.0
            if any(line in clause.fab_lines for line in rewritten.inferred_fab_lines):
                points += 15.0
            for fault in rewritten.inferred_faults:
                if fault.upper() in body_upper:
                    points += 20.0
            scores[clause.clause_id] = points * scale_factor
        return scores

    def fuse_channels_with_ips(
        self,
        clauses: Sequence[ClauseRecord],
        bm25_scores: dict[str, float],
        tfidf_scores: dict[str, float],
        entity_scores: dict[str, float],
        enable_ips: bool = True,
    ) -> list[tuple[ClauseRecord, ChannelScoreBreakdown]]:
        if not clauses:
            return []
        bm25_ranks = _assign_dense_ranks(bm25_scores)
        tfidf_ranks = _assign_dense_ranks(tfidf_scores)
        entity_ranks = _assign_dense_ranks(entity_scores)
        max_bm25 = max(bm25_scores.values(), default=0.0)
        max_tfidf = max(tfidf_scores.values(), default=0.0)
        max_entity = max(entity_scores.values(), default=0.0)
        pool_size = len(clauses)

        weight_bm25 = self.channel_weights.get("bm25", 0.40)
        weight_tfidf = self.channel_weights.get("tfidf_cosine", 0.35)
        weight_entity = self.channel_weights.get("entity_exact", 0.25)
        total_weight = max(1e-9, weight_bm25 + weight_tfidf + weight_entity)

        raw_ips: dict[str, tuple[float, float]] = {}
        for clause in clauses:
            rank_val = max(1, clause.historical_rank)
            propensity = max(
                self.ips_min_propensity, 1.0 / (float(rank_val) ** self.ips_position_gamma)
            )
            ips_factor = (1.0 / propensity) ** 0.22 if enable_ips else 1.0
            raw_ips[clause.clause_id] = (propensity, ips_factor)

        mean_ips = sum(pair[1] for pair in raw_ips.values()) / max(1, len(raw_ips))

        ranked_rows: list[tuple[ClauseRecord, ChannelScoreBreakdown]] = []
        for clause in clauses:
            cid = clause.clause_id
            r_bm25 = bm25_ranks[cid]
            r_tfidf = tfidf_ranks[cid]
            r_entity = entity_ranks[cid]

            def calibrated_rank_score(rank_pos: int, raw_val: float, max_val: float) -> float:
                if raw_val <= 0.0 or max_val <= 0.0:
                    return 0.0
                rrf_part = (self.rrf_k + 1.0) / (self.rrf_k + rank_pos)
                quantile_part = 1.0 if pool_size == 1 else (pool_size - rank_pos) / (pool_size - 1)
                peak_ratio = raw_val / max_val
                return 0.40 * rrf_part + 0.20 * quantile_part + 0.40 * peak_ratio

            fused = (
                weight_bm25 * calibrated_rank_score(r_bm25, bm25_scores.get(cid, 0.0), max_bm25)
                + weight_tfidf * calibrated_rank_score(r_tfidf, tfidf_scores.get(cid, 0.0), max_tfidf)
                + weight_entity * calibrated_rank_score(r_entity, entity_scores.get(cid, 0.0), max_entity)
            ) / total_weight

            propensity, ips_factor = raw_ips[cid]
            norm_ips = ips_factor / max(1e-9, mean_ips)
            effective_ips = norm_ips if fused >= 0.35 else min(1.0, norm_ips)
            final_score = fused * effective_ips
            ranked_rows.append(
                (
                    clause,
                    ChannelScoreBreakdown(
                        bm25_raw=bm25_scores.get(cid, 0.0),
                        tfidf_cosine_raw=tfidf_scores.get(cid, 0.0),
                        entity_exact_raw=entity_scores.get(cid, 0.0),
                        bm25_rank=r_bm25,
                        tfidf_rank=r_tfidf,
                        entity_rank=r_entity,
                        calibrated_fusion=fused,
                        ips_propensity=propensity,
                        ips_weight=effective_ips,
                        final_score=final_score,
                    ),
                )
            )

        ranked_rows.sort(
            key=lambda pair: (-pair[1].final_score, -pair[1].calibrated_fusion, pair[0].clause_id)
        )
        return ranked_rows

    def search(
        self,
        rewritten: RewrittenShiftQuery,
        all_clauses: Sequence[ClauseRecord],
        clearance: ClearanceDecision,
        top_k: int = 5,
        channel_scale_multipliers: dict[str, float] | None = None,
        enable_ips: bool = True,
    ) -> SearchResult:
        authorized_pool, blocked_ids, superseded_count = self.filter_authorized_active_clauses(
            all_clauses, clearance
        )
        if not authorized_pool:
            return SearchResult(
                status="NO_AUTHORIZED_HIT",
                query_fingerprint=rewritten.query_fingerprint,
                authorized_pool_size=0,
                blocked_by_clearance_count=len(blocked_ids),
                filtered_superseded_count=superseded_count,
                hits=(),
                blocked_clause_ids=tuple(blocked_ids),
            )

        query_terms = extract_search_terms(rewritten.rewritten_query)
        docs_terms = {
            clause.clause_id: extract_search_terms(
                f"{clause.title} {clause.content} {clause.doc_ref} {clause.ecn_id} {clause.station}"
            )
            for clause in authorized_pool
        }
        scales = channel_scale_multipliers or {}
        bm25_scores = self._score_bm25(
            query_terms, docs_terms, scale_factor=float(scales.get("bm25", 1.0))
        )
        tfidf_scores = self._score_tfidf_cosine(
            query_terms, docs_terms, scale_factor=float(scales.get("tfidf_cosine", 1.0))
        )
        entity_scores = self._score_entity_exact(
            rewritten, authorized_pool, scale_factor=float(scales.get("entity_exact", 1.0))
        )

        fused_rows = self.fuse_channels_with_ips(
            authorized_pool,
            bm25_scores,
            tfidf_scores,
            entity_scores,
            enable_ips=enable_ips,
        )

        hits: list[SearchHit] = []
        for clause, breakdown in fused_rows:
            has_lexical_signal = (
                breakdown.bm25_raw > 0.0 or breakdown.tfidf_cosine_raw > 0.02
            )
            if not has_lexical_signal or breakdown.final_score < self.min_authorized_score:
                continue
            raw_logit = 4.2 * breakdown.calibrated_fusion + 1.4 * min(1.0, breakdown.tfidf_cosine_raw) - 0.9
            hits.append(
                SearchHit(
                    clause=clause,
                    rank=len(hits) + 1,
                    raw_logit=raw_logit,
                    scores=breakdown,
                )
            )
            if len(hits) >= max(1, top_k):
                break

        if not hits:
            return SearchResult(
                status="EMPTY_CORPUS_MATCH",
                query_fingerprint=rewritten.query_fingerprint,
                authorized_pool_size=len(authorized_pool),
                blocked_by_clearance_count=len(blocked_ids),
                filtered_superseded_count=superseded_count,
                hits=(),
                blocked_clause_ids=tuple(blocked_ids),
            )

        return SearchResult(
            status="OK",
            query_fingerprint=rewritten.query_fingerprint,
            authorized_pool_size=len(authorized_pool),
            blocked_by_clearance_count=len(blocked_ids),
            filtered_superseded_count=superseded_count,
            hits=tuple(hits),
            blocked_clause_ids=tuple(blocked_ids),
        )
