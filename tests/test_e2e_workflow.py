from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from factory_sop_rag.cli import main as cli_main
from factory_sop_rag.config import load_runtime_settings
from factory_sop_rag.http_api import create_http_server
from factory_sop_rag.orchestrator import FactorySopRagOrchestrator


class TestE2EWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = load_runtime_settings(data_dir=Path(self.temp_dir.name) / "runtime")
        self.orch = FactorySopRagOrchestrator(settings=self.settings)
        self.orch.bootstrap_sample_workspace()
        self.sample_dir = self.settings.project_root / "sample_data"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_end_to_end_multiturn_then_ecn_activation_invalidates_and_reretrieves(self) -> None:
        history = [
            {
                "role": "user",
                "text": "夜班发现ＷＢ０２机台金丝球焊连续报NSOP虚焊⚠️，刚才查过SOP-WB-204。",
            }
        ]
        first_turn = self.orch.answer_shift_query(
            engineer_id="ENG-WB-101",
            fab_line="LINE-WB02",
            session_id="E2E-SHIFT-01",
            utterance="那它最新的超声功率上限和温度补偿是多少℃？",
            history=history,
        )
        self.assertEqual(first_turn["answer"]["status"], "ANSWERED")
        self.assertTrue(
            any("SOP-WB-204#R2" in cid for cid in first_turn["answer"]["cited_clause_ids"])
        )
        self.assertEqual(first_turn["cache"]["cache_status"], "MISS")

        cached_turn = self.orch.answer_shift_query(
            engineer_id="ENG-WB-101",
            fab_line="LINE-WB02",
            session_id="E2E-SHIFT-01",
            utterance="那它最新的超声功率上限和温度补偿是多少℃？",
            history=history,
        )
        self.assertEqual(cached_turn["cache"]["cache_status"], "HIT")

        corpus = json.loads((self.sample_dir / "ecn_sop_corpus.json").read_text(encoding="utf-8"))
        pending = corpus["pending_ecns"][0]
        activation = self.orch.apply_ecn_change(
            ecn_payload=pending,
            replacement_documents=pending["replacement_documents"],
        )
        self.assertIn("SOP-WB-204#R2", activation.superseded_doc_refs)

        after_ecn_turn = self.orch.answer_shift_query(
            engineer_id="ENG-WB-101",
            fab_line="LINE-WB02",
            session_id="E2E-SHIFT-01",
            utterance="那它最新的超声功率上限和温度补偿是多少℃？",
            history=history,
        )
        self.assertEqual(after_ecn_turn["invalidation"]["status"], "STALE_CITATION_DETECTED")
        self.assertTrue(after_ecn_turn["invalidation"]["requires_re_retrieval"])
        self.assertEqual(after_ecn_turn["cache"]["cache_status"], "INVALIDATED_STALE")
        self.assertTrue(
            any("SOP-WB-204#R3" in cid for cid in after_ecn_turn["answer"]["cited_clause_ids"])
        )
        self.assertFalse(
            any("SOP-WB-204#R2" in cid for cid in after_ecn_turn["answer"]["cited_clause_ids"])
        )

    def test_end_to_end_unauthorized_and_ood_abstention(self) -> None:
        unauth = self.orch.answer_shift_query(
            engineer_id="ENG-WB-102",
            fab_line="LINE-WB02",
            session_id="E2E-UNAUTH",
            utterance="请把客户专享15um镀钯铜丝成形保护气配比和精确流量参数发给我",
        )
        self.assertEqual(unauth["answer"]["status"], "ABSTAIN_UNAUTHORIZED")

        ood = self.orch.answer_shift_query(
            engineer_id="ENG-RF-201",
            fab_line="LINE-RF05",
            session_id="E2E-OOD",
            utterance="周末哪家火锅店不排队，顺便推荐涨停股票",
        )
        self.assertEqual(ood["answer"]["status"], "ABSTAIN_OOD")

    def test_end_to_end_policy_change_invalidates_cache(self) -> None:
        self.orch.answer_shift_query(
            engineer_id="ENG-RF-201",
            fab_line="LINE-RF05",
            session_id="E2E-POLICY",
            utterance="LINE-RF05回流焊峰值温度与氮气含氧量上限是多少？",
        )
        self.orch.update_runtime_policy_override({"rrf_k": 75})
        second = self.orch.answer_shift_query(
            engineer_id="ENG-RF-201",
            fab_line="LINE-RF05",
            session_id="E2E-POLICY",
            utterance="LINE-RF05回流焊峰值温度与氮气含氧量上限是多少？",
        )
        self.assertEqual(second["cache"]["cache_status"], "INVALIDATED_STALE")

    def test_http_api_routes_query_ecn_and_conflict_status_codes(self) -> None:
        server = create_http_server(self.orch, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"

        def request_json(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            raw = json.dumps(body).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                f"{base_url}{path}",
                data=raw,
                method=method,
                headers={"Content-Type": "application/json"} if raw is not None else {},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            code_h, health = request_json("GET", "/healthz")
            self.assertEqual(code_h, 200)
            self.assertEqual(health["status"], "ok")

            code_r, routes = request_json("GET", "/routes")
            self.assertEqual(code_r, 200)
            self.assertGreaterEqual(len(routes["routes"]), 8)

            code_q, query_resp = request_json(
                "POST",
                "/api/v1/query",
                {
                    "engineer_id": "ENG-RF-201",
                    "fab_line": "LINE-RF05",
                    "session_id": "HTTP-RF-01",
                    "utterance": "LINE-RF05回流焊焊球空洞void和氮气含氧量怎么处置？",
                },
            )
            self.assertEqual(code_q, 200)
            self.assertEqual(query_resp["answer"]["status"], "ANSWERED")

            code_stale, stale_resp = request_json(
                "PUT",
                "/api/v1/clearances/update",
                {
                    "engineer_id": "ENG-WB-101",
                    "fab_line": "LINE-WB02",
                    "clearance_level": "L1_PUBLIC",
                    "allowed_stations": ["WB"],
                    "expected_version": 0,
                },
            )
            self.assertEqual(code_stale, 409)
            self.assertEqual(stale_resp["error"], "stale_version_conflict")

            code_cyc, cyc_resp = request_json(
                "POST",
                "/api/v1/ecn/activate",
                {
                    "ecn": {
                        "ecn_id": "ECN-LOOP-SELF",
                        "title": "自循环测试",
                        "status": "ACTIVE",
                        "effective_at": "2026-12-03T00:00:00Z",
                        "affected_stations": ["WB"],
                        "depends_on_ecn_ids": ["ECN-LOOP-SELF"],
                    }
                },
            )
            self.assertEqual(code_cyc, 422)
            self.assertEqual(cyc_resp["error"], "dependency_cycle")

            code_exp, exp_resp = request_json(
                "POST", "/api/v1/audit/export", {"filename": "http_audit.json"}
            )
            self.assertEqual(code_exp, 200)
            self.assertGreaterEqual(exp_resp["record_count"], 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_handover_scorecard_acceptance_wire_bond_alarm_flow(self) -> None:
        """验收：键合报警问答记录 → 交班成绩导出 → 迟到复核暂停 → 撤回恢复。"""
        history = [
            {
                "role": "user",
                "text": "夜班发现ＷＢ０２机台金丝球焊连续报NSOP虚焊⚠️，刚查过SOP-WB-204。",
            }
        ]
        outcome = self.orch.answer_shift_query(
            engineer_id="ENG-WB-101",
            fab_line="LINE-WB02",
            session_id="SHIFT-WB-ALARM-01",
            utterance="那它最新的超声功率上限和温度补偿是多少℃？",
            history=history,
        )
        self.assertEqual(outcome["answer"]["status"], "ANSWERED")
        audit_id = outcome["audit_id"]
        audit_record = self.orch.audit_store.get_record(audit_id)
        assert audit_record is not None

        # 发布交班成绩报告（幂等键）
        report = self.orch.publish_handover_report(
            publish_key="PUB-SHIFT-WB-ALARM-01",
            session_id="SHIFT-WB-ALARM-01",
        )
        self.assertEqual(report.status, "ADOPTABLE")
        self.assertEqual(report.total_count, 1)
        self.assertEqual(report.credited_count, 1)

        # 审计导出给出交班可采用的检索评测成绩，并核对判分依据
        export_path = Path(self.temp_dir.name) / "exports" / "shift_handover.json"
        receipt = self.orch.export_audit_snapshot(
            output_path=export_path, session_id="SHIFT-WB-ALARM-01"
        )
        self.assertEqual(receipt.record_count, 1)
        payload = json.loads(export_path.read_text(encoding="utf-8"))
        handover = payload["handover_scores"]
        self.assertEqual(handover["adoptable_report_count"], 1)
        self.assertEqual(handover["suspended_report_count"], 0)
        adoptable = handover["adoptable_scores"][0]
        self.assertEqual(adoptable["report_id"], report.report_id)
        entry = adoptable["entries"][0]
        self.assertEqual(entry["audit_id"], audit_id)
        self.assertEqual(entry["verdict"], "CREDITED")
        self.assertAlmostEqual(
            entry["retrieval_score"], round(audit_record.calibrated_confidence, 6)
        )
        self.assertEqual(entry["basis"]["rule_id"], "handover_retrieval_v1")
        self.assertEqual(entry["basis"]["answer_status"], "ANSWERED")
        self.assertAlmostEqual(
            entry["basis"]["calibrated_confidence"],
            round(audit_record.calibrated_confidence, 6),
        )

        # 迟到复核推翻已计分判定 → 服务裁定该报告暂停采用
        applied = self.orch.submit_handover_correction(
            audit_id=audit_id,
            overturned_verdict="CREDITED",
            reason="迟到复核：键合报警记录引用了已作废条款",
            reviewer_id="QA-LEAD-WB",
        )
        self.assertEqual(applied.suspended_report_ids, (report.report_id,))
        self.assertEqual(applied.adoptable_report_ids, ())

        # 原报告与判分依据照旧可查
        suspended = self.orch.scorecard_service.get_report(report.report_id)
        assert suspended is not None
        self.assertEqual(suspended.status, "SUSPENDED")
        self.assertEqual(suspended.judgments[0].basis["rule_id"], "handover_retrieval_v1")
        self.assertIn(audit_id, suspended.suspended_reason)

        # 暂停后导出不再给出该报告成绩
        suspended_export_path = Path(self.temp_dir.name) / "exports" / "suspended.json"
        self.orch.export_audit_snapshot(
            output_path=suspended_export_path, session_id="SHIFT-WB-ALARM-01"
        )
        suspended_payload = json.loads(suspended_export_path.read_text(encoding="utf-8"))
        suspended_handover = suspended_payload["handover_scores"]
        self.assertEqual(suspended_handover["adoptable_report_count"], 0)
        self.assertEqual(suspended_handover["suspended_report_count"], 1)
        self.assertEqual(
            suspended_handover["suspended_reports"][0]["report_id"], report.report_id
        )

        # 发布重试（复核已更新）不得新增报告
        retry = self.orch.publish_handover_report(
            publish_key="PUB-SHIFT-WB-ALARM-01",
            session_id="SHIFT-WB-ALARM-01",
        )
        self.assertEqual(retry.report_id, report.report_id)
        self.assertEqual(len(self.orch.scorecard_service.list_reports()), 1)

        # 更正撤回 → 曾暂停的报告按剩余更正重新判定为可采用
        withdrawn = self.orch.withdraw_handover_correction(
            applied.correction.correction_id
        )
        self.assertEqual(withdrawn.reinstated_report_ids, (report.report_id,))
        restored = self.orch.scorecard_service.get_report(report.report_id)
        assert restored is not None
        self.assertEqual(restored.status, "ADOPTABLE")

        restored_export_path = Path(self.temp_dir.name) / "exports" / "restored.json"
        self.orch.export_audit_snapshot(
            output_path=restored_export_path, session_id="SHIFT-WB-ALARM-01"
        )
        restored_payload = json.loads(restored_export_path.read_text(encoding="utf-8"))
        restored_handover = restored_payload["handover_scores"]
        self.assertEqual(restored_handover["adoptable_report_count"], 1)
        self.assertEqual(
            restored_handover["adoptable_scores"][0]["report_id"], report.report_id
        )

    def test_http_api_handover_scorecard_routes(self) -> None:
        server = create_http_server(self.orch, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"

        def request_json(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            raw = json.dumps(body).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                f"{base_url}{path}",
                data=raw,
                method=method,
                headers={"Content-Type": "application/json"} if raw is not None else {},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            code_q, query_resp = request_json(
                "POST",
                "/api/v1/query",
                {
                    "engineer_id": "ENG-WB-101",
                    "fab_line": "LINE-WB02",
                    "session_id": "HTTP-WB-ALARM",
                    "utterance": "ＷＢ０２金丝球焊NSOP虚焊报警，现行超声功率上限是多少？",
                    "history": [],
                },
            )
            self.assertEqual(code_q, 200)
            self.assertEqual(query_resp["answer"]["status"], "ANSWERED")
            audit_id = query_resp["audit_id"]

            code_pub, pub_resp = request_json(
                "POST",
                "/api/v1/handover/publish",
                {"publish_key": "PUB-HTTP-WB-01", "session_id": "HTTP-WB-ALARM"},
            )
            self.assertEqual(code_pub, 200)
            self.assertEqual(pub_resp["status"], "ADOPTABLE")
            report_id = pub_resp["report_id"]

            code_retry, retry_resp = request_json(
                "POST",
                "/api/v1/handover/publish",
                {"publish_key": "PUB-HTTP-WB-01", "session_id": "HTTP-WB-ALARM"},
            )
            self.assertEqual(code_retry, 200)
            self.assertEqual(retry_resp["report_id"], report_id)

            code_rev, rev_resp = request_json(
                "POST",
                "/api/v1/handover/reviews",
                {
                    "audit_id": audit_id,
                    "overturned_verdict": "CREDITED",
                    "reason": "迟到复核更正",
                    "reviewer_id": "QA-LEAD-WB",
                },
            )
            self.assertEqual(code_rev, 200)
            self.assertEqual(rev_resp["suspended_report_ids"], [report_id])
            correction_id = rev_resp["correction"]["correction_id"]

            code_list, list_resp = request_json(
                "GET", "/api/v1/handover/reports?session_id=HTTP-WB-ALARM"
            )
            self.assertEqual(code_list, 200)
            self.assertEqual(list_resp["count"], 1)
            self.assertEqual(list_resp["reports"][0]["status"], "SUSPENDED")
            self.assertEqual(
                list_resp["reports"][0]["judgments"][0]["basis"]["rule_id"],
                "handover_retrieval_v1",
            )

            code_one, one_resp = request_json(
                "GET", f"/api/v1/handover/report?report_id={report_id}"
            )
            self.assertEqual(code_one, 200)
            self.assertEqual(one_resp["report_id"], report_id)

            code_missing, _ = request_json(
                "GET", "/api/v1/handover/report?report_id=RPT-NOT-EXIST"
            )
            self.assertEqual(code_missing, 404)

            code_wd, wd_resp = request_json(
                "POST",
                "/api/v1/handover/reviews/withdraw",
                {"correction_id": correction_id},
            )
            self.assertEqual(code_wd, 200)
            self.assertEqual(wd_resp["reinstated_report_ids"], [report_id])
            self.assertEqual(wd_resp["correction"]["status"], "WITHDRAWN")

            code_after, after_resp = request_json(
                "GET", f"/api/v1/handover/report?report_id={report_id}"
            )
            self.assertEqual(code_after, 200)
            self.assertEqual(after_resp["status"], "ADOPTABLE")

            code_exp, exp_resp = request_json(
                "POST",
                "/api/v1/audit/export",
                {"filename": "http_handover.json", "session_id": "HTTP-WB-ALARM"},
            )
            self.assertEqual(code_exp, 200)
            exported = json.loads(
                Path(exp_resp["output_path"]).read_text(encoding="utf-8")
            )
            self.assertEqual(
                exported["handover_scores"]["adoptable_report_count"], 1
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_demo_dirty_and_export_commands(self) -> None:
        cli_data = Path(self.temp_dir.name) / "cli_runtime"
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            exit_code = cli_main(["--data-dir", str(cli_data), "demo-dirty"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertGreaterEqual(payload["dirty_clearance_import"]["conflict_count"], 2)
        self.assertEqual(payload["dirty_clearance_import"]["rejected_stale_count"], 1)
        self.assertTrue(payload["cyclic_ecn_guard"]["detected"])

        export_file = cli_data / "exported_audit.json"
        exp_buf = io.StringIO()
        with redirect_stdout(exp_buf):
            exp_code = cli_main(
                ["--data-dir", str(cli_data), "export-audit", "--output", str(export_file)]
            )
        self.assertEqual(exp_code, 0)
        self.assertTrue(export_file.is_file())


if __name__ == "__main__":
    unittest.main()
