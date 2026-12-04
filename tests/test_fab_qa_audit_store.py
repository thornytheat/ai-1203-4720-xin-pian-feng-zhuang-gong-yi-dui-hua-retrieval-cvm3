from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from factory_sop_rag.ecn_invalidation_gate import CacheLookupResult, PipelineCacheKey
from factory_sop_rag.fab_clearance_matrix import ClearanceDecision
from factory_sop_rag.fab_qa_audit_store import (
    FabQaAuditStoreService,
    StaleAuditRevisionError,
)
from factory_sop_rag.step_citation_composer import (
    CalibrationDiagnostic,
    ComposedAnswer,
    GroundedStep,
)


class TestFabQaAuditStore(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "audit.sqlite3"
        self.store = FabQaAuditStoreService(self.db_path)
        self.clearance = ClearanceDecision(
            authorized=True,
            engineer_id="ENG-WB-101",
            fab_line="LINE-WB02",
            clearance_level="L3_PROCESS_CONFIDENTIAL",
            clearance_rank=3,
            allowed_stations=("WB", "DA"),
            grant_version=2,
        )
        self.cache_lookup = CacheLookupResult(
            cache_status="MISS",
            cache_key=PipelineCacheKey(
                code_version="0.1.0",
                config_hash="cfg-hash-1",
                clearance_epoch="clr-epoch-1",
                ecn_epoch_digest="ecn-epoch-1",
                upstream_digest="up-hash-1",
                query_fingerprint="qfp-1",
                composite_digest="comp-digest-1",
            ),
        )
        self.answer = ComposedAnswer(
            status="ANSWERED",
            summary="基于现行ECN-2026-0412合成步骤。",
            steps=(
                GroundedStep(
                    step_index=1,
                    step_phase="parameter_limit",
                    step_label="参数核定",
                    anchor="[SOP-WB-204#R2 | ECN-2026-0412 | SOP-WB-204#R2-C2]",
                    clause_id="SOP-WB-204#R2-C2",
                    doc_ref="SOP-WB-204#R2",
                    ecn_id="ECN-2026-0412",
                    station="WB",
                    guidance="功率上限78mW",
                    calibrated_confidence=0.81,
                ),
            ),
            calibration=CalibrationDiagnostic(
                temperature=1.85,
                raw_top_confidence=0.94,
                calibrated_confidence=0.81,
                energy_score=-2.1,
                domain_token_ratio=0.85,
                ood_rejected=False,
            ),
            cited_clause_ids=("SOP-WB-204#R2-C2",),
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_record_turn_persists_clearance_and_ecn_epoch(self) -> None:
        record = self.store.record_turn(
            session_id="SHIFT-01",
            clearance=self.clearance,
            ecn_epoch_digest="ecn-epoch-1",
            cache_lookup=self.cache_lookup,
            original_utterance="WB02超声功率上限？",
            rewritten_query="WB02超声功率上限 LINE-WB02 WB",
            answer=self.answer,
        )
        loaded = self.store.get_record(record.audit_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.clearance_version, 2)
        self.assertEqual(loaded.ecn_epoch_digest, "ecn-epoch-1")
        self.assertEqual(loaded.cache_key_digest, "comp-digest-1")

    def test_get_latest_session_citations_extracts_refs(self) -> None:
        self.store.record_turn(
            session_id="SHIFT-02",
            clearance=self.clearance,
            ecn_epoch_digest="ecn-epoch-1",
            cache_lookup=self.cache_lookup,
            original_utterance="查参数",
            rewritten_query="查参数",
            answer=self.answer,
        )
        refs = self.store.get_latest_session_citations("SHIFT-02")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].clause_id, "SOP-WB-204#R2-C2")
        self.assertEqual(refs[0].ecn_id, "ECN-2026-0412")

    def test_trap_26_audit_review_note_optimistic_lock(self) -> None:
        """TRAP-26: Audit review note update enforces revision optimistic lock."""
        record = self.store.record_turn(
            session_id="SHIFT-03",
            clearance=self.clearance,
            ecn_epoch_digest="ecn-epoch-1",
            cache_lookup=self.cache_lookup,
            original_utterance="查参数",
            rewritten_query="查参数",
            answer=self.answer,
        )
        updated = self.store.append_review_note(
            record.audit_id, review_note="已由工艺主管核对放行", expected_revision=1
        )
        self.assertEqual(updated.revision, 2)
        self.assertEqual(updated.review_note, "已由工艺主管核对放行")

        with self.assertRaises(StaleAuditRevisionError) as ctx:
            self.store.append_review_note(
                record.audit_id, review_note="过期覆盖备注", expected_revision=1
            )
        self.assertEqual(ctx.exception.current_revision, 2)

    def test_export_atomic_json_verifies_sha256_and_leaves_no_tmp(self) -> None:
        self.store.record_turn(
            session_id="SHIFT-04",
            clearance=self.clearance,
            ecn_epoch_digest="ecn-epoch-1",
            cache_lookup=self.cache_lookup,
            original_utterance="查参数",
            rewritten_query="查参数",
            answer=self.answer,
        )
        out_path = Path(self.temp_dir.name) / "exports" / "audit_out.json"
        receipt = self.store.export_atomic_json(out_path, session_id="SHIFT-04")
        self.assertEqual(receipt.record_count, 1)
        raw_text = out_path.read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(raw_text.encode("utf-8")).hexdigest(), receipt.sha256)
        parsed = json.loads(raw_text)
        self.assertEqual(parsed["record_count"], 1)
        tmp_files = list(out_path.parent.glob("*.tmp"))
        self.assertEqual(tmp_files, [])

    def test_export_atomic_json_merges_extra_sections(self) -> None:
        self.store.record_turn(
            session_id="SHIFT-05",
            clearance=self.clearance,
            ecn_epoch_digest="ecn-epoch-1",
            cache_lookup=self.cache_lookup,
            original_utterance="查参数",
            rewritten_query="查参数",
            answer=self.answer,
        )
        out_path = Path(self.temp_dir.name) / "exports" / "audit_extra.json"
        receipt = self.store.export_atomic_json(
            out_path,
            session_id="SHIFT-05",
            extra_sections={"handover_scores": {"adoptable_report_count": 1}},
        )
        self.assertEqual(receipt.record_count, 1)
        parsed = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["handover_scores"]["adoptable_report_count"], 1)
        raw_text = out_path.read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(raw_text.encode("utf-8")).hexdigest(), receipt.sha256)

    def test_list_records_filters_by_session_id(self) -> None:
        self.store.record_turn(
            session_id="S-A",
            clearance=self.clearance,
            ecn_epoch_digest="e1",
            cache_lookup=self.cache_lookup,
            original_utterance="q1",
            rewritten_query="q1",
            answer=self.answer,
        )
        self.store.record_turn(
            session_id="S-B",
            clearance=self.clearance,
            ecn_epoch_digest="e1",
            cache_lookup=self.cache_lookup,
            original_utterance="q2",
            rewritten_query="q2",
            answer=self.answer,
        )
        self.assertEqual(len(self.store.list_records(session_id="S-A")), 1)
        self.assertEqual(len(self.store.list_records()), 2)

    def test_missing_audit_id_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            self.store.append_review_note("AUD-NOT-EXIST", "note", expected_revision=1)


if __name__ == "__main__":
    unittest.main()
