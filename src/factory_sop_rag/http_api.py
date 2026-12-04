from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from factory_sop_rag.ecn_document_ledger import DependencyCycleError
from factory_sop_rag.ecn_invalidation_gate import PipelineCycleError
from factory_sop_rag.fab_clearance_matrix import (
    ClearanceUpdateRequest,
    StaleClearanceVersionError,
)
from factory_sop_rag.fab_qa_audit_store import StaleAuditRevisionError
from factory_sop_rag.orchestrator import FactorySopRagOrchestrator

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与当前 ECN/权限世代摘要"},
    {"method": "GET", "path": "/routes", "summary": "返回全部公开 HTTP 路由目录"},
    {"method": "GET", "path": "/api/v1/clearances", "summary": "查询当前产线保密权限与冲突记录"},
    {"method": "POST", "path": "/api/v1/clearances/import", "summary": "批量导入权限矩阵并归因重复键冲突"},
    {"method": "PUT", "path": "/api/v1/clearances/update", "summary": "带版本号乐观锁更新单条工程师产线权限"},
    {"method": "GET", "path": "/api/v1/ecn/snapshot", "summary": "查询现行与作废 ECN/SOP 台账快照"},
    {"method": "POST", "path": "/api/v1/ecn/activate", "summary": "激活新 ECN、检测依赖环并作废旧版 SOP"},
    {"method": "POST", "path": "/api/v1/query", "summary": "执行多轮封装工艺对话检索与 ECN 失效重检"},
    {"method": "GET", "path": "/api/v1/invalidation/check", "summary": "按 session_id 检查历史会话引用是否受 ECN 失效"},
    {"method": "GET", "path": "/api/v1/audit/records", "summary": "查询已落盘的 SQLite WAL 问答审计记录"},
    {"method": "POST", "path": "/api/v1/audit/export", "summary": "原子导出问答审计台账 JSON 快照（附交班可采用成绩区段）"},
    {"method": "POST", "path": "/api/v1/handover/publish", "summary": "幂等发布交班可采用检索评测成绩报告（重试不新增报告）"},
    {"method": "POST", "path": "/api/v1/handover/reviews", "summary": "登记迟到复核更正并由服务裁定暂停采用的报告"},
    {"method": "POST", "path": "/api/v1/handover/reviews/withdraw", "summary": "撤回复核更正并按剩余生效更正重新裁定曾暂停报告"},
    {"method": "GET", "path": "/api/v1/handover/reports", "summary": "查询交班成绩报告与判分依据（含已暂停报告）"},
    {"method": "GET", "path": "/api/v1/handover/report", "summary": "按 report_id 查询单份交班成绩报告原文与判分依据"},
]


class FactorySopRagHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        orchestrator: FactorySopRagOrchestrator,
    ) -> None:
        self.orchestrator = orchestrator
        super().__init__(server_address, FactorySopRagRequestHandler)


class FactorySopRagRequestHandler(BaseHTTPRequestHandler):
    server: FactorySopRagHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0"))
        if raw_len <= 0:
            return {}
        raw_bytes = self.rfile.read(raw_len)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        orch = self.server.orchestrator

        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, orch.health_summary())
            elif path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
            elif path == "/api/v1/clearances":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "clearance_epoch": orch.clearance_service.compute_clearance_epoch(),
                        "grants": [item.to_dict() for item in orch.clearance_service.list_grants()],
                        "conflicts": [
                            item.to_dict() for item in orch.clearance_service.list_conflicts()
                        ],
                    },
                )
            elif path == "/api/v1/ecn/snapshot":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "snapshot": orch.ledger_service.snapshot().to_dict(),
                        "ecns": [item.to_dict() for item in orch.ledger_service.list_ecns()],
                    },
                )
            elif path == "/api/v1/invalidation/check":
                session_id = (query.get("session_id") or [""])[0].strip()
                if not session_id:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "missing_parameter", "detail": "session_id is required"},
                    )
                    return
                result = orch.check_session_invalidation(session_id)
                self._send_json(HTTPStatus.OK, result.to_dict())
            elif path == "/api/v1/audit/records":
                session_id = (query.get("session_id") or [None])[0]
                records = orch.audit_store.list_records(session_id=session_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "count": len(records),
                        "records": [item.to_dict() for item in records],
                    },
                )
            elif path == "/api/v1/handover/reports":
                session_id = (query.get("session_id") or [None])[0]
                reports = orch.scorecard_service.list_reports(session_id=session_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "count": len(reports),
                        "reports": [item.to_dict() for item in reports],
                    },
                )
            elif path == "/api/v1/handover/report":
                report_id = (query.get("report_id") or [""])[0].strip()
                if not report_id:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "missing_parameter", "detail": "report_id is required"},
                    )
                    return
                report = orch.scorecard_service.get_report(report_id)
                if report is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "not_found", "detail": f"report not found: {report_id}"},
                    )
                    return
                self._send_json(HTTPStatus.OK, report.to_dict())
            else:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "not_found", "path": path},
                )
        except Exception as err:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "internal_error", "detail": str(err)},
            )

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        orch = self.server.orchestrator
        try:
            payload = self._read_json_body()
            if path == "/api/v1/clearances/import":
                report = orch.import_clearance_payload(payload)
                self._send_json(HTTPStatus.OK, report.to_dict())
            elif path == "/api/v1/ecn/activate":
                ecn_data = payload.get("ecn") or payload
                replacements = payload.get("replacement_documents") or []
                activation = orch.apply_ecn_change(ecn_data, replacements)
                self._send_json(HTTPStatus.OK, activation.to_dict())
            elif path == "/api/v1/query":
                response = orch.answer_shift_query(
                    engineer_id=str(payload["engineer_id"]),
                    fab_line=str(payload["fab_line"]),
                    session_id=str(payload.get("session_id", "HTTP-SESSION")),
                    utterance=str(payload["utterance"]),
                    history=payload.get("history") or [],
                    top_k=payload.get("top_k"),
                )
                self._send_json(HTTPStatus.OK, response)
            elif path == "/api/v1/audit/export":
                filename = str(payload.get("filename", "audit_snapshot.json")).strip()
                safe_name = Path(filename).name or "audit_snapshot.json"
                target = orch.settings.data_dir / "exports" / safe_name
                receipt = orch.export_audit_snapshot(
                    output_path=target,
                    session_id=payload.get("session_id"),
                )
                self._send_json(HTTPStatus.OK, receipt.to_dict())
            elif path == "/api/v1/handover/publish":
                report = orch.publish_handover_report(
                    publish_key=str(payload["publish_key"]),
                    session_id=str(payload["session_id"]),
                )
                self._send_json(HTTPStatus.OK, report.to_dict())
            elif path == "/api/v1/handover/reviews":
                result = orch.submit_handover_correction(
                    audit_id=str(payload["audit_id"]),
                    overturned_verdict=str(payload["overturned_verdict"]),
                    reason=str(payload.get("reason", "")),
                    reviewer_id=str(payload.get("reviewer_id", "REVIEWER")),
                    correction_id=payload.get("correction_id"),
                )
                self._send_json(HTTPStatus.OK, result.to_dict())
            elif path == "/api/v1/handover/reviews/withdraw":
                result = orch.withdraw_handover_correction(
                    correction_id=str(payload["correction_id"]),
                )
                self._send_json(HTTPStatus.OK, result.to_dict())
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "path": path})
        except (DependencyCycleError, PipelineCycleError) as err:
            self._send_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {"error": "dependency_cycle", "detail": str(err), "cycle_path": err.cycle_path},
            )
        except (StaleClearanceVersionError, StaleAuditRevisionError) as err:
            self._send_json(
                HTTPStatus.CONFLICT,
                {"error": "stale_version_conflict", "detail": str(err)},
            )
        except (KeyError, ValueError, json.JSONDecodeError) as err:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "bad_request", "detail": str(err)},
            )
        except Exception as err:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "internal_error", "detail": str(err)},
            )

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        orch = self.server.orchestrator
        try:
            payload = self._read_json_body()
            if path == "/api/v1/clearances/update":
                request = ClearanceUpdateRequest(
                    engineer_id=str(payload["engineer_id"]),
                    fab_line=str(payload["fab_line"]),
                    clearance_level=str(payload["clearance_level"]),
                    allowed_stations=tuple(payload.get("allowed_stations", ())),
                    approved_by=str(payload.get("approved_by", "API-ADMIN")),
                    approved_at=str(payload.get("approved_at", "2026-12-03T00:00:00Z")),
                    expected_version=int(payload["expected_version"]),
                    role=payload.get("role"),
                    engineer_name=payload.get("engineer_name"),
                )
                result = orch.update_clearance_grant(request)
                self._send_json(HTTPStatus.OK, result)
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "path": path})
        except StaleClearanceVersionError as err:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "stale_version_conflict",
                    "detail": str(err),
                    "expected_version": err.expected_version,
                    "current_version": err.current_version,
                },
            )
        except (KeyError, ValueError, json.JSONDecodeError) as err:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "bad_request", "detail": str(err)},
            )


def create_http_server(
    orchestrator: FactorySopRagOrchestrator,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> FactorySopRagHttpServer:
    return FactorySopRagHttpServer((host, port), orchestrator)
