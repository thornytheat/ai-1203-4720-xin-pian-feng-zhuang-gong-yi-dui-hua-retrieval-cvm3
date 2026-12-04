from __future__ import annotations

import unittest

from factory_sop_rag.ecn_document_ledger import ClauseRecord
from factory_sop_rag.fab_clearance_matrix import ClearanceDecision
from factory_sop_rag.shift_dialog_rewriter import ShiftDialogRewriterService
from factory_sop_rag.sop_chunk_searcher import (
    QueryJudgment,
    SopChunkSearcherService,
    evaluate_retrieval_metrics,
)


def _make_sample_clauses() -> list[ClauseRecord]:
    return [
        ClauseRecord(
            clause_id="SOP-WB-204#R1-C1",
            doc_id="SOP-WB-204",
            rev="R1",
            ecn_id="ECN-2026-0301",
            status="SUPERSEDED",
            station="WB",
            fab_lines=("LINE-WB02",),
            clearance_level="L2_LINE",
            step_phase="parameter_limit",
            title="旧版R1超声功率",
            content="旧版超声功率85mW已作废。",
            historical_rank=1,
            exposure_count=300,
        ),
        ClauseRecord(
            clause_id="SOP-WB-204#R2-C1",
            doc_id="SOP-WB-204",
            rev="R2",
            ecn_id="ECN-2026-0412",
            status="ACTIVE",
            station="WB",
            fab_lines=("LINE-WB02",),
            clearance_level="L2_LINE",
            step_phase="prepare_check",
            title="NSOP虚焊前检与劈刀核查",
            content="WB02机台发生NSOP虚焊报警先核查劈刀端面与等离子清洗。",
            historical_rank=1,
            exposure_count=200,
        ),
        ClauseRecord(
            clause_id="SOP-WB-204#R2-C2",
            doc_id="SOP-WB-204",
            rev="R2",
            ecn_id="ECN-2026-0412",
            status="ACTIVE",
            station="WB",
            fab_lines=("LINE-WB02",),
            clearance_level="L2_LINE",
            step_phase="parameter_limit",
            title="超声功率上限与温度补偿规范",
            content="WB02金丝球焊超声功率上限78mW，预热温度188±3℃，防NSOP虚焊。",
            historical_rank=6,
            exposure_count=12,
        ),
        ClauseRecord(
            clause_id="SOP-WB-901#R1-C1",
            doc_id="SOP-WB-901",
            rev="R1",
            ecn_id="ECN-2026-0412",
            status="ACTIVE",
            station="WB",
            fab_lines=("LINE-WB02",),
            clearance_level="L4_CUSTOMER_RESTRICTED",
            step_phase="parameter_limit",
            title="客户专享镀钯铜丝保护气",
            content="客户专享镀钯铜丝成形保护气95%氮气加5%氢气。",
            historical_rank=1,
            exposure_count=15,
        ),
    ]


class TestSopChunkSearcher(unittest.TestCase):
    def setUp(self) -> None:
        self.rewriter = ShiftDialogRewriterService()
        self.searcher = SopChunkSearcherService()
        self.clauses = _make_sample_clauses()
        self.l2_clearance = ClearanceDecision(
            authorized=True,
            engineer_id="ENG-WB-102",
            fab_line="LINE-WB02",
            clearance_level="L2_LINE",
            clearance_rank=2,
            allowed_stations=("WB",),
            grant_version=1,
        )

    def test_prefilter_blocks_higher_clearance_and_superseded_clauses(self) -> None:
        rewritten = self.rewriter.rewrite("WB02镀钯铜丝保护气和旧版85mW超声功率")
        result = self.searcher.search(rewritten, self.clauses, self.l2_clearance)
        returned_ids = [hit.clause.clause_id for hit in result.hits]
        self.assertNotIn("SOP-WB-901#R1-C1", returned_ids)
        self.assertNotIn("SOP-WB-204#R1-C1", returned_ids)
        self.assertEqual(result.blocked_by_clearance_count, 1)
        self.assertEqual(result.filtered_superseded_count, 1)

    def test_trap_50_scale_invariant_rrf_and_ips_debias(self) -> None:
        """TRAP-50: Constant scaling of any single channel does not alter fused ranking; IPS boosts tail items."""
        rewritten = self.rewriter.rewrite("WB02金丝球焊NSOP虚焊超声功率上限和劈刀核查")
        baseline = self.searcher.search(rewritten, self.clauses, self.l2_clearance)
        scaled = self.searcher.search(
            rewritten,
            self.clauses,
            self.l2_clearance,
            channel_scale_multipliers={"bm25": 1000.0, "tfidf_cosine": 0.01, "entity_exact": 500.0},
        )
        self.assertEqual(
            [hit.clause.clause_id for hit in baseline.hits],
            [hit.clause.clause_id for hit in scaled.hits],
        )
        self.assertAlmostEqual(
            baseline.hits[0].scores.final_score,
            scaled.hits[0].scores.final_score,
            places=6,
        )

        tail_clause = ClauseRecord(
            clause_id="TAIL-HIGH-REL",
            doc_id="SOP-WB-204",
            rev="R2",
            ecn_id="ECN-2026-0412",
            status="ACTIVE",
            station="WB",
            fab_lines=("LINE-WB02",),
            clearance_level="L2_LINE",
            step_phase="parameter_limit",
            title="超声功率精准规范",
            content="超声功率上限78mW温度补偿。",
            historical_rank=8,
            exposure_count=5,
        )
        head_clause = ClauseRecord(
            clause_id="HEAD-STALE-EXPOSURE",
            doc_id="SOP-WB-204",
            rev="R2",
            ecn_id="ECN-2026-0412",
            status="ACTIVE",
            station="WB",
            fab_lines=("LINE-WB02",),
            clearance_level="L2_LINE",
            step_phase="parameter_limit",
            title="超声功率精准规范",
            content="超声功率上限78mW温度补偿。",
            historical_rank=1,
            exposure_count=500,
        )
        equal_scores = {"TAIL-HIGH-REL": 5.0, "HEAD-STALE-EXPOSURE": 5.0}
        debiased = self.searcher.fuse_channels_with_ips(
            [head_clause, tail_clause],
            bm25_scores=equal_scores,
            tfidf_scores=equal_scores,
            entity_scores=equal_scores,
            enable_ips=True,
        )
        self.assertEqual(debiased[0][0].clause_id, "TAIL-HIGH-REL")
        self.assertGreater(debiased[0][1].ips_weight, debiased[1][1].ips_weight)

    def test_trap_43_empty_positive_and_zero_hit_safe(self) -> None:
        """TRAP-43: All-negative buckets and empty-hit queries never divide by zero or report fake high accuracy."""
        no_auth = ClearanceDecision(
            authorized=False,
            engineer_id="ENG-NONE",
            fab_line="LINE-WB02",
            clearance_level="NONE",
            clearance_rank=0,
            allowed_stations=(),
            grant_version=0,
            denial_reason="无授权",
        )
        rewritten = self.rewriter.rewrite("完全无关的火锅推荐股票")
        unauth_res = self.searcher.search(rewritten, self.clauses, no_auth)
        self.assertEqual(unauth_res.status, "NO_AUTHORIZED_HIT")
        self.assertEqual(len(unauth_res.hits), 0)

        empty_match_res = self.searcher.search(rewritten, self.clauses, self.l2_clearance)
        self.assertEqual(empty_match_res.status, "EMPTY_CORPUS_MATCH")
        self.assertEqual(len(empty_match_res.hits), 0)

        all_neg_report = evaluate_retrieval_metrics(
            [
                QueryJudgment(
                    query_id="Q-NEG-1",
                    ranked_ids=("C1", "C2", "C3"),
                    ranked_scores=(0.2, 0.1, 0.05),
                    relevant_ids=frozenset(),
                ),
                QueryJudgment(
                    query_id="Q-NEG-2",
                    ranked_ids=("C4", "C5"),
                    ranked_scores=(0.3, 0.1),
                    relevant_ids=frozenset(),
                ),
            ],
            top_k=5,
        )
        self.assertEqual(all_neg_report.status, "EMPTY_POSITIVE_BUCKET")
        self.assertEqual(all_neg_report.empty_positive_queries, 2)
        self.assertIsNone(all_neg_report.ndcg_at_k)
        self.assertIsNone(all_neg_report.map_score)
        self.assertIsNone(all_neg_report.pr_auc)

    def test_mixed_positive_and_empty_positive_eval_metrics(self) -> None:
        report = evaluate_retrieval_metrics(
            [
                QueryJudgment(
                    query_id="Q-POS",
                    ranked_ids=("C1", "C2", "C3"),
                    ranked_scores=(0.9, 0.6, 0.2),
                    relevant_ids=frozenset({"C1", "C3"}),
                    score_threshold=0.5,
                ),
                QueryJudgment(
                    query_id="Q-EMPTY",
                    ranked_ids=("C4",),
                    ranked_scores=(0.1,),
                    relevant_ids=frozenset(),
                    score_threshold=0.5,
                ),
            ],
            top_k=3,
        )
        self.assertEqual(report.status, "PARTIAL_EMPTY_POSITIVES")
        self.assertEqual(report.empty_positive_queries, 1)
        assert report.ndcg_at_k is not None
        assert report.pr_auc is not None
        assert report.macro_f1 is not None
        self.assertGreater(report.ndcg_at_k, 0.7)
        self.assertGreater(report.pr_auc, 0.6)

    def test_l4_engineer_can_retrieve_restricted_clause(self) -> None:
        l4_clearance = ClearanceDecision(
            authorized=True,
            engineer_id="ENG-VIP-901",
            fab_line="LINE-WB02",
            clearance_level="L4_CUSTOMER_RESTRICTED",
            clearance_rank=4,
            allowed_stations=("WB",),
            grant_version=1,
        )
        rewritten = self.rewriter.rewrite("WB02客户专享镀钯铜丝成形保护气配比")
        result = self.searcher.search(rewritten, self.clauses, l4_clearance)
        self.assertEqual(result.status, "OK")
        self.assertEqual(result.hits[0].clause.clause_id, "SOP-WB-901#R1-C1")

    def test_empty_eval_set_returns_explicit_status(self) -> None:
        report = evaluate_retrieval_metrics([])
        self.assertEqual(report.status, "EMPTY_EVAL_SET")
        self.assertEqual(report.total_queries, 0)


if __name__ == "__main__":
    unittest.main()
