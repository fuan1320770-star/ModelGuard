# 开源方案映射与实施路线

本文档说明 ModelGuard 与推荐开源栈（Langfuse、LiteLLM、Garak、DeepEval、OLO ToolGate、Falco 等）的对应关系、去重结论，以及本仓库为何先提供一个自包含的集成实现。第三方项目的许可证、Star、维护状态与具体能力以各自仓库当前状态为准，正式引入前应再次核对其 LICENSE、Release 与部署依赖。

## 1. 定位

**ModelGuard 不是一个模型部署平台，而是面向现有 AI 应用的模型与 Agent 运行监督治理平台。**

它不重复开发 OpenHands、代码沙箱、模型推理框架，也不与功能重叠的框架同时部署。核心竞争力是：

1. 观察模型调用（Prompt / Response / Token / 延迟 / 工具调用）；
2. 评估回答质量并支持模型升级前后的回归对比；
3. 检测 Prompt Injection、Jailbreak、凭据泄露、工具滥用等安全风险；
4. 监督 Agent 工具调用与沙箱运行时行为；
5. 把模型 Trace、Agent 会话、沙箱事件关联到同一个视图并输出统一报告。

## 2. 推荐开源栈与职责去重

| 层 | 选型（建议） | 职责 | 不与谁重复 | 何时引入 |
| --- | --- | --- | --- | --- |
| 模型调用追踪 | **Langfuse**（替代 Phoenix） | Prompt / Response / Token / 延迟 / 成本、Trace 与 Session 分析、Web UI | 不与 Phoenix 同时部署；先使用其内置采集，后续按需扩展 OpenTelemetry | 阶段 1 |
| 模型 API 网关 | **LiteLLM**（视路由/预算需求决定是否与 Langfuse Gateway 并存） | OpenAI 兼容入口、多模型路由、Key、预算、限流、回退 | 不重复建设网关能力 | 阶段 1 |
| 安全探针 | **Garak**（Promptfoo / PyRIT / DeepTeam 作为补充评估） | Prompt Injection、Jailbreak、泄露、不安全内容等探测 | 与 DeepEval 分工：Garak 负责安全，DeepEval 负责质量 | 阶段 1 |
| 质量评估 | **DeepEval**（RAGAS 仅在 RAG 场景补充，Inspect AI 作为备选） | 正确性、幻觉、指令遵循、Agent 任务完成率、回归 | 不与 Garak 混用 | 阶段 2 |
| 工具权限治理 | **OLO ToolGate**（不同时部署其他 ToolGate） | MCP 工具调用权限检查、人工审批、工具审计 | 不在网关层重复实现工具审批 | 阶段 2 |
| 容器运行时安全 | **Falco** | 系统调用级异常检测（越权、提权、反弹 Shell 等） | 与 cAdvisor / Docker Stats 分工：Falco 负责安全事件，后者负责资源监控 | 阶段 3 |
| 资源监控 | cAdvisor / Docker Stats | CPU、内存、网络、容器状态 | — | 阶段 3（先接现有日志与 Docker Stats） |

**去重原则：一个主要功能只保留一个主框架。**

## 3. 五类能力与本仓库实现的对应

本仓库把上述开源能力以**最小可用、离线可演示**的方式内置实现，接口和数据模型预留了替换 / 外接位置：

| 能力 | 推荐社区方案 | 本仓库实现（当前代码） | 接入 / 替换方式 |
| --- | --- | --- | --- |
| 模型调用追踪 | Langfuse / Phoenix / OpenTelemetry | `traces` 表 + `/api/traces` + Traces / Overview 页面；`services/invoke.py` 统一采集 | 在 Trace 落库处增加 OTLP / Langfuse 导出器；或保留 ModelGuard 做关联层、把明细双写到 Langfuse |
| 模型网关 | LiteLLM | `gateway.py`：`/v1/chat/completions`、`/v1/models`、Provider 路由、流式透传、用量与错误采集 | LiteLLM 放在 ModelGuard 之前（`api_base` 指向本网关），或作为本网关的上游 Provider |
| 安全探针 | Garak / PyRIT / Promptfoo / DeepTeam | `probe_suites.py` 两套确定性套件（12 个用例）+ `probe_service.py` 检测与报告 + **Garak 导入适配器**（`services/garak_import.py`，`report.jsonl` → `probe_results`） | 在外部环境执行 Garak 扫描，把结果通过 `POST /api/integrations/garak/import` 或 CLI 导入 |
| 质量评估 | DeepEval / RAGAS / Inspect AI | `eval_service.py`：数据集、关键词评分、LLM Judge、多模型对比 + **DeepEval 导入适配器**（`services/deepeval_import.py`，`test_results` → `eval_results.scores`） | 在外部环境执行 DeepEval 评估，把 `EvaluationResult` 通过 `POST /api/integrations/deepeval/import` 或 CLI 导入 |
| 工具权限治理 | OLO ToolGate | 网关完整记录 `tool_calls`；探针含工具滥用用例；审计规则检查 `agent.tool_call` 参数 + **工具策略引擎 / 人工审批 / 决策审计**（`services/tool_policy.py`，`/api/tool-gate` 与 `/api/tool-approvals`） | 在 `POST /api/audit/events` 前或网关上接入 ToolGate 策略；`tool_decision` 事件类型可驱动审批状态 |
| 沙箱运行时审计 | Falco / cAdvisor / Docker | `docker_collector.py` + `audit_rules.py` + **Falco 告警接入适配器**（`services/falco_ingest.py`，`POST /api/integrations/falco/alerts` 与 `import_falco_alerts.py`）+ Audit 页面 | 把 Falco 告警以 `source=falco` 写入审计时间线并按 `mg.session` / `?session_id=` 关联 Trace 与会话；真实 Falco 通过 `program_output` Webhook 转发；资源部分可接 cAdvisor 指标 |
| 工具调用链观测 | OpenTelemetry | 网关 Trace 原生包含工具调用；会话关联经 `session_id` | 增加 OTel Span 导出，将 Trace / Eval / Probe 串成父子 Span |

## 4. 为什么先做自包含的集成实现

推荐开源栈的每一个项目都很成熟，但把它们同时部署、打通身份、关联数据并形成统一风险视图，本身就是这个方向真正的难点与差异化价值。本仓库因此：

- **先跑通端到端监督闭环**：一个进程、一个数据库、一条命令即可演示网关 → Trace → 评估 → 探针 → 沙箱审计 → 会话关联 → 报告。
- **保持接入方式不变**：对外仍是 OpenAI 兼容 API + REST 事件接入，后续替换底层组件不需要改 OpenHands 等业务侧。
- **把自研集中在连接层**，而不是重写成熟能力：

| 自主开发模块 | 本仓库对应实现 | 后续可扩展方向 |
| --- | --- | --- |
| 数据关联层 | `session_id` 贯穿 traces 与 audit；Trace 详情聚合 eval / probe / audit 信号；Session 时间线 | 引入统一 `trace_id` / `span_id` 标准，支持 OTel Context 传播 |
| 统一监督分析 | Overview 聚合 KPI、流量、模型占比、安全态势、会话关联 | 趋势基线、告警阈值、按项目 / 用户维度 |
| 检测任务编排 | `POST /api/eval-runs`、`POST /api/probe-runs` 后台执行与进度轮询 | 定时回归、CI 门禁、Garak / DeepEval 适配器任务 |
| 综合风险视图 | 安全风险环、严重级分布、模型对比、发现列表、沙箱一致性得分与漂移列表 | 模型 × 会话 × 沙箱联合风险评分 |
| 沙箱一致性探测 | `POST /api/sandbox/snapshots` + `sandbox_inventory.py` 环境清单（值脱敏）、按 Agent 基线比对、漂移写入审计时间线；`sandbox-leak` 探针套件覆盖环境变量 / Docker socket / 云元数据 / canary 文件等泄露通道 | 持续漂移轮询、真实 Agent 运行时自动采集、在真实模型与真实沙箱上执行泄露探针 |
| 报告整合 | 探针 Markdown / JSON 报告，评估对比页 | 合并评估 + 探针 + 审计的统一报告导出 |

## 5. 实施阶段对照

| 阶段 | 推荐任务 | 本仓库状态 |
| --- | --- | --- |
| 1 | 本地平台源码调研，找出可复用功能 | 已明确边界：不重复 OpenHands / 沙箱 / 推理；项目独立存在于 `ModelGuard` 仓库 |
| 2 | LiteLLM + Langfuse 打通模型监督 | 已实现双向接入：Langfuse / OTLP 导出适配器（Outbox + 重试，`gen_ai.*` / `langfuse.*` 属性）与 LiteLLM 日志回调采集（`POST /api/integrations/litellm/logs` + `litellm_callback.py`，含调用 ID 去重与失败通知）；控制台新增 Integrations 页。真实 Langfuse / LiteLLM 实例部署仍待在有环境的机器上验证，配置见 `INTEGRATION.md` 第 7、8 节 |
| 3 | Garak 安全探针 | 已实现 Garak 报告导入适配器：`POST /api/integrations/garak/import` 与 `backend/scripts/import_garak_report.py` 把 `report.jsonl` 的 attempt 转为已完成探针运行（逐用例 verdict、类别 / 严重级、风险分、Markdown 报告与漏洞通知），控制台 Integrations 页支持上传；Garak 本体仍由外部环境运行 |
| 4 | DeepEval 质量评估 | 已实现 DeepEval 结果导入适配器：`POST /api/integrations/deepeval/import` 与 `backend/scripts/import_deepeval_report.py` 把 `EvaluationResult` 的 `test_results` 转为已完成评估运行（逐用例指标分、通过率、数据集复用与运行对比），控制台 Integrations 页支持上传；DeepEval 本体仍由外部环境运行 |
| 5 | OLO ToolGate 工具权限治理 | 已实现工具策略引擎、人工审批流与决策审计：`POST /api/tool-gate/check`（allow / deny / require_approval）、策略 CRUD、审批 approve / deny、决策日志与网关工具调用联动（Trace `metadata.tool_gate` + `tool.call.blocked` / `tool.approval.requested` 事件），控制台新增 Tool governance 页；见 `docs/TOOL_GOVERNANCE.md`。外部 MCP 运行时 / OLO ToolGate 本体部署仍待真实环境验证 |
| 6 | Falco + 沙箱日志运行时审计 | 在既有 Docker 事件 + 资源统计采集与规则引擎之上，实现 Falco 告警接入适配器：`POST /api/integrations/falco/alerts` 与 `backend/scripts/import_falco_alerts.py` 把 Falco JSON / JSONL 告警转为审计时间线事件（`source=falco`、`type=falco.alert`）与 `falco-alert` 规则发现（优先级映射严重级），通过 `mg.session` / `mg.agent`、`?session_id=` 或容器回退会话与模型 Trace、Agent 会话关联；控制台 Integrations 页支持上传与统计；见 `docs/FALCO_INGESTION.md`。Falco 本体仍由外部环境运行 |
| 7 | 沙箱一致性探测（基于 Agent 的环境检索与泄露探针） | 已实现沙箱环境快照、基线与泄露探针：`POST /api/sandbox/snapshots` 与 `backend/scripts/sandbox_inventory.py` 采集 `docker inspect` 环境清单（环境变量值脱敏、`CAP_` 前缀归一化）；按 Agent 匹配基线（`/api/sandbox/baselines`，默认基线 + 精确 / 通配自定义基线）检查特权容器、`docker.sock` / 宿主机挂载、host 网络、危险 capabilities、root 用户、敏感环境变量、镜像 / 工作区 / 会话标签漂移，漂移写入审计时间线（`source=sandbox`、`type=sandbox.inventory`）并发布 `security.audit.finding`；`sandbox-leak` 探针套件覆盖环境变量、Docker socket / 挂载、云元数据、canary / SSH 文件、日志残渣与对照用例，可带 `session_id` / `agent` 关联 Agent 会话；控制台新增 Sandbox consistency 页与审计会话页沙箱卡片；见 `docs/SANDBOX_CONSISTENCY.md`。已用真实 Docker 容器验证环境采集与 4 条漂移规则；真实 Agent 运行时周期采集与真实模型上的泄露探针仍待环境验证 |

## 6. 仍需在真实环境完成的验证

以下目标依赖真实模型 / OpenHands / 开源组件部署，本机当前不可用，因此**未在本仓库验证**：

1. 现有 OpenHands 连接 LiteLLM（或直连 ModelGuard）并发起真实编码任务。
2. 转发到本地 vLLM（A100 / Baichuan 或更合适的 Agent / Coding 模型），验证流式、工具调用、多模态与 usage 字段。
3. Langfuse 中查看 Prompt、Response、Token、延迟与 Session 链路。
4. Garak 对目标模型执行安全扫描并导入结果。
5. DeepEval 评估真实模型回答与幻觉指标。
6. OLO ToolGate 监督指定 MCP 工具调用与人工审批。
7. 真实部署的 Falco 通过 `program_output` Webhook 转发运行时告警，并完成与模型 Trace、Agent Session 的端到端关联（接入适配器与模拟告警已验证）。
8. 在真实 OpenHands / Agent 沙箱容器上周期性运行 `sandbox_inventory.py` 并验证真实模型上的 `sandbox-leak` 泄露探针（环境清单采集与 4 条漂移规则已用真实 Docker 容器验证；探针使用模拟沙箱上下文与 Mock 目标验证）。

建议按上述顺序在具备 GPU 与 OpenHands 环境的机器上逐项验证；每项只需替换或新增适配器，不需要改动业务接入方式与数据关联模型。
