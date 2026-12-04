from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from factory_sop_rag.fab_clearance_matrix import (
    ClearanceUpdateRequest,
    FabClearanceMatrixService,
    StaleClearanceVersionError,
)


class TestFabClearanceMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "clearances.sqlite3"
        self.service = FabClearanceMatrixService(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_import_clean_grants_and_evaluate_access(self) -> None:
        report = self.service.import_batch(
            "BATCH-CLEAN-1",
            [
                {
                    "engineer_id": "ENG-WB-101",
                    "engineer_name": "周明远",
                    "role": "wb_shift_engineer",
                    "fab_line": "LINE-WB02",
                    "clearance_level": "L3_PROCESS_CONFIDENTIAL",
                    "allowed_stations": ["WB", "DA"],
                    "approved_by": "MGR-01",
                    "approved_at": "2026-11-10T08:00:00Z",
                }
            ],
        )
        self.assertEqual(report.applied_count, 1)
        self.assertEqual(report.conflict_count, 0)
        decision = self.service.evaluate_access(
            "ENG-WB-101",
            "LINE-WB02",
            required_station="WB",
            required_clearance="L3_PROCESS_CONFIDENTIAL",
        )
        self.assertTrue(decision.authorized)
        self.assertEqual(decision.grant_version, 1)

    def test_trap_14_duplicate_key_conflict_attribution(self) -> None:
        """TRAP-14: Duplicate business key conflicts are attributed, preserved deterministically, and exportable."""
        report = self.service.import_batch(
            "BATCH-TRAP-14",
            [
                {
                    "engineer_id": "ENG-WB-102",
                    "engineer_name": "林晓峰",
                    "role": "wb_operator",
                    "fab_line": "LINE-WB02",
                    "clearance_level": "L4_CUSTOMER_RESTRICTED",
                    "allowed_stations": ["WB", "DA", "RF"],
                    "approved_by": "TMP-LEAD",
                    "approved_at": "2026-11-21T02:00:00Z",
                },
                {
                    "engineer_id": "ENG-WB-102",
                    "engineer_name": "林晓峰",
                    "role": "wb_operator",
                    "fab_line": "LINE-WB02",
                    "clearance_level": "L2_LINE",
                    "allowed_stations": ["WB"],
                    "approved_by": "SEC-AUDIT",
                    "approved_at": "2026-11-21T02:05:00Z",
                },
            ],
        )
        self.assertEqual(report.conflict_count, 1)
        stored = self.service.get_grant("ENG-WB-102", "LINE-WB02")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.clearance_level, "L2_LINE")
        self.assertEqual(stored.allowed_stations, ("WB",))
        conflicts = self.service.list_conflicts("BATCH-TRAP-14")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].winner_clearance_level, "L2_LINE")
        self.assertEqual(conflicts[0].loser_clearance_level, "L4_CUSTOMER_RESTRICTED")
        self.assertIn("最小权限", conflicts[0].resolution_reason)

        export_path = Path(self.temp_dir.name) / "conflicts.json"
        self.service.export_conflicts_atomic(export_path)
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(exported["conflict_count"], 1)

    def test_trap_26_stale_version_rejected(self) -> None:
        """TRAP-26: Optimistic lock rejects stale clearance updates."""
        self.service.import_batch(
            "BATCH-TRAP-26",
            [
                {
                    "engineer_id": "ENG-WB-101",
                    "engineer_name": "周明远",
                    "role": "wb_shift_engineer",
                    "fab_line": "LINE-WB02",
                    "clearance_level": "L2_LINE",
                    "allowed_stations": ["WB"],
                    "approved_by": "MGR-01",
                    "approved_at": "2026-11-10T08:00:00Z",
                    "version": 1,
                }
            ],
        )
        upgraded = self.service.update_grant_with_lock(
            ClearanceUpdateRequest(
                engineer_id="ENG-WB-101",
                fab_line="LINE-WB02",
                clearance_level="L3_PROCESS_CONFIDENTIAL",
                allowed_stations=("WB", "DA"),
                approved_by="DIR-01",
                approved_at="2026-11-25T08:00:00Z",
                expected_version=1,
            )
        )
        self.assertEqual(upgraded.version, 2)

        with self.assertRaises(StaleClearanceVersionError) as ctx:
            self.service.update_grant_with_lock(
                ClearanceUpdateRequest(
                    engineer_id="ENG-WB-101",
                    fab_line="LINE-WB02",
                    clearance_level="L1_PUBLIC",
                    allowed_stations=("WB",),
                    approved_by="OLD-SYNC",
                    approved_at="2026-11-11T00:00:00Z",
                    expected_version=1,
                )
            )
        self.assertEqual(ctx.exception.current_version, 2)
        self.assertEqual(ctx.exception.expected_version, 1)
        still_latest = self.service.get_grant("ENG-WB-101", "LINE-WB02")
        assert still_latest is not None
        self.assertEqual(still_latest.clearance_level, "L3_PROCESS_CONFIDENTIAL")

    def test_station_and_level_denial_reasons(self) -> None:
        self.service.import_batch(
            "BATCH-DENY",
            [
                {
                    "engineer_id": "ENG-MD-301",
                    "engineer_name": "许静雯",
                    "role": "molding_specialist",
                    "fab_line": "LINE-MD03",
                    "clearance_level": "L2_LINE",
                    "allowed_stations": ["MD"],
                    "approved_by": "MGR-02",
                    "approved_at": "2026-11-18T10:00:00Z",
                }
            ],
        )
        level_deny = self.service.evaluate_access(
            "ENG-MD-301", "LINE-MD03", required_clearance="L4_CUSTOMER_RESTRICTED"
        )
        self.assertFalse(level_deny.authorized)
        self.assertIn("密级不足", level_deny.denial_reason)

        station_deny = self.service.evaluate_access(
            "ENG-MD-301", "LINE-MD03", required_station="RF", required_clearance="L2_LINE"
        )
        self.assertFalse(station_deny.authorized)
        self.assertIn("工段未授权", station_deny.denial_reason)

    def test_unknown_engineer_denied_cleanly(self) -> None:
        decision = self.service.evaluate_access("ENG-UNKNOWN", "LINE-WB02")
        self.assertFalse(decision.authorized)
        self.assertEqual(decision.clearance_rank, 0)

    def test_clearance_epoch_changes_after_update(self) -> None:
        self.service.import_batch(
            "BATCH-EPOCH",
            [
                {
                    "engineer_id": "ENG-RF-201",
                    "engineer_name": "陈海涛",
                    "role": "reflow_owner",
                    "fab_line": "LINE-RF05",
                    "clearance_level": "L2_LINE",
                    "allowed_stations": ["RF"],
                    "approved_by": "MGR-02",
                    "approved_at": "2026-11-15T09:00:00Z",
                }
            ],
        )
        epoch_before = self.service.compute_clearance_epoch()
        self.service.update_grant_with_lock(
            ClearanceUpdateRequest(
                engineer_id="ENG-RF-201",
                fab_line="LINE-RF05",
                clearance_level="L3_PROCESS_CONFIDENTIAL",
                allowed_stations=("RF", "BGA"),
                approved_by="MGR-02",
                approved_at="2026-11-16T09:00:00Z",
                expected_version=1,
            )
        )
        epoch_after = self.service.compute_clearance_epoch()
        self.assertNotEqual(epoch_before, epoch_after)

    def test_cross_batch_conflict_preserves_existing_least_privilege(self) -> None:
        self.service.import_batch(
            "BATCH-BASE",
            [
                {
                    "engineer_id": "ENG-DA-401",
                    "engineer_name": "何佳宁",
                    "role": "da_engineer",
                    "fab_line": "LINE-DA01",
                    "clearance_level": "L2_LINE",
                    "allowed_stations": ["DA"],
                    "approved_by": "MGR-03",
                    "approved_at": "2026-11-22T06:00:00Z",
                }
            ],
        )
        second_report = self.service.import_batch(
            "BATCH-LATER",
            [
                {
                    "engineer_id": "ENG-DA-401",
                    "engineer_name": "何佳宁",
                    "role": "da_engineer",
                    "fab_line": "LINE-DA01",
                    "clearance_level": "L3_PROCESS_CONFIDENTIAL",
                    "allowed_stations": ["DA", "WB"],
                    "approved_by": "TMP-SYNC",
                    "approved_at": "2026-11-23T06:00:00Z",
                }
            ],
        )
        self.assertEqual(second_report.conflict_count, 1)
        grant = self.service.get_grant("ENG-DA-401", "LINE-DA01")
        assert grant is not None
        self.assertEqual(grant.clearance_level, "L2_LINE")


if __name__ == "__main__":
    unittest.main()
