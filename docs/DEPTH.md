# 架构深度与工程防线说明

- **所属方向**：`AI/ML - 搜索与推荐`
- **业务主题**：芯片封装工艺对话检索（封测车间工艺值班工程师）
- **核心机制**：交接班多轮异常排查会话指代改写 + 前置产线保密权限与现行版本过滤 + 多路异构融合/IPS 位置纠偏 + ECN 生效即刻作废旧会话引用与多阶段缓存自动失效 + 温度缩放 OOD/越权拒识 + SQLite WAL 审计落盘 + 交班检索评测成绩幂等发布与迟到复核更正裁定。
- **运行约束**：Python 3.11 纯标准库零第三方依赖，8 个物理隔离业务子包呈严格无环 DAG 依赖。

## 功能模块

| 模块编号 | 子包名称 | 职责与数据契约 | 核心实现文件 | 独立测试文件 |
|---|---|---|---|---|
| M1 | `fab_clearance_matrix` | 封测产线保密级别与岗位权限矩阵 SQLite WAL 持久化、重复业务键冲突归因导出与版本号乐观锁 | `src/factory_sop_rag/fab_clearance_matrix/contracts.py`, `src/factory_sop_rag/fab_clearance_matrix/service.py` | `tests/test_fab_clearance_matrix.py` |
| M2 | `ecn_document_ledger` | ECN 工程变更通知与 SOP 作业指导书多版本台账、引用依赖环/自引用检测并输出环路径、世代指纹计算 | `src/factory_sop_rag/ecn_document_ledger/contracts.py`, `src/factory_sop_rag/ecn_document_ledger/service.py` | `tests/test_ecn_document_ledger.py` |
| M3 | `shift_dialog_rewriter` | 交接班多轮异常排查指代消解与查询改写、中英工艺术语/全半角/Emoji/组合字符原文 `[start, end)` Offset 精确对齐 | `src/factory_sop_rag/shift_dialog_rewriter/contracts.py`, `src/factory_sop_rag/shift_dialog_rewriter/service.py` | `tests/test_shift_dialog_rewriter.py` |
| M4 | `sop_chunk_searcher` | 前置产线保密权限与现行状态过滤、BM25/TF-IDF 余弦/实体精确三路 RRF-分位融合、IPS 位置纠偏与空正样本安全评估 | `src/factory_sop_rag/sop_chunk_searcher/contracts.py`, `src/factory_sop_rag/sop_chunk_searcher/service.py` | `tests/test_sop_chunk_searcher.py` |
| M5 | `ecn_invalidation_gate` | ECN 生效时即时检测并作废旧会话引用触发重检、多阶段检索缓存 DAG 环校验与复合版本键自动失效 | `src/factory_sop_rag/ecn_invalidation_gate/contracts.py`, `src/factory_sop_rag/ecn_invalidation_gate/service.py` | `tests/test_ecn_invalidation_gate.py` |
| M6 | `step_citation_composer` | 按准备检查/参数核定/异常处置/复测放行合成带现行 ECN 条款锚点的分步回答、温度缩放 ECE 校准与 OOD/越权拒识 | `src/factory_sop_rag/step_citation_composer/contracts.py`, `src/factory_sop_rag/step_citation_composer/service.py` | `tests/test_step_citation_composer.py` |
| M7 | `fab_qa_audit_store` | 绑定产线权限版本与现行 ECN 世代的 SQLite WAL 问答审计台账、乐观锁复核备注修订与原子 JSON 快照导出 | `src/factory_sop_rag/fab_qa_audit_store/contracts.py`, `src/factory_sop_rag/fab_qa_audit_store/service.py` | `tests/test_fab_qa_audit_store.py` |
| M8 | `handover_scorecard` | 交班检索评测成绩按 `publish_key` 幂等发布（重试不新增报告、不重算判定）、迟到复核更正推翻已计分判定后由服务裁定暂停采用的报告、更正撤回后按剩余生效更正重新裁定、原报告与判分依据持久可查 | `src/factory_sop_rag/handover_scorecard/contracts.py`, `src/factory_sop_rag/handover_scorecard/service.py` | `tests/test_handover_scorecard.py` |

## 依赖拓扑（严格 DAG）

- 基础层（无跨子包依赖）：`fab_clearance_matrix`（M1）、`ecn_document_ledger`（M2）、`shift_dialog_rewriter`（M3）
- 检索层：`sop_chunk_searcher`（M4）仅依赖 M1/M2/M3 公开契约
- 失效门禁层：`ecn_invalidation_gate`（M5）仅依赖 M2/M4 公开契约
- 合成校准层：`step_citation_composer`（M6）仅依赖 M3/M4/M5 公开契约
- 审计层：`fab_qa_audit_store`（M7）仅依赖 M1/M2/M5/M6 公开契约
- 交班成绩层：`handover_scorecard`（M8）仅依赖 M7 公开契约
- 顶层编排与接口：`orchestrator.py`、`http_api.py`、`cli.py` 经子包公开门面串联全链路

## 工程陷阱与验证映射

| TRAP 编号 | 风险场景 | 防护设计与落地点 | 核心处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-14 | 重复业务键 `(engineer_id, fab_line)` 权限取值冲突 | 按最小权限与审批时间规则裁决胜出项，写入 `clearance_conflicts` 归因表并支持原子导出 | `src/factory_sop_rag/fab_clearance_matrix/service.py` | `tests/test_fab_clearance_matrix.py::TestFabClearanceMatrix::test_trap_14_duplicate_key_conflict_attribution` |
| TRAP-26 | 陈旧版本提交无条件覆盖最新权限或审计复核记录 | 引入单调 `version` / `revision` 乐观锁条件更新，陈旧提交直接拒绝并返回当前版本冲突错误 | `src/factory_sop_rag/fab_clearance_matrix/service.py`, `src/factory_sop_rag/fab_qa_audit_store/service.py` | `tests/test_fab_clearance_matrix.py::TestFabClearanceMatrix::test_trap_26_stale_version_rejected` |
| TRAP-20 | ECN 依赖关系或 SOP 交叉引用出现自引用或循环依赖 | 入库与激活前执行三色 DFS 环检测，发现环即阻断并返回完整 `cycle_path` | `src/factory_sop_rag/ecn_document_ledger/service.py` | `tests/test_ecn_document_ledger.py::TestEcnDocumentLedger::test_trap_20_cycle_and_self_reference_rejected` |
| TRAP-45 | 全半角、组合变音字符与 Emoji 导致分词/实体原文 Offset 错位 | 按组合字符聚类做保形 NFKC 字符区间投影，精确还原每个 Token 与实体的原文 `[start, end)` | `src/factory_sop_rag/shift_dialog_rewriter/service.py` | `tests/test_shift_dialog_rewriter.py::TestShiftDialogRewriter::test_trap_45_nfkc_emoji_combining_offset_exact` |
| TRAP-43 | 全负样本桶或空正样本/无命中查询导致指标假高或 `0/0` 崩溃 | 检索空命中返回约定状态码；评估器显式区分空正样本计数并报告 `PR-AUC`/`Macro-F1`/`Micro-F1`/`NDCG`/`mAP` | `src/factory_sop_rag/sop_chunk_searcher/service.py` | `tests/test_sop_chunk_searcher.py::TestSopChunkSearcher::test_trap_43_empty_positive_and_zero_hit_safe` |
| TRAP-50 | 异构多路召回原始分直接相加导致单路垄断与头部曝光位置偏置 | 采用 RRF 与分位秩融合保证单路常数缩放不变性，叠加历史曝光位次 IPS 逆倾向加权纠偏 | `src/factory_sop_rag/sop_chunk_searcher/service.py` | `tests/test_sop_chunk_searcher.py::TestSopChunkSearcher::test_trap_50_scale_invariant_rrf_and_ips_debias` |
| TRAP-54 | 多阶段特征/检索缓存存在环依赖或改配置/新 ECN 后静默复用陈旧缓存 | 强制执行阶段 DAG 环校验，并以 `code_version + config_hash + clearance_epoch + ecn_epoch_digest + upstream_digest + query_fingerprint` 驱动缓存失效 | `src/factory_sop_rag/ecn_invalidation_gate/service.py` | `tests/test_ecn_invalidation_gate.py::TestEcnInvalidationGate::test_trap_54_dag_cycle_and_config_cache_invalidation` |
| TRAP-44 | 未校准 Logits 盲目放行高置信回答与 OOD/越权提问误判 | 温度缩放拟合降低 ECE，结合自由能分数、领域词覆盖比例与权限阻断门限触发显式拒识 | `src/factory_sop_rag/step_citation_composer/service.py` | `tests/test_step_citation_composer.py::TestStepCitationComposer::test_trap_44_temperature_ece_and_ood_abstention` |
