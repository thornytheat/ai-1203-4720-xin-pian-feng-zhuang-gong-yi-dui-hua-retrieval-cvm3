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
