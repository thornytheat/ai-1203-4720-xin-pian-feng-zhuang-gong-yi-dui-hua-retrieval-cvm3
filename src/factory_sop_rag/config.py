from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RetrievalPolicyConfig:
    code_version: str
    fusion_mode: str
    rrf_k: int
    bm25_k1: float
    bm25_b: float
    channel_weights: dict[str, float]
    ips_position_gamma: float
    ips_min_propensity: float
    top_k: int
    min_authorized_score: float
    conflict_resolution_policy: str
    cache_max_entries: int
    cache_ttl_seconds: int

    def to_hashable_dict(self) -> dict[str, Any]:
        return {
            "code_version": self.code_version,
            "fusion_mode": self.fusion_mode,
            "rrf_k": self.rrf_k,
            "bm25_k1": self.bm25_k1,
            "bm25_b": self.bm25_b,
            "channel_weights": dict(sorted(self.channel_weights.items())),
            "ips_position_gamma": self.ips_position_gamma,
            "ips_min_propensity": self.ips_min_propensity,
            "top_k": self.top_k,
            "min_authorized_score": self.min_authorized_score,
            "conflict_resolution_policy": self.conflict_resolution_policy,
        }


@dataclass(frozen=True)
class CalibrationPolicyConfig:
    temperature: float
    min_calibrated_confidence: float
    ood_energy_threshold: float
    min_domain_token_ratio: float
    ece_num_bins: int
    max_steps_per_answer: int
    require_active_ecn_anchor: bool
    abstain_on_empty_evidence: bool
    domain_keywords: tuple[str, ...]

    def to_hashable_dict(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "min_calibrated_confidence": self.min_calibrated_confidence,
            "ood_energy_threshold": self.ood_energy_threshold,
            "min_domain_token_ratio": self.min_domain_token_ratio,
            "ece_num_bins": self.ece_num_bins,
            "max_steps_per_answer": self.max_steps_per_answer,
            "require_active_ecn_anchor": self.require_active_ecn_anchor,
            "abstain_on_empty_evidence": self.abstain_on_empty_evidence,
        }


@dataclass(frozen=True)
class RuntimeSettings:
    project_root: Path
    data_dir: Path
    host: str
    port: int
    retrieval_policy: RetrievalPolicyConfig
    calibration_policy: CalibrationPolicyConfig

    @property
    def clearance_db_path(self) -> Path:
        return self.data_dir / "clearance_matrix.sqlite3"

    @property
    def ecn_ledger_db_path(self) -> Path:
        return self.data_dir / "ecn_document_ledger.sqlite3"

    @property
    def audit_db_path(self) -> Path:
        return self.data_dir / "fab_qa_audit.sqlite3"

    @property
    def scorecard_db_path(self) -> Path:
        return self.data_dir / "handover_scorecard.sqlite3"

    def combined_policy_payload(self) -> dict[str, Any]:
        return {
            "retrieval": self.retrieval_policy.to_hashable_dict(),
            "calibration": self.calibration_policy.to_hashable_dict(),
        }


def _resolve_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _read_json_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in config file: {path}")
    return data


def load_runtime_settings(
    data_dir: str | Path | None = None,
    retrieval_config_path: str | Path | None = None,
    calibration_config_path: str | Path | None = None,
) -> RuntimeSettings:
    project_root = _resolve_project_root()
    resolved_data_dir = Path(
        data_dir or os.environ.get("FAB_RAG_DATA_DIR") or (project_root / "runtime_data")
    )
    resolved_retrieval = Path(
        retrieval_config_path
        or os.environ.get("FAB_RAG_RETRIEVAL_CONFIG")
        or (project_root / "configs" / "retrieval_policy.json")
    )
    resolved_calibration = Path(
        calibration_config_path
        or os.environ.get("FAB_RAG_CALIBRATION_CONFIG")
        or (project_root / "configs" / "calibration_policy.json")
    )

    raw_ret = _read_json_file(resolved_retrieval)
    raw_cal = _read_json_file(resolved_calibration)

    code_version = os.environ.get("FAB_RAG_CODE_VERSION") or str(raw_ret.get("code_version", "0.1.0"))
    weights_raw = raw_ret.get("channel_weights") or {}
    retrieval_policy = RetrievalPolicyConfig(
        code_version=code_version,
        fusion_mode=str(raw_ret.get("fusion_mode", "rrf_quantile")),
        rrf_k=int(raw_ret.get("rrf_k", 45)),
        bm25_k1=float(raw_ret.get("bm25_k1", 1.35)),
        bm25_b=float(raw_ret.get("bm25_b", 0.72)),
        channel_weights={str(key): float(val) for key, val in weights_raw.items()},
        ips_position_gamma=float(raw_ret.get("ips_position_gamma", 0.65)),
        ips_min_propensity=float(raw_ret.get("ips_min_propensity", 0.12)),
        top_k=int(raw_ret.get("top_k", 5)),
        min_authorized_score=float(raw_ret.get("min_authorized_score", 0.08)),
        conflict_resolution_policy=str(
            raw_ret.get("conflict_resolution_policy", "least_privilege_latest_approval")
        ),
        cache_max_entries=int(raw_ret.get("cache_max_entries", 256)),
        cache_ttl_seconds=int(raw_ret.get("cache_ttl_seconds", 3600)),
    )

    calibration_policy = CalibrationPolicyConfig(
        temperature=float(raw_cal.get("temperature", 1.85)),
        min_calibrated_confidence=float(raw_cal.get("min_calibrated_confidence", 0.52)),
        ood_energy_threshold=float(raw_cal.get("ood_energy_threshold", -0.35)),
        min_domain_token_ratio=float(raw_cal.get("min_domain_token_ratio", 0.18)),
        ece_num_bins=int(raw_cal.get("ece_num_bins", 10)),
        max_steps_per_answer=int(raw_cal.get("max_steps_per_answer", 4)),
        require_active_ecn_anchor=bool(raw_cal.get("require_active_ecn_anchor", True)),
        abstain_on_empty_evidence=bool(raw_cal.get("abstain_on_empty_evidence", True)),
        domain_keywords=tuple(str(item) for item in raw_cal.get("domain_keywords", ())),
    )

    host = os.environ.get("FAB_RAG_HOST", "0.0.0.0")
    port = int(os.environ.get("FAB_RAG_PORT", "8000"))
    return RuntimeSettings(
        project_root=project_root,
        data_dir=resolved_data_dir,
        host=host,
        port=port,
        retrieval_policy=retrieval_policy,
        calibration_policy=calibration_policy,
    )
