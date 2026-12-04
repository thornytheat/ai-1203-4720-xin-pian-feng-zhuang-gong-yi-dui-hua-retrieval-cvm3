from __future__ import annotations

import math
from typing import Sequence

from factory_sop_rag.ecn_invalidation_gate.contracts import InvalidationCheckResult
from factory_sop_rag.shift_dialog_rewriter.contracts import RewrittenShiftQuery
from factory_sop_rag.sop_chunk_searcher.contracts import SearchHit, SearchResult
from factory_sop_rag.step_citation_composer.contracts import (
    STEP_PHASE_LABELS,
    STEP_PHASE_ORDER,
    CalibrationDiagnostic,
    ComposedAnswer,
    GroundedStep,
)


def sigmoid(value: float) -> float:
    clamped = max(-40.0, min(40.0, value))
    return 1.0 / (1.0 + math.exp(-clamped))


def compute_ece(
    confidences: Sequence[float],
    correctness: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Expected Calibration Error across equal-width probability bins."""
    total = len(confidences)
    if total == 0 or total != len(correctness):
        return 0.0
    bins = max(1, int(num_bins))
    ece_sum = 0.0
    for bin_idx in range(bins):
        low = bin_idx / bins
        high = (bin_idx + 1) / bins
        indices = [
            idx
            for idx, conf in enumerate(confidences)
            if (low <= conf <= high if bin_idx == bins - 1 else low <= conf < high)
        ]
        if not indices:
            continue
        avg_conf = sum(confidences[idx] for idx in indices) / len(indices)
        avg_acc = sum(correctness[idx] for idx in indices) / len(indices)
        ece_sum += (len(indices) / total) * abs(avg_conf - avg_acc)
    return ece_sum


def fit_temperature_scaler(
    logits: Sequence[float],
    labels: Sequence[int],
    candidate_grid: Sequence[float] | None = None,
) -> tuple[float, float, float]:
    """Fit scalar temperature minimizing binary NLL and return (best_T, raw_ece, cal_ece)."""
    if not logits or len(logits) != len(labels):
        return 1.0, 0.0, 0.0
    grid = list(candidate_grid) if candidate_grid else [
        round(0.4 + step * 0.1, 2) for step in range(1, 47)
    ]
    raw_probs = [sigmoid(val) for val in logits]
    raw_ece = compute_ece(raw_probs, labels)

    best_temp = 1.0
    best_nll = float("inf")
    for temp in grid:
        if temp <= 0.0:
            continue
        nll = 0.0
        for logit, label in zip(logits, labels):
            prob = max(1e-7, min(1.0 - 1e-7, sigmoid(logit / temp)))
            nll -= label * math.log(prob) + (1 - label) * math.log(1.0 - prob)
        if nll < best_nll:
            best_nll = nll
            best_temp = temp

    cal_probs = [sigmoid(val / best_temp) for val in logits]
    cal_ece = compute_ece(cal_probs, labels)
    return best_temp, raw_ece, cal_ece


def compute_energy_score(logits: Sequence[float], temperature: float) -> float:
    """Free-energy OOD score E(x) = -T * log(sum(exp(logit / T))); lower means more in-distribution."""
    if not logits:
        return 5.0
    safe_temp = max(0.1, float(temperature))
    scaled = [val / safe_temp for val in logits]
    max_scaled = max(scaled)
    sum_exp = sum(math.exp(val - max_scaled) for val in scaled)
    return -safe_temp * (max_scaled + math.log(max(1e-12, sum_exp)))


class StepCitationComposerService:
    """Compose step-by-step grounded SOP guidance with temperature scaling and OOD abstention."""

    def __init__(
        self,
        temperature: float = 1.85,
        min_calibrated_confidence: float = 0.52,
        ood_energy_threshold: float = -0.35,
        min_domain_token_ratio: float = 0.18,
        max_steps_per_answer: int = 4,
        domain_keywords: Sequence[str] = (),
    ) -> None:
        self.temperature = max(0.1, float(temperature))
        self.min_calibrated_confidence = float(min_calibrated_confidence)
        self.ood_energy_threshold = float(ood_energy_threshold)
        self.min_domain_token_ratio = float(min_domain_token_ratio)
        self.max_steps_per_answer = max(1, int(max_steps_per_answer))
        self.domain_keywords = tuple(item.strip().lower() for item in domain_keywords if item.strip())

    def compute_domain_token_ratio(self, rewritten: RewrittenShiftQuery) -> float:
        if rewritten.inferred_stations or rewritten.inferred_doc_ids or rewritten.inferred_faults:
            entity_bonus = 0.35
        else:
            entity_bonus = 0.0
        norm_lower = rewritten.rewritten_query.lower()
        tokens = [item.normalized_token for item in rewritten.tokens]
        if not tokens and not norm_lower:
            return 0.0
        matched_tokens = 0
        for token in tokens:
            if any(kw in token or token in kw for kw in self.domain_keywords):
                matched_tokens += 1
        keyword_hits = sum(1 for kw in self.domain_keywords if kw in norm_lower)
        token_ratio = matched_tokens / max(1, len(tokens))
        keyword_ratio = min(1.0, keyword_hits / 3.0) * 0.5
        return min(1.0, max(token_ratio, keyword_ratio) + entity_bonus)

    def _diagnose_calibration(
        self,
        rewritten: RewrittenShiftQuery,
        search_result: SearchResult,
    ) -> CalibrationDiagnostic:
        domain_ratio = self.compute_domain_token_ratio(rewritten)
        logits = [hit.raw_logit for hit in search_result.hits]
        if not logits:
            return CalibrationDiagnostic(
                temperature=self.temperature,
                raw_top_confidence=0.0,
                calibrated_confidence=0.0,
                energy_score=5.0,
                domain_token_ratio=domain_ratio,
                ood_rejected=True,
                rejection_reason="无有效授权依据命中",
            )
        top_logit = logits[0]
        raw_conf = sigmoid(top_logit)
        cal_conf = sigmoid(top_logit / self.temperature)
        energy = compute_energy_score(logits, self.temperature)

        if domain_ratio < self.min_domain_token_ratio:
            return CalibrationDiagnostic(
                temperature=self.temperature,
                raw_top_confidence=raw_conf,
                calibrated_confidence=cal_conf,
                energy_score=energy,
                domain_token_ratio=domain_ratio,
                ood_rejected=True,
                rejection_reason=(
                    f"问题偏离芯片封装工艺域（domain_ratio={domain_ratio:.2f} < "
                    f"{self.min_domain_token_ratio:.2f}）"
                ),
            )
        if energy > self.ood_energy_threshold:
            return CalibrationDiagnostic(
                temperature=self.temperature,
                raw_top_confidence=raw_conf,
                calibrated_confidence=cal_conf,
                energy_score=energy,
                domain_token_ratio=domain_ratio,
                ood_rejected=True,
                rejection_reason=(
                    f"能量分数超出分布内门限（energy={energy:.3f} > "
                    f"{self.ood_energy_threshold:.3f}）"
                ),
            )
        if cal_conf < self.min_calibrated_confidence:
            return CalibrationDiagnostic(
                temperature=self.temperature,
                raw_top_confidence=raw_conf,
                calibrated_confidence=cal_conf,
                energy_score=energy,
                domain_token_ratio=domain_ratio,
                ood_rejected=True,
                rejection_reason=(
                    f"温度校准后置信度不足（cal_conf={cal_conf:.3f} < "
                    f"{self.min_calibrated_confidence:.3f}）"
                ),
            )
        return CalibrationDiagnostic(
            temperature=self.temperature,
            raw_top_confidence=raw_conf,
            calibrated_confidence=cal_conf,
            energy_score=energy,
            domain_token_ratio=domain_ratio,
            ood_rejected=False,
        )

    def _is_restricted_query_blocked(
        self,
        rewritten: RewrittenShiftQuery,
        search_result: SearchResult,
    ) -> bool:
        if search_result.status == "NO_AUTHORIZED_HIT":
            return True
        restricted_hints = ("客户专享", "镀钯铜丝", "机密", "l4", "成形保护气", "0.48l/min")
        query_lower = rewritten.normalized_utterance.lower()
        if search_result.blocked_by_clearance_count > 0 and any(
            hint in query_lower for hint in restricted_hints
        ):
            top_tfidf = search_result.hits[0].scores.tfidf_cosine_raw if search_result.hits else 0.0
            if top_tfidf < 0.28:
                return True
        return False

    def _format_invalidation_notice(
        self,
        invalidation: InvalidationCheckResult | None,
    ) -> str:
        if invalidation is None or not invalidation.requires_re_retrieval:
            return ""
        stale_ids = [item.clause_id for item in invalidation.invalidated_items]
        return (
            f"检测到上游 ECN 变更已使历史会话引用 {', '.join(stale_ids)} 作废，"
            "本轮已自动剔除旧条款并按现行 ECN 世代重新检索。"
        )

    def compose(
        self,
        rewritten: RewrittenShiftQuery,
        search_result: SearchResult,
        invalidation: InvalidationCheckResult | None = None,
    ) -> ComposedAnswer:
        notice = self._format_invalidation_notice(invalidation)
        calibration = self._diagnose_calibration(rewritten, search_result)

        if self._is_restricted_query_blocked(rewritten, search_result):
            reason = "目标工艺条款超出当前工程师产线或保密级别权限，已前置阻断访问"
            return ComposedAnswer(
                status="ABSTAIN_UNAUTHORIZED",
                summary="当前账号无权查阅所询高密级或跨产线作业条款，请联系产线主管提单审批。",
                steps=(),
                calibration=CalibrationDiagnostic(
                    temperature=calibration.temperature,
                    raw_top_confidence=calibration.raw_top_confidence,
                    calibrated_confidence=calibration.calibrated_confidence,
                    energy_score=calibration.energy_score,
                    domain_token_ratio=calibration.domain_token_ratio,
                    ood_rejected=True,
                    rejection_reason=reason,
                ),
                invalidated_notice=notice,
                abstain_reason=reason,
            )

        if search_result.status == "EMPTY_CORPUS_MATCH" or calibration.ood_rejected:
            status = (
                "ABSTAIN_OOD"
                if calibration.domain_token_ratio < self.min_domain_token_ratio
                or calibration.energy_score > self.ood_energy_threshold
                or search_result.status == "EMPTY_CORPUS_MATCH"
                else "ABSTAIN_LOW_CONFIDENCE"
            )
            reason = calibration.rejection_reason or "未命中现行受控 SOP 依据"
            return ComposedAnswer(
                status=status,
                summary=f"触发安全拒识（{status}）：{reason}，不生成无依据操作建议。",
                steps=(),
                calibration=calibration,
                invalidated_notice=notice,
                abstain_reason=reason,
            )

        selected_hits: list[SearchHit] = list(search_result.hits[: self.max_steps_per_answer])
        selected_hits.sort(
            key=lambda hit: (
                STEP_PHASE_ORDER.get(hit.clause.step_phase, 9),
                hit.rank,
            )
        )

        steps: list[GroundedStep] = []
        for idx, hit in enumerate(selected_hits, start=1):
            clause = hit.clause
            step_cal_conf = sigmoid(hit.raw_logit / self.temperature)
            label = STEP_PHASE_LABELS.get(clause.step_phase, "工序执行")
            anchor = f"[{clause.doc_ref} | {clause.ecn_id} | {clause.clause_id}]"
            steps.append(
                GroundedStep(
                    step_index=idx,
                    step_phase=clause.step_phase,
                    step_label=label,
                    anchor=anchor,
                    clause_id=clause.clause_id,
                    doc_ref=clause.doc_ref,
                    ecn_id=clause.ecn_id,
                    station=clause.station,
                    guidance=f"{clause.title}：{clause.content}",
                    calibrated_confidence=step_cal_conf,
                )
            )

        cited_ids = tuple(step.clause_id for step in steps)
        active_ecns = sorted({step.ecn_id for step in steps})
        summary = (
            f"已基于现行有效 {', '.join(active_ecns)} 合成 {len(steps)} 步封测处置依据"
            f"（校准置信度 {calibration.calibrated_confidence:.2f}）。"
        )
        if notice:
            summary = f"{notice} {summary}"

        return ComposedAnswer(
            status="ANSWERED",
            summary=summary,
            steps=tuple(steps),
            calibration=calibration,
            cited_clause_ids=cited_ids,
            invalidated_notice=notice,
        )
