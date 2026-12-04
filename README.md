> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 芯片封装工艺对话检索服务（`factory_sop_rag`）

面向封测车间工艺值班工程师的多轮异常排查对话检索系统，采用 Python 3.11 纯标准库实现（零第三方依赖），围绕产线保密级别权限矩阵、工程变更通知（ECN）版本生效作废、交接班指代改写、多路校准召回与问答审计持久化构建完整后端链路，并支持交班检索评测成绩的幂等发布与迟到复核更正裁定。

## 适用角色与核心流程

- **业务角色**：半导体封测车间（引线键合 WB / 装片 DA / 塑封 MD / 回流焊 RF / 植球 BGA / 终测 FT）工艺值班工程师与产线质量复核员。
- **数据流向**：产线保密权限与 ECN/SOP 台账入库（SQLite WAL） → 交接班多轮会话指代消解与精确字符偏移投影 → 前置权限与现行版本裁剪后的多路异构 RRF/分位融合与 IPS 纠偏召回 → ECN 失效检测与多阶段复合键缓存失效门禁 → 按工序分步合成现行 ECN 条款锚点与温度缩放 OOD/越权拒识 → 问答审计落盘与原子 JSON 导出 → 交班检索评测成绩幂等发布、迟到复核更正暂停裁定与撤回重裁。

## 快速运行

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 正常与脏数据演示

```bash
# 初始化正常产线权限与 ECN/SOP 台账
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data init-sample

# 执行交接班多轮异常排查提问
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data ask \
  --engineer-id ENG-WB-101 --fab-line LINE-WB02 --session-id SHIFT-20261203-A \
  --history-json '[{"role":"user","text":"夜班发现ＷＢ０２机台金丝球焊连续报NSOP虚焊⚠️，刚查过SOP-WB-204。"}]' \
  --utterance "对，那它最新的超声功率上限和温度补偿是多少℃？"

# 激活待生效 ECN-2026-0501 并即时检测旧会话引用失效
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data apply-pending-ecn \
  --session-id SHIFT-20261203-A

# 运行脏数据全流程核验（重复键冲突归因、乐观锁拒旧、ECN 依赖环拦截、越权/OOD 拒识）
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data_dirty demo-dirty

# 原子导出问答审计台账 JSON（附交班可采用成绩区段）
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data export-audit \
  --output ./runtime_data/exports/shift_audit.json

# 幂等发布交班检索评测成绩报告（同一 publish-key 重试不新增报告）
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data publish-handover \
  --session-id SHIFT-20261203-A --publish-key PUB-SHIFT-20261203-A

# 登记迟到复核更正：服务裁定受影响报告暂停采用，未受影响成绩仍可采用
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data submit-correction \
  --audit-id AUD-XXXXXXXXXXXX --overturned-verdict CREDITED \
  --reason "迟到复核：引用条款已作废" --reviewer-id QA-LEAD-01

# 撤回更正：曾暂停的报告按剩余生效更正重新判定能否采用
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data withdraw-correction \
  --correction-id COR-XXXXXXXXXXXX

# 查询交班成绩报告与判分依据（含已暂停报告，照旧可查）
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data list-handover-reports \
  --session-id SHIFT-20261203-A
```

### 3. 启动标准库 HTTP API 服务

```bash
PYTHONPATH=src python3 -m factory_sop_rag --data-dir ./runtime_data serve \
  --host 127.0.0.1 --port 18339 --bootstrap-sample
```

服务启动后可访问：
- `GET /healthz`：查看运行状态、当前 ECN 世代摘要与台账计数
- `GET /routes`：查看完整 HTTP 路由清单
- `POST /api/v1/query`：提交多轮工艺异常排查问答请求
- `POST /api/v1/ecn/activate`：生效新 ECN 并作废旧版作业指导书
- `GET /api/v1/invalidation/check?session_id=...`：检测指定会话历史引用是否失效
- `POST /api/v1/audit/export`：原子导出问答审计台账快照（附交班可采用成绩区段）
- `POST /api/v1/handover/publish`：幂等发布交班检索评测成绩报告
- `POST /api/v1/handover/reviews`：登记迟到复核更正并裁定暂停采用的报告
- `POST /api/v1/handover/reviews/withdraw`：撤回复核更正并按剩余更正重新裁定
- `GET /api/v1/handover/reports`：查询交班成绩报告与判分依据（含已暂停）

### 4. 容器部署（`compose.yaml`）

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18339/healthz
```

详细架构说明见 `docs/DEPTH.md`，接口与数据结构契约见 `docs/SPEC.md`。
