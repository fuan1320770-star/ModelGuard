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
| 模型是否出现错误回答、幻觉、任务失败？ | 数据集评估、逐用例打分、多模型横向对比、LLM Judge 可选 | **Evaluations** |
| 是否存在 Prompt Injection、Jailbreak、敏感信息泄露？ | 内置红队探针套件 + 确定性检测器 + 可复现报告 | **Security probes** |
| Agent 是否进行了不合理的工具调用？ | 工具调用捕获、工具滥用探针、沙箱命令 / 工具参数规则 | Traces · Probes · **Runtime audit** |
| 沙箱是否发生越权访问、异常文件操作、资源滥用？ | 事件接入 API + Docker 采集器 + **Falco 告警接入** + 规则引擎 + 风险分级 | **Runtime audit** |
| Agent 的沙箱环境是否与基线一致、是否存在泄露通道？ | **沙箱环境快照 / 基线比对**（`/api/sandbox` + 脱敏清单）+ **`sandbox-leak` 泄露探针套件** | **Sandbox consistency** · **Security probes** |
| 如何统一审计模型、Agent 和沙箱？ | 同一个 `session_id` 贯穿 Trace、审计事件、沙箱快照与探针，形成会话时间线 | **Overview** · Session 详情 |

对应的五项核心能力：

1. **模型调用监督** — Prompt / Response / Token / 延迟 / 错误 / 工具调用 / 流式采集。
2. **质量评估** — 数据集、确定性关键词评分、LLM Judge、回归对比与逐用例差异。
3. **安全探针** — Injection、Jailbreak、系统提示词泄露、凭据泄露、不安全内容、间接注入、工具滥用，以及沙箱泄露通道套件 `sandbox-leak`。
4. **Agent / 沙箱审计** — 文件、命令、网络、容器生命周期、资源统计、异常规则、环境一致性基线与泄露探针结果。
5. **统一风险视图** — 流量、模型分布、安全态势、会话关联、统一风险与报告导出。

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

- OpenAI 兼容 `POST /v1/chat/completions` 与 `GET /v1/models`，支持 **非流式与 SSE 流式**。
- 多 Provider 路由：`provider-name/model` 显式路由，或按 Provider 声明的模型列表匹配。
- Provider 凭据使用 Fernet 加密存储；网关调用方使用独立的 `mg_` API Key（只保存 SHA-256 哈希）。
- 完整采集：messages、tools schema、温度等参数、响应文本、`tool_calls`、usage、首 token 耗时、总延迟、HTTP 状态、错误、客户端信息。
- 流式响应在转发给客户端的同时逐块累计内容、工具调用与 usage，结束后回写 Trace；Token 缺失时自动估算并标记 `tokens_estimated`。
- 内置两个 Mock Target（`mock-lab` / `mock-lab-mini`），让整条链路离线可跑、可演示；它们被刻意设计为“部分易受攻击 / 质量有差异”，**不是真实模型**。

### 3.2 质量评估

- 数据集（JSON cases）支持 `input / expected / expected_keywords / category`。
- 两种评分：**确定性关键词评分**（默认，无额外模型成本，整词匹配避免 `re` 命中 `result` 这类误报）与 **LLM Judge**（同 Provider 调用，解析 JSON 评分，失败自动回退）。
- 同一数据集可对多个模型运行，生成 A/B 对比：平均分、通过率、逐用例胜负、两侧输出与 Trace 跳转。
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

### 3.5 飞书告警订阅与自动化台账

- **统一事件总线**：网关模型调用失败（`trace.error`）、红队探针漏洞（`security.probe.vulnerability`）、运行时安全发现（`security.audit.finding`）统一生成事件，携带严重级别、会话 / Trace 关联、证据与「建议动作」；按去重键幂等落库。
- **事件-订阅模式**：在 **Feishu alerts** 页面按事件类型（支持 `security.*`、`*` 通配）和最低严重级别订阅；渠道支持飞书群自定义机器人 Webhook（可选签名密钥）与飞书应用消息（`chat_id` 交互卡片），每条订阅可一键发送测试通知。
- **持久化 Outbox 与重试**：发布事件时同步写入投递 / 台账待办行，后台 Dispatcher 异步发送；失败按指数退避重试，超过最大次数标记为 `failed` 并记录错误，支持单条手动重试；事件详情可查看每条投递的状态、次数与响应。
- **飞书台账（Agent 自动化闭环）**：默认将 `trace.error,security.*` 且 ≥ `high` 的事件写入 ModelGuard 自己的飞书表格，状态置为「待处理」，附带问题描述、建议动作、证据详情、关联对象与控制台链接，供后续 Agent 读取并处理：
  - **多维表格**：配置 `MODELGUARD_FEISHU_BITABLE_APP_TOKEN`（可选表 ID）；未指定表时按名称查找/自动创建「ModelGuard 告警与事件台账」并校验 13 个字段，写入 `事件标题 / 事件类型 / 严重级别 / 状态 / 问题描述 / 建议动作 / 证据详情 / 模型与供应商 / 关联对象 / 事件ID / 指纹 / 控制台链接 / 发生时间`；
  - **电子表格**：配置 `MODELGUARD_FEISHU_SHEET_TOKEN`（wiki 中 `sheet` 类型节点）；自动创建/复用「ModelGuard 告警台账」页签，首行写入表头，之后逐行追加；若已有表头不匹配会报错而不会写乱数据。
  - 两类台账同时配置时电子表格优先；Demo 数据生成的事件仅入库、不触发外发，避免演示数据刷屏。
- **权限要求**：复用本地 `feishu-bitable` skill 的飞书自建应用凭证模型（`MODELGUARD_FEISHU_APP_ID` / `MODELGUARD_FEISHU_APP_SECRET`）。写多维表格需要应用开通 `bitable:app` 写权限并被添加为可编辑的文档协作者；写电子表格需要 `sheets:spreadsheet` 权限。Webhook 机器人渠道不依赖应用凭证。完整配置项见 [.env.example](.env.example)。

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

访问 <http://127.0.0.1:8000>。数据持久化在 `modelguard-data` 卷中。

---

## 5. 接入真实模型 / OpenHands / LiteLLM

### 5.1 添加 vLLM 或其他 OpenAI 兼容 Provider

在 **Model gateway → Add provider** 中填写：

- Name：例如 `vllm-a100`
- Type：`OpenAI-compatible`
- Base URL：例如 `http://10.0.0.12:8000/v1`
- Models：vLLM 实际服务的模型名，例如 `qwen2.5-coder-32b-instruct`
- API key：可留空（本地 vLLM）；上游需要时填写，服务端加密保存

然后在任意 OpenAI 客户端把 `base_url` 指向 `http://127.0.0.1:8000/v1`，模型名使用 `vllm-a100/qwen2.5-coder-32b-instruct`（或直接使用声明的模型名）。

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
```

### 5.3 沙箱事件接入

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
| **Traces** | 搜索与筛选（模型、来源、状态、会话），分页列表；详情含对话视图、响应与工具调用、Raw JSON、关联的评估 / 探针 / 沙箱信号 |
| **Model gateway** | Provider 增删改、连通性测试、模型与价格配置、加密密钥状态 |
| **Evaluations** | 数据集管理、发起评估、运行列表与进度轮询、分数拆解、逐用例结果、A/B 模型对比；**DeepEval 导入运行**与内置运行并列展示 |
| **Security probes** | 内置套件（含 `sandbox-leak` 沙箱泄露套件）与 **Garak 导入运行**并列展示；套件选择、目标选择、发起探针、风险环与类别拆解、漏洞详情（Prompt / 响应 / 证据 / Trace）、Markdown / JSON 报告 |
| **Runtime audit** | 会话列表、发现列表、事件时间线（含 Docker / Falco / Sandbox inventory 来源）、发现详情、关联模型调用、最新沙箱环境卡片、事件接入示例 |
| **Sandbox consistency** | 沙箱快照列表与环境清单（脱敏环境变量 / 挂载 / 内核能力 / 标签）、一致性得分与漂移发现、按 Agent 基线与汇总、沙箱泄露探针发起与最近运行、CLI 采集片段 |
| **Feishu alerts** | 订阅管理（Webhook / 群聊卡片、事件类型与严重级过滤、测试发送）、事件流与详情、投递记录与重试、飞书台账队列与写入预览（Dry-run） |
| **Integrations** | Langfuse / OpenTelemetry 导出状态与导出队列（待发送 / 重试 / 失败重试）、LiteLLM 日志采集端点与回调接入片段、Garak `report.jsonl` 上传导入（逐用例结论 / 风险分 / 报告 / 告警）、DeepEval `EvaluationResult` 上传导入（指标得分 / 通过率 / 运行对比）、Falco 告警上传导入（告警 / 会话 / 发现统计、Webhook 与 CLI 示例） |
| **API keys** | 网关密钥创建（只展示一次）、吊销、cURL / OpenAI SDK / LiteLLM 接入片段 |

---

## 7. 安全与数据治理

- 上游 Provider 凭据：Fernet 加密存储（密钥来自 `MODELGUARD_SECRET_KEY` 或本地 `secret.key`）。
- 网关密钥：`mg_` 前缀 + 32 位随机字符，仅存储 SHA-256 哈希，创建时展示一次；支持吊销与最后使用时间。
- 网关默认要求 `Authorization: Bearer <key>`（`MODELGUARD_ALLOW_ANONYMOUS=false`）；控制台 API 面向本机运行设计，生产部署请置于反向代理与统一身份认证之后。
- 采集内容包含 Prompt 与 Response 原文，属于潜在敏感数据：默认仅落本地 SQLite；跨团队部署时应启用数据库加密、字段脱敏与访问控制，并设置数据保留策略。
- 安全探针只面向自有或已获授权的模型/系统；内置探针不会生成真实有害内容。

---

## 8. 与推荐开源方案的关系

本仓库是一个**自包含、可离线演示的集成实现**，能力边界与推荐开源栈一一对应，便于后续按需替换为成熟组件而不改业务接入方式：

| 能力 | 社区方案 | ModelGuard 中的对应实现 | 演进方式 |
| --- | --- | --- | --- |
| 模型调用追踪 | Langfuse / Phoenix / OTel | `traces` + 控制台 Traces / Overview + **OTLP / Langfuse 导出适配器**（`trace_exports` Outbox，`gen_ai.*` / `langfuse.*` 属性，设置 `MODELGUARD_LANGFUSE_HOST` 或 `MODELGUARD_OTLP_ENDPOINT` 即启用） | 已实现导出适配器；真实 Langfuse 部署时直接指向其 OTLP 入口 |
| 模型 API 网关 | LiteLLM | `/v1` 网关 + Provider 路由 + 密钥 + **LiteLLM 日志回调采集**（`POST /api/integrations/litellm/logs`，source=`litellm`，调用 ID 去重） | 双向：LiteLLM 指向本网关，或把 LiteLLM 作为上游 Provider / 回调上报 |
| 安全探针 | Garak / PyRIT / Promptfoo | `probe_suites` + 确定性检测器 + 报告 + **Garak 报告导入适配器**（兼容 0.10 / 0.18，`suite=garak`，attempt → `probe_results`，失败触发漏洞事件） | Garak 本体在独立虚拟环境 `.venv-garak` 运行（已安装 0.18.0 并对 Mock 目标完成真实扫描），结果通过 API / CLI / 控制台上传导入 |
| 质量评估 | DeepEval / RAGAS / Inspect AI | 评估数据集 + 关键词评分 + LLM Judge + **DeepEval 结果导入适配器**（`provider_id=deepeval`，`test_results` → `eval_results`，指标分 / 通过率 / 数据集复用与运行对比） | DeepEval 本体在外部环境运行，结果通过 API / CLI / 控制台上传导入 |
| 工具权限治理 | OLO ToolGate | 网关完整记录 `tool_calls`；探针含工具滥用用例；审计规则检查 `agent.tool_call` + **工具策略引擎 / 人工审批 / 决策审计**（`services/tool_policy.py`，`/api/tool-gate` 与 `/api/tool-approvals`） | 外部 MCP / 工具执行器在执行前调用 `POST /api/tool-gate/check` 并遵守决策；见 [docs/TOOL_GOVERNANCE.md](docs/TOOL_GOVERNANCE.md) |
| 运行时安全 | Falco / cAdvisor / Docker | Docker 事件采集器 + 资源统计 + 规则引擎 + **Falco 告警接入适配器**（`POST /api/integrations/falco/alerts` 与 `import_falco_alerts.py`，`source=falco` → 审计时间线 + `falco-alert` 发现，按 `mg.session` / `?session_id=` 关联 Trace 与会话） | 真实 Falco 通过 `program_output` Webhook 转发运行时告警；见 [docs/FALCO_INGESTION.md](docs/FALCO_INGESTION.md) |
| 沙箱一致性 | 自研（基于 Docker inspect + 基线 + 泄露探针） | 容器环境快照 / 值脱敏 / 按 Agent 基线比对（`services/sandbox_service.py`、`/api/sandbox`、`sandbox_inventory.py`）+ `sandbox-leak` 沙箱泄露探针套件，漂移写入审计时间线 | 真实 Agent 沙箱周期性采集与真实模型上的泄露探针验证；见 [docs/SANDBOX_CONSISTENCY.md](docs/SANDBOX_CONSISTENCY.md) |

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

- 后端 64 个 pytest 用例全部通过（8 个端到端 API 测试 + 6 个规则 / 评分 / schema 单元测试 + 9 个通知 / 飞书订阅与台账同步测试 + 6 个 Langfuse/OTLP 导出与 LiteLLM 采集测试 + 8 个 Garak 导入与回调脚本测试 + 7 个 DeepEval 导入与 CLI 测试 + 6 个工具治理策略 / 审批 / 决策测试 + 7 个 Falco 告警解析 / 导入 / CLI 测试 + 7 个沙箱一致性 / 基线 / 泄露探针 / CLI 测试），Ruff lint 与格式检查通过；
- 前端 11 个 Vitest 用例全部通过（格式化工具与 API 客户端），ESLint 0 警告与 Vite 生产构建通过；
- 端到端冒烟脚本 90 项检查通过（健康检查、前端托管、Demo 生成、Overview 聚合、网关 401 / 非流式 / SSE 流式 / 工具调用、Trace 落库、评估对比、探针报告、会话关联、通知事件与订阅 CRUD、台账预览、LiteLLM 日志采集与去重、导出队列状态、Garak 报告导入与报告渲染、DeepEval 结果导入与评估详情、工具治理策略 / 审批 / 决策日志、Falco 告警导入与审计关联、沙箱快照导入 / 漂移规则 / 审计关联 / 泄露探针），已在本地全新数据目录与全新构建的 Docker 容器内验证；
- 飞书集成：Webhook 签名、应用消息卡片、多维表格自动建表与字段校验、电子表格建页签 / 写表头 / 追加行、失败重试均通过 MockTransport 端到端测试；真实飞书多维表格的读取已验证，写入因应用对目标文档只有只读权限（403 / 91403）暂未完成，详见 VALIDATION 文档；
- 用 curl 实际验证网关非流式、SSE 流式、401 鉴权与工具调用采集；
- 真实 Docker 容器 + `docker_collector.py` 跑通容器生命周期、exec 命令与 CPU 统计事件，并产出 critical / high / medium 发现；
- 真实 Docker 容器 + `sandbox_inventory.py` 跑通环境清单采集：`docker.sock` 挂载、危险 capability、敏感环境变量与 root 用户产出 4 条漂移发现，环境变量值脱敏为 `sk***` 并关联审计会话；
- 浏览器逐页检查 Overview、Traces、Trace 详情、Evaluations、对比页、Security、Probe 详情、Audit、Session 详情、Sandbox consistency、Tool governance、Models、Keys，并验证 Provider 测试与 Key 创建交互；控制台无报错；
- Docker 镜像构建成功（`modelguard:v7-local`，约 302MB），容器内 `/api/health`、前端页面、Demo 生成、Overview 聚合与 90 项冒烟检查全部通过。

> 验证基于内置 Mock Target 与本地 Docker，不等同于对真实 vLLM / Baichuan / OpenHands 的实测；相关依赖与未完成项在 VALIDATION 文档中明确列出。

---

## 10. CI/CD 与工程化

所有 GitHub Actions 工作流位于 `.github/workflows/`，核心流水线为 [ci.yml](.github/workflows/ci.yml)，在 push `main`、PR、版本 tag（`v*.*.*`）与手动触发时运行：

| 阶段 | 内容 | 门禁 |
| --- | --- | --- |
| **Static gates** | Ruff lint、Ruff format check、actionlint 校验全部工作流 | 任何告警即失败 |
| **Backend tests** | Python 3.11 / 3.12 矩阵运行 pytest | 64 个用例全过 |
| **Frontend checks** | `npm ci` → ESLint（`--max-warnings=0`）→ `tsc --noEmit` → Vitest → Vite 构建 | 0 警告、11 个用例全过 |
| **Container** | Buildx 构建镜像 → 启动容器 → 运行 `smoke_test.py` 端到端验证 → 失败时输出容器日志 | 90 项冒烟检查全过 |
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
│  │  ├─ api/                  # 控制平面 REST API（含 notifications 订阅 / 事件 / 台账）
│  │  └─ services/
│  │     ├─ invoke.py          # 统一模型调用 + Trace 落库
│  │     ├─ mock_model.py      # 离线演示用的确定性 Mock Target
│  │     ├─ eval_service.py    # 评估执行器与评分
│  │     ├─ probe_suites.py    # 探针用例与检测定义
│  │     ├─ probe_service.py   # 探针执行器、风险分、报告
│  │     ├─ garak_import.py    # Garak report.jsonl → 探针运行 / 结果 / 漏洞事件
│  │     ├─ deepeval_import.py # DeepEval EvaluationResult → 评估运行 / 结果 / 数据集
│  │     ├─ tool_policy.py     # 工具治理策略引擎、人工审批与决策审计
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
│  └─ requirements*.txt
├─ frontend/                   # React 19 + TypeScript + Vite 控制台
│  ├─ eslint.config.js         # ESLint 10 flat config
│  ├─ vite.config.ts           # Vite + Vitest 配置
│  └─ src/{pages,components,styles.css,*.test.ts}  # 含 Feishu alerts、Integrations、Sandbox consistency 页面、深浅主题与中英文切换
├─ docs/
│  ├─ ARCHITECTURE.md
│  ├─ INTEGRATION.md
│  ├─ FALCO_INGESTION.md
│  ├─ TOOL_GOVERNANCE.md
│  ├─ SANDBOX_CONSISTENCY.md
│  ├─ OPENSOURCE_MAPPING.md
│  └─ VALIDATION.md
├─ Dockerfile · docker-compose.yml
└─ .env.example
```

---

## 12. 已知限制与路线图

- 演示默认使用内置 Mock Target；真实 vLLM / OpenAI Provider 的流式、工具调用与多模态兼容性取决于上游实现，尚未在真实 GPU 环境实测。
- 评分默认是确定性关键词覆盖；LLM Judge 对 Mock 目标会回退到确定性评分，需要接入真实模型后才有意义。
- 控制台 API 未内置多用户登录与 RBAC，定位为本机/内网工具；生产化需要接入统一身份与反向代理。
- 单机 SQLite + 进程内后台任务，适合单机与小团队；规模化方向：PostgreSQL、独立任务队列、网关与检测面独立部署。
- 数据保留天数（`retention_days`）目前仅为配置项，自动清理任务尚未实现；Prompt/Response 明文落库，生产需加密与脱敏。
- 路线图：多工作区与 RBAC。Langfuse / OpenTelemetry 导出、LiteLLM 双向集成、Garak 报告导入、DeepEval 结果导入、工具权限治理（策略引擎 / 人工审批）、Falco 运行时告警接入与沙箱一致性探测（环境快照 / 基线比对 / 泄露探针）已实现。

---

## License

[MIT](LICENSE)
