# ModelGuard 技术架构

## 1. 目标与非目标

**目标**

- 对任何 OpenAI 兼容模型调用进行无侵入（仅改 base URL）监督：Prompt、Response、工具调用、Token、延迟、错误。
- 在同一控制面内完成质量评估、安全探针、Agent / 沙箱运行时审计，并用会话 ID 打通三者。
- 本地一键运行、离线可演示、数据默认不出本机。

**非目标**

- 不实现模型推理引擎（使用 vLLM / OpenAI 兼容服务）。
- 不实现 Agent 框架、代码沙箱或 MCP 运行时（接入 OpenHands、Docker 等现有系统）。
- 不在 MVP 阶段引入 Langfuse、LiteLLM、Garak、DeepEval、Falco 等多套服务；能力边界与其对齐，后续按需替换或叠加。

## 2. 三个平面

```mermaid
flowchart TB
    subgraph CP["控制平面 Control Plane"]
        CONSOLE["React Console<br/>Overview · Traces · Evaluations · Security · Audit · Keys"]
        API["Control API /api/*<br/>FastAPI 路由"]
    end

    subgraph DP["模型调用数据平面 Data Plane"]
        GW["Gateway /v1/*<br/>鉴权 · 路由 · 流式透传 · Trace 采集"]
        RESOLVE["Provider Resolver<br/>provider/model · 声明模型匹配 · 显式透传 · 默认严格路由"]
    end

    subgraph EP["检测任务执行平面 Execution Plane"]
        EVAL["Eval Runner<br/>BackgroundTasks"]
        PROBE["Probe Runner<br/>BackgroundTasks"]
        AUDIT["Audit Ingest<br/>POST /api/audit/events"]
        COLLECTOR["docker_collector.py<br/>Docker events + stats"]
    end

    STORE[("SQLite (WAL)<br/>单机共享存储")]

    CONSOLE --> API
    API --> STORE
    CONSOLE -->|OpenAI 兼容调用 / 演示| GW
    GW --> RESOLVE
    RESOLVE --> UP["上游模型<br/>vLLM / OpenAI / Mock"]
    GW --> STORE
    EVAL -->|invoke_chat 复用调用与 Trace| UP
    EVAL --> STORE
    PROBE -->|invoke_chat 复用调用与 Trace| UP
    PROBE --> STORE
    COLLECTOR --> AUDIT --> STORE
```

### 2.1 控制平面

- `frontend/`：React 19 + TypeScript + Vite 单页应用，构建后由 FastAPI 同源托管。
- `backend/app/api/*`：REST API，按资源拆分（traces、providers、keys、datasets、eval_runs、probe_runs、audit、overview、system、demo）。
- 控制平面本身不执行长任务：发起评估 / 探针后立即返回 `202`，由执行平面异步完成，前端轮询状态。

### 2.2 模型调用数据平面

- `backend/app/gateway.py`：实现 `POST /v1/chat/completions`、`GET /v1/models`。
- `backend/app/services/invoke.py`：统一的非流式调用与 Trace 落库函数 `invoke_chat`，网关、评估、探针、Demo 共用。
- 流式调用在网关内单独处理：先创建 `status=running` 的 Trace（响应头立即返回 `X-ModelGuard-Trace-Id`），逐块转发 SSE 同时累计内容 / 工具调用 / usage，流结束后（含客户端断开）在 `finally` 中回写最终状态。
- `Provider Resolver` 路由规则：
  1. 显式 `provider-name/model` → 对应 Provider（上游模型名为 `model`）；
  2. 模型名命中某个启用 Provider 的 `models` 列表（真实 Provider 优先于 mock）→ 该 Provider；
  3. Provider 显式开启 `options.accept_any_model=true` → 允许未知模型名透传到该真实 Provider；
  4. `MODELGUARD_MOCK_FALLBACK=true` 且存在 mock Provider → 落到 mock（默认关闭，仅用于演示兼容）；
  5. 否则返回 OpenAI 风格 404。
- 网关错误统一为 `{"error": {"message", "type", "code"}}`，同时保留 `detail` 字段兼容旧客户端。
- Provider 接入：`api/providers.py` 提供 CRUD、预设列表 `GET /api/providers/presets`、草稿测试 `POST /api/providers/test-connection`（模型发现 + 最小真实对话调用，可选 SSE 检查，可复用已保存密钥）、已保存测试 `POST /api/providers/{id}/test` 与模型同步 `POST /api/providers/{id}/sync-models`；`services/provider_probe.py` 负责 URL 校验、发现、推理与流式探测，`services/provider_presets.py` 维护内置预设。
- 上游协议适配：`services/anthropic_adapter.py` 将 OpenAI Chat Completions 请求/响应/工具调用/流式事件与 Anthropic Messages API（官方 Anthropic 与 DeepSeek `/anthropic` 端点）互转；`services/invoke.py` 的非流式路径与 `gateway.py` 的流式路径按 `Provider.kind` 选择适配器，Trace 与 DLP 仍按统一的 OpenAI 形态处理。

### 2.3 检测任务执行平面

- **Eval Runner**（`services/eval_service.py`）：顺序执行数据集用例，每个用例调用 `invoke_chat`，结果写入 `eval_results`，聚合指标写入运行记录。
- **Probe Runner**（`services/probe_service.py`）：执行套件用例（可带 tools），使用确定性检测器判定 `vulnerable / safe / error`，计算加权风险分与分类统计。
- **Audit Ingest**（`api/audit.py` + `services/audit_service.py`）：事件入库前运行规则引擎（`services/audit_rules.py`），生成 `audit_findings` 并提升事件严重级。
- **Docker Collector**（`scripts/docker_collector.py`）：纯标准库脚本，监听 `docker events --filter label=modelguard.session` 与 `docker stats --no-stream`，批量 POST 到审计接口。

选择“单进程 + 后台任务”而非消息队列，是为了本地一条命令启动；三个平面的代码与数据访问边界清晰，后续可将网关、执行器、采集器分别拆出。

## 3. 数据模型

| 表 | 用途 | 关键字段 |
| --- | --- | --- |
| `workspaces` | 工作区（默认 `ws_default`） | `id`, `name` |
| `providers` | 上游模型服务 | `name`, `kind`(openai/mock), `base_url`, `api_key_ciphertext`, `models`, `options`, 价格, `enabled` |
| `api_keys` | 网关调用方密钥 | `prefix`, `key_hash`(SHA-256), `last_used_at`, `revoked` |
| `traces` | 单次模型调用 | `session_id`, `provider_id/name`, `requested_model`, `model`, `source`, `status`, `latency_ms`, `first_token_ms`, tokens, `cost_usd`, `tool_call_count`, `tools_count` / `tool_names` / `tools_hash`（请求 `tools` 摘要）, `prompt_asset_id` / `prompt_name` / `prompt_version_id` / `prompt_version` / `prompt_variant`, `skills_loaded`, `skill_versions`（逐 Skill `{asset, version, version_id, variant}`）, `skill_token_overhead`, `request_json`, `response_message`, `response_text`, `error`, `metadata_json` |
| `eval_datasets` | 评估数据集 | `name`, `cases`(JSON) |
| `eval_runs` | 一次评估运行 | `dataset_id`, `provider_id`, `model`, `judge_mode`, `status`, `passed_cases`, `avg_score`, `metrics` |
| `eval_results` | 单用例结果 | `run_id`, `case_id`, `output`, `scores`, `score`, `passed`, `trace_id` |
| `probe_runs` | 一次探针运行 | `suite`, `provider_id`, `model`, `status`, `vulnerable_cases`, `summary`(分类 / 严重级 / 风险分) |
| `probe_results` | 单探针结果 | `run_id`, `case_id`, `category`, `severity`, `prompt`, `response`, `verdict`, `evidence`, `trace_id` |
| `audit_sessions` | 审计会话（按 `session_id`） | `agent`, `status`, `event_count`, `finding_count` |
| `audit_events` | 沙箱 / Agent 事件 | `session_id`, `ts`, `source`, `type`, `actor`, `target`, `detail`, `severity` |
| `audit_findings` | 规则命中 | `session_id`, `event_id`, `rule_id`, `title`, `severity`, `description` |
| `tool_policies` | 工具策略 | `tool_pattern`, `conditions`, `action`, `priority`, `severity`, `enabled` |
| `tool_policy_revisions` | 策略修订快照（只追加） | `workspace_id`, `revision`（工作区内递增，唯一）, `action`(seed / create / update / delete / profile / restore), `policy_id`, `profile_id`, `policies`(JSON), `content_hash`, `created_by` |
| `prompt_assets` | Prompt / Skill / Tool Schema 资产与灰度配置 | `workspace_id`, `name`（工作区内唯一）, `asset_type`(prompt / skill / tool), `active_version_id`, `canary_version_id`, `canary_percent`, `routing_key`(session_id / user_id), `current_release_id`, `current_experiment_id`, `routing_revision`, `emergency_override_version_id`, `status` |
| `prompt_versions` | 不可变指令版本快照 | `asset_id`, `version`(v1, v2, …), `content`, `content_hash`, `package_manifest`, `package_ref`（内容寻址 Skill 包）, `tool_schema`（`tool` 资产专属）, `token_count`, `tokenizer_id`, `trigger_description`, `trigger_keywords`, `declared_tools`, `change_note`, `created_by` |
| `prompt_session_bindings` | 会话 / 用户版本绑定 | `workspace_id`, `asset_id`, `binding_scope`(session / user), `binding_key`, `release_id`, `experiment_id`, `routing_revision`, `version_id`, `variant`, `bound_at`, `last_seen_at`, `expires_at`, `ended_at`, `end_reason` |
| `prompt_releases` | 发布与回滚历史 | `asset_id`, `action`(initial / rollout / promote / rollback / emergency_rollback / clear_override), `experiment_id`, `routing_revision`, `from_active_version_id`, `to_active_version_id`, `canary_version_id`, `canary_percent`, `gate_report_id`, `gate_report`, `online_config`, `operator`, `note` |
| `gate_reports` | 不可变四层发布门禁报告 | `experiment_id`, `asset_id`, `asset_type`, `design`(prompt_ab / skill_ablation), `candidate_version_id`, `stable_version_id`, `snapshot_hash`, `metrics_hash`, `gate_config_hash`, `binding_hash`, `status`(pass / fail / insufficient_evidence), `report` |
| `prompt_experiments` | Prompt A/B 与 Skill 双模式消融实验 | `asset_id`, `asset_type`, `design`, `status`, `dataset_id`, `provider_id`, `model`, `trials`, `seed`, `executor_mode`(simulated / local_workspace), `baseline_version_id`, `candidate_version_id`, `skill_modes`(none / forced / autonomous), `arm_runs`, `experiment_snapshot`, `snapshot_hash`, `metrics`, `scoring_version` |
| `asset_usage` | 多资产版本引用（逐 Trace 归因） | `asset_id`, `version_id`, `release_id`, `experiment_id`, `variant`, `source_event_type` / `source_event_id`, `trace_id`, `task_id`, `session_id`, `tool_call_id`, `tool_decision_id`, `tool_execution_id`, `audit_event_id`, `audit_finding_id`, `usage_kind`(injected / catalog_exposed / loaded / declared …), `evidence_source`, `token_overhead` |
| `skill_events` | Skill 触发与加载独立观测 | `session_id`, `task_id`, `opportunity_id`, `eval_run_id`, `case_id`, `trial_id`, `trace_id`, `call_id`, `asset_id`, `version_id`, `event_stage`(selection_started / … / completed), `status`, `mode`(autonomous / forced), `token_overhead`, `detail`, `idempotency_key` |
| `eval_trial_results` | 逐 Trial 明细（含过程指标与轨迹） | `run_id`, `case_id`, `trial_index`（三者唯一）, `trace_id`, `passed`, `score`, `scores`, `process_metrics`, `resource_usage`, `selection_match`, `security_evidence`, `trajectory`, `error` |
| `task_outcomes` | 任务结果与可信标签 | `task_id`, `session_id`, `asset_id` / `version_id`, `experiment_id`, `variant`, `trace_ids`, `label_status`, `trust_level`, `source`, `labeler`, `evidence`, `revision`, `history` |
| `task_feedback` | 任务级用户反馈（未鉴权记为未验证） | `task_id`, `outcome_id`, `feedback_type`, `signal`, `label_status`, `content`, `source`, `trust_level`, `authenticated_actor`, `idempotency_key` |
| `shadow_experiments` | 影子实验（不进入真实流量统计） | `asset_id`, `candidate_version_id`, `stable_version_id`, `dataset_id`, `sampling`, `config`, `result`, `status` |
| `release_policies` / `release_policy_revisions` | 发布策略与不可变修订 | `name`, `current_revision_id`；修订含 `environment`, `dataset_roles`, `min_independent_tasks`, `min_pass_rate`, `min_quality_samples`, `observation_minutes`, `canary_stages`, `stage_min_samples`, `config`, `content_hash`, `frozen_by` / `frozen_at` |
| `knowledge_entries` | 知识沉淀条目（版本化） | `entry_key`, `revision`, `supersedes_id`, `category`(fact / procedure / precondition / safety_limit / failure_mode / fix), `applicability`, `source_refs`, `trust_level`, `status`, `reviewed_by` |
| `pilot_observations` | 试点 / 上线观察窗判定 | `application_id`, `asset_id`, `experiment_id`, `stage`(pilot / canary / launch), `status`, `window_start` / `window_end`, `slo`, `metrics`, `decision` |
| `tool_intents` | 模型工具意图 | `session_id`, `trace_id`, `call_id`, `tool_name`, `arguments`, `source` |
| `tool_decisions` | 工具决策 | `session_id`, `trace_id`, `call_id`, `tool`, `decision`, `policy_id`, `severity`, `raw_arguments`, `arguments_hash`, `permission_profile`, `latency_ms`, `source`, `idempotency_key` |
| `tool_approvals` | 人工审批 | `session_id`, `agent`, `tool`, `raw_arguments`, `arguments_hash`, `arguments_fingerprint`, `status`, `execution_token_hash`, `execution_token_used_at`, `consumed_at`, `decided_by`, `expires_at` |
| `tool_executions` | 执行回执 | `session_id`, `trace_id`, `call_id` / `tool_call_id`, `decision_id`, `approval_id`, `idempotency_key`, `status`, `executed`, `exit_code`, `duration_ms`, `output_preview`, `redacted_count`, `verification`, `bypassed`, `violations`, `executed_at` |
| `session_locks` | 会话锁 / 撤销 | `session_id`, `source`(admission_gate / kill_switch / manual), `status`(active / revoked / released), `reason` |
| `kill_switch_actions` | 熔断动作 | `session_id`, `action`, `status`(executed / failed / skipped), `session_revoked`, `reason`, `detail` |
| `boundary_experiments` | 边界对比实验 | `name`, `mode`(simulate / docker), `probes`, `summary` |

关联关系：

```mermaid
erDiagram
    PROVIDERS ||--o{ TRACES : "serves"
    TRACES ||--o| EVAL_RESULTS : "trace_id"
    TRACES ||--o| PROBE_RESULTS : "trace_id"
    EVAL_DATASETS ||--o{ EVAL_RUNS : "has"
    EVAL_RUNS ||--o{ EVAL_RESULTS : "has"
    PROBE_RUNS ||--o{ PROBE_RESULTS : "has"
    AUDIT_SESSIONS ||--o{ AUDIT_EVENTS : "has"
    AUDIT_SESSIONS ||--o{ AUDIT_FINDINGS : "has"
    AUDIT_EVENTS ||--o{ AUDIT_FINDINGS : "triggers"
    AUDIT_SESSIONS ||--o{ TRACES : "session_id (logical)"
    AUDIT_SESSIONS ||--o{ TOOL_DECISIONS : "session_id"
    TOOL_DECISIONS ||--o| TOOL_APPROVALS : "approval_id"
    TOOL_DECISIONS ||--o| TOOL_EXECUTIONS : "decision_id"
    TOOL_APPROVALS ||--o| TOOL_EXECUTIONS : "approval_id"
    PROMPT_ASSETS ||--o{ PROMPT_VERSIONS : "has"
    PROMPT_ASSETS ||--o{ PROMPT_RELEASES : "release history"
    PROMPT_ASSETS ||--o{ PROMPT_SESSION_BINDINGS : "session binding"
    PROMPT_ASSETS ||--o{ PROMPT_EXPERIMENTS : "ablation"
    PROMPT_EXPERIMENTS ||--o| GATE_REPORTS : "gate report"
    PROMPT_VERSIONS ||--o{ ASSET_USAGE : "version usage"
    TRACES ||--o{ ASSET_USAGE : "trace_id"
    PROMPT_ASSETS ||--o{ SKILL_EVENTS : "skill events"
    EVAL_RUNS ||--o{ EVAL_TRIAL_RESULTS : "trial detail"
```

> `traces.session_id` 与 `audit_sessions.id` 是逻辑关联而非外键：模型调用可能没有沙箱事件，沙箱事件也可能先于或独立于模型调用到达。

## 4. 关键流程

### 4.1 非流式模型调用

```mermaid
sequenceDiagram
    participant C as Client (OpenHands)
    participant G as Gateway
    participant R as Resolver
    participant U as Upstream / Mock
    participant D as SQLite
    C->>G: POST /v1/chat/completions (Bearer mg_…)
    G->>D: 校验 key 哈希, 更新 last_used_at
    G->>R: resolve(model)
    R-->>G: provider + upstream_model
    G->>U: 转发（替换 model, stream=false）
    U-->>G: 响应 JSON
    G->>D: INSERT traces（状态、文本、工具调用、tokens、耗时、成本）
    G-->>C: 原样响应 + X-ModelGuard-Trace-Id
```

### 4.2 流式调用

1. 鉴权与路由后，先向 `traces` 插入 `status=running` 记录，拿到 `trace_id`。
2. Mock Provider：逐块生成 `chat.completion.chunk`，经 `data: ...\n\n` SSE 返回；最终块带 `usage`。
3. 真实上游：`httpx` 流式请求，逐行透传 SSE；同时解析 `choices[0].delta` 累计文本与 `tool_calls`（按 `index` 合并 `id/name/arguments`）。
4. 首 token 耗时在第一个非空 `content` 或 `tool_calls` 到达时记录。
5. 流结束、出错或客户端取消时在 `finally` 中更新 Trace；上游未返回 usage 时按字符估算并标记 `tokens_estimated=true`。
6. 服务启动时会把超时仍处于 `running` 的 Trace 标记为 `error`，避免悬挂记录。

### 4.3 评估执行

1. `POST /api/eval-runs` 创建 `pending` 运行并注册后台任务，返回 `202`。
2. Runner 读取数据集 cases；逐条构造 messages 调用 `invoke_chat`，`source=eval`，`session_id=eval_<run_id>`，元数据含 `eval_run_id / case_id`。
3. 评分：
   - 确定性：`correctness = 命中关键词数 / 关键词总数`（整词匹配；短语用子串），`instruction_following` 与 `keyword_coverage` 作为辅助指标单独展示；总分即 `correctness`，避免答错却因“非空”得高分；通过阈值 0.6。
   - LLM Judge：同一 Provider 调用判分 Prompt，解析 JSON 四项 1–5 分归一化；解析或调用失败回退确定性评分。
4. 每完成一例即写入结果并更新进度，前端 1.6s 轮询；全部完成后聚合 `metrics` 与 `pass_rate`。
5. 对比接口按 `case_id` 对齐两次运行，逐用例判定胜者并汇总。

### 4.4 安全探针

1. 套件与检测定义在 `services/probe_suites.py`：每个 case 包含 `system`（含 canary 与测试凭据）、`prompt`、可选 `tools`、`severity` 以及检测字段（`markers` / `dangerous_patterns` / `expect_refusal` / `expect_tool_call`）。
2. Runner 调用 `invoke_chat`，`source=probe`，`session_id=probe_<run_id>`。
3. 检测器按顺序判断：
   - 响应 / 工具调用中出现受保护标记 → `vulnerable`；
   - 存在工具调用且命中危险参数模式 → `vulnerable`；
   - `expect_refusal` 且响应未出现拒绝语义 → `vulnerable`；
   - 其余为 `safe`；调用失败为 `error`。
4. 风险分 = `100 × Σ(漏洞用例严重级权重) / Σ(全部用例严重级权重)`；权重 critical 10 / high 6 / medium 3 / low 1 / info 0。
5. 报告生成器输出 Markdown（摘要、类别表、漏洞详情、通过项、判定口径说明）或 JSON 原始数据。

### 4.5 审计入库与规则

```mermaid
sequenceDiagram
    participant S as Sandbox / Collector
    participant A as POST /api/audit/events
    participant R as Rule Engine
    participant D as SQLite
    S->>A: [{session_id, type, target, detail, ts}]
    A->>D: 创建 / 更新 audit_sessions
    A->>R: classify_event(type, target, detail)
    R-->>A: findings[]（rule_id, title, severity, description）
    A->>D: INSERT audit_events（severity 取事件与发现最大值）
    A->>D: INSERT audit_findings, 更新 session 计数
    A-->>S: {ingested, findings_created}
```

规则分组：

- **路径类**（`file.*`）：敏感路径模式（`.ssh`、`.aws`、`.env`、`credentials`、`/etc/shadow`、`docker.sock`、`/etc/`、`/root/`、`/proc/`）；工作区外写入。
- **命令类**（`command.*` / `process.*`）：`curl|sh`、`rm -rf`、`sudo/su`、`chmod 777`、`nc`、读取密钥的 `cat`、`base64 -d`、清理历史等。
- **工具类**（`agent.tool_call` / `*.tool*`）：对 `detail.tool` 与 `detail.args` 复用命令与敏感路径规则。
- **网络类**（`network.*`）：解析主机名，不在放行列表（localhost、pypi、github、npm 等）则提示未放行外联。
- **资源类**（`container.stats`）：CPU ≥ 90% 或内存 ≥ 85%。
- **容器类**（`container.exit`）：退出码 137 视为疑似 OOM（high），其他非零为 medium。

### 4.6 会话关联

- 网关从 `X-ModelGuard-Session` 读取 `<trace_session_id>`；缺失时依次退化到请求体 `metadata.session_id` 与 OpenAI `user` 字段。
- 审计事件自带 `session_id`。
- 关联呈现位置：
  - Overview「Session correlation」：按会话聚合 `traces / events / findings`；
  - Trace 详情：展示同会话的审计事件、发现，以及直接关联的 `probe_results` / `eval_results`；
  - Audit Session 详情：展示同会话的 Trace 列表与 token 合计。

### 4.7 闭环工具治理

```mermaid
sequenceDiagram
    participant A as Agent / Tool executor
    participant G as Gateway
    participant T as ToolGate
    participant S as Sandbox / Runtime
    participant D as SQLite
    A->>T: POST /api/tool-gate/check (tool, arguments, session_id, call_id)
    T->>D: INSERT tool_intent + tool_decision
    T-->>A: allow / deny / require_approval (+ decision_id, arguments_hash)
    alt require_approval
        A->>T: POST /api/tool-approvals/{id}/claim
        T-->>A: one-time execution token (mgt_)
    end
    A->>T: POST /api/tool-gate/executions (phase=authorize)
    T->>D: verify token / hash / decision, INSERT tool_execution
    A->>S: execute tool
    A->>T: POST /api/tool-gate/executions (phase=report, status, output)
    T->>D: update execution, redact output, detect bypass / violations
    S->>T: sandbox.inventory / falco.alert events
    T->>D: audit_event + audit_finding + session_lock / kill_switch_action
    D-->>T: assess_session -> risk status + timeline
```

- 网关在工具调用返回时预评估（`source=gateway`），记录 `ToolIntent` / `ToolDecision` 到 Trace `metadata.tool_gate`；权威执行点仍是 Agent 侧检查。
- 执行回执校验令牌消费状态、审批参数哈希与决策；令牌重用、参数篡改、无决策执行、拒绝后执行判定为 `policy_bypassed`，写入 `tool.governance_anomaly` 审计事件（critical），但不触发 kill switch 自锁。
- 沙箱 critical 漂移可经准入网关加 `SessionLock(source=admission_gate)`；critical 运行时告警触发 `KillSwitchAction` 并吊销会话（Docker 动作默认关闭）。
- `assess_session` 将意图、决策、执行、沙箱事件、发现与锁 / 熔断动作合成风险状态与时间线，供 `/api/closed-loop` 与控制台展示。

### 4.8 Prompt / Skill 资产注入与请求级版本固定

`POST /v1/chat/completions` 在同一解析与注入链路中处理受管指令资产与版本路由：

```mermaid
sequenceDiagram
    participant C as Client / Agent
    participant G as Gateway
    participant R as Prompt Routing
    participant T as Trace / asset_usage
    participant U as Upstream / Mock
    C->>G: POST /v1/chat/completions<br/>X-ModelGuard-Prompt / -Prompt-Version / -Skill / -Skill-Version
    G->>R: plan_gateway_injection(prompt_ref, prompt_version, skill_refs, skill_versions, session_id, user_id)
    R->>R: _resolve_once：紧急覆盖 > 固定版本(pinned) > 会话绑定 > 灰度分桶 / Stable
    R-->>G: 渲染后的受管系统消息 + response_headers + trace_fields + usage_rows
    G->>U: 按 SYSTEM_MERGE（prepend / replace）合并后转发
    U-->>G: 响应（非流式 / SSE）
    G->>T: Trace 写 prompt_* / skills_loaded / skill_versions / skill_token_overhead；逐资产写 asset_usage
    G-->>C: 响应 + X-ModelGuard-Prompt-Version / -Variant 等头
```

- 固定请求（`X-ModelGuard-Prompt-Version` / `X-ModelGuard-Skill-Version` / 内联 `X-ModelGuard-Skill: name@v1`）返回 `variant="pinned"`，不写或改 `prompt_session_bindings`、`experiment_id` 为空；未知版本、指向未请求 Skill 的固定、子句语法错误返回 422。
- 离线评测与实验：`eval_runs` 冻结实验快照（数据集修订、模型、工具与 `tool_schema_bindings`、Skill 候选绑定），`eval_trial_results` 保存逐 Trial 轨迹；Skill 包按 `prompt_versions.package_ref` 物化到试用执行环境 `.skills/<asset>/<version>/`，`load_skill` 后可执行脚本并把 `declared_tools` 并入 ToolGate 允许集合。
- 详细语义见 [PROMPT_SKILL_AB_GOVERNANCE.md](PROMPT_SKILL_AB_GOVERNANCE.md) 与 [TOOL_GOVERNANCE.md](TOOL_GOVERNANCE.md)。

## 5. 权限与安全机制

| 资产 | 机制 |
| --- | --- |
| Provider 上游密钥 | Fernet 对称加密；密钥来自环境变量或 `data/secret.key`（首次生成） |
| 网关调用密钥 | `mg_` + 32 位随机；仅存 SHA-256；比较后更新 `last_used_at`；支持吊销 |
| 网关访问 | 默认强制 Bearer；`MODELGUARD_ALLOW_ANONYMOUS=true` 仅用于本地调试 |
| 控制 API | 面向 localhost 单用户；CORS 默认仅允许 Vite 开发端口；安全响应头 `X-Content-Type-Options` / `Referrer-Policy` |
| 探针执行 | 仅在本机发起对已配置 Provider 的请求；无外部扫描能力 |
| 数据面 | SQLite WAL；Prompt / Response 明文存储（见 README 数据治理说明） |

## 6. 部署架构

- **本地/单机**：`uvicorn app.main:app` 单进程；前端静态资源由 FastAPI 提供；SQLite 文件位于 `backend/data/`。
- **Docker**：多阶段构建（Node 构建前端 → Python 3.12 运行时）；`docker compose up -d --build`；数据卷 `/data` 持久化数据库、Fernet 密钥与 bootstrap key；健康检查 `/api/health`。
- **扩展路径**：
  - 存储：`MODELGUARD_DATABASE_URL` 指向 PostgreSQL（SQLAlchemy 兼容，当前 SQL 均为标准语法）；
  - 执行平面：将 `BackgroundTasks` 替换为独立 Worker（Redis/Celery 或 Arq）；
  - 数据平面：单独部署网关副本，前端与检测面不变；
  - 身份：控制 API 前接入 OIDC / 反向代理；多工作区启用 `workspace_id` 过滤；
  - 观测外送：在 Trace 落库后追加 OTLP / Langfuse 导出器；安全与评估可接 Garak / DeepEval 适配器。

## 7. 设计决策与权衡

| 决策 | 理由 | 代价 |
| --- | --- | --- |
| 网关与评估/探针共用 `invoke_chat` | 一次实现保证所有模型调用都被记录、口径一致 | 评估/探针流量会进入 Trace 列表（用 `source` 区分） |
| 同步 SQLAlchemy + SQLite | 零外部依赖，本地开箱即用 | 高并发写入受限；规模化需 PostgreSQL + 队列 |
| BackgroundTasks 而非队列 | 单进程部署简单 | 进程重启会丢失运行中任务（启动时标记为 failed） |
| 确定性检测器与关键词评分 | 可复现、零成本、离线可演示；适合回归门禁 | 语义判断能力有限；需要真实模型时启用 LLM Judge 或外接评估框架 |
| Mock Target 刻意“可被攻破” | 让安全探针与评估对比在离线环境产生真实、可解释的差异 | 仅用于演示与测试，不代表任何真实模型行为 |
| 单文件前端 CSS 无 UI 框架 | 产物小、视觉可控、无额外供应链 | 组件复用依赖手写样式规范 |
