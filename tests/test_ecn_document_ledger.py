from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from factory_sop_rag.ecn_document_ledger import (
    DependencyCycleError,
    EcnDocumentLedgerService,
)


class TestEcnDocumentLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "ecn_ledger.sqlite3"
        self.service = EcnDocumentLedgerService(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_register_acyclic_ecns_and_documents(self) -> None:
        self.service.register_ecns(
            [
                {
                    "ecn_id": "ECN-2026-0301",
                    "title": "金丝球焊基准",
                    "status": "ACTIVE",
                    "effective_at": "2026-09-01T00:00:00Z",
                    "affected_stations": ["WB"],
                },
                {
                    "ecn_id": "ECN-2026-0412",
                    "title": "超声功率收紧",
                    "status": "ACTIVE",
                    "effective_at": "2026-11-18T00:00:00Z",
                    "affected_stations": ["WB"],
                    "depends_on_ecn_ids": ["ECN-2026-0301"],
                },
            ]
        )
        docs = self.service.register_documents(
            [
                {
                    "doc_id": "SOP-WB-204",
                    "rev": "R2",
                    "title": "金丝球焊规范R2",
                    "ecn_id": "ECN-2026-0412",
                    "status": "ACTIVE",
                    "station": "WB",
                    "fab_lines": ["LINE-WB02"],
                    "clearance_level": "L2_LINE",
                    "clauses": [
                        {
                            "clause_id": "SOP-WB-204#R2-C1",
                            "step_phase": "parameter_limit",
                            "title": "功率上限",
                            "content": "超声功率不超过78mW。",
                        }
                    ],
                }
            ]
        )
        self.assertEqual(len(docs), 1)
        self.assertEqual(len(self.service.list_clauses(only_active=True)), 1)

    def test_trap_20_cycle_and_self_reference_rejected(self) -> None:
        """TRAP-20: Reject self-reference and multi-hop ECN/SOP dependency cycles with explicit cycle_path."""
        with self.assertRaises(DependencyCycleError) as self_ctx:
            self.service.register_ecns(
                [
                    {
                        "ecn_id": "ECN-SELF-01",
                        "title": "自引用错误",
                        "status": "DRAFT",
                        "effective_at": "2026-12-01T00:00:00Z",
                        "affected_stations": ["WB"],
                        "depends_on_ecn_ids": ["ECN-SELF-01"],
                    }
                ]
            )
        self.assertEqual(self_ctx.exception.cycle_path, ["ECN-SELF-01", "ECN-SELF-01"])

        with self.assertRaises(DependencyCycleError) as cyc_ctx:
            self.service.register_ecns(
                [
                    {
                        "ecn_id": "ECN-A",
                        "title": "环A",
                        "status": "DRAFT",
                        "effective_at": "2026-12-01T00:00:00Z",
                        "affected_stations": ["WB"],
                        "depends_on_ecn_ids": ["ECN-B"],
                    },
                    {
                        "ecn_id": "ECN-B",
                        "title": "环B",
                        "status": "DRAFT",
                        "effective_at": "2026-12-01T00:00:00Z",
                        "affected_stations": ["WB"],
                        "depends_on_ecn_ids": ["ECN-C"],
                    },
                    {
                        "ecn_id": "ECN-C",
                        "title": "环C",
                        "status": "DRAFT",
                        "effective_at": "2026-12-01T00:00:00Z",
                        "affected_stations": ["WB"],
                        "depends_on_ecn_ids": ["ECN-A"],
                    },
                ]
            )
        cycle_path = cyc_ctx.exception.cycle_path
        self.assertGreaterEqual(len(cycle_path), 4)
        self.assertEqual(cycle_path[0], cycle_path[-1])
        self.assertEqual(len(self.service.list_ecns()), 0)

    def test_sop_document_cross_reference_cycle_rejected(self) -> None:
        with self.assertRaises(DependencyCycleError) as ctx:
            self.service.register_documents(
                [
                    {
                        "doc_id": "SOP-WB-100",
                        "rev": "R1",
                        "title": "文档100",
                        "ecn_id": "ECN-1",
                        "status": "ACTIVE",
                        "station": "WB",
                        "fab_lines": ["LINE-WB02"],
                        "clearance_level": "L2_LINE",
                        "references_doc_refs": ["SOP-WB-101#R1"],
                        "clauses": [],
                    },
                    {
                        "doc_id": "SOP-WB-101",
                        "rev": "R1",
                        "title": "文档101",
                        "ecn_id": "ECN-1",
                        "status": "ACTIVE",
                        "station": "WB",
                        "fab_lines": ["LINE-WB02"],
                        "clearance_level": "L2_LINE",
                        "references_doc_refs": ["SOP-WB-100#R1"],
                        "clauses": [],
                    },
                ]
            )
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_activate_ecn_supersedes_old_revision_and_updates_epoch(self) -> None:
        self.service.register_documents(
            [
                {
                    "doc_id": "SOP-WB-204",
                    "rev": "R2",
                    "title": "R2作业书",
                    "ecn_id": "ECN-2026-0412",
                    "status": "ACTIVE",
                    "station": "WB",
                    "fab_lines": ["LINE-WB02"],
                    "clearance_level": "L2_LINE",
                    "clauses": [
                        {
                            "clause_id": "SOP-WB-204#R2-C2",
                            "step_phase": "parameter_limit",
                            "title": "R2功率",
                            "content": "78mW上限",
                        }
                    ],
                }
            ]
        )
        epoch_before = self.service.compute_ecn_epoch_digest()
        result = self.service.activate_ecn(
            {
                "ecn_id": "ECN-2026-0501",
                "title": "升版R3",
                "status": "ACTIVE",
                "effective_at": "2026-12-01T00:00:00Z",
                "affected_stations": ["WB"],
                "supersedes_doc_refs": ["SOP-WB-204#R2"],
            },
            replacement_documents=[
                {
                    "doc_id": "SOP-WB-204",
                    "rev": "R3",
                    "title": "R3作业书",
                    "ecn_id": "ECN-2026-0501",
                    "status": "ACTIVE",
                    "station": "WB",
                    "fab_lines": ["LINE-WB02"],
                    "clearance_level": "L2_LINE",
                    "clauses": [
                        {
                            "clause_id": "SOP-WB-204#R3-C2",
                            "step_phase": "parameter_limit",
                            "title": "R3功率",
                            "content": "72mW上限",
                        }
                    ],
                }
            ],
        )
        self.assertIn("SOP-WB-204#R2", result.superseded_doc_refs)
        self.assertIn("SOP-WB-204#R3", result.activated_doc_refs)
        self.assertNotEqual(epoch_before, result.ecn_epoch_digest)

        old_clause = self.service.get_clause("SOP-WB-204#R2-C2")
        assert old_clause is not None
        self.assertEqual(old_clause.status, "SUPERSEDED")
        replacements = self.service.find_active_replacement_clauses("SOP-WB-204")
        self.assertEqual([item.clause_id for item in replacements], ["SOP-WB-204#R3-C2"])

    def test_invalid_status_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.service.register_ecns(
                [
                    {
                        "ecn_id": "ECN-BAD",
                        "title": "非法状态",
                        "status": "UNKNOWN_STATE",
                        "effective_at": "2026-12-01T00:00:00Z",
                        "affected_stations": ["WB"],
                    }
                ]
            )

    def test_snapshot_reports_active_and_superseded_sets(self) -> None:
        self.service.register_ecns(
            [
                {
                    "ecn_id": "ECN-2026-0419",
                    "title": "回流焊修订",
                    "status": "ACTIVE",
                    "effective_at": "2026-11-20T00:00:00Z",
                    "affected_stations": ["RF"],
                }
            ]
        )
        self.service.register_documents(
            [
                {
                    "doc_id": "SOP-RF-309",
                    "rev": "R2",
                    "title": "旧版回流焊",
                    "ecn_id": "ECN-2026-0100",
                    "status": "SUPERSEDED",
                    "station": "RF",
                    "fab_lines": ["LINE-RF05"],
                    "clearance_level": "L3_PROCESS_CONFIDENTIAL",
                    "clauses": [
                        {
                            "clause_id": "SOP-RF-309#R2-C1",
                            "step_phase": "parameter_limit",
                            "title": "旧温区",
                            "content": "旧峰值250℃",
                        }
                    ],
                },
                {
                    "doc_id": "SOP-RF-309",
                    "rev": "R3",
                    "title": "新版回流焊",
                    "ecn_id": "ECN-2026-0419",
                    "status": "ACTIVE",
                    "station": "RF",
                    "fab_lines": ["LINE-RF05"],
                    "clearance_level": "L3_PROCESS_CONFIDENTIAL",
                    "clauses": [
                        {
                            "clause_id": "SOP-RF-309#R3-C1",
                            "step_phase": "parameter_limit",
                            "title": "新温区",
                            "content": "新峰值243±4℃",
                        }
                    ],
                },
            ]
        )
        snap = self.service.snapshot()
        self.assertIn("SOP-RF-309#R3", snap.active_doc_refs)
        self.assertIn("SOP-RF-309#R2", snap.superseded_doc_refs)
        self.assertEqual(snap.total_clauses, 2)


if __name__ == "__main__":
    unittest.main()
