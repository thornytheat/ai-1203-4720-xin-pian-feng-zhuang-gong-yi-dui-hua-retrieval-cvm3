from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from factory_sop_rag.fab_qa_audit_store.contracts import FabQaAuditRecord
from factory_sop_rag.handover_scorecard.contracts import (
    CORRECTION_STATUS_ACTIVE,
    CORRECTION_STATUS_WITHDRAWN,
    REPORT_STATUS_ADOPTABLE,
    REPORT_STATUS_SUSPENDED,
    SCORING_RULE_ID,
    VALID_VERDICTS,
    VERDICT_CREDITED,
    VERDICT_NO_CREDIT,
    CorrectionApplyResult,
    CorrectionWithdrawResult,
    HandoverReport,
    ReviewCorrection,
    ScoredJudgment,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HandoverScorecardService:
    """交班检索评测成绩发布与迟到复核更正裁定的 SQLite WAL 持久化服务。

    - 发布按 ``publish_key`` 幂等：重试返回原报告，绝不新增报告或重新计分，
      即使复核更正已在重试前登记。
    - 复核更正登记后由服务统一裁定哪些报告暂停采用；未受影响的报告成绩
      交班仍可继续采用。
    - 更正撤回后按剩余生效更正重新裁定曾暂停的报告能否恢复采用。
    - 原报告与判分依据始终可查，与报告当前状态无关。
    """

    def __init__(self, db_path: str | Path, min_calibrated_confidence: float = 0.52) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.min_calibrated_confidence = float(min_calibrated_confidence)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS handover_reports (
                    report_id TEXT PRIMARY KEY,
                    publish_key TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    scoring_rule_id TEXT NOT NULL,
                    judgments_json TEXT NOT NULL,
                    credited_count INTEGER NOT NULL,
                    total_count INTEGER NOT NULL,
                    aggregate_score REAL NOT NULL,
                    suspended_reason TEXT NOT NULL DEFAULT '',
                    active_correction_ids_json TEXT NOT NULL DEFAULT '[]',
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_handover_reports_session
                ON handover_reports (session_id, created_at);

                CREATE TABLE IF NOT EXISTS review_corrections (
                    correction_id TEXT PRIMARY KEY,
                    audit_id TEXT NOT NULL,
                    overturned_verdict TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    reviewer_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    submitted_at TEXT NOT NULL,
                    withdrawn_at TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_review_corrections_audit
                ON review_corrections (audit_id, status);
                """
            )

    # ------------------------------------------------------------------
    # 计分规则 handover_retrieval_v1
    # ------------------------------------------------------------------
    def _score_record(self, record: FabQaAuditRecord) -> ScoredJudgment:
        answered = record.answer_status == "ANSWERED"
        invalidated = tuple(record.invalidated_clause_ids)
        confidence = float(record.calibrated_confidence)
        credited = (
            answered
            and not invalidated
            and confidence >= self.min_calibrated_confidence
        )
        verdict = VERDICT_CREDITED if credited else VERDICT_NO_CREDIT
        score = round(confidence, 6) if credited else 0.0
        basis = {
            "rule_id": SCORING_RULE_ID,
            "answer_status": record.answer_status,
            "calibrated_confidence": round(confidence, 6),
            "min_calibrated_confidence": round(self.min_calibrated_confidence, 6),
            "invalidated_clause_ids": list(invalidated),
            "credited": credited,
        }
        return ScoredJudgment(
            audit_id=record.audit_id,
            verdict=verdict,
            retrieval_score=score,
            basis=basis,
        )

    # ------------------------------------------------------------------
    # 发布（幂等）
    # ------------------------------------------------------------------
    def publish_report(
        self,
        publish_key: str,
        session_id: str,
        audit_records: Sequence[FabQaAuditRecord],
    ) -> HandoverReport:
        key = str(publish_key).strip()
        if not key:
            raise ValueError("publish_key is required")
        sid = str(session_id).strip()
        if not sid:
            raise ValueError("session_id is required")
        with self._connect() as conn:
            existing = self._fetch_report_by_key(conn, key)
            if existing is not None:
                # 幂等重试：即使复核已在此前更新，也只返回原报告，不新增、不重算。
                return existing
            records = list(audit_records)
            if not records:
                raise ValueError(f"no audit records found for session: {sid}")
            judgments = tuple(self._score_record(item) for item in records)
            credited_count = sum(1 for item in judgments if item.verdict == VERDICT_CREDITED)
            aggregate = round(
                sum(item.retrieval_score for item in judgments) / len(judgments), 6
            )
            report_id = f"RPT-{uuid.uuid4().hex[:12].upper()}"
            conn.execute(
                """
                INSERT INTO handover_reports (
                    report_id, publish_key, session_id, status, scoring_rule_id,
                    judgments_json, credited_count, total_count, aggregate_score,
                    suspended_reason, active_correction_ids_json, revision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    key,
                    sid,
                    REPORT_STATUS_ADOPTABLE,
                    SCORING_RULE_ID,
                    json.dumps([item.to_dict() for item in judgments], ensure_ascii=False),
                    credited_count,
                    len(judgments),
                    aggregate,
                    "",
                    "[]",
                    1,
                    _utc_now_iso(),
                ),
            )
            # 若迟到复核先于发布登记，新报告立即按既有生效更正裁定。
            self._readjudicate_locked(conn)
            report = self._fetch_report(conn, report_id)
        assert report is not None
        return report

    # ------------------------------------------------------------------
    # 复核更正登记与撤回
    # ------------------------------------------------------------------
    def submit_correction(
        self,
        audit_id: str,
        overturned_verdict: str,
        reason: str,
        reviewer_id: str,
        correction_id: str | None = None,
    ) -> CorrectionApplyResult:
        target_audit = str(audit_id).strip()
        if not target_audit:
            raise ValueError("audit_id is required")
        verdict = str(overturned_verdict).strip()
        if verdict not in VALID_VERDICTS:
            raise ValueError(
                f"overturned_verdict must be one of {VALID_VERDICTS}, got: {verdict!r}"
            )
        with self._connect() as conn:
            cid = str(correction_id).strip() if correction_id else ""
            if cid:
                prior = self._fetch_correction(conn, cid)
                if prior is not None:
                    # 更正登记幂等：同一 correction_id 重复提交不重复计更正。
                    return self._build_apply_result(conn, prior)
            cid = cid or f"COR-{uuid.uuid4().hex[:12].upper()}"
            conn.execute(
                """
                INSERT INTO review_corrections (
                    correction_id, audit_id, overturned_verdict, reason,
                    reviewer_id, status, submitted_at, withdrawn_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    target_audit,
                    verdict,
                    str(reason).strip(),
                    str(reviewer_id).strip() or "REVIEWER",
                    CORRECTION_STATUS_ACTIVE,
                    _utc_now_iso(),
                    "",
                ),
            )
            self._readjudicate_locked(conn)
            correction = self._fetch_correction(conn, cid)
            assert correction is not None
            return self._build_apply_result(conn, correction)

    def withdraw_correction(self, correction_id: str) -> CorrectionWithdrawResult:
        cid = str(correction_id).strip()
        if not cid:
            raise ValueError("correction_id is required")
        with self._connect() as conn:
            correction = self._fetch_correction(conn, cid)
            if correction is None:
                raise KeyError(f"Review correction not found: {cid}")
            suspended_before = self._suspended_report_ids(conn)
            if correction.status != CORRECTION_STATUS_WITHDRAWN:
                conn.execute(
                    """
                    UPDATE review_corrections
                    SET status = ?, withdrawn_at = ?
                    WHERE correction_id = ?
                    """,
                    (CORRECTION_STATUS_WITHDRAWN, _utc_now_iso(), cid),
                )
            # 按剩余生效更正重新裁定曾暂停的报告。
            self._readjudicate_locked(conn)
            suspended_after = self._suspended_report_ids(conn)
            reinstated = tuple(sorted(suspended_before - suspended_after))
            updated = self._fetch_correction(conn, cid)
            assert updated is not None
            return CorrectionWithdrawResult(
                correction=updated,
                reinstated_report_ids=reinstated,
                still_suspended_report_ids=tuple(sorted(suspended_after)),
            )

    # ------------------------------------------------------------------
    # 查询（原报告与判分依据照旧可查）
    # ------------------------------------------------------------------
    def get_report(self, report_id: str) -> HandoverReport | None:
        with self._connect() as conn:
            return self._fetch_report(conn, str(report_id).strip())

    def list_reports(self, session_id: str | None = None) -> list[HandoverReport]:
        with self._connect() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM handover_reports WHERE session_id = ? ORDER BY rowid ASC",
                    (session_id.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM handover_reports ORDER BY rowid ASC"
                ).fetchall()
        return [self._row_to_report(row) for row in rows]

    def list_corrections(self, audit_id: str | None = None) -> list[ReviewCorrection]:
        with self._connect() as conn:
            if audit_id:
                rows = conn.execute(
                    "SELECT * FROM review_corrections WHERE audit_id = ? ORDER BY rowid ASC",
                    (audit_id.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM review_corrections ORDER BY rowid ASC"
                ).fetchall()
        return [self._row_to_correction(row) for row in rows]

    def build_handover_export(self, session_id: str | None = None) -> dict[str, Any]:
        """构造审计导出附带的交班成绩区段：仅可采用报告给出成绩。"""
        reports = self.list_reports(session_id=session_id)
        adoptable = [item for item in reports if item.status == REPORT_STATUS_ADOPTABLE]
        suspended = [item for item in reports if item.status == REPORT_STATUS_SUSPENDED]
        return {
            "session_filter": session_id,
            "generated_at": _utc_now_iso(),
            "adoptable_report_count": len(adoptable),
            "suspended_report_count": len(suspended),
            "adoptable_scores": [
                {
                    "report_id": item.report_id,
                    "publish_key": item.publish_key,
                    "session_id": item.session_id,
                    "scoring_rule_id": item.scoring_rule_id,
                    "aggregate_score": round(item.aggregate_score, 6),
                    "credited_count": item.credited_count,
                    "total_count": item.total_count,
                    "entries": [judgment.to_dict() for judgment in item.judgments],
                }
                for item in adoptable
            ],
            "suspended_reports": [
                {
                    "report_id": item.report_id,
                    "publish_key": item.publish_key,
                    "session_id": item.session_id,
                    "suspended_reason": item.suspended_reason,
                    "active_correction_ids": list(item.active_correction_ids),
                }
                for item in suspended
            ],
        }

    # ------------------------------------------------------------------
    # 内部：统一裁定
    # ------------------------------------------------------------------
    def _readjudicate_locked(self, conn: sqlite3.Connection) -> None:
        active = [
            self._row_to_correction(row)
            for row in conn.execute(
                "SELECT * FROM review_corrections WHERE status = ? ORDER BY rowid ASC",
                (CORRECTION_STATUS_ACTIVE,),
            ).fetchall()
        ]
        report_rows = conn.execute(
            "SELECT * FROM handover_reports ORDER BY rowid ASC"
        ).fetchall()
        for row in report_rows:
            judgments = json.loads(str(row["judgments_json"]))
            matched = sorted(
                correction.correction_id
                for correction in active
                if any(
                    judgment.get("audit_id") == correction.audit_id
                    and judgment.get("verdict") == correction.overturned_verdict
                    for judgment in judgments
                )
            )
            desired_status = (
                REPORT_STATUS_SUSPENDED if matched else REPORT_STATUS_ADOPTABLE
            )
            reason = ""
            if matched:
                details = "; ".join(
                    f"{correction.correction_id} 推翻审计 {correction.audit_id} 的 "
                    f"{correction.overturned_verdict} 判定（{correction.reason or '无说明'}）"
                    for correction in active
                    if correction.correction_id in matched
                )
                reason = f"复核更正推翻已计分判定: {details}"
            current_ids = tuple(json.loads(str(row["active_correction_ids_json"])))
            if str(row["status"]) != desired_status or current_ids != tuple(matched):
                conn.execute(
                    """
                    UPDATE handover_reports
                    SET status = ?, suspended_reason = ?, active_correction_ids_json = ?,
                        revision = revision + 1
                    WHERE report_id = ?
                    """,
                    (
                        desired_status,
                        reason,
                        json.dumps(matched, ensure_ascii=False),
                        str(row["report_id"]),
                    ),
                )

    def _build_apply_result(
        self, conn: sqlite3.Connection, correction: ReviewCorrection
    ) -> CorrectionApplyResult:
        affected: list[str] = []
        suspended: list[str] = []
        adoptable: list[str] = []
        for row in conn.execute(
            "SELECT * FROM handover_reports ORDER BY rowid ASC"
        ).fetchall():
            report = self._row_to_report(row)
            if correction.status == CORRECTION_STATUS_ACTIVE and any(
                judgment.audit_id == correction.audit_id
                and judgment.verdict == correction.overturned_verdict
                for judgment in report.judgments
            ):
                affected.append(report.report_id)
            if report.status == REPORT_STATUS_SUSPENDED:
                suspended.append(report.report_id)
            else:
                adoptable.append(report.report_id)
        return CorrectionApplyResult(
            correction=correction,
            affected_report_ids=tuple(affected),
            suspended_report_ids=tuple(sorted(suspended)),
            adoptable_report_ids=tuple(sorted(adoptable)),
        )

    def _suspended_report_ids(self, conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute(
            "SELECT report_id FROM handover_reports WHERE status = ?",
            (REPORT_STATUS_SUSPENDED,),
        ).fetchall()
        return {str(row["report_id"]) for row in rows}

    # ------------------------------------------------------------------
    # 内部：行映射
    # ------------------------------------------------------------------
    def _fetch_report(
        self, conn: sqlite3.Connection, report_id: str
    ) -> HandoverReport | None:
        row = conn.execute(
            "SELECT * FROM handover_reports WHERE report_id = ?", (report_id,)
        ).fetchone()
        return self._row_to_report(row) if row is not None else None

    def _fetch_report_by_key(
        self, conn: sqlite3.Connection, publish_key: str
    ) -> HandoverReport | None:
        row = conn.execute(
            "SELECT * FROM handover_reports WHERE publish_key = ?", (publish_key,)
        ).fetchone()
        return self._row_to_report(row) if row is not None else None

    def _fetch_correction(
        self, conn: sqlite3.Connection, correction_id: str
    ) -> ReviewCorrection | None:
        row = conn.execute(
            "SELECT * FROM review_corrections WHERE correction_id = ?", (correction_id,)
        ).fetchone()
        return self._row_to_correction(row) if row is not None else None

    def _row_to_report(self, row: sqlite3.Row) -> HandoverReport:
        judgments = tuple(
            ScoredJudgment(
                audit_id=str(item["audit_id"]),
                verdict=str(item["verdict"]),
                retrieval_score=float(item["retrieval_score"]),
                basis=dict(item.get("basis") or {}),
            )
            for item in json.loads(str(row["judgments_json"]))
        )
        return HandoverReport(
            report_id=str(row["report_id"]),
            publish_key=str(row["publish_key"]),
            session_id=str(row["session_id"]),
            status=str(row["status"]),
            scoring_rule_id=str(row["scoring_rule_id"]),
            judgments=judgments,
            credited_count=int(row["credited_count"]),
            total_count=int(row["total_count"]),
            aggregate_score=float(row["aggregate_score"]),
            suspended_reason=str(row["suspended_reason"]),
            active_correction_ids=tuple(json.loads(str(row["active_correction_ids_json"]))),
            revision=int(row["revision"]),
            created_at=str(row["created_at"]),
        )

    def _row_to_correction(self, row: sqlite3.Row) -> ReviewCorrection:
        return ReviewCorrection(
            correction_id=str(row["correction_id"]),
            audit_id=str(row["audit_id"]),
            overturned_verdict=str(row["overturned_verdict"]),
            reason=str(row["reason"]),
            reviewer_id=str(row["reviewer_id"]),
            status=str(row["status"]),
            submitted_at=str(row["submitted_at"]),
            withdrawn_at=str(row["withdrawn_at"]),
        )
