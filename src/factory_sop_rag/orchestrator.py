from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from factory_sop_rag.config import RuntimeSettings, load_runtime_settings
from factory_sop_rag.ecn_document_ledger import (
    EcnActivationResult,
    EcnDocumentLedgerService,
)
from factory_sop_rag.ecn_invalidation_gate import (
    EcnInvalidationGateService,
    InvalidationCheckResult,
)
from factory_sop_rag.fab_clearance_matrix import (
    ClearanceBatchImportReport,
    ClearanceUpdateRequest,
    FabClearanceMatrixService,
)
from factory_sop_rag.fab_qa_audit_store import (
    AuditExportReceipt,
    FabQaAuditStoreService,
)
from factory_sop_rag.handover_scorecard import (
    CorrectionApplyResult,
    CorrectionWithdrawResult,
    HandoverReport,
    HandoverScorecardService,
)
from factory_sop_rag.shift_dialog_rewriter import (
    DialogTurn,
    ShiftDialogRewriterService,
)
from factory_sop_rag.sop_chunk_searcher import SopChunkSearcherService
from factory_sop_rag.step_citation_composer import StepCitationComposerService


class FactorySopRagOrchestrator:
    """End-to-end coordinator wiring M1..M8 for chip packaging SOP dialog RAG."""

    def __init__(self, settings: RuntimeSettings | None = None) -> None:
        self.settings = settings or load_runtime_settings()
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        ret_cfg = self.settings.retrieval_policy
        cal_cfg = self.settings.calibration_policy

        self.clearance_service = FabClearanceMatrixService(
            db_path=self.settings.clearance_db_path,
            conflict_policy=ret_cfg.conflict_resolution_policy,
        )
        self.ledger_service = EcnDocumentLedgerService(
            db_path=self.settings.ecn_ledger_db_path,
        )
        self.rewriter_service = ShiftDialogRewriterService()
        self.searcher_service = SopChunkSearcherService(
            rrf_k=ret_cfg.rrf_k,
            bm25_k1=ret_cfg.bm25_k1,
            bm25_b=ret_cfg.bm25_b,
            channel_weights=ret_cfg.channel_weights,
            ips_position_gamma=ret_cfg.ips_position_gamma,
            ips_min_propensity=ret_cfg.ips_min_propensity,
            min_authorized_score=ret_cfg.min_authorized_score,
        )
        self.invalidation_gate = EcnInvalidationGateService(
            code_version=ret_cfg.code_version,
            max_entries=ret_cfg.cache_max_entries,
            ttl_seconds=ret_cfg.cache_ttl_seconds,
        )
        self.composer_service = StepCitationComposerService(
            temperature=cal_cfg.temperature,
            min_calibrated_confidence=cal_cfg.min_calibrated_confidence,
            ood_energy_threshold=cal_cfg.ood_energy_threshold,
            min_domain_token_ratio=cal_cfg.min_domain_token_ratio,
            max_steps_per_answer=cal_cfg.max_steps_per_answer,
            domain_keywords=cal_cfg.domain_keywords,
        )
        self.audit_store = FabQaAuditStoreService(db_path=self.settings.audit_db_path)
        self.scorecard_service = HandoverScorecardService(
            db_path=self.settings.scorecard_db_path,
            min_calibrated_confidence=cal_cfg.min_calibrated_confidence,
        )
        self._policy_override: dict[str, Any] = {}

    def bootstrap_sample_workspace(self, sample_dir: str | Path | None = None) -> dict[str, Any]:
        base = Path(sample_dir) if sample_dir else (self.settings.project_root / "sample_data")
        clean_clearances = json.loads(
            (base / "fab_clearances_clean.json").read_text(encoding="utf-8")
        )
        corpus_payload = json.loads(
            (base / "ecn_sop_corpus.json").read_text(encoding="utf-8")
        )
        clearance_report = self.clearance_service.import_batch(
            batch_id=str(clean_clearances["batch_id"]),
            raw_records=clean_clearances["records"],
        )
        ecns = self.ledger_service.register_ecns(corpus_payload["ecns"])
        docs = self.ledger_service.register_documents(corpus_payload["documents"])
        return {
            "clearance_import": clearance_report.to_dict(),
            "registered_ecn_count": len(ecns),
            "registered_doc_count": len(docs),
            "ecn_epoch_digest": self.ledger_service.compute_ecn_epoch_digest(),
            "clearance_epoch": self.clearance_service.compute_clearance_epoch(),
        }

    def import_clearance_payload(self, payload: dict[str, Any]) -> ClearanceBatchImportReport:
        return self.clearance_service.import_batch(
            batch_id=str(payload.get("batch_id", "MANUAL-BATCH")),
            raw_records=payload.get("records", ()),
            stale_updates=payload.get("stale_updates", ()),
        )

    def update_clearance_grant(self, request: ClearanceUpdateRequest) -> dict[str, Any]:
        updated = self.clearance_service.update_grant_with_lock(request)
        return {
            "grant": updated.to_dict(),
            "clearance_epoch": self.clearance_service.compute_clearance_epoch(),
        }

    def apply_ecn_change(
        self,
        ecn_payload: dict[str, Any],
        replacement_documents: Sequence[dict[str, Any]] = (),
    ) -> EcnActivationResult:
        return self.ledger_service.activate_ecn(
            ecn_payload=ecn_payload,
            replacement_documents=replacement_documents,
        )

    def update_runtime_policy_override(self, overrides: dict[str, Any]) -> dict[str, Any]:
        self._policy_override.update(overrides)
        if "rrf_k" in overrides:
            self.searcher_service.rrf_k = max(1, int(overrides["rrf_k"]))
        if "ips_position_gamma" in overrides:
            self.searcher_service.ips_position_gamma = float(overrides["ips_position_gamma"])
        if "temperature" in overrides:
            self.composer_service.temperature = max(0.1, float(overrides["temperature"]))
        return self._effective_policy_payload()

    def _effective_policy_payload(self) -> dict[str, Any]:
        base = self.settings.combined_policy_payload()
        if self._policy_override:
            base["runtime_override"] = dict(sorted(self._policy_override.items()))
        return base

    def check_session_invalidation(self, session_id: str) -> InvalidationCheckResult:
        prior_refs = self.audit_store.get_latest_session_citations(session_id)
        all_clauses = self.ledger_service.list_clauses(only_active=False)
        epoch_digest = self.ledger_service.compute_ecn_epoch_digest()
        return self.invalidation_gate.inspect_session_citations(
            prior_citations=prior_refs,
            all_clauses=all_clauses,
            ecn_epoch_digest=epoch_digest,
        )

    def answer_shift_query(
        self,
        engineer_id: str,
        fab_line: str,
        session_id: str,
        utterance: str,
        history: Sequence[DialogTurn | dict[str, str]] = (),
        top_k: int | None = None,
    ) -> dict[str, Any]:
        rewritten = self.rewriter_service.rewrite(
            current_utterance=utterance,
            history=history,
            fallback_fab_line=fab_line,
        )
        clearance = self.clearance_service.evaluate_access(
            engineer_id=engineer_id,
            fab_line=fab_line,
            required_clearance="L1_PUBLIC",
        )
        all_clauses = self.ledger_service.list_clauses(only_active=False)
        ecn_epoch = self.ledger_service.compute_ecn_epoch_digest()
        clearance_epoch = self.clearance_service.compute_clearance_epoch()

        invalidation = self.check_session_invalidation(session_id)
        cache_key = self.invalidation_gate.build_cache_key(
            config_payload=self._effective_policy_payload(),
            clearance_epoch=clearance_epoch,
            ecn_epoch_digest=ecn_epoch,
            query_fingerprint=rewritten.query_fingerprint,
        )
        cache_lookup = self.invalidation_gate.lookup_cache(
            engineer_id=engineer_id,
            fab_line=fab_line,
            cache_key=cache_key,
        )

        if cache_lookup.cached_result is not None and not invalidation.requires_re_retrieval:
            search_result = cache_lookup.cached_result
        else:
            search_result = self.searcher_service.search(
                rewritten=rewritten,
                all_clauses=all_clauses,
                clearance=clearance,
                top_k=top_k or self.settings.retrieval_policy.top_k,
            )
            self.invalidation_gate.store_cache(
                engineer_id=engineer_id,
                fab_line=fab_line,
                cache_key=cache_key,
                result=search_result,
            )

        composed = self.composer_service.compose(
            rewritten=rewritten,
            search_result=search_result,
            invalidation=invalidation,
        )
        audit_record = self.audit_store.record_turn(
            session_id=session_id,
            clearance=clearance,
            ecn_epoch_digest=ecn_epoch,
            cache_lookup=cache_lookup,
            original_utterance=utterance,
            rewritten_query=rewritten.rewritten_query,
            answer=composed,
            invalidation=invalidation,
        )
        return {
            "audit_id": audit_record.audit_id,
            "session_id": session_id,
            "clearance": clearance.to_dict(),
            "ecn_epoch_digest": ecn_epoch,
            "invalidation": invalidation.to_dict(),
            "cache": cache_lookup.to_dict(),
            "rewrite": rewritten.to_dict(),
            "retrieval": search_result.to_dict(),
            "answer": composed.to_dict(),
        }

    def publish_handover_report(self, publish_key: str, session_id: str) -> HandoverReport:
        """幂等发布交班可采用的检索评测成绩报告（重试不新增报告）。"""
        records = self.audit_store.list_records(session_id=session_id)
        return self.scorecard_service.publish_report(
            publish_key=publish_key,
            session_id=session_id,
            audit_records=records,
        )

    def submit_handover_correction(
        self,
        audit_id: str,
        overturned_verdict: str,
        reason: str,
        reviewer_id: str,
        correction_id: str | None = None,
    ) -> CorrectionApplyResult:
        """登记迟到复核更正，由服务裁定哪些报告暂停采用。"""
        return self.scorecard_service.submit_correction(
            audit_id=audit_id,
            overturned_verdict=overturned_verdict,
            reason=reason,
            reviewer_id=reviewer_id,
            correction_id=correction_id,
        )

    def withdraw_handover_correction(self, correction_id: str) -> CorrectionWithdrawResult:
        """撤回复核更正，曾暂停的报告按剩余生效更正重新裁定。"""
        return self.scorecard_service.withdraw_correction(correction_id)

    def export_audit_snapshot(
        self,
        output_path: str | Path,
        session_id: str | None = None,
    ) -> AuditExportReceipt:
        handover_section = self.scorecard_service.build_handover_export(
            session_id=session_id
        )
        return self.audit_store.export_atomic_json(
            output_path=output_path,
            session_id=session_id,
            extra_sections={"handover_scores": handover_section},
        )

    def health_summary(self) -> dict[str, Any]:
        snapshot = self.ledger_service.snapshot()
        handover_reports = self.scorecard_service.list_reports()
        return {
            "status": "ok",
            "service": "factory_sop_rag",
            "code_version": self.settings.retrieval_policy.code_version,
            "clearance_grants": len(self.clearance_service.list_grants()),
            "clearance_conflicts": len(self.clearance_service.list_conflicts()),
            "ecn_epoch_digest": snapshot.ecn_epoch_digest,
            "active_ecns": len(snapshot.active_ecn_ids),
            "active_docs": len(snapshot.active_doc_refs),
            "audit_records": len(self.audit_store.list_records()),
            "handover_reports": len(handover_reports),
            "handover_reports_suspended": sum(
                1 for item in handover_reports if item.status == "SUSPENDED"
            ),
        }
