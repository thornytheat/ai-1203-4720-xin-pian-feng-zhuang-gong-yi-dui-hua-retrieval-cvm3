from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

STEP_PHASE_ORDER: dict[str, int] = {
    "prepare_check": 1,
    "parameter_limit": 2,
    "abnormal_action": 3,
    "retest_release": 4,
}

STEP_PHASE_LABELS: dict[str, str] = {
    "prepare_check": "准备检查",
    "parameter_limit": "参数核定",
    "abnormal_action": "异常处置",
    "retest_release": "复测放行",
}


@dataclass(frozen=True)
class GroundedStep:
    step_index: int
    step_phase: str
    step_label: str
    anchor: str
    clause_id: str
    doc_ref: str
    ecn_id: str
    station: str
    guidance: str
    calibrated_confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "step_phase": self.step_phase,
            "step_label": self.step_label,
            "anchor": self.anchor,
            "clause_id": self.clause_id,
            "doc_ref": self.doc_ref,
            "ecn_id": self.ecn_id,
            "station": self.station,
            "guidance": self.guidance,
            "calibrated_confidence": round(self.calibrated_confidence, 6),
        }


@dataclass(frozen=True)
class CalibrationDiagnostic:
    temperature: float
    raw_top_confidence: float
    calibrated_confidence: float
    energy_score: float
    domain_token_ratio: float
    ood_rejected: bool
    rejection_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 6),
            "raw_top_confidence": round(self.raw_top_confidence, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "energy_score": round(self.energy_score, 6),
            "domain_token_ratio": round(self.domain_token_ratio, 6),
            "ood_rejected": self.ood_rejected,
            "rejection_reason": self.rejection_reason,
        }


@dataclass(frozen=True)
class ComposedAnswer:
    status: str
    summary: str
    steps: tuple[GroundedStep, ...]
    calibration: CalibrationDiagnostic
    cited_clause_ids: tuple[str, ...] = field(default_factory=tuple)
    invalidated_notice: str = ""
    abstain_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "steps": [step.to_dict() for step in self.steps],
            "calibration": self.calibration.to_dict(),
            "cited_clause_ids": list(self.cited_clause_ids),
            "invalidated_notice": self.invalidated_notice,
            "abstain_reason": self.abstain_reason,
        }
