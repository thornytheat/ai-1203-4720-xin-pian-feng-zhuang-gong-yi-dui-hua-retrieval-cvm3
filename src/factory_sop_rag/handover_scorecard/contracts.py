from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

REPORT_STATUS_ADOPTABLE = "ADOPTABLE"
REPORT_STATUS_SUSPENDED = "SUSPENDED"

CORRECTION_STATUS_ACTIVE = "ACTIVE"
CORRECTION_STATUS_WITHDRAWN = "WITHDRAWN"

VERDICT_CREDITED = "CREDITED"
VERDICT_NO_CREDIT = "NO_CREDIT"
VALID_VERDICTS = (VERDICT_CREDITED, VERDICT_NO_CREDIT)

SCORING_RULE_ID = "handover_retrieval_v1"


@dataclass(frozen=True)
class ScoredJudgment:
    """一条问答审计记录在交班报告中的已计分判定与判分依据。"""

    audit_id: str
    verdict: str
    retrieval_score: float
    basis: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "verdict": self.verdict,
            "retrieval_score": round(self.retrieval_score, 6),
            "basis": dict(self.basis),
        }


@dataclass(frozen=True)
class HandoverReport:
    """一次发布产生的交班检索评测成绩报告（原报告与判分依据持久可查）。"""

    report_id: str
    publish_key: str
    session_id: str
    status: str
    scoring_rule_id: str
    judgments: tuple[ScoredJudgment, ...] = field(default_factory=tuple)
    credited_count: int = 0
    total_count: int = 0
    aggregate_score: float = 0.0
    suspended_reason: str = ""
    active_correction_ids: tuple[str, ...] = field(default_factory=tuple)
    revision: int = 1
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "publish_key": self.publish_key,
            "session_id": self.session_id,
            "status": self.status,
            "scoring_rule_id": self.scoring_rule_id,
            "judgments": [item.to_dict() for item in self.judgments],
            "credited_count": self.credited_count,
            "total_count": self.total_count,
            "aggregate_score": round(self.aggregate_score, 6),
            "suspended_reason": self.suspended_reason,
            "active_correction_ids": list(self.active_correction_ids),
            "revision": self.revision,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ReviewCorrection:
    """迟到复核登记的一条更正，可推翻已计分判定；撤回后不再参与裁定。"""

    correction_id: str
    audit_id: str
    overturned_verdict: str
    reason: str
    reviewer_id: str
    status: str
    submitted_at: str
    withdrawn_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id,
            "audit_id": self.audit_id,
            "overturned_verdict": self.overturned_verdict,
            "reason": self.reason,
            "reviewer_id": self.reviewer_id,
            "status": self.status,
            "submitted_at": self.submitted_at,
            "withdrawn_at": self.withdrawn_at,
        }


@dataclass(frozen=True)
class CorrectionApplyResult:
    """登记复核更正后的裁定结果：哪些报告被暂停采用，哪些成绩仍可采用。"""

    correction: ReviewCorrection
    affected_report_ids: tuple[str, ...] = field(default_factory=tuple)
    suspended_report_ids: tuple[str, ...] = field(default_factory=tuple)
    adoptable_report_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction": self.correction.to_dict(),
            "affected_report_ids": list(self.affected_report_ids),
            "suspended_report_ids": list(self.suspended_report_ids),
            "adoptable_report_ids": list(self.adoptable_report_ids),
        }


@dataclass(frozen=True)
class CorrectionWithdrawResult:
    """撤回更正后的重新裁定结果：恢复采用的报告与仍被暂停的报告。"""

    correction: ReviewCorrection
    reinstated_report_ids: tuple[str, ...] = field(default_factory=tuple)
    still_suspended_report_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction": self.correction.to_dict(),
            "reinstated_report_ids": list(self.reinstated_report_ids),
            "still_suspended_report_ids": list(self.still_suspended_report_ids),
        }
