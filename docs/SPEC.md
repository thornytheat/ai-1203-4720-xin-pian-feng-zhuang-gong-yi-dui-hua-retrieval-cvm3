# 接口与数据契约规格（SPEC）

## 1. 权限分级与产线范围模型

- **保密等级序**：`L1_PUBLIC(1) < L2_LINE(2) < L3_PROCESS_CONFIDENTIAL(3) < L4_CUSTOMER_RESTRICTED(4)`。
- **权限业务主键**：`(engineer_id, fab_line)`，携带 `allowed_stations`（如 `WB`, `DA`, `MD`, `RF`, `BGA`, `FT`）、审批人、审批时间及单调乐观锁整数 `version`。
- **冲突裁决策略**（`least_privilege_latest_approval`）：同批或跨批出现重复业务键且密级/工段取值冲突时，按最小密级优先、工段最小暴露面优先、最新审批时间优先保留胜出项，并将冲突双方与裁决理由落入 `clearance_conflicts` 表。

## 2. ECN 与 SOP 版本台账模型

- **文档标识**：`doc_ref = "{doc_id}#{rev}"`（例如 `SOP-WB-204#R2`），每份文档归属一个生效 ECN（如 `ECN-2026-0412`）与状态（`DRAFT | ACTIVE | SUPERSEDED | REVOKED`）。
- **切片条目**：每个 `ClauseRecord` 绑定 `step_phase`（`prepare_check | parameter_limit | abnormal_action | retest_release`）、`station`、`fab_lines`、`clearance_level`、`historical_rank`、`exposure_count`。
- **依赖环门禁**：登记或激活 ECN 时合并校验既有图与待写入图的 `depends_on_ecn_ids` 和 `references_doc_refs`，一旦发现自引用或环路即抛出 `DependencyCycleError` 并返回 `cycle_path`。
- **ECN 世代摘要**：`ecn_epoch_digest` 为全体 ECN 与 SOP 状态的确定性 SHA-256 截断摘要，随任意 ECN 激活或文档作废立即变化。

## 3. 检索、缓存与校准策略配置

- `configs/retrieval_policy.json`：定义 `code_version`, `fusion_mode`, `rrf_k`, `bm25_k1`, `bm25_b`, `channel_weights`, `ips_position_gamma`, `ips_min_propensity`, `top_k`, `min_authorized_score`, `conflict_resolution_policy`, `cache_max_entries`, `cache_ttl_seconds`。
- `configs/calibration_policy.json`：定义 `temperature`, `min_calibrated_confidence`, `ood_energy_threshold`, `min_domain_token_ratio`, `ece_num_bins`, `max_steps_per_answer`, `domain_keywords`。

## 4. HTTP API 契约（默认端口 `18339 -> 8000`）

| 方法 | 路径 | 输入要点 | 成功响应要点 | 常见业务状态码 |
|---|---|---|---|---|
| `GET` | `/healthz` | 无 | `status`, `code_version`, `ecn_epoch_digest`, 各类计数 | `200` |
| `GET` | `/routes` | 无 | 公开路由目录 `routes[]` | `200` |
| `GET` | `/api/v1/clearances` | 无 | `clearance_epoch`, `grants[]`, `conflicts[]` | `200` |
| `POST` | `/api/v1/clearances/import` | `batch_id`, `records[]`, `stale_updates[]` | `applied_count`, `conflict_count`, `rejected_stale_count`, `conflicts[]` | `200`, `400` |
| `PUT` | `/api/v1/clearances/update` | `engineer_id`, `fab_line`, `clearance_level`, `allowed_stations`, `expected_version` | 更新后的 `grant` 与新 `clearance_epoch` | `200`, `409`（陈旧版本） |
| `GET` | `/api/v1/ecn/snapshot` | 无 | `snapshot`（现行/作废文档与 `ecn_epoch_digest`）与 `ecns[]` | `200` |
| `POST` | `/api/v1/ecn/activate` | `ecn`, `replacement_documents[]` | `superseded_doc_refs`, `activated_doc_refs`, 新 `ecn_epoch_digest` | `200`, `422`（依赖环） |
| `POST` | `/api/v1/query` | `engineer_id`, `fab_line`, `session_id`, `utterance`, `history[]` | `audit_id`, `clearance`, `invalidation`, `cache`, `rewrite`, `retrieval`, `answer` | `200`, `400` |
| `GET` | `/api/v1/invalidation/check` | Query 参数 `session_id` | `status`, `requires_re_retrieval`, `invalidated_items[]` | `200`, `400` |
| `GET` | `/api/v1/audit/records` | 可选 Query 参数 `session_id` | `count`, `records[]` | `200` |
| `POST` | `/api/v1/audit/export` | `filename`, 可选 `session_id` | `output_path`, `record_count`, `sha256`, `exported_at`（导出 JSON 附 `handover_scores` 区段） | `200` |
| `POST` | `/api/v1/handover/publish` | `publish_key`, `session_id` | 交班成绩报告（`report_id`, `status`, `judgments[]`, `aggregate_score`） | `200`, `400`（无审计记录） |
| `POST` | `/api/v1/handover/reviews` | `audit_id`, `overturned_verdict`, `reason`, `reviewer_id`, 可选 `correction_id` | `correction`, `affected_report_ids[]`, `suspended_report_ids[]`, `adoptable_report_ids[]` | `200`, `400` |
| `POST` | `/api/v1/handover/reviews/withdraw` | `correction_id` | `correction`, `reinstated_report_ids[]`, `still_suspended_report_ids[]` | `200`, `400`（更正不存在） |
| `GET` | `/api/v1/handover/reports` | 可选 Query 参数 `session_id` | `count`, `reports[]`（含已暂停报告与判分依据） | `200` |
| `GET` | `/api/v1/handover/report` | Query 参数 `report_id` | 单份交班成绩报告原文与判分依据 | `200`, `404` |

## 5. 问答状态码与拒识约定

- `ANSWERED`：通过前置权限裁剪、现行 ECN 核验与温度校准门限，输出按工序排序且每步带 `[DOC#REV | ECN-ID | clause_id]` 锚点的依据单。
- `ABSTAIN_UNAUTHORIZED`：用户无目标产线/工段/密级权限，或请求指向已被权限层阻断的客户专享机密条款。
- `ABSTAIN_OOD`：问题明显偏离芯片封装工艺领域、自由能分数超出门限或无有效语料命中。
- `ABSTAIN_LOW_CONFIDENCE`：检索命中经温度缩放后置信度低于配置阈值，触发安全拒答。

## 6. 交班检索评测成绩与复核更正裁定

- **计分规则 `handover_retrieval_v1`**：发布时按会话内每条问答审计记录计分——`answer_status == ANSWERED` 且 `calibrated_confidence >= min_calibrated_confidence` 且无 `invalidated_clause_ids` 记 `CREDITED`（成绩取校准置信度），否则记 `NO_CREDIT`（成绩 0）。每条判定携带判分依据 `basis`（规则号、回答状态、校准置信度、门限、失效条款列表、是否得分），报告聚合 `aggregate_score` 为各条目成绩均值。
- **幂等发布**：`publish_key` 全库唯一。发布重试直接返回原报告，绝不新增报告、不重新计分，即使复核更正已在重试前登记更新。
- **迟到复核更正**：更正记录 `(audit_id, overturned_verdict)` 生效（`ACTIVE`）后，服务统一裁定——凡报告中存在同 `audit_id` 且同判定值的已计分判定，该报告即暂停采用（`SUSPENDED`）并记录暂停原因与生效更正号；未受影响的报告成绩交班仍可采用（`ADOPTABLE`）。
- **更正撤回**：撤回（`WITHDRAWN`）后不再参与裁定；曾暂停的报告按剩余生效更正重新判定，无剩余命中即恢复 `ADOPTABLE`，否则维持暂停。
- **可查性**：原报告与判分依据与报告状态无关，始终可经 `GET /api/v1/handover/reports` / `GET /api/v1/handover/report` 查询。
- **审计导出**：`POST /api/v1/audit/export` 与 CLI `export-audit` 的导出 JSON 附 `handover_scores` 区段，仅 `ADOPTABLE` 报告给出交班可采用成绩（含逐条 `entries` 与判分依据），暂停报告单列于 `suspended_reports` 且不带成绩。
