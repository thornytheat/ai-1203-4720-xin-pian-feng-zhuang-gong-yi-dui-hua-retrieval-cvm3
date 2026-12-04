from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from factory_sop_rag.config import load_runtime_settings
from factory_sop_rag.ecn_document_ledger import DependencyCycleError
from factory_sop_rag.http_api import create_http_server
from factory_sop_rag.orchestrator import FactorySopRagOrchestrator


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factory-sop-rag",
        description="芯片封装工艺多轮对话检索与 ECN 权限失效核验工具",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="SQLite WAL 与导出目录（默认使用环境变量或 ./runtime_data）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_cmd = subparsers.add_parser("init-sample", help="初始化示例产线权限与 ECN/SOP 台账")
    init_cmd.add_argument("--sample-dir", default=None, help="样例数据目录")

    dirty_cmd = subparsers.add_parser(
        "demo-dirty",
        help="运行脏数据核验：重复键冲突归因、陈旧乐观锁拒绝、ECN 引用环拦截与 OOD 拒识",
    )
    dirty_cmd.add_argument("--sample-dir", default=None, help="样例数据目录")

    ask_cmd = subparsers.add_parser("ask", help="执行一轮值班工程师工艺对话检索")
    ask_cmd.add_argument("--engineer-id", required=True)
    ask_cmd.add_argument("--fab-line", required=True)
    ask_cmd.add_argument("--session-id", default="CLI-SHIFT-01")
    ask_cmd.add_argument("--utterance", required=True)
    ask_cmd.add_argument("--history-json", default="[]")
    ask_cmd.add_argument("--top-k", type=int, default=5)

    ecn_cmd = subparsers.add_parser("apply-pending-ecn", help="激活样例中待生效的 ECN 并核验旧会话失效")
    ecn_cmd.add_argument("--sample-dir", default=None)
    ecn_cmd.add_argument("--session-id", default="SHIFT-20261203-A")

    export_cmd = subparsers.add_parser("export-audit", help="原子导出问答审计台账 JSON（附交班可采用成绩区段）")
    export_cmd.add_argument("--output", required=True)
    export_cmd.add_argument("--session-id", default=None)

    publish_cmd = subparsers.add_parser(
        "publish-handover",
        help="幂等发布交班可采用检索评测成绩报告（同一 publish-key 重试不新增报告）",
    )
    publish_cmd.add_argument("--session-id", required=True)
    publish_cmd.add_argument("--publish-key", required=True)

    correction_cmd = subparsers.add_parser(
        "submit-correction",
        help="登记迟到复核更正，由服务裁定哪些交班报告暂停采用",
    )
    correction_cmd.add_argument("--audit-id", required=True)
    correction_cmd.add_argument(
        "--overturned-verdict", default="CREDITED", choices=["CREDITED", "NO_CREDIT"]
    )
    correction_cmd.add_argument("--reason", default="")
    correction_cmd.add_argument("--reviewer-id", default="CLI-REVIEWER")
    correction_cmd.add_argument("--correction-id", default=None)

    withdraw_cmd = subparsers.add_parser(
        "withdraw-correction",
        help="撤回复核更正，曾暂停报告按剩余生效更正重新裁定",
    )
    withdraw_cmd.add_argument("--correction-id", required=True)

    handover_cmd = subparsers.add_parser(
        "list-handover-reports",
        help="查询交班成绩报告与判分依据（含已暂停报告）",
    )
    handover_cmd.add_argument("--session-id", default=None)

    serve_cmd = subparsers.add_parser("serve", help="启动纯标准库 HTTP API 服务")
    serve_cmd.add_argument("--host", default="0.0.0.0")
    serve_cmd.add_argument("--port", type=int, default=8000)
    serve_cmd.add_argument("--bootstrap-sample", action="store_true")

    return parser


def _run_dirty_demo(orch: FactorySopRagOrchestrator, sample_dir: Path) -> dict[str, Any]:
    bootstrap = orch.bootstrap_sample_workspace(sample_dir)
    dirty_clearances = json.loads(
        (sample_dir / "fab_clearances_dirty.json").read_text(encoding="utf-8")
    )
    dirty_report = orch.import_clearance_payload(dirty_clearances)

    corpus = json.loads((sample_dir / "ecn_sop_corpus.json").read_text(encoding="utf-8"))
    cycle_error: dict[str, Any] = {"detected": False}
    try:
        orch.ledger_service.register_ecns(corpus["dirty_cyclic_ecns"])
    except DependencyCycleError as err:
        cycle_error = {
            "detected": True,
            "cycle_path": err.cycle_path,
            "message": str(err),
        }

    cases = json.loads((sample_dir / "shift_dialogs_cases.json").read_text(encoding="utf-8"))[
        "cases"
    ]
    dialog_outcomes: list[dict[str, Any]] = []
    for case in cases:
        outcome = orch.answer_shift_query(
            engineer_id=case["engineer_id"],
            fab_line=case["fab_line"],
            session_id=case["session_id"],
            utterance=case["current_utterance"],
            history=case.get("history", ()),
        )
        dialog_outcomes.append(
            {
                "case_id": case["case_id"],
                "answer_status": outcome["answer"]["status"],
                "cited_clause_ids": outcome["answer"]["cited_clause_ids"],
                "calibrated_confidence": outcome["answer"]["calibration"]["calibrated_confidence"],
                "abstain_reason": outcome["answer"]["abstain_reason"],
            }
        )
    return {
        "bootstrap": bootstrap,
        "dirty_clearance_import": dirty_report.to_dict(),
        "cyclic_ecn_guard": cycle_error,
        "dialog_cases": dialog_outcomes,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    settings = load_runtime_settings(data_dir=args.data_dir)
    orch = FactorySopRagOrchestrator(settings=settings)

    if args.command == "init-sample":
        result = orch.bootstrap_sample_workspace(args.sample_dir)
        _print_json(result)
        return 0

    if args.command == "demo-dirty":
        base = Path(args.sample_dir) if args.sample_dir else (settings.project_root / "sample_data")
        result = _run_dirty_demo(orch, base)
        _print_json(result)
        return 0

    if args.command == "ask":
        history = json.loads(args.history_json)
        result = orch.answer_shift_query(
            engineer_id=args.engineer_id,
            fab_line=args.fab_line,
            session_id=args.session_id,
            utterance=args.utterance,
            history=history,
            top_k=args.top_k,
        )
        _print_json(result)
        return 0

    if args.command == "apply-pending-ecn":
        base = Path(args.sample_dir) if args.sample_dir else (settings.project_root / "sample_data")
        corpus = json.loads((base / "ecn_sop_corpus.json").read_text(encoding="utf-8"))
        pending = corpus["pending_ecns"][0]
        activation = orch.apply_ecn_change(
            ecn_payload=pending,
            replacement_documents=pending.get("replacement_documents", ()),
        )
        check = orch.check_session_invalidation(args.session_id)
        _print_json({"activation": activation.to_dict(), "session_invalidation": check.to_dict()})
        return 0

    if args.command == "export-audit":
        receipt = orch.export_audit_snapshot(args.output, session_id=args.session_id)
        _print_json(receipt.to_dict())
        return 0

    if args.command == "publish-handover":
        report = orch.publish_handover_report(
            publish_key=args.publish_key,
            session_id=args.session_id,
        )
        _print_json(report.to_dict())
        return 0

    if args.command == "submit-correction":
        result = orch.submit_handover_correction(
            audit_id=args.audit_id,
            overturned_verdict=args.overturned_verdict,
            reason=args.reason,
            reviewer_id=args.reviewer_id,
            correction_id=args.correction_id,
        )
        _print_json(result.to_dict())
        return 0

    if args.command == "withdraw-correction":
        result = orch.withdraw_handover_correction(args.correction_id)
        _print_json(result.to_dict())
        return 0

    if args.command == "list-handover-reports":
        reports = orch.scorecard_service.list_reports(session_id=args.session_id)
        _print_json({"count": len(reports), "reports": [item.to_dict() for item in reports]})
        return 0

    if args.command == "serve":
        if args.bootstrap_sample:
            orch.bootstrap_sample_workspace()
        server = create_http_server(orch, host=args.host, port=args.port)
        print(f"factory_sop_rag listening on http://{args.host}:{args.port}", file=sys.stderr)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2
