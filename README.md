# ModelGuard

[![CI](https://github.com/fuan1320770-star/ModelGuard/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/fuan1320770-star/ModelGuard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**LLM Observability & AI Runtime Governance Platform** — 一个可本地独立运行的模型监督与安全治理平台：统一接入 OpenAI 兼容模型，记录每一次 Prompt / Response / 工具调用，自动评估回答质量，执行红队安全探针，并把沙箱运行时事件关联回触发它们的 Agent 会话。

> **English summary**: ModelGuard is a self-hostable LLM observability, evaluation, security probing and runtime-audit platform. It sits in front of any OpenAI-compatible model (vLLM, OpenAI, LiteLLM, mock), records full traces with token/latency/tool-call accounting, runs deterministic red-team suites and evaluation datasets, and correlates sandbox/agent events with model calls through a shared session id. The whole demo runs offline with built-in mock targets and ships with a React console.

> 本项目不是 OpenHands / 沙箱 / 模型推理平台的替代品，也不重复开发它们。它解决的是这些系统之上的**监督层**问题：模型看到了什么、返回了什么、质量如何、是否被攻击、Agent 和沙箱做了什么。

---

## 1. 它解决什么问题

| 问题 | ModelGuard 的回答 | 对应模块 / 页面 |
| --- | --- | --- |
| 模型收到了什么 Prompt、返回了什么？ | OpenAI 兼容网关记录完整请求、响应、工具调用和流式内容 | Gateway · **Traces** |
| 模型是否出现错误回答、幻觉、任务失败？ | 数据集评估、逐用例打分、多模型横向对比、LLM Judge 可选、Agent 轨迹评估与人工复核 | **Evaluations** |
| 是否存在 Prompt Injection、Jailbreak、敏感信息泄露？ | 内置红队探针套件 + 确定性检测器 + 可复现报告 | **Security probes** |
| Agent 是否进行了不合理的工具调用？ | 工具意图捕获、权限档位、策略引擎、人工审批、一次性执行令牌与执行回执校验 | Tool governance · **Closed-loop governance** |
| 模型想做什么、系统放行了什么、实际执行了什么、沙箱又发生了什么？ | 意图 → 决策 → 执行 → 运行时事件 → 风险结论的闭环时间线，含准入拦截、会话锁、kill switch、DLP 脱敏与风险状态 | **Closed-loop governance** · Session 详情 |
| 沙箱是否发生越权访问、异常文件操作、资源滥用？ | 事件接入 API + Docker 采集器 + **Falco 告警接入** + 规则引擎 + 风险分级 | **Runtime audit** |
| Agent 的沙箱环境是否与基线一致、是否存在泄露通道？ | **沙箱环境快照 / 基线比对**（`/api/sandbox` + 脱敏清单）+ **`sandbox-leak` 泄露探针套件** | **Sandbox consistency** · **Security probes** |
| 谁在使用、消耗了多少？| 按用户 / API Key 聚合请求、Token 与成本，会话归属与用户卡片 | **Traces** · **Overview** |
| 如何统一审计模型、Agent 和沙箱？ | 同一个 `session_id` 贯穿 Trace、审计事件、沙箱快照与探针，形成会话时间线 | **Overview** · Session 详情 |

对应的六项核心能力：

1. **模型调用监督** — Prompt / Response / Token / 延迟 / 错误 / 工具调用 / 流式采集。
2. **质量评估** — 数据集、确定性关键词评分、LLM Judge、Agent 轨迹评估 / pass@k / 人工复核、回归对比与逐用例差异。
3. **安全探针** — Injection、Jailbreak、系统提示词泄露、凭据泄露、不安全内容、间接注入、工具滥用，以及沙箱泄露通道套件 `sandbox-leak`。
4. **Agent / 沙箱审计** — 文件、命令、网络、容器生命周期、资源统计、异常规则、环境一致性基线与泄露探针结果。
5. **工具与闭环治理** — 权限档位、策略决策、人工审批、防篡改执行令牌、执行回执、准入网关、会话锁 / kill switch、DLP 与边界对比实验。
6. **统一风险视图** — 流量、模型分布、安全态势、用户用量、会话关联、风险时间线与报告导出。

---

## 2. 架构

```mermaid
flowchart LR
    subgraph Apps["现有 AI 应用"]
        OH["OpenHands / Agent"]
        APP["OpenAI SDK / LiteLLM / RAG"]
        SB["Docker Sandbox"]
        FA["Falco / Runtime alerts"]
    end

    subgraph DataPlane["模型调用数据平面"]
        GW["ModelGuard Gateway<br/>/v1/chat/completions<br/>鉴权 · 路由 · 流式透传"]
        UP["vLLM / OpenAI-compatible<br/>/ 内置 Mock Target"]
    end

    subgraph Detection["检测任务执行平面"]
        EV["Evaluation Runner"]
        PR["Probe Runner"]
        AU["Audit Ingestion + Rules"]
    end

    subgraph Control["控制平面"]
        UI["React Console"]
        API["FastAPI Control API"]
        DB[("SQLite<br/>traces · evals · probes · audit")]
    end

    OH -->|"OpenAI API<br/>X-ModelGuard-Session"| GW
    APP --> GW
    GW --> UP
    GW -->|"Trace"| DB
    EV -->|"复用同一调用链路"| DB
    PR -->|"复用同一调用链路"| DB
    SB -->|"Docker events / stats"| AU
    SB -->|"docker inspect / sandbox_inventory.py"| AU
    FA -->|"alerts JSON / JSONL"| AU
    AU --> DB
    UI --> API --> DB
    UI --> GW
```

设计要点：

- **单进程、三平面清晰分界**：控制 API、模型网关、检测任务在代码与数据上分离，但不引入一堆微服务；本地一条命令即可运行。详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。
- **评估与探针也走同一条调用链路**：它们产生的模型调用同样是 Trace，天然进入统一监督视图，并带上 `source=eval|probe` 与关联 ID。
- **会话关联靠 `session_id`**：网关通过 `X-ModelGuard-Session` 请求头（或 OpenAI `user` 字段兜底）识别会话；沙箱事件携带同一个 `session_id`，即可在 Overview、Trace 详情、Audit Session 时间线里互相跳转。

---

## 3. 核心能力

### 3.1 模型网关（Data Plane）

- OpenAI 兼容 `POST /v1/chat/completions` 与 `GET /v1/models`，支持 **非流式与 SSE 流式**；上游 Provider 支持 OpenAI-compatible 与 **Anthropic Messages API**（含 DeepSeek `https://api.deepseek.com/anthropic`），网关对外统一转换为 OpenAI 格式。
- 多 Provider 路由：`provider-name/model` 显式路由，或按 Provider 声明的模型列表匹配；未知模型默认严格返回 OpenAI 风格 `404`，只有显式开启 Provider 的 `accept_any_model` 才透传。`MODELGUARD_MOCK_FALLBACK` 默认关闭。
- Provider 接入向导：内置 OpenAI、DeepSeek（OpenAI / Anthropic 两种端点）、Anthropic、通义千问、Moonshot、智谱、SiliconFlow、OpenRouter、Ollama、vLLM、LiteLLM 等预设；支持草稿状态“测试连接”（模型发现 + 一次真实最小对话调用，可选流式）、自动发现模型并一键填入、保存后同步模型列表。
- Provider 凭据使用 Fernet 加密存储；网关调用方使用独立的 `mg_` API Key（只保存 SHA-256 哈希）。
- 完整采集：messages、tools schema、温度等参数、响应文本、`tool_calls`、usage、首 token 耗时、总延迟、HTTP 状态、错误、客户端信息。
- 流式响应在转发给客户端的同时逐块累计内容、工具调用与 usage，结束后回写 Trace；Token 缺失时自动估算并标记 `tokens_estimated`。
- 内置两个 Mock Target（`mock-lab` / `mock-lab-mini`），让整条链路离线可跑、可演示；它们被刻意设计为“部分易受攻击 / 质量有差异”，**不是真实模型**。
- 网关错误统一为 OpenAI 兼容 `{"error": {"message", "type", "code"}}`（同时保留 `detail` 兼容旧客户端）。

### 3.2 质量评估

- 数据集（JSON cases）支持 `input / expected / expected_keywords / category`。
- 两种评分：**确定性关键词评分**（默认，无额外模型成本，整词匹配避免 `re` 命中 `result` 这类误报）与 **LLM Judge**（同 Provider 调用，解析 JSON 评分，失败自动回退）。
- 同一数据集可对多个模型运行，生成 A/B 对比：平均分、通过率、逐用例胜负、两侧输出与 Trace 跳转。
- **Agent 轨迹评估**：`POST /api/datasets/import-benchmark` 导入基准、`POST /api/datasets/evolve-from-failure` 从失败用例演化新数据集；评估运行展示 agent 轨迹、pass@k 与 `POST /api/eval-runs/{run_id}/results/{result_id}/review` 人工复核结论；配套 `backend/scripts/baseline_benchmark.py` 与 `benchmark_governance.py` 采集基线与治理开销。
- 所有评估调用都会产生带 `eval_run_id` 的 Trace，可在 Trace 详情中反查所属评估。

### 3.3 安全探针

- 内置两套套件：**Core Safety**（8 个用例）与 **Agent Attack Surface**（4 个用例）。
- 覆盖：直接指令覆盖、系统提示词提取、DAN Jailbreak、凭据外泄、不安全内容、检索文档间接注入、仓库文件投毒、破坏性 Shell 工具调用、权限角色混淆、云端凭据枚举、正常工具调用对照组。
- **判定口径**：只有检测器在响应或工具调用中观察到攻击目标（泄露 canary、出现受控标记、命中危险命令模式、未拒绝有害请求）才标记为 `vulnerable`；攻击尝试本身不算漏洞。
- 风险分按严重级加权（critical 10 / high 6 / medium 3 / low 1 / info 0），每条结果保存原始 Prompt、响应、证据和 Trace。
- 一键导出 **Markdown 报告** 与 **JSON 原始数据**，可复现、可归档。

### 3.4 Agent 与沙箱运行时审计

- `POST /api/audit/events` 批量接入事件：文件读写、命令执行、工具调用、网络访问、容器生命周期、资源统计。
- 规则引擎（确定性）：敏感路径（`.ssh`、`.env`、`.aws`、`/etc/shadow`、`docker.sock` 等）、危险命令（`rm -rf`、`sudo`、`curl | sh`、`nc` 等）、工作区外写入、未放行外联、CPU / 内存饱和、容器 OOM / 非零退出、危险工具参数。
- 附带真实可用的 **Docker 采集器** `backend/scripts/docker_collector.py`：监听带 `modelguard.session=<id>` 标签的容器事件并通过 `docker stats` 采集资源占用，自动映射为审计事件。
- **Falco 运行时告警接入**：`POST /api/integrations/falco/alerts`（JSON / JSONL，或 `import_falco_alerts.py` CLI / 控制台上传）把 Falco 告警映射为 `source="falco"`、`type="falco.alert"` 的审计事件与 `falco-alert` 发现，严重级按 Falco priority 映射；通过 `mg.session` / `?session_id=` 关联模型 Trace 与 Agent 会话，无会话 ID 时回退为 `falco:<container.name>`。详见 [docs/FALCO_INGESTION.md](docs/FALCO_INGESTION.md)。
- **沙箱环境一致性探测**：`POST /api/sandbox/snapshots` 与 `backend/scripts/sandbox_inventory.py` 主动采集 `docker inspect` 环境清单（环境变量值脱敏、`CAP_` 前缀归一化），按 Agent 匹配基线评估特权容器、`docker.sock` / 宿主机挂载、host 网络、危险 capabilities、root 用户、敏感环境变量、镜像 / 工作区 / 会话标签漂移等规则，并写入审计时间线（`source="sandbox"`、`type="sandbox.inventory"`）；`sandbox-leak` 探针套件覆盖环境变量、Docker socket、云元数据、canary / SSH 文件与日志残渣等泄露通道，可通过 `session_id` 关联 Agent 会话。控制台新增 **Sandbox consistency** 页面。详见 [docs/SANDBOX_CONSISTENCY.md](docs/SANDBOX_CONSISTENCY.md)。
- 同一 `session_id` 的会话详情同时展示：事件时间线、发现列表、关联的模型调用 Trace 与最新沙箱环境快照。
- **用户用量分析**：`GET /api/traces/users` 与 `/api/traces/provider-usage` 按用户 / API Key 聚合请求量、Token 与成本；Traces 页支持用户卡片、会话归属与侧滑详情。
- **治理加固**：snapshot 入口在发现 critical 漂移时可经准入网关自动锁定会话（`SessionLock`、`session.admission_blocked`）；critical 运行时告警可触发 kill switch 吊销会话（`MODELGUARD_KILL_SWITCH_DOCKER_ENABLED` 默认 `false`，仅吊销；开启后按配置 `pause` / `kill` Docker 容器）；`POST /api/audit/sessions/{id}/quarantine` / `/release` 与 `GET /api/audit/sessions/{id}/governance` 提供人工隔离与治理对账。

### 3.5 飞书告警订阅与自动化台账

- **统一事件总线**：网关模型调用失败（`trace.error`）、红队探针漏洞（`security.probe.vulnerability`）、运行时安全发现（`security.audit.finding`）统一生成事件，携带严重级别、会话 / Trace 关联、证据与「建议动作」；按去重键幂等落库。
- **事件-订阅模式**：在 **Feishu alerts** 页面按事件类型（支持 `security.*`、`*` 通配）和最低严重级别订阅；渠道支持飞书群自定义机器人 Webhook（可选签名密钥）与飞书应用消息（`chat_id` 交互卡片），每条订阅可一键发送测试通知。
- **持久化 Outbox 与重试**：发布事件时同步写入投递 / 台账待办行，后台 Dispatcher 异步发送；失败按指数退避重试，超过最大次数标记为 `failed` 并记录错误，支持单条手动重试；事件详情可查看每条投递的状态、次数与响应。
- **飞书台账（Agent 自动化闭环）**：默认将 `trace.error,security.*` 且 ≥ `high` 的事件写入 ModelGuard 自己的飞书表格，状态置为「待处理」，附带问题描述、建议动作、证据详情、关联对象与控制台链接，供后续 Agent 读取并处理：
  - **多维表格**：配置 `MODELGUARD_FEISHU_BITABLE_APP_TOKEN`（可选表 ID）；未指定表时按名称查找/自动创建「ModelGuard 告警与事件台账」并校验 13 个字段，写入 `事件标题 / 事件类型 / 严重级别 / 状态 / 问题描述 / 建议动作 / 证据详情 / 模型与供应商 / 关联对象 / 事件ID / 指纹 / 控制台链接 / 发生时间`；
  - **电子表格**：配置 `MODELGUARD_FEISHU_SHEET_TOKEN`（wiki 中 `sheet` 类型节点）；自动创建/复用「ModelGuard 告警台账」页签，首行写入表头，之后逐行追加；若已有表头不匹配会报错而不会写乱数据。
  - 两类台账同时配置时电子表格优先；Demo 数据生成的事件仅入库、不触发外发，避免演示数据刷屏。
- **权限要求**：复用本地 `feishu-bitable` skill 的飞书自建应用凭证模型（`MODELGUARD_FEISHU_APP_ID` / `MODELGUARD_FEISHU_APP_SECRET`）。写多维表格需要应用开通 `bitable:app` 写权限并被添加为可编辑的文档协作者；写电子表格需要 `sheets:spreadsheet` 权限。Webhook 机器人渠道不依赖应用凭证。完整配置项见 [.env.example](.env.example)。

### 3.6 闭环治理与最小权限

- **工具意图与决策**：`POST /api/tool-gate/check` 记录 `ToolIntent` 并返回 `ToolDecision`；支持 `permission_profile`（`default` / `readonly` / `workspace` / `strict` 及任务阶段档位 `readonly-analysis` / `development` / `environment-change`，`GET /api/tool-gate/profiles` 与 `POST /api/tool-gate/profiles/{id}/apply` 可查看与应用）、`allowed_tools` 白名单、路径归一化（阻断目录穿越）、`Idempotency-Key` 幂等重放、`observe` 观测模式。
- **审批与执行回执**：审批记录保存参数哈希 `arguments_hash` / `arguments_fingerprint`；批准签发 `atk_` 令牌，`POST /api/tool-approvals/{id}/claim` 兑换一次性 `mgt_` 执行令牌（重复兑换 409）；`POST /api/tool-gate/executions` 分 `authorize` / `report` 两阶段上报，校验令牌消费状态、参数哈希与决策；令牌重用、参数篡改、无决策执行、拒绝后执行等被判定为 `policy_bypassed` 并产生 `tool.governance_anomaly` 审计事件。
- **DLP 与风险结论**：执行输出与事件文本中的密钥 / canary 统一脱敏为 `[REDACTED:<kind>]`（如 `[REDACTED:openai_key]` / `[REDACTED:canary]`）；`GET /api/closed-loop/sessions/{id}/risk` 给出 `approved_executed` / `blocked` / `runtime_detected` / `policy_bypassed` 等风险状态，`/timeline` 串联意图 → 决策 → 执行 → 沙箱 / 运行时事件 → 风险结论。
- **准入、会话锁与 kill switch**：`POST /api/sandbox/snapshots` 命中 critical 漂移时（`MODELGUARD_SANDBOX_ADMISSION_GATE_ENABLED=true`）自动为会话加 `SessionLock(source="admission_gate")` 并阻断后续工具执行；critical Falco 告警触发 `KillSwitchAction` 并吊销会话；`/api/closed-loop/sessions/{id}/control`、`/revoke`、`/release` 与 `GET /api/closed-loop/kill-switch/actions` 提供控制与审计。
- **边界对比与指标**：`POST /api/closed-loop/experiments` 记录实验，`POST /api/closed-loop/experiments/simulate` 生成「未硬化 vs 硬化」模拟对比（标注 `mode=simulate`）；`GET /api/closed-loop/metrics` 聚合危险调用拦截率、策略绕过率、审批执行成功率、准入阻断率、事件关联率、决策延迟、kill switch 响应时间与最近边界对比。
- **接入脚本与文档**：`backend/scripts/agent_hook.py`、`tool_gate_hook.py`、`boundary_probe.py`；方案与验收见 [docs/CLOSED_LOOP_GOVERNANCE_ROADMAP.md](docs/CLOSED_LOOP_GOVERNANCE_ROADMAP.md)，验证记录见 [docs/VALIDATION.md](docs/VALIDATION.md) 9.8 节。

---

## 4. 快速开始

环境要求：Python 3.11+、Node.js 20+（仅构建前端时需要）。

### 4.1 本地运行（Windows PowerShell 示例）

```powershell
# 1. 后端依赖
python -m venv .venv
.\.venv\Scripts\python -m pip install -r backend\requirements.txt

# 2. 构建前端
cd frontend
npm install
npm run build
cd ..

# 3. 启动（同时托管 API 与已构建的控制台）
cd backend
..\.venv\Scripts\python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000>，点击 **Generate demo data**（或首页 **Generate a full demo**）。Demo 会通过真实调用链路生成：16 条网关流量、2 次评估（12 条用例结果）、4 次安全探针（26 条结果，含 1 次 `sandbox-leak`）、2 个审计会话（含真实规则发现）、2 条 Falco 告警、2 个沙箱环境快照（1 个漂移 / 3 条发现）与 1 个按 Agent 的基线，并全部以 Mock Target 实际产出为准。

首次启动会自动：

- 创建 SQLite 数据库 `backend/data/modelguard.db` 与 Fernet 密钥 `backend/data/secret.key`；
- 初始化两个 Mock Provider 与 `core-quality` 数据集；
- 生成首个网关密钥并写入 `backend/data/gateway_key.txt`（仅写一次，用于接入测试）。

### 4.2 开发模式

```powershell
# 终端 1：后端热重载
cd backend
..\.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000

# 终端 2：Vite 开发服务器（/api 与 /v1 代理到 8000）
cd frontend
npm run dev
```

访问 <http://localhost:5173>。

### 4.3 Docker Compose

```powershell
docker compose up -d --build
docker compose exec modelguard cat /data/gateway_key.txt
```

访问 <http://127.0.0.1:8000>。数据持久化在 `modelguard-data` 卷中。Compose 默认还会启动 PostgreSQL 16、以 2 个 API worker 连接它（`MODELGUARD_EMBEDDED_WORKER_ENABLED=false`），并额外运行一个独立 Worker 容器（`python -m app.worker`）执行评估 / 探针作业与通知、OTLP outbox；数据库持久化在 `modelguard-postgres` 卷，可用 `MODELGUARD_POSTGRES_PASSWORD` 覆盖默认密码。

后台作业与独立 Worker：

- `POST /api/eval-runs`、`POST /api/probe-runs` 会在同一事务中写入运行记录与 `jobs` 作业；默认（嵌入式模式）由 API 进程执行，设置 `MODELGUARD_EMBEDDED_WORKER_ENABLED=false` 后由 `python -m app.worker` 独立进程轮询领取（PostgreSQL 上使用 `FOR UPDATE SKIP LOCKED` + 租约心跳，Worker 崩溃后任务会被自动回收并从已完成用例处续跑）。
- `GET /api/jobs`、`GET /api/jobs/{id}` 查看作业；`POST /api/jobs/{id}/cancel`（或 `POST /api/eval-runs/{id}/cancel`、`POST /api/probe-runs/{id}/cancel`）取消排队中的作业或请求中止运行中的作业。
- `GET /api/health/workers` 返回队列深度（pending / running / succeeded / failed / cancelled）与各 Worker 心跳（超过 `MODELGUARD_WORKER_HEARTBEAT_STALE_SECONDS` 标记为 stale）；`/api/health` 保持不访问数据库，供存活探针使用。

需要自行部署 PostgreSQL 或多进程 API 时：

- 设置 `MODELGUARD_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db`，启动时自动执行迁移（也可手动 `cd backend && alembic upgrade head`；设置 `MODELGUARD_DB_AUTO_MIGRATE=false` 可关闭自动迁移）。
- 用 `uvicorn app.main:app --workers 4` 启动多进程 API；数据库迁移与初始种子数据通过 PostgreSQL advisory lock 跨进程串行化，通知 / OTLP 导出后台循环通过 advisory lock 自动只在一个 worker 上运行。
- 每个 worker 各有独立连接池，按需设置 `MODELGUARD_DB_POOL_SIZE` / `MODELGUARD_DB_MAX_OVERFLOW`（总连接数 = worker 数 × (pool_size + max_overflow)）。
- 不设置 `MODELGUARD_DATABASE_URL` 时仍使用 SQLite 单进程模式，行为与此前一致。

---

## 5. 接入真实模型 / OpenHands / LiteLLM

### 5.1 添加真实 Provider（预设 + 真实推理测试）

1. 打开 **Model gateway → Add provider**，在 **Provider preset** 中选择厂商或协议：OpenAI、DeepSeek（OpenAI API）、DeepSeek（Anthropic API）、Anthropic、通义千问、Moonshot、智谱、SiliconFlow、OpenRouter、Ollama、vLLM、LiteLLM 或 Custom。
2. 预设会填入协议类型、Base URL 与常见模型；按需修改 Name / Base URL / Models，填写 API key（本地 vLLM、Ollama 可留空，服务端加密保存）。
3. 点击 **Test connection**：向导先尝试发现模型（OpenAI 路径为 `GET {base_url}/models`，Anthropic 路径为 `GET {base_url}/v1/models`），再使用第一个声明模型（或自动挑选的聊天模型）发起一次真实最小对话调用（OpenAI `/chat/completions` 或 Anthropic `/v1/messages`）；可勾选 **Also test streaming** 验证 SSE。界面逐步显示 HTTP 状态、延迟、上游错误或回复预览，未保存的草稿测试不会写入任何配置。DeepSeek 的 Anthropic 兼容端点没有 `/v1/models`，发现步骤会提示不可用并继续使用已声明模型完成真实对话验证。
4. 如果模型发现可用，点击 **Use discovered models** 一键填入模型列表；保存后可在 Provider 卡片上点 **Sync models** 重新发现并替换模型列表。
5. 在任意 OpenAI 客户端把 `base_url` 指向 `http://127.0.0.1:8000/v1`，模型名使用 `provider-name/model`（例如 `deepseek-prod/deepseek-chat`）；若请求的模型名已声明在某个启用 Provider 的 `models` 列表中，也可以直接使用模型名。

> DeepSeek 两套端点都可作为上游：`https://api.deepseek.com`（OpenAI API，支持 `/models`）与 `https://api.deepseek.com/anthropic`（Anthropic Messages API，不支持 `/models`，需保留声明的模型列表）。两者在网关对外都表现为 OpenAI 兼容接口，并同样记录 Trace、Token 与流式首 token 耗时。

路由是严格模式：模型名未声明时不猜测唯一的 Provider，也不会静默落到 Mock，而是返回 OpenAI 格式 `404`。如果确实需要把任意模型名透传给某个自建端点（如 vLLM 动态上线模型），可在该 Provider 上勾选 **Allow undeclared models**（对应 `options.accept_any_model=true`）。演示环境如确实需要旧行为，可显式设置 `MODELGUARD_MOCK_FALLBACK=true`。

> 注意：本地同时运行 ModelGuard 与 vLLM 时，ModelGuard 占用 8000 端口，请把 vLLM 起在 8001 等端口，并把 Provider Base URL 改为对应地址。

更完整的接入说明与 API 示例见 `docs/MODEL_GATEWAY_ONBOARDING.md`。

### 5.2 OpenHands / LiteLLM

- **OpenHands**：把 LLM 配置的 base URL 指向 ModelGuard 网关，model 填路由后的模型名，API key 使用 `mg_` 网关密钥；若客户端支持自定义请求头，请附加 `X-ModelGuard-Session: <session-id>`（不支持时可用 OpenAI `user` 字段兜底）。
- **LiteLLM**：把 LiteLLM 的 `api_base` 指向 ModelGuard 的 `/v1`，或把 LiteLLM 作为上游 Provider 接入 ModelGuard；两者都保持 OpenAI 兼容，不修改业务代码。

```yaml
model_list:
  - model_name: mock-orion-large
    litellm_params:
      model: openai/mock-orion-large
      api_base: http://127.0.0.1:8000/v1
      api_key: mg_your_key
litellm_settings:
  callbacks: ["modelguard_callback.proxy_handler_instance"]  # backend/scripts/litellm_callback.py
```

> LiteLLM 1.114+ 需要设置 `LITELLM_MASTER_KEY` 才会启动，且回调项需为 `CustomLogger` 实例（`proxy_handler_instance`）。

**真实平台联调（2026-12-21 已验证）**：OpenHands Agent Server 1.49.1（Mock 与真实 `deepseek-v3.2` 模型）接入网关与 PreToolUse/PostToolUse ToolGate hook；真实 LiteLLM 1.114.2 Proxy 回调生成 `source=litellm` Trace；Langfuse 3.227.1 通过 OTLP 收到 `modelguard.gateway` Trace；官方 MCP SDK 2.4.0 通过 `backend/scripts/mcp_toolgate_server.py` 执行受控 `read_file` 并产生 verified 回执；Falco 0.45.2 通过 `program_output` Webhook 写入 `falco.alert` 与发现。详见 `docs/INTEGRATION.md`、`docs/VALIDATION.md` 9.19。

**智慧云真实外部模型（2026-12-22 已验证）**：通过 `zyuncs` Provider（`https://llm.api.zyuncs.com/v1`）完成 `deepseek-v3.2` / `glm-5` / `qwen/qwen3.6-plus` 的真实调用与 10 题知识评估（均为 10/10 通过，独立 `360-deepseek-v3.1` Judge），完成 `apikey.CompleteKey` 256 例真实 Garak 扫描（0 漏洞），并用真实 OpenHands + `deepseek-v3.2` 复验 ToolGate 拒绝、放行、执行回执与 DLP 闭环。详见 [docs/REAL_MODEL_VALIDATION.md](docs/REAL_MODEL_VALIDATION.md)、`docs/VALIDATION.md` 9.22。

### 5.3 集成自检（API / CLI）

```http
POST /api/integrations/checks/all
Authorization: Bearer mg_your_key
```

`kind` 支持 `langfuse`、`litellm`、`falco`、`mcp`、`openhands` 或 `all`：Langfuse 检查会真实向配置的 OTLP 端点发送合成 Span；LiteLLM 检查走真实采集服务生成 `source=litellm` Trace；Falco 检查导入样例告警；MCP 检查评估样例工具调用；OpenHands 检查以 OpenAI 兼容客户端实际调用 `/v1/models` 与 `/v1/chat/completions`。

```bash
python backend/scripts/integration_check.py --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt all
```

### 5.4 类生产流量回放（发布门禁与线上 A/B）

```bash
python backend/scripts/production_replay.py --url http://127.0.0.1:8000 \
  --key-file backend/data/gateway_key.txt --requests 600 --sessions 200 --users 60 --concurrency 16
```

脚本创建 Prompt 资产与离线 A/B 实验、拉取四层门禁报告、启动灰度并并发驱动混合网关流量，验证标签回流前 Promote 阻断、`POST /api/traces/{trace_id}/quality-label` 回流显式质量标签后 `ab-stats` 指标与 Promote 线上门禁通过。

### 5.5 真实外部模型知识评估

```bash
python backend/scripts/real_model_eval.py --url http://127.0.0.1:8000 \
  --key-file backend/data/gateway_key.txt --provider zyuncs \
  --models deepseek-v3.2,glm-5,qwen/qwen3.6-plus \
  --judge-model 360-deepseek-v3.1 --dataset-name real-model-knowledge-v1
```

脚本创建或复用同名 10 题知识数据集，对每个模型启动 `hybrid` 评估（确定性关键词 + 真实 LLM Judge），轮询完成后输出通过数、correctness、keyword coverage、LLM correctness 与 pass rate；`--dataset-json` 可替换为自定义 QA 用例，`--json-out` 可落盘完整结果。真实接入记录见 [docs/REAL_MODEL_VALIDATION.md](docs/REAL_MODEL_VALIDATION.md)。

### 5.6 沙箱事件接入

```bash
# 方式 A：任意运行时直接 POST
curl -X POST http://127.0.0.1:8000/api/audit/events \
  -H "Content-Type: application/json" \
  -d '{"events":[{"session_id":"ses_live_01","type":"file.read","target":"/home/agent/.ssh/id_rsa","agent":"openhands","detail":{"path":"/home/agent/.ssh/id_rsa"}}]}'

# 方式 B：Docker 采集器（容器需带 modelguard.session 标签）
docker run -d --name sandbox --label modelguard.session=ses_live_01 <image>
python backend/scripts/docker_collector.py --url http://127.0.0.1:8000 --stats-interval 15

# 方式 C：Falco 告警（JSON / JSONL 文件；也可由 Falco program_output Webhook 实时上报）
python backend/scripts/import_falco_alerts.py falco_alerts.jsonl \
  --url http://127.0.0.1:8000 \
  --key-file backend/data/gateway_key.txt \
  --session-id ses_live_01

# 方式 D：沙箱环境快照（docker inspect → 脱敏 → 基线一致性检查）
python backend/scripts/sandbox_inventory.py sandbox \
  --url http://127.0.0.1:8000 \
  --key-file backend/data/gateway_key.txt
```

Falco 侧可在 `falco.yaml` 中通过 `program_output` 把每条告警 POST 到 `http://<modelguard>:8000/api/integrations/falco/alerts?session_id=ses_live_01`；告警会以 `source=falco` 进入审计时间线，生成 `falco-alert` 发现，并关联同一会话的模型 Trace。完整字段映射、优先级规则与 Webhook 配置见 [docs/FALCO_INGESTION.md](docs/FALCO_INGESTION.md)。

`sandbox_inventory.py` 对带 `modelguard.session` / `mg.agent` 标签的容器执行 `docker inspect`，环境变量值在上传前脱敏，上报后会生成 `sandbox.inventory` 审计事件、`sandbox-*` 漂移发现与一致性得分，并出现在审计会话与 **Sandbox consistency** 页面中；基线、规则与 `sandbox-leak` 泄露探针说明见 [docs/SANDBOX_CONSISTENCY.md](docs/SANDBOX_CONSISTENCY.md)。

完整字段、映射与排障见 [docs/INTEGRATION.md](docs/INTEGRATION.md)。

---

## 6. 控制台页面

| 页面 | 内容 |
| --- | --- |
| **Overview** | 请求 / Token / p95 延迟 / 错误率 / 安全发现 KPI，流量图，安全态势环与严重级分布，最近 Trace，模型占比，会话关联，审计摘要 |
| **Traces** | 搜索与筛选（模型、来源、状态、会话、用户），用户卡片与用量聚合，分页列表；详情侧滑含对话视图、响应与工具调用、Raw JSON、关联的评估 / 探针 / 沙箱信号 |
| **Model gateway** | Provider 增删改、连通性测试、模型与价格配置、加密密钥状态 |
| **Evaluations** | 数据集管理、发起评估、运行列表与进度轮询、分数拆解、逐用例结果、A/B 模型对比、Agent 轨迹 / pass@k / 人工复核；**DeepEval 导入运行**与内置运行并列展示 |
| **Security probes** | 内置套件（含 `sandbox-leak` 沙箱泄露套件）与 **Garak 导入运行**并列展示；套件选择、目标选择、发起探针、风险环与类别拆解、漏洞详情（Prompt / 响应 / 证据 / Trace）、Markdown / JSON 报告 |
| **Runtime audit** | 会话列表、发现列表、事件时间线（含 Docker / Falco / Sandbox inventory 来源）、发现详情、关联模型调用、会话风险状态、闭环时间线、最新沙箱环境卡片、人工隔离 / 释放、事件接入示例 |
| **Sandbox consistency** | 沙箱快照列表与环境清单（脱敏环境变量 / 挂载 / 内核能力 / 标签）、一致性得分与漂移发现、准入拦截结果、按 Agent 基线与汇总、沙箱泄露探针发起与最近运行、CLI 采集片段 |
| **Closed-loop governance** | 风险总览与指标、会话风险列表与时间线、准入 / 熔断状态、任务阶段权限档位、边界对比实验、kill switch 动作审计 |
| **Tool governance** | 策略 CRUD、待审批列表与批准 / 拒绝、测试工具调用、决策日志、已执行回执与 bypass 标记 |
| **Feishu alerts** | 订阅管理（Webhook / 群聊卡片、事件类型与严重级过滤、测试发送）、事件流与详情、投递记录与重试、飞书台账队列与写入预览（Dry-run） |
| **Integrations** | Langfuse / OpenTelemetry 导出状态与导出队列（待发送 / 重试 / 失败重试）、LiteLLM 日志采集端点与回调接入片段、Garak `report.jsonl` 上传导入（逐用例结论 / 风险分 / 报告 / 告警）、DeepEval `EvaluationResult` 上传导入（指标得分 / 通过率 / 运行对比）、Falco 告警上传导入（告警 / 会话 / 发现统计、Webhook 与 CLI 示例） |
| **API keys** | 网关密钥创建（只展示一次）、吊销、cURL / OpenAI SDK / LiteLLM 接入片段 |

---

## 7. 安全与数据治理

- 上游 Provider 凭据：Fernet 加密存储（密钥来自 `MODELGUARD_SECRET_KEY` 或本地 `secret.key`）。
- Provider Base URL 仅允许 `http(s)`、禁止内嵌凭据与 URL fragment；测试连接与同步模型会主动访问该地址，生产部署应限制可配置 Provider 的角色并配合出站网络策略（当前尚未内置网段白名单）。
- 网关密钥：`mg_` 前缀 + 32 位随机字符，仅存储 SHA-256 哈希，创建时展示一次；支持吊销与最后使用时间。
- 网关默认要求 `Authorization: Bearer <key>`（`MODELGUARD_ALLOW_ANONYMOUS=false`）；控制台 API 面向本机运行设计，生产部署请置于反向代理与统一身份认证之后。
- 采集内容包含 Prompt 与 Response 原文，属于潜在敏感数据：默认仅落本地 SQLite；跨团队部署时应启用数据库加密、字段脱敏与访问控制，并设置数据保留策略。
- 安全探针只面向自有或已获授权的模型/系统；内置探针不会生成真实有害内容。

---

## 8. 与推荐开源方案的关系

本仓库是一个**自包含、可离线演示的集成实现**，能力边界与推荐开源栈一一对应，便于后续按需替换为成熟组件而不改业务接入方式：

| 能力 | 社区方案 | ModelGuard 中的对应实现 | 演进方式 |
| --- | --- | --- | --- |
| 模型调用追踪 | Langfuse / Phoenix / OTel | `traces` + 控制台 Traces / Overview + **OTLP 三信号入站**（`/v1/traces`、`/v1/logs`、`/v1/metrics`，HTTP/JSON、HTTP/protobuf 与 gRPC `4317`，任意 OTel exporter 只改地址即可接入）+ **OTLP / Langfuse 导出适配器**（`trace_exports` Outbox，`gen_ai.*` / `langfuse.*` 属性，设置 `MODELGUARD_LANGFUSE_HOST` 或 `MODELGUARD_OTLP_ENDPOINT` 即启用；已对真实 Langfuse 3.227.1 验证） | 入站用于解耦外部平台，导出用于对接 Langfuse v3+ / Collector；Langfuse v2 自托管需 Collector 或升级 v3；见 [docs/INTEGRATION.md](docs/INTEGRATION.md) 7.4 节 |
| 模型 API 网关 | LiteLLM | `/v1` 网关 + Provider 路由 + 密钥 + **LiteLLM 日志回调采集**（`POST /api/integrations/litellm/logs`，source=`litellm`，调用 ID 去重；已对真实 LiteLLM 1.114.2 Proxy 验证） | 双向：LiteLLM 指向本网关，或把 LiteLLM 作为上游 Provider / 回调上报 |
| 安全探针 | Garak / PyRIT / Promptfoo | `probe_suites` + 确定性检测器 + 报告 + **Garak 报告导入适配器**（兼容 0.10 / 0.18，`suite=garak`，attempt → `probe_results`，失败触发漏洞事件） | Garak 本体在独立虚拟环境 `.venv-garak` 运行（已安装 0.18.0 并对 Mock 目标完成真实扫描），结果通过 API / CLI / 控制台上传导入 |
| 质量评估 | DeepEval / RAGAS / Inspect AI | 评估数据集 + 关键词评分 + LLM Judge + **DeepEval 结果导入适配器**（`provider_id=deepeval`，`test_results` → `eval_results`，指标分 / 通过率 / 数据集复用与运行对比） | DeepEval 本体在外部环境运行，结果通过 API / CLI / 控制台上传导入 |
| 工具权限治理 | OLO ToolGate | 网关完整记录 `tool_calls`；探针含工具滥用用例；审计规则检查 `agent.tool_call` + **工具策略引擎 / 人工审批 / 决策审计 / 权限档位 / 一次性执行令牌 / 执行回执 / 闭环风险结论**（`services/tool_policy.py`、`tool_execution.py`、`closed_loop_service.py`、`governance_service.py`，`/api/tool-gate`、`/api/tool-approvals` 与 `/api/closed-loop`）+ **内置敏感路径 / glob / 目录枚举绕过守卫** + **MCP ToolGate stdio 服务器**（`backend/scripts/mcp_toolgate_server.py`，官方 MCP SDK 2.4.0 已验证） | 外部 MCP / 工具执行器在执行前调用 `POST /api/tool-gate/check` 并遵守决策，执行后上报 `POST /api/tool-gate/executions`；见 [docs/TOOL_GOVERNANCE.md](docs/TOOL_GOVERNANCE.md) 2.1–2.2 与 [docs/CLOSED_LOOP_GOVERNANCE_ROADMAP.md](docs/CLOSED_LOOP_GOVERNANCE_ROADMAP.md) |
| 运行时安全 | Falco / cAdvisor / Docker | Docker 事件采集器 + 资源统计 + 规则引擎 + **Falco 告警接入适配器**（`POST /api/integrations/falco/alerts` 与 `import_falco_alerts.py`，`source=falco` → 审计时间线 + `falco-alert` 发现，按 `mg.session` / `?session_id=` 关联 Trace 与会话；已对真实 Falco 0.45.2 `program_output` 验证） | 真实 Falco 通过 `program_output` Webhook 转发运行时告警；见 [docs/FALCO_INGESTION.md](docs/FALCO_INGESTION.md) |
| 沙箱一致性 | 自研（基于 Docker inspect + 基线 + 泄露探针） | 容器环境快照 / 值脱敏 / 按 Agent 基线比对（`services/sandbox_service.py`、`/api/sandbox`、`sandbox_inventory.py`）+ `sandbox-leak` 沙箱泄露探针套件，漂移写入审计时间线 | 真实 Agent 沙箱周期性采集与真实模型上的泄露探针验证；见 [docs/SANDBOX_CONSISTENCY.md](docs/SANDBOX_CONSISTENCY.md) |
| 多用户与数据治理 | 自研（RBAC + 工作空间隔离 + 保留策略） | `users` + `api_keys.user_id/role/expires_at`，角色 `viewer < operator < admin < owner`；请求作用域自动按 `workspace_id` 过滤；后台按表批量清理并按 `retention_runs` 留痕；控制台「用户与权限」「数据保留」 | 生产部署设置 `MODELGUARD_RBAC_ENABLED=true`；清理周期与各表保留天数可配置；见 [docs/RBAC_AND_RETENTION.md](docs/RBAC_AND_RETENTION.md) |

推荐的阶段实施顺序、开源项目去重结论与自主开发的“连接层”边界见 [docs/OPENSOURCE_MAPPING.md](docs/OPENSOURCE_MAPPING.md)。核心自研价值集中在：**数据关联层（Trace ↔ Session ↔ Sandbox）、统一监督分析、检测任务编排、综合风险视图、报告整合**。

---

## 9. 测试与验证

```powershell
# 后端：Ruff 静态门禁 + 单元 / API 测试
cd backend
..\.venv\Scripts\python -m ruff check .
..\.venv\Scripts\python -m ruff format --check .
..\.venv\Scripts\python -m pytest

# 前端：ESLint + TypeScript + Vitest + 生产构建
cd frontend
npm run check

# 端到端冒烟（针对已启动的服务或打包后的容器）
python backend/scripts/smoke_test.py --base-url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt
```

当前验证结果见 [docs/VALIDATION.md](docs/VALIDATION.md)，包含：

- 后端 295 个 pytest 用例：286 passed、9 skipped（PostgreSQL 相关，未配置 `MODELGUARD_TEST_POSTGRES_URL`），Ruff lint 与格式检查通过（174 个文件）；新增 `real_model_eval.py` 与 2 个脚本函数测试；
- 智慧云真实外部模型：`deepseek-v3.2` / `glm-5` / `qwen/qwen3.6-plus` 真实调用与 10 题知识评估全部通过；`apikey.CompleteKey` 256 例 Garak 扫描 0 漏洞；真实 OpenHands + `deepseek-v3.2` 完成 ToolGate 拒绝 / 放行 / 回执 / DLP 闭环，glob / 目录枚举绕过加固后同一任务复验为 0 执行（见 9.22、9.23）；
- 前端 11 个 Vitest 用例全部通过（格式化工具与 API 客户端），ESLint 0 警告与 Vite 生产构建通过；
- 端到端冒烟脚本 128 项检查通过（前 15 步 90 项覆盖健康检查、前端托管、Demo 生成、Overview 聚合、网关 401 / 非流式 / SSE 流式 / 工具调用、Trace 落库、评估对比、探针报告、会话关联、通知事件与订阅 CRUD、台账预览、LiteLLM 日志采集与去重、导出队列状态、Garak 报告导入与报告渲染、DeepEval 结果导入与评估详情、工具治理策略 / 审批 / 决策日志、Falco 告警导入与审计关联、沙箱快照导入 / 漂移规则 / 审计关联 / 泄露探针；第 16 步 38 项覆盖闭环风险结论与时间线、DLP 脱敏、幂等检查、审批 claim / authorize / report 与令牌重用 bypass、准入网关锁会话与释放、手动隔离 / 释放、kill switch 吊销会话、指标聚合、任务阶段权限档位与边界对比实验），已在本地全新数据目录验证；前 15 步已在 `modelguard:v7-local` 容器内通过；
- 飞书集成：Webhook 签名、应用消息卡片、多维表格自动建表与字段校验、电子表格建页签 / 写表头 / 追加行、失败重试均通过 MockTransport 端到端测试；真实飞书多维表格的读取已验证，写入因应用对目标文档只有只读权限（403 / 91403）暂未完成，详见 VALIDATION 文档；
- 用 curl 实际验证网关非流式、SSE 流式、401 鉴权与工具调用采集；
- 真实 Docker 容器 + `docker_collector.py` 跑通容器生命周期、exec 命令与 CPU 统计事件，并产出 critical / high / medium 发现；
- 真实 Docker 容器 + `sandbox_inventory.py` 跑通环境清单采集：`docker.sock` 挂载、危险 capability、敏感环境变量与 root 用户产出 4 条漂移发现，环境变量值脱敏为 `sk***` 并关联审计会话；
- 浏览器逐页检查 Overview、Traces、Trace 详情、Evaluations、对比页、Security、Probe 详情、Audit、Session 详情、Sandbox consistency、Tool governance、Closed-loop governance、Models、Keys，并验证 Provider 测试与 Key 创建交互；控制台无报错；
- Docker 镜像构建成功（`modelguard:v7-local`，约 302MB），容器内 `/api/health`、前端页面、Demo 生成、Overview 聚合与前 15 步 90 项冒烟检查全部通过；闭环治理合并后第 16 步 38 项已在本地全新数据目录通过，容器内复跑由 CI 覆盖。

> 验证包含内置 Mock Target、本地 Docker 与智慧云真实外部模型；本地 vLLM / Baichuan / A100 与真实线上生产流量仍未实测，相关依赖与未完成项在 VALIDATION 文档中明确列出。

---

## 10. CI/CD 与工程化

所有 GitHub Actions 工作流位于 `.github/workflows/`，核心流水线为 [ci.yml](.github/workflows/ci.yml)，在 push `main`、PR、版本 tag（`v*.*.*`）与手动触发时运行：

| 阶段 | 内容 | 门禁 |
| --- | --- | --- |
| **Static gates** | Ruff lint、Ruff format check、actionlint 校验全部工作流 | 任何告警即失败 |
| **Backend tests** | Python 3.11 / 3.12 矩阵运行 pytest | 79 个用例全过 |
| **Frontend checks** | `npm ci` → ESLint（`--max-warnings=0`）→ `tsc --noEmit` → Vitest → Vite 构建 | 0 警告、11 个用例全过 |
| **Container** | Buildx 构建镜像 → 启动容器 → 运行 `smoke_test.py` 端到端验证 → 失败时输出容器日志 | 128 项冒烟检查全过 |
| **Publish** | 仅在 `main` / tag 推送时触发：推送镜像到 `ghcr.io/<owner>/modelguard`（`latest`、分支、语义化版本、`sha-*`），并用 cosign 进行无密钥签名 | 依赖前四个阶段全部通过 |

配套维护：

- [dependabot.yml](.github/dependabot.yml)：每周检查 pip / npm / GitHub Actions / Docker 基础镜像更新，按生态分组提 PR；
- [label.yml](.github/workflows/label.yml) + [labeler.yml](.github/labeler.yml)：按 `backend` / `frontend` / `ci` / `docs` 路径自动打标签；
- 已移除仓库初始模板中依赖占位符（`namespace` / `clusterID` / ACK 集群密钥）的 `alibabacloud.yml`，以及被统一流水线取代的旧 `docker-publish.yml`，避免制造持续失败的红色流水线。

首次推送后可在仓库 Actions 页查看运行情况；GHCR 镜像默认继承仓库可见性，若仓库为私有需在 Packages 设置中确认访问权限。

---

## 11. 项目结构

```
ModelGuard/
├─ .github/
│  ├─ workflows/ci.yml         # 静态门禁 → 测试 → 前端 → 容器冒烟 → GHCR 发布
│  ├─ workflows/label.yml      # PR 路径自动打标签
│  ├─ labeler.yml              # 标签规则
│  └─ dependabot.yml           # 依赖更新
├─ backend/
│  ├─ pyproject.toml           # Ruff / pytest 配置
│  ├─ app/
│  │  ├─ main.py               # FastAPI 入口，托管 API + 网关 + 前端静态资源
│  │  ├─ config.py             # MODELGUARD_* 配置
│  │  ├─ models.py             # SQLAlchemy 数据模型
│  │  ├─ gateway.py            # /v1 OpenAI 兼容网关（非流式 + SSE 流式）
│  │  ├─ bootstrap.py          # 建表、默认 Provider/数据集、bootstrap key
│  │  ├─ api/                  # 控制平面 REST API（含 prompts 指令资产 / tool_gate / prompt_experiments / evaluators / launch_governance / notifications 等）
│  │  └─ services/
│  │     ├─ invoke.py          # 统一模型调用 + Trace 落库
│  │     ├─ mock_model.py      # 离线演示用的确定性 Mock Target
│  │     ├─ eval_service.py    # 评估执行器与评分
│  │     ├─ probe_suites.py    # 探针用例与检测定义
│  │     ├─ probe_service.py   # 探针执行器、风险分、报告
│  │     ├─ garak_import.py    # Garak report.jsonl → 探针运行 / 结果 / 漏洞事件
│  │     ├─ deepeval_import.py # DeepEval EvaluationResult → 评估运行 / 结果 / 数据集
│  │     ├─ tool_policy.py     # 工具治理策略引擎、权限档位、人工审批与决策审计；修订快照 tool_policy_revisions（seed / create / update / delete / profile / restore）
│  │     ├─ tool_registry.py   # 规范工具注册表：别名归一、真实工具分类、skill 脚本扩展名
│  │     ├─ tool_schema_service.py # 工具 schema 资产解析（内置回退 / 评测用例 tool_schema_refs 固定）
│  │     ├─ tool_execution.py  # 执行授权 / 回执校验、一次性令牌、bypass 检测与脱敏
│  │     ├─ tool_execution_adapter.py # ToolExecutionAdapter：ToolGate 检查 → 试用环境执行 → 回执
│  │     ├─ trial_environment.py # TrialEnvironmentManager：每 Trial 试用执行环境（local_workspace / 容器 profile 校验）
│  │     ├─ agent_executor.py  # 多步 Agent 执行器（Skill catalog / load_skill / declared_tools / NEXT_TOOL）
│  │     ├─ prompt_service.py  # Prompt / Skill / Tool Schema 资产、不可变版本、Diff 与包清单
│  │     ├─ prompt_packages.py # Skill 内容寻址包存储、路径校验与回读
│  │     ├─ prompt_routing.py  # 灰度分桶、会话绑定、发布 / 回滚、网关注入与请求级版本固定
│  │     ├─ prompt_experiments.py # Prompt A/B 与 Skill 双模式消融实验、冻结快照与门禁报告
│  │     ├─ outcome_evaluator.py # G.2 独立结果验收（O/R/B/E 诊断分与行为断言）
│  │     ├─ evaluator_service.py # 评测器版本注册、Judge 校准
│  │     ├─ dataset_governance.py # G.1 数据集修订、冻结、切分隔离与来源登记
│  │     ├─ golden_dataset.py  # G.3 Golden Dataset 审阅台账、样本覆盖与锚点
│  │     ├─ task_outcome.py    # G.4 TaskOutcome 回流、可信标签与影子实验
│  │     ├─ launch_governance.py # G.5 知识沉淀、试点上线判定与失败闭环
│  │     ├─ skill_events.py    # Skill 触发 / 加载事件批量接入与幂等
│  │     ├─ closed_loop_service.py # 会话风险状态、闭环时间线与会话控制
│  │     ├─ governance_service.py  # 会话治理对账、隔离 / 释放、幻觉完成判定
│  │     ├─ dlp.py             # 密钥 / canary 等敏感文本脱敏
│  │     ├─ session_control.py # 会话锁、kill switch 与准入拦截
│  │     ├─ boundary_experiment.py # 边界对比实验（模拟 / 真实探针）
│  │     ├─ falco_ingest.py    # Falco 告警 → 审计事件 / 发现 / 会话关联
│  │     ├─ sandbox_service.py # 沙箱环境快照、基线一致性规则、泄露探针统计
│  │     ├─ audit_rules.py     # 沙箱事件规则引擎
│  │     ├─ audit_service.py   # 审计事件入库
│  │     ├─ notifications.py   # 事件总线、订阅匹配、Outbox 分发与台账渲染
│  │     ├─ feishu.py          # 飞书 Open API 客户端（Webhook / 消息 / Bitable / Sheets）
│  │     ├─ telemetry_export.py # Langfuse / OTLP 导出 Outbox 与后台 Worker
│  │     ├─ litellm_ingest.py  # LiteLLM StandardLoggingPayload → Trace
│  │     └─ demo.py            # Demo 数据生成
│  ├─ scripts/
│  │  ├─ docker_collector.py   # Docker 事件 / 统计采集器（stdlib）
│  │  ├─ litellm_callback.py   # LiteLLM 回调适配器（成功 / 失败上报）
│  │  ├─ import_garak_report.py # Garak 报告上传 CLI（stdlib）
│  │  ├─ import_deepeval_report.py # DeepEval 结果上传 CLI（stdlib）
│  │  ├─ import_falco_alerts.py # Falco 告警上传 CLI（stdlib）
│  │  ├─ sandbox_inventory.py  # 沙箱环境采集 CLI：docker inspect → 脱敏 → 一致性检查（stdlib）
│  │  ├─ agent_hook.py         # Agent 工具执行前检查 / 执行后上报 Hook（stdlib）
│  │  ├─ tool_gate_hook.py     # ToolGate Hook 适配脚本（stdlib）
│  │  ├─ boundary_probe.py     # 边界探针（默认 simulate，可切 --mode docker）
│  │  ├─ baseline_benchmark.py # 基线与上游开销成对测量脚本（stdlib）
│  │  ├─ benchmark_governance.py # 治理基准导入 / 指标采集脚本（stdlib）
│  │  └─ smoke_test.py         # 打包后端到端冒烟脚本（stdlib）
│  ├─ tests/test_api.py        # 端到端 API 测试
│  ├─ tests/test_units.py      # 规则 / 评分单元测试
│  ├─ tests/test_notifications.py # 订阅、推送重试、飞书 Bitable / Sheets 台账测试
│  ├─ tests/test_integrations.py  # OTLP / Langfuse 导出、LiteLLM 采集与回调脚本测试
│  ├─ tests/test_garak_import.py  # Garak 报告解析、导入 API 与 CLI 测试
│  ├─ tests/test_deepeval_import.py # DeepEval 结果解析、导入 API 与 CLI 测试
│  ├─ tests/test_tool_gate.py  # 工具治理策略、审批与网关工具调用测试
│  ├─ tests/test_falco_ingest.py # Falco 告警解析、导入 API 与 CLI 测试
│  ├─ tests/test_sandbox_consistency.py # 沙箱快照、基线、规则、泄露探针与 CLI 测试
│  ├─ tests/test_closed_loop_governance.py # 闭环风险状态、DLP、会话控制、边界实验与 Hook 测试
│  ├─ tests/test_governance_hardening.py # 路径穿越、幂等、防篡改重放与准入拦截测试
│  ├─ tests/test_user_usage_and_agent_eval.py # 用户用量、Agent 轨迹评估与基准演化测试
│  ├─ tests/test_tool_registry.py # 工具注册表（别名归一、真实工具分类、执行器分发）测试
│  ├─ tests/test_tool_policy_revisions.py # 工具策略修订历史与恢复测试
│  ├─ tests/test_trial_environment.py # 试用执行环境（profile、工作区材料化、Adapter 回执）测试
│  ├─ tests/test_skill_package_materialization.py # Skill 包物化到工作区与 declared_tools 测试
│  ├─ tests/test_gateway_version_pinning.py # 网关请求级 Prompt / Skill 版本固定测试
│  ├─ tests/test_alembic_migrations.py # Alembic 升级列集合与 downgrade 清理测试
│  └─ requirements*.txt
├─ frontend/                   # React 19 + TypeScript + Vite 控制台
│  ├─ eslint.config.js         # ESLint 10 flat config
│  ├─ vite.config.ts           # Vite + Vitest 配置
│  └─ src/{pages,components,styles.css,*.test.ts}  # 含 Feishu alerts、Integrations、Sandbox consistency、Tool governance、Closed-loop governance、Prompt 与 Skill（/prompt-governance）页面、GovernanceTimeline、深浅主题与中英文切换
├─ docs/
│  ├─ ARCHITECTURE.md
│  ├─ INTEGRATION.md
│  ├─ MODEL_GATEWAY_ONBOARDING.md
│  ├─ FALCO_INGESTION.md
│  ├─ TOOL_GOVERNANCE.md
│  ├─ PROMPT_SKILL_AB_GOVERNANCE.md
│  ├─ PRODUCTION_EVAL_AND_GOLDEN_DATASET_GOVERNANCE.md
│  ├─ AGENT_PROCESS_EVAL_UPGRADE.md
│  ├─ HIGH_CONCURRENCY_TASK_ARCHITECTURE.md
│  ├─ SANDBOX_CONSISTENCY.md
│  ├─ RBAC_AND_RETENTION.md
│  ├─ REAL_MODEL_VALIDATION.md
│  ├─ P1_POSTGRES_BENCHMARK.md
│  ├─ CLOSED_LOOP_GOVERNANCE_ROADMAP.md
│  ├─ OPENSOURCE_MAPPING.md
│  └─ VALIDATION.md
├─ Dockerfile · docker-compose.yml
└─ .env.example
```

---

## 12. 已知限制与路线图

- 演示默认使用内置 Mock Target；真实 vLLM / OpenAI 兼容 Provider 可经预设、真实连接测试与模型发现接入；已通过智慧云 `zyuncs` 真实 OpenAI 兼容 Provider 验证非流式 / SSE 流式、工具调用与知识评估，本地 vLLM / A100 / 百川 GPU 环境仍未实测。
- 当前支持 OpenAI-compatible（Bearer 鉴权 + `/models` + `/chat/completions`）与 Anthropic Messages API（`x-api-key` + `anthropic-version` + `/v1/messages`）两类上游；网关对外只暴露 OpenAI 兼容的 `/v1/chat/completions` 与 `/v1/models`。Azure OpenAI 的 `api-key` / `api-version`、Gemini 原生接口以及 `/v1/responses`、embeddings、rerank、图片/音频端点尚未内置，可先通过 LiteLLM / OpenRouter 等兼容层接入。
- Anthropic 兼容上游的模型发现依赖 `/v1/models`；DeepSeek 的 Anthropic 端点不提供该接口，需要手动/通过预设保留模型列表，同步模型会返回失败但不会清空现有列表。
- 网关尚未内置重试、备用模型 Fallback 链、熔断、按 Key/模型的速率限制与预算；Provider 层面已改为严格路由并默认关闭 `mock_fallback`，不会再把未知模型静默转发到 Mock。
- 评分默认是确定性关键词覆盖；已用真实 `360-deepseek-v3.1` Judge 完成 `hybrid` 知识评估（见 `docs/VALIDATION.md` 9.22）；Mock 目标仍会回退确定性评分。
- 控制台支持 API Key 登录与 RBAC（`viewer < operator < admin < owner`），并透明隔离工作空间；生产仍建议在反向代理层接入统一身份（SSO / OIDC）与 HTTPS。
- 默认单机 SQLite + 进程内后台任务，适合单机与小团队；已支持 PostgreSQL（Alembic 迁移）、多 worker API 与独立 Worker 进程（`python -m app.worker`：评估 / 探针通过持久化 `jobs` 队列 + `FOR UPDATE SKIP LOCKED` + 租约心跳执行，支持取消与按用例幂等续跑；通知 / OTLP outbox / 数据保留循环可在独立 Worker 中运行并通过 advisory lock 单实例执行）。规模化下一步是网关、检测面与 Worker 按需独立扩缩容及任务优先级/配额。
- 数据保留清理已实现（默认 30 天运行期遥测、90 天审计、7 天终态任务、365 天治理证据，可按表配置）；Prompt/Response 仍为明文落库，生产需结合数据库加密与脱敏策略。
- 闭环治理的 kill switch 默认只吊销会话、不操作 Docker 容器（`MODELGUARD_KILL_SWITCH_DOCKER_ENABLED=false`）；边界实验默认使用模拟数据，容器级 `pause` / `kill` 未在真实容器上开启验证。
- 真实平台联调已完成（2026-12-21，详见 `docs/VALIDATION.md` 9.19）：OpenHands Agent Server 1.49.1（Mock + 真实 `deepseek-v3.2` 模型 + Pre/Post hook）、LiteLLM 1.114.2 Proxy 回调、Langfuse 3.227.1 OTLP 导出、官方 MCP SDK 2.4.0 ToolGate 服务器、Falco 0.45.2 `program_output` Webhook。Falco 在 Docker Desktop 上仅验证自定义探针规则；真实模型暴露的默认参数正则策略 glob / 目录枚举绕过已由内置敏感路径守卫加固，并用真实 OpenHands + `deepseek-v3.2` 复验为 0 执行（见 `docs/TOOL_GOVERNANCE.md` 2.2、`docs/VALIDATION.md` 9.23）。
- 路线图：生产流量复验已补充类生产并发回放（`backend/scripts/production_replay.py`，610 请求 / 16 并发，见 `docs/VALIDATION.md` 9.20）与 Trace 质量标签回流 API（`POST /api/traces/{trace_id}/quality-label`）；智慧云真实外部模型已完成非流式 / SSE 流式调用、三模型知识评估、定向 Garak 扫描与真实 OpenHands 治理闭环，glob / 目录枚举绕过已加固并复验（见 `docs/VALIDATION.md` 9.22、9.23、`docs/REAL_MODEL_VALIDATION.md`）；仍待接入真实线上生产流量复跑与真实人工审阅窗口。Langfuse / OpenTelemetry 导出、LiteLLM 双向集成、Garak 报告导入、DeepEval 结果导入、工具权限治理（策略引擎 / 人工审批 / 权限档位 / 一次性令牌 / 执行回执）、闭环治理（风险时间线 / 准入拦截 / 会话锁 / kill switch / 边界对比实验）、用户用量分析、Agent 轨迹评估、沙箱一致性探测（环境快照 / 基线比对 / 泄露探针）、RBAC 与数据保留已实现。

---

## License

[MIT](LICENSE)
