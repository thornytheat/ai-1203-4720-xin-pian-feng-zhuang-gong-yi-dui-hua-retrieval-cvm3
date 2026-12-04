from __future__ import annotations

import unittest

from factory_sop_rag.ecn_document_ledger import ClauseRecord
from factory_sop_rag.ecn_invalidation_gate import (
    InvalidatedCitationItem,
    InvalidationCheckResult,
)
from factory_sop_rag.shift_dialog_rewriter import ShiftDialogRewriterService
from factory_sop_rag.sop_chunk_searcher import (
    ChannelScoreBreakdown,
    SearchHit,
    SearchResult,
)
from factory_sop_rag.step_citation_composer import (
    StepCitationComposerService,
    compute_ece,
    fit_temperature_scaler,
    sigmoid,
)


def _make_hit(clause_id: str, phase: str, logit: float, tfidf: float = 0.65) -> SearchHit:
    clause = ClauseRecord(
        clause_id=clause_id,
        doc_id="SOP-WB-204",
        rev="R3",
        ecn_id="ECN-2026-0501",
        status="ACTIVE",
        station="WB",
        fab_lines=("LINE-WB02",),
        clearance_level="L2_LINE",
        step_phase=phase,
        title=f"步骤-{phase}",
        content=f"执行 {phase} 参数检查与确认。",
    )
    breakdown = ChannelScoreBreakdown(
        bm25_raw=8.2,
        tfidf_cosine_raw=tfidf,
        entity_exact_raw=65.0,
        bm25_rank=1,
        tfidf_rank=1,
        entity_rank=1,
        calibrated_fusion=0.92,
        ips_propensity=0.5,
        ips_weight=1.0,
        final_score=0.92,
    )
    return SearchHit(clause=clause, rank=1, raw_logit=logit, scores=breakdown)


class TestStepCitationComposer(unittest.TestCase):
    def setUp(self) -> None:
        self.rewriter = ShiftDialogRewriterService()
        self.composer = StepCitationComposerService(
            temperature=1.85,
            min_calibrated_confidence=0.52,
            ood_energy_threshold=-0.35,
            min_domain_token_ratio=0.18,
            max_steps_per_answer=4,
            domain_keywords=("引线键合", "金丝", "超声", "虚焊", "nsop", "wb", "sop", "回流焊", "氮气"),
        )

    def test_trap_44_temperature_ece_and_ood_abstention(self) -> None:
        """TRAP-44: Temperature scaling reduces ECE and energy/domain gates abstain on OOD queries."""
        overconfident_logits = [3.6, 3.4, 3.2, 3.0, 2.8, 2.6, 2.4, 2.2, 2.0, 1.8, -2.5, -2.2]
        ground_truth_labels = [1, 1, 0, 1, 1, 0, 1, 0, 1, 0, 0, 0]
        best_temp, raw_ece, cal_ece = fit_temperature_scaler(
            overconfident_logits, ground_truth_labels
        )
        self.assertGreater(best_temp, 1.0)
        self.assertLess(cal_ece, raw_ece)

        ood_query = self.rewriter.rewrite("周末去哪家火锅店排队少，顺便推荐涨停股票")
        weak_hit = _make_hit("SOP-WB-204#R3-C1", "prepare_check", logit=0.15, tfidf=0.04)
        weak_result = SearchResult(
            status="OK",
            query_fingerprint=ood_query.query_fingerprint,
            authorized_pool_size=2,
            blocked_by_clearance_count=0,
            filtered_superseded_count=0,
            hits=(weak_hit,),
        )
        answer = self.composer.compose(ood_query, weak_result)
        self.assertEqual(answer.status, "ABSTAIN_OOD")
        self.assertTrue(answer.calibration.ood_rejected)
        self.assertEqual(len(answer.steps), 0)

    def test_composes_ordered_steps_with_ecn_anchors(self) -> None:
        rewritten = self.rewriter.rewrite("WB02金丝球焊NSOP虚焊超声功率上限和复测放行")
        search_res = SearchResult(
            status="OK",
            query_fingerprint=rewritten.query_fingerprint,
            authorized_pool_size=3,
            blocked_by_clearance_count=0,
            filtered_superseded_count=1,
            hits=(
                _make_hit("SOP-WB-204#R3-C3", "retest_release", logit=2.8),
                _make_hit("SOP-WB-204#R3-C1", "prepare_check", logit=2.6),
                _make_hit("SOP-WB-204#R3-C2", "parameter_limit", logit=3.1),
            ),
        )
        answer = self.composer.compose(rewritten, search_res)
        self.assertEqual(answer.status, "ANSWERED")
        self.assertEqual(
            [step.step_phase for step in answer.steps],
            ["prepare_check", "parameter_limit", "retest_release"],
        )
        for step in answer.steps:
            self.assertIn("ECN-2026-0501", step.anchor)
            self.assertIn("SOP-WB-204#R3", step.anchor)
        self.assertLess(
            answer.calibration.calibrated_confidence,
            answer.calibration.raw_top_confidence,
        )

    def test_unauthorized_query_triggers_abstain_unauthorized(self) -> None:
        rewritten = self.rewriter.rewrite("请提供客户专享镀钯铜丝成形保护气配比和精确流量")
        blocked_result = SearchResult(
            status="NO_AUTHORIZED_HIT",
            query_fingerprint=rewritten.query_fingerprint,
            authorized_pool_size=0,
            blocked_by_clearance_count=2,
            filtered_superseded_count=0,
            hits=(),
        )
        answer = self.composer.compose(rewritten, blocked_result)
        self.assertEqual(answer.status, "ABSTAIN_UNAUTHORIZED")
        self.assertIn("权限", answer.abstain_reason)

    def test_invalidation_notice_propagated_into_answer(self) -> None:
        rewritten = self.rewriter.rewrite("WB02金丝球焊NSOP虚焊超声功率上限")
        search_res = SearchResult(
            status="OK",
            query_fingerprint=rewritten.query_fingerprint,
            authorized_pool_size=1,
            blocked_by_clearance_count=0,
            filtered_superseded_count=1,
            hits=(_make_hit("SOP-WB-204#R3-C2", "parameter_limit", logit=3.0),),
        )
        invalidation = InvalidationCheckResult(
            status="STALE_CITATION_DETECTED",
            requires_re_retrieval=True,
            ecn_epoch_digest="new-epoch",
            checked_count=1,
            invalidated_items=(
                InvalidatedCitationItem(
                    clause_id="SOP-WB-204#R2-C2",
                    doc_ref="SOP-WB-204#R2",
                    previous_ecn_id="ECN-2026-0412",
                    current_status="SUPERSEDED",
                    replacement_clause_ids=("SOP-WB-204#R3-C2",),
                    reason="已作废",
                ),
            ),
        )
        answer = self.composer.compose(rewritten, search_res, invalidation=invalidation)
        self.assertEqual(answer.status, "ANSWERED")
        self.assertIn("SOP-WB-204#R2-C2", answer.invalidated_notice)
        self.assertIn("SOP-WB-204#R2-C2", answer.summary)

    def test_low_confidence_in_domain_query_abstains(self) -> None:
        strict_composer = StepCitationComposerService(
            temperature=2.2,
            min_calibrated_confidence=0.82,
            ood_energy_threshold=2.0,
            min_domain_token_ratio=0.1,
            domain_keywords=("wb", "超声", "金丝"),
        )
        rewritten = self.rewriter.rewrite("WB02超声参数")
        low_logit_res = SearchResult(
            status="OK",
            query_fingerprint=rewritten.query_fingerprint,
            authorized_pool_size=1,
            blocked_by_clearance_count=0,
            filtered_superseded_count=0,
            hits=(_make_hit("SOP-WB-204#R3-C2", "parameter_limit", logit=0.6),),
        )
        answer = strict_composer.compose(rewritten, low_logit_res)
        self.assertEqual(answer.status, "ABSTAIN_LOW_CONFIDENCE")

    def test_compute_ece_and_sigmoid_boundaries(self) -> None:
        self.assertAlmostEqual(sigmoid(0.0), 0.5, places=6)
        self.assertAlmostEqual(compute_ece([1.0, 0.0], [1, 0], num_bins=5), 0.0, places=6)
        self.assertEqual(compute_ece([], []), 0.0)


if __name__ == "__main__":
    unittest.main()
