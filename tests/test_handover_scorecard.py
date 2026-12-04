from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from factory_sop_rag.fab_qa_audit_store import FabQaAuditRecord
from factory_sop_rag.handover_scorecard import (
    CORRECTION_STATUS_ACTIVE,
    CORRECTION_STATUS_WITHDRAWN,
    REPORT_STATUS_ADOPTABLE,
    REPORT_STATUS_SUSPENDED,
    SCORING_RULE_ID,
    VERDICT_CREDITED,
    VERDICT_NO_CREDIT,
    HandoverScorecardService,
)


def _make_record(
    audit_id: str,
    session_id: str = "SHIFT-WB-ALARM",
    answer_status: str = "ANSWERED",
    confidence: float = 0.81,
    invalidated: tuple[str, ...] = (),
) -> FabQaAuditRecord:
    return FabQaAuditRecord(
        audit_id=audit_id,
        session_id=session_id,
        engineer_id="ENG-WB-101",
        fab_line="LINE-WB02",
        clearance_level="L3_PROCESS_CONFIDENTIAL",
        clearance_version=2,
        ecn_epoch_digest="ecn-epoch-1",
        cache_key_digest="cache-digest-1",
        cache_status="MISS",
        original_utterance="WB02金丝球焊连续报NSOP虚焊报警，超声功率上限是多少？",
        rewritten_query="LINE-WB02 WB 金丝球焊 NSOP 虚焊 超声功率上限",
        answer_status=answer_status,
        calibrated_confidence=confidence,
        energy_score=-2.1,
        cited_clauses=(
            {
                "clause_id": "SOP-WB-204#R2-C2",
                "doc_id": "SOP-WB-204",
                "rev": "R2",
                "ecn_id": "ECN-2026-0412",
            },
        ),
        invalidated_clause_ids=invalidated,
        abstain_reason="" if answer_status == "ANSWERED" else "ood_rejected",
        created_at="2026-12-03T22:00:00Z",
    )


class TestHandoverScorecard(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "handover.sqlite3"
        self.service = HandoverScorecardService(
            self.db_path, min_calibrated_confidence=0.52
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _publish(
        self,
        publish_key: str = "PUB-WB-01",
        session_id: str = "SHIFT-WB-ALARM",
        records: list[FabQaAuditRecord] | None = None,
    ):
        if records is None:
            records = [_make_record("AUD-WB-0001", session_id=session_id)]
        return self.service.publish_report(
            publish_key=publish_key,
            session_id=session_id,
            audit_records=records,
        )

    def test_publish_scores_judgments_with_basis(self) -> None:
        records = [
            _make_record("AUD-WB-0001", confidence=0.81),
            _make_record("AUD-WB-0002", confidence=0.31),
            _make_record("AUD-WB-0003", confidence=0.9, invalidated=("SOP-WB-204#R2-C1",)),
            _make_record("AUD-WB-0004", answer_status="ABSTAIN_OOD", confidence=0.12),
        ]
        report = self._publish(records=records)
        self.assertEqual(report.status, REPORT_STATUS_ADOPTABLE)
        self.assertEqual(report.scoring_rule_id, SCORING_RULE_ID)
        self.assertEqual(report.total_count, 4)
        self.assertEqual(report.credited_count, 1)
        self.assertAlmostEqual(report.aggregate_score, round(0.81 / 4, 6))

        verdicts = {item.audit_id: item for item in report.judgments}
        self.assertEqual(verdicts["AUD-WB-0001"].verdict, VERDICT_CREDITED)
        self.assertAlmostEqual(verdicts["AUD-WB-0001"].retrieval_score, 0.81)
        self.assertEqual(verdicts["AUD-WB-0002"].verdict, VERDICT_NO_CREDIT)
        self.assertEqual(verdicts["AUD-WB-0002"].retrieval_score, 0.0)
        self.assertEqual(verdicts["AUD-WB-0003"].verdict, VERDICT_NO_CREDIT)
        self.assertEqual(verdicts["AUD-WB-0004"].verdict, VERDICT_NO_CREDIT)

        basis = verdicts["AUD-WB-0001"].basis
        self.assertEqual(basis["rule_id"], SCORING_RULE_ID)
        self.assertEqual(basis["answer_status"], "ANSWERED")
        self.assertAlmostEqual(basis["calibrated_confidence"], 0.81)
        self.assertAlmostEqual(basis["min_calibrated_confidence"], 0.52)
        self.assertEqual(basis["invalidated_clause_ids"], [])
        self.assertTrue(basis["credited"])
        invalidated_basis = verdicts["AUD-WB-0003"].basis
        self.assertEqual(
            invalidated_basis["invalidated_clause_ids"], ["SOP-WB-204#R2-C1"]
        )
        self.assertFalse(invalidated_basis["credited"])

    def test_publish_retry_never_creates_new_report_even_after_review_update(self) -> None:
        """发布重试不得新增报告，即使复核在重试前已更新。"""
        report = self._publish()
        # 复核在重试前登记并推翻了已计分判定
        self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="复核认定引用条款已失效",
            reviewer_id="QA-LEAD-01",
        )
        suspended = self.service.get_report(report.report_id)
        assert suspended is not None
        self.assertEqual(suspended.status, REPORT_STATUS_SUSPENDED)

        retry = self._publish()
        self.assertEqual(retry.report_id, report.report_id)
        self.assertEqual(retry.revision, suspended.revision)
        self.assertEqual(len(self.service.list_reports()), 1)
        # 重试不得重算已计分判定
        self.assertEqual(
            [item.to_dict() for item in retry.judgments],
            [item.to_dict() for item in report.judgments],
        )

    def test_late_correction_suspends_only_affected_reports(self) -> None:
        """迟到复核推翻已计分判定：仅受影响报告暂停，未受影响成绩仍可采用。"""
        affected = self._publish(
            publish_key="PUB-WB-A",
            session_id="SHIFT-WB-A",
            records=[_make_record("AUD-WB-0001", session_id="SHIFT-WB-A")],
        )
        unaffected = self._publish(
            publish_key="PUB-WB-B",
            session_id="SHIFT-WB-B",
            records=[_make_record("AUD-WB-0002", session_id="SHIFT-WB-B")],
        )
        result = self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="迟到复核：功率上限判分引用了作废条款",
            reviewer_id="QA-LEAD-01",
        )
        self.assertEqual(result.correction.status, CORRECTION_STATUS_ACTIVE)
        self.assertEqual(result.affected_report_ids, (affected.report_id,))
        self.assertEqual(result.suspended_report_ids, (affected.report_id,))
        self.assertEqual(result.adoptable_report_ids, (unaffected.report_id,))

        suspended_report = self.service.get_report(affected.report_id)
        assert suspended_report is not None
        self.assertEqual(suspended_report.status, REPORT_STATUS_SUSPENDED)
        self.assertIn(result.correction.correction_id, suspended_report.suspended_reason)
        self.assertEqual(
            suspended_report.active_correction_ids, (result.correction.correction_id,)
        )
        still_ok = self.service.get_report(unaffected.report_id)
        assert still_ok is not None
        self.assertEqual(still_ok.status, REPORT_STATUS_ADOPTABLE)

    def test_suspended_report_and_basis_remain_queryable(self) -> None:
        """被暂停采用的原报告与判分依据照旧可查。"""
        report = self._publish()
        submitted = self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="复审核对键合报警记录后推翻原判定",
            reviewer_id="QA-LEAD-02",
        )
        loaded = self.service.get_report(report.report_id)
        assert loaded is not None
        self.assertEqual(loaded.status, REPORT_STATUS_SUSPENDED)
        self.assertEqual(loaded.total_count, 1)
        judgment = loaded.judgments[0]
        self.assertEqual(judgment.audit_id, "AUD-WB-0001")
        self.assertEqual(judgment.verdict, VERDICT_CREDITED)
        self.assertEqual(judgment.basis["rule_id"], SCORING_RULE_ID)
        self.assertTrue(judgment.basis["credited"])

        corrections = self.service.list_corrections(audit_id="AUD-WB-0001")
        self.assertEqual(len(corrections), 1)
        self.assertEqual(
            corrections[0].correction_id, submitted.correction.correction_id
        )
        self.assertEqual(corrections[0].reviewer_id, "QA-LEAD-02")

    def test_withdraw_reinstates_when_no_remaining_corrections(self) -> None:
        """更正撤回后，曾暂停的报告按剩余更正重新判定为可采用。"""
        report = self._publish()
        submitted = self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="迟到复核更正",
            reviewer_id="QA-LEAD-01",
        )
        withdrawn = self.service.withdraw_correction(submitted.correction.correction_id)
        self.assertEqual(withdrawn.correction.status, CORRECTION_STATUS_WITHDRAWN)
        self.assertTrue(withdrawn.correction.withdrawn_at)
        self.assertEqual(withdrawn.reinstated_report_ids, (report.report_id,))
        self.assertEqual(withdrawn.still_suspended_report_ids, ())

        reinstated = self.service.get_report(report.report_id)
        assert reinstated is not None
        self.assertEqual(reinstated.status, REPORT_STATUS_ADOPTABLE)
        self.assertEqual(reinstated.suspended_reason, "")
        self.assertEqual(reinstated.active_correction_ids, ())

    def test_withdraw_keeps_suspended_when_other_corrections_remain(self) -> None:
        """撤回一条更正后仍有其他生效更正时，报告维持暂停采用。"""
        report = self._publish()
        first = self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="复核更正一",
            reviewer_id="QA-LEAD-01",
        )
        second = self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="复核更正二",
            reviewer_id="QA-LEAD-02",
        )
        withdrawn = self.service.withdraw_correction(first.correction.correction_id)
        self.assertEqual(withdrawn.reinstated_report_ids, ())
        self.assertEqual(withdrawn.still_suspended_report_ids, (report.report_id,))

        still_suspended = self.service.get_report(report.report_id)
        assert still_suspended is not None
        self.assertEqual(still_suspended.status, REPORT_STATUS_SUSPENDED)
        self.assertEqual(
            still_suspended.active_correction_ids, (second.correction.correction_id,)
        )

        final = self.service.withdraw_correction(second.correction.correction_id)
        self.assertEqual(final.reinstated_report_ids, (report.report_id,))
        restored = self.service.get_report(report.report_id)
        assert restored is not None
        self.assertEqual(restored.status, REPORT_STATUS_ADOPTABLE)

    def test_correction_with_non_matching_verdict_does_not_suspend(self) -> None:
        records = [_make_record("AUD-WB-LOW", confidence=0.31)]
        report = self._publish(records=records)
        self.assertEqual(report.judgments[0].verdict, VERDICT_NO_CREDIT)
        result = self.service.submit_correction(
            audit_id="AUD-WB-LOW",
            overturned_verdict=VERDICT_CREDITED,
            reason="复核目标判定与实际判定不符",
            reviewer_id="QA-LEAD-01",
        )
        self.assertEqual(result.affected_report_ids, ())
        self.assertEqual(result.suspended_report_ids, ())
        loaded = self.service.get_report(report.report_id)
        assert loaded is not None
        self.assertEqual(loaded.status, REPORT_STATUS_ADOPTABLE)

    def test_correction_registered_before_publish_suspends_new_report(self) -> None:
        """迟到复核先于发布登记时，新发布的报告立即按既有更正裁定。"""
        self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="复核先行登记",
            reviewer_id="QA-LEAD-01",
        )
        report = self._publish()
        self.assertEqual(report.status, REPORT_STATUS_SUSPENDED)
        self.assertEqual(len(report.active_correction_ids), 1)

    def test_submit_correction_is_idempotent_on_correction_id(self) -> None:
        self._publish()
        first = self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="复核更正",
            reviewer_id="QA-LEAD-01",
            correction_id="COR-FIXED-01",
        )
        second = self.service.submit_correction(
            audit_id="AUD-WB-0001",
            overturned_verdict=VERDICT_CREDITED,
            reason="重复提交应被忽略",
            reviewer_id="QA-LEAD-09",
            correction_id="COR-FIXED-01",
        )
        self.assertEqual(first.correction.correction_id, "COR-FIXED-01")
        self.assertEqual(second.correction.reason, "复核更正")
        self.assertEqual(len(self.service.list_corrections()), 1)

    def test_handover_export_contains_only_adoptable_scores(self) -> None:
        """交班导出只给出可采用报告的成绩，暂停报告单列且不带成绩。"""
        adoptable = self._publish(
            publish_key="PUB-WB-A",
            session_id="SHIFT-WB-A",
            records=[_make_record("AUD-WB-0001", session_id="SHIFT-WB-A")],
        )
        suspended = self._publish(
            publish_key="PUB-WB-B",
            session_id="SHIFT-WB-B",
            records=[_make_record("AUD-WB-0002", session_id="SHIFT-WB-B")],
        )
        self.service.submit_correction(
            audit_id="AUD-WB-0002",
            overturned_verdict=VERDICT_CREDITED,
            reason="复核推翻",
            reviewer_id="QA-LEAD-01",
        )
        export = self.service.build_handover_export()
        self.assertEqual(export["adoptable_report_count"], 1)
        self.assertEqual(export["suspended_report_count"], 1)
        self.assertEqual(
            [item["report_id"] for item in export["adoptable_scores"]],
            [adoptable.report_id],
        )
        entry = export["adoptable_scores"][0]["entries"][0]
        self.assertEqual(entry["audit_id"], "AUD-WB-0001")
        self.assertEqual(entry["verdict"], VERDICT_CREDITED)
        self.assertAlmostEqual(entry["retrieval_score"], 0.81)
        self.assertEqual(entry["basis"]["rule_id"], SCORING_RULE_ID)
        self.assertEqual(
            [item["report_id"] for item in export["suspended_reports"]],
            [suspended.report_id],
        )
        self.assertNotIn("entries", export["suspended_reports"][0])

        filtered = self.service.build_handover_export(session_id="SHIFT-WB-B")
        self.assertEqual(filtered["adoptable_report_count"], 0)
        self.assertEqual(filtered["suspended_report_count"], 1)

    def test_publish_without_records_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.service.publish_report(
                publish_key="PUB-EMPTY",
                session_id="SHIFT-NONE",
                audit_records=[],
            )

    def test_invalid_overturned_verdict_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.service.submit_correction(
                audit_id="AUD-WB-0001",
                overturned_verdict="MAYBE",
                reason="非法判定",
                reviewer_id="QA-LEAD-01",
            )

    def test_withdraw_unknown_correction_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            self.service.withdraw_correction("COR-NOT-EXIST")


if __name__ == "__main__":
    unittest.main()
