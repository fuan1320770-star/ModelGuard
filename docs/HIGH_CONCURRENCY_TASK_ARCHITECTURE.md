# ModelGuard 高并发与分布式任务调度方案（v2 统一版）

## 1. 背景与目标

ModelGuard 已具备模型网关、离线质量评测、安全探针、Agent 运行时审计、ToolGate、飞书通知和 OTLP 导出等能力。Prompt 与 Skill 版本治理引入三组消融、多次 Trial、多步工具执行及在线灰度后，模型调用、工具决策、Trace 和审计事件的规模将进一步扩大。

本方案统一 P0/P1/P2 高并发底座及 Prompt/Skill 任务契约。在现有 PostgreSQL `jobs` 表与独立 asyncio Worker 上增强 Trial 调度、资源隔离和可恢复执行。本地仍支持 SQLite。Redis/arq 为远期可选扩展，现阶段无需引入独立消息 Broker、通用任务 Outbox 发布器或 Celery。

关联方案见 [PROMPT_SKILL_AB_GOVERNANCE.md](PROMPT_SKILL_AB_GOVERNANCE.md)。本文为前置基础设施设计，Prompt/Skill 的版本、评测及发布门禁仍按该方案实施。

## 2. 当前实现与并发瓶颈

### 2.1 历史压测问题及已提交底座

前序压测团队报告旧网关在约 40 并发时出现服务停滞，连健康检查也无法响应。本次检查确认旧代码的 `chat_completions` 通过 `Depends(get_db)` 持有同步 Session，Provider 等查询后跨上游 `await` 保留事务和连接；后续在事件循环执行同步数据库操作，在连接池耗尽时可能阻塞事件循环，持有连接的协程也无法继续执行释放操作。同时每次鉴权更新 `api_keys.last_used_at`，造成同一密钥热行写竞争。实际根因与 P0 提交的改动吻合。原始压测报告未在此次检查的仓库路径中发现，40 并发故障属于前序团队报告，不能直接代表当前版本容量。

截至 `origin/main` 提交 `3d7eb32`，P0、P1、P2 实现已进入远程主分支。应继续在这套实现上增强。

| 阶段 | 已提交实现及证据 | 本方案处理 |
| --- | --- | --- |
| P0 `9c3ef25` | 网关短事务、线程池数据库操作、脱离 ORM 的 ProviderView、`last_used_at` 默认 60 秒节流、共享 HTTPX Client、连接池耗尽返回 503；新增 40 请求+health、20 SSE 等回归测试 | 最高优先级，复用实现并执行回归和混合负载验收 |
| P1 `24aafb1` | PostgreSQL 16、Alembic、启动迁移互斥、多个 API Worker、通知与 OTLP 主实例选举，以及 PostgreSQL 并发测试 | 保留现有迁移和部署方案，评估实际容量 |
| P2 `3d7eb32` | `jobs` / `worker_heartbeats` 表、事务入队、`SKIP LOCKED` 认领、租约心跳、按 Case 恢复、取消及独立 `app.worker`、任务 API | 直接扩展现有 `jobs`，避免新建并行队列表及第二套运行时 |

以上为现有提交与测试代码检查结果；本次文档修订没有重新运行压测或 CI，不能据此声明具体回归已经通过或给出生产 QPS。

### 2.2 当前底座及待补充项

| 模块 | 当前实现 | 扩容限制 |
| --- | --- | --- |
| 在线模型网关 | P0 短事务、线程池、连接池配置、共享 HTTPX Client | 统一 Provider 并发、在线预留和 RPM/TPM 配额仍待实现 |
| 离线质量/Agent 评测 | P2 `eval_run` Job，按 Case 恢复，独立 Worker | Trial 级并行、执行代数保护、中途结果 fencing 尚待增强 |
| 安全探针 | P2 `probe_run` Job，按用例恢复 | 与评测共享资源时需公平调度及配额隔离 |
| 飞书通知与台账 | 持久化 Outbox、后台轮询、主实例选举 | 主实例切换时的单条租约、外部未知副作用及幂等核对需增强 |
| OTLP 导出 | `TraceExport` 持久化 Outbox、主实例选举和重试 | 大规模并发导出与重复发送证据需进一步验证 |
| 数据库 | P1 PostgreSQL、Alembic、SQLite WAL 本地兼容 | 生产连接预算、索引、队列扫描及写入吞吐需压测 |
| 应用部署 | P1 多 API Worker；P2 独立 `app.worker` | 跨进程全局配额、Worker 池容量及混合负载 SLO 待定 |

实现位置如下。

- [backend/app/gateway.py](../backend/app/gateway.py)、[backend/app/services/invoke.py](../backend/app/services/invoke.py)
- [backend/app/api/eval_runs.py](../backend/app/api/eval_runs.py)、[backend/app/services/eval_service.py](../backend/app/services/eval_service.py)
- [backend/app/api/probe_runs.py](../backend/app/api/probe_runs.py)、[backend/app/services/probe_service.py](../backend/app/services/probe_service.py)
- [backend/app/services/notifications.py](../backend/app/services/notifications.py)、[backend/app/services/telemetry_export.py](../backend/app/services/telemetry_export.py)
- [backend/app/main.py](../backend/app/main.py)、[backend/app/db.py](../backend/app/db.py)、[backend/app/bootstrap.py](../backend/app/bootstrap.py)、[docker-compose.yml](../docker-compose.yml)

P0 回归和 P2 可靠性测试分别见 [backend/tests/test_gateway_concurrency.py](../backend/tests/test_gateway_concurrency.py)、[backend/tests/test_postgres_support.py](../backend/tests/test_postgres_support.py) 和 [backend/tests/test_jobs.py](../backend/tests/test_jobs.py)。核心队列为 [backend/app/services/jobs.py](../backend/app/services/jobs.py) 及 [backend/app/worker.py](../backend/app/worker.py)。

## 3. 总体架构

默认生产架构为 FastAPI + PostgreSQL + 独立 asyncio Worker。PostgreSQL `jobs` 兼任持久化任务队列和任务状态来源，Worker 直接从数据库认领，提交事务后执行异步业务逻辑。每个 Worker 进程复用其事件循环与 HTTP Client。同步数据库操作通过有界线程执行器或经过验证的异步数据库接口完成。该架构复用当前 P2，无需为同一任务额外建立 Broker 消息和发布器。

```mermaid
flowchart LR
    C[控制台 / Agent / SDK] --> A[FastAPI API 与模型网关]
    A --> L[共享配额与流量控制]
    L --> M[上游 LLM Provider]
    A --> D[(PostgreSQL)]
    A --> S[任务提交与业务事务]
    S --> D
    D --> Q[现有 jobs 表与租约认领]
    Q --> E[Evaluation Worker]
    Q --> B[Skill / Agent Worker]
    Q --> G[Probe Worker]
    D --> N[现有 Notification / Export Outbox]
    E --> L
    B --> L
    G --> L
    E --> D
    B --> D
    G --> D
    N --> D
    N --> X[飞书 / OTLP]
    B --> T[ToolGate 与受控工具执行层]
    T --> D
```

### 3.1 处理平面划分

| 平面 | 主要职责 | 扩容方式 |
| --- | --- | --- |
| 在线请求 | 鉴权、版本解析、流量控制、模型请求、SSE 流式响应 | 多个 API/Gateway 实例，负载均衡 |
| 离线任务 | 质量评测、Probe、Skill 消融、Agent 多步执行、统计与报告 | 按队列独立扩容 Worker |
| 治理与数据 | ToolGate、任务状态、发布绑定、实验结果、审计 | PostgreSQL 持久化、事务和索引；高度读写场景再按实测扩展 |
| 外部投递 | 飞书通知与台账、OTLP 导出、失败重试 | 独立 Outbox Worker，按外部服务配额扩容 |

线上鉴权、Provider/版本解析、紧急隔离检查、ToolGate 执行前判定及执行授权必须在调用路径中同步取得确定结果。Trace 后续导出、告警通知、聚合报告可以异步处理；队列积压不得使安全判定进入绕过状态。现有面向 SDK 的模型接口继续直接返回模型响应，SSE 连接在对应 Gateway 实例上持续传输。

### 3.2 本地与生产双模式

| 模式 | 任务执行 | 存储 | 适用场景 |
| --- | --- | --- | --- |
| `local` | 有界的单进程后台执行器、数据库持久化任务及启动恢复 | SQLite | 开发、演示和低并发单机环境 |
| `distributed` | `jobs` + `FOR UPDATE SKIP LOCKED`，独立 `asyncio` Worker | PostgreSQL | 多用户、高并发和多实例生产环境 |

两种模式复用统一的任务提交、状态转换、Handler、Trial 执行和幂等规则。业务模块通过 `TaskScheduler` 接口适配当前 `enqueue_job` 等 P2 服务，禁止另起调度系统。SQLite 本地模式仅支持一个认领调度器实例，认领使用事务和条件更新，避免将 PostgreSQL 行锁语义直接套用到 SQLite。

复用 P1/P2 已有生产 Compose 的 PostgreSQL、API 与 Worker 服务，现有嵌入式模式供本地开发。初期按逻辑任务类型及 Worker 配置分配容量，无需为每个任务种类启动独立服务。任务 payload 仅保存运行记录、快照等引用，凭据、Prompt、文件包和完整轨迹通过授权的数据层读取。通知和 OTLP 沿用既有业务 Outbox。

只有压测确认数据库队列认领、索引/扫描或分布式配额成为瓶颈时，再评估 Redis 配额或 arq 等 asyncio 兼容 Broker 适配器。外部 Broker 一旦引入，才需要补充消息投递一致性方案。Celery 不属于当前实施选型。

## 4. 统一任务队列

### 4.1 队列划分

| 队列 | 任务类型 | 调度优先级与隔离 |
| --- | --- | --- |
| `security` | 安全事件异步分析与告警归并 | 高优先级、预留消费者资源 |
| `evaluation` | Prompt A/B、通用质量评测、Judge | 独立 Worker 并发及 Provider 配额 |
| `skill_ablation` | Skill 强制加载/自主触发、Agent 多步 Trial | 独立 Worker、沙箱配额和任务预算 |
| `probe` | 红队安全探针 | 独立配额，防止探针突发流量影响在线业务 |
| `aggregation` | 实验组汇总、差值、置信区间和门禁报告 | CPU 任务池、限量并行 |
| `notification` | 飞书通知与台账 | 外部服务并发限制、持久化重试 |
| `telemetry` | OTLP 导出与非实时统计 | 可批量发送，独立于安全告警 |

队列为 `jobs.kind`、`priority` 等字段的逻辑调度视图。P2 已支持按类型和优先级认领；现有 `eval_run` 和 `probe_run` 继续兼容，再增量支持 Trial 和汇总任务。通过 Worker 可接收任务类别、预留容量和工作区级公平调度约束积压、在途任务数、执行时间及重试预算，避免单个实验独占 Worker。无需每个逻辑队列独立部署服务。

### 4.2 任务与实验拆分

离线评测使用实验 → 实验组 → Case → Trial 的层级。调度单元优先采用完整 Trial，同一 Trial 的 Agent 多步调用顺序执行，彼此独立的 Trial 可并行。

```mermaid
flowchart TD
    A[提交实验与冻结快照] --> B[创建实验组]
    B --> C[Control]
    B --> D[Skill v1]
    B --> E[Skill v2]
    C --> F[Case × Trial 任务]
    D --> G[Case × Trial 任务]
    E --> H[Case × Trial 任务]
    F --> I[按配额并行执行]
    G --> I
    H --> I
    I --> J[持久化逐 Trial 结果]
    J --> K[汇总与门禁任务]
```

调度拆分不改变评测协议。Prompt/Skill 消融实验的 Control、旧版和新版使用相同数据集、推理参数和其他资产；只改变目标 Skill 是否存在及其版本。按 `case_id × trial_index` 配对汇总，执行顺序交错，减少上游模型时变状态对某一组的集中影响。Forced 与 Autonomous 模式分别统计。

采用有界的分批展开，实验提交时生成快照及预期任务清单，逐批在 `jobs` 创建 Trial 任务，按父任务及幂等键恢复缺失任务。每个 Trial 独立创建 Agent 会话与工具环境，预算累计覆盖整个 Trial。资源不足时等待配额，等待时间与实际推理耗时分别记录。一个组失败、取消或尚未达到全部预期结果时，不触发有效发布门禁。

### 4.3 核心数据模型

以 P2 Alembic `0002` 已创建的 `jobs` 与 `worker_heartbeats` 为统一任务记录，后续迁移增量扩展；`eval_runs.job_id` 与 `probe_runs.job_id` 保持兼容。下表复用实际字段名称，新增项才需要迁移。无需新建 `task_jobs`。

| 字段 | 说明 |
| --- | --- |
| `id` / `workspace_id`（新增后者） | 任务唯一 ID、所属工作区 |
| `kind` / `priority` | 现有任务类型及调度级别，由 kind 路由逻辑队列 |
| `parent_job_id` / `experiment_id` / `run_id`（新增或 payload 引用） | 父任务、实验与领域运行记录关联 |
| `case_id` / `trial_index` / `snapshot_id`（新增或 payload 引用） | 评测最小执行单元及不可变快照引用（允许为空） |
| `idempotency_key`（新增） | 业务幂等键，工作区及任务类型范围内唯一 |
| `payload` / `result` | 现有 JSON 字段，保存输入与结果的授权数据引用或摘要 |
| `status` | 任务生命周期状态，包括 `needs_review`（外部副作用未知，待核对） |
| `attempts` / `max_attempts` / `available_at` | 现有重试次数、上限和下次可认领时间 |
| `locked_by` / `lease_expires_at` | 现有任务认领与执行租约，Worker 存活使用 `worker_heartbeats` |
| `execution_generation`（新增） | 每次认领产生的递增执行代数，用于拒绝未持有租约的旧 Worker 写入 |
| `cancel_requested` / `deadline_at`（新增后者） | 现有取消标志与任务执行截止时间 |
| `created_at` / `started_at` / `finished_at` | 任务生命周期时间戳 |
| `error` / `last_error_code`（新增后者） | 现有错误摘要及结构化错误分类 |

现有 `jobs` 行提交后即持久化入队。可增量增加 `job_attempts` 记录每次认领、失败原因、外部成本及执行 Trace；历史尝试与最终有效结果明确区分。飞书和 OTLP 的既有业务 Outbox 保留。

关键约束及索引包括任务幂等键、`kind + status + available_at`、优先级排序、租约失效时间、实验/运行关联和 `created_at`，具体索引按 PostgreSQL EXPLAIN 和负载测试确定。一个实验组中的 `(run_id, case_id, trial_index)` 只允许一个最终评分结果。每个汇总任务的幂等键包含实验 ID 与报告版本；同一版本重复触发时复用既有汇总。新 Trial 级任务不得与旧 Run 级任务同时执行同一个运行记录。

## 5. 任务可靠性和状态管理

### 5.1 状态机

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> running
    pending --> cancelled
    running --> succeeded
    running --> pending
    running --> failed
    running --> needs_review
    running --> cancel_requested
    cancel_requested --> cancelled
    cancel_requested --> needs_review
    needs_review --> pending
    needs_review --> succeeded
    needs_review --> failed
    needs_review --> cancelled
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

API 返回 `202 Accepted` 时，领域运行记录与 `jobs` 行已在同一事务提交，复用 P2 入队方式。沿用 P2 的 `pending`、`running`、`succeeded`、`failed`、`cancelled`，新增 `needs_review`。图中的 `cancel_requested` 表示运行中的取消标志，实际状态仍为 `running`；退避等待通过 `pending` 与未来的 `available_at` 表示，控制台可将二者分别呈现为正在取消和等待重试。

### 5.2 数据库原子认领、执行代数与恢复

PostgreSQL Worker 使用 P2 的 `FOR UPDATE SKIP LOCKED` 直接认领可执行 `pending` 行。短事务内完成选中任务、更新 `locked_by`、递增 `attempts` 与新增的 `execution_generation`、写入租约及状态，提交后再执行模型或工具。示意 SQL 如下，实际复用 SQLAlchemy 认领函数并补齐截止时间、工作区筛选、尝试上限及首次启动时间。

```sql
WITH candidate AS (
    SELECT id FROM jobs
    WHERE status = 'pending' AND available_at <= :now
        AND NOT cancel_requested AND kind = :kind
    ORDER BY priority DESC, created_at, id
    LIMIT 1 FOR UPDATE SKIP LOCKED
)
UPDATE jobs AS j SET status = 'running', locked_by = :worker_id,
    attempts = attempts + 1,
    execution_generation = execution_generation + 1,
    lease_expires_at = :lease_expires_at
FROM candidate WHERE j.id = candidate.id RETURNING j.*;
```

心跳、续租、完成、失败、释放及 Trial/Case 领域结果写入都必须以任务 ID、`locked_by`、`execution_generation` 及有效租约进行原子校验。领域结果的验证与写入应在同一事务完成，并通过唯一约束保证有效结果只有一份。现有 P2 部分完成和失败逻辑只检查 Worker ID，且采用先读后写方式，必须补齐代数条件更新覆盖所有写入路径。失去认领权后停止新的外部调用；数据库 fencing 与调用级幂等职责独立。

复用 P2 Worker 的恢复循环，周期性检查以下状态。

- 已到期但尚未认领的任务及长时间积压任务。
- Worker 心跳超时、租约已失效的运行任务。
- 已满足依赖条件但未创建汇总任务的实验。

恢复时遵循重试上限、截止时间和执行代数。确认可安全重放才恢复为 `pending`；存在未知外部副作用时进入 `needs_review`，冻结下游依赖并由实际执行证据决定后续动作。旧 Worker 的结果写入必须被当前代数拒绝。外部系统是否实际重复执行需要依靠调用级幂等及核对证据。此流程无需另建任务 Outbox 或发布/恢复进程。

### 5.3 重试、取消与外部副作用

| 情况 | 处理方式 |
| --- | --- |
| 短暂网络故障、Provider 限流或可重试的上游错误 | 在预算内指数退避并加入随机抖动，尊重上游明确提供的重试时间 |
| 参数校验错误、权限拒绝或确定性永久错误 | 记录失败，停止自动重试 |
| ToolGate 拒绝 | 正常安全决策，工具不执行；按评测协议计入结果 |
| 模型拒答、测试断言失败或达到 Agent 步数预算 | 作为已完成的业务评测结果，按协议评分，不因分数低而重跑 |
| Worker 异常退出 | 在租约失效后恢复；根据副作用状态重试或转人工核对 |
| 用户取消 | 未启动任务直接取消，运行中任务协作检查取消标志并释放资源 |

业务层结果幂等不代表上游模型调用、工具执行和外部通知能够物理上仅发生一次。仅在第三方支持幂等时使用稳定的请求幂等键；外部执行结果不明且可能产生不可逆副作用时必须避免盲目重试。模型重试产生的额外 Token、费用及请求 Trace 单独计入执行尝试成本。取消任务时不强行终止已经提交的外部操作，记录最终或未知结果。

大模型 Trial 可以重启整个隔离环境或从可校验的执行检查点恢复。检查点不可证明环境状态一致时，使用明确的重试策略，最终结果只保留一个有效评分并记录所有执行尝试。评测异常与任务真实失败分开统计，确保统计门禁不会因选择性重试高分或低分样本产生偏差。

## 6. 在线流量、Provider 并发与资源配额

### 6.1 全局容量控制

在 Gateway 和全部模型调用 Worker 之间复用统一的 `ProviderLimiter`。所有调用路径，包括主模型、Judge、安全探针及重试请求，在发出之前获取配额。

| 控制维度 | 策略 |
| --- | --- |
| Provider / 模型 | 并发请求数、每分钟请求数（RPM）、每分钟 Token 数（TPM） |
| 工作区 / 用户 / API key | 独立并发上限、提交配额及 Token/费用预算 |
| 在线 / 离线 | 在线请求预留容量、离线共享剩余容量，离线配置单独上限 |
| 沙箱 / 工具 | 同时运行容器数、CPU、内存、工具调用次数及执行时间 |
| 导出及通知 | 按目标地址和平台配额约束请求及重试流量 |

`ProviderLimiter` 先定义统一 `acquire(request_id, provider, workspace, traffic_class, estimated_tokens)`、`renew`、`release(usage)` 语义。单进程模式使用内存 Semaphore 和速率计数；P1/P2 多 API/Worker 进程部署必须共享预算，初期可用 PostgreSQL 短事务、按 Provider/流量类别聚合的配额状态表与请求租约。单 Worker Semaphore 只控制本进程，不能宣称满足全局 RPM/TPM 配额。跨维度配额申请具有原子性，失败时不部分占用资源。配置预留在线容量、限制离线并发，租约绑定请求 ID、具备过期及续约机制；调用完成、异常、取消或 SSE 关闭及时释放，长时间推理持续续约。未来共享配额出现数据库热行瓶颈时，可替换为 Redis 适配器，业务调用契约不变。

TPM 按请求预估输入 Token 和输出预算先行预留，响应结束后按实际或估算 usage 调整记账。结合 Provider 配额、实际错误率及每日费用预算动态降低离线并发。共享配额服务不可用时暂停离线发送，线上按预先配置的保守限额处理或返回 503，防止多实例同时降级突破全局额度。安全授权与审计持久化失败时禁止放开受控工具执行。

### 6.2 HC.0 / P0 优先级与线上 Gateway 验收

以下 P0 事项先验收，再增加离线任务并发；当前远程已有实现，后续修复依实测进行。

- 在每个 API/Worker 事件循环的生命周期内复用 P0 的 HTTPX Client，隔离不同上游配置所需的认证和代理参数；设置连接、读取、请求队列及总超时预算。
- 保持鉴权、Provider 查询、Trace 与版本绑定等操作为短事务，脱离 ORM 后才等待上游；`last_used_at` 使用 P0 的节流策略，吊销检查仍实时执行。
- 控制流式连接数、等待上游容量的时间和最大请求体大小，记录首 Token 延迟（TTFT）、完整输出延迟以及断流状态。客户端断开及时关闭上游响应并释放容量。
- 将阻塞的 SQLAlchemy 操作与 CPU 密集统计移出异步事件循环的阻塞路径；初期可用有界线程执行器，成熟后按实测采用异步数据库访问。事务保持短小，不跨外部网络等待或长时间推理。
- 请求接入时持久化必要的 Trace 和实际 Prompt/Skill 版本引用，响应结束时持久化完整状态；通知、OTLP 导出走既有 Outbox，聚合走 `jobs`。任何必要的审计证据落库失败均可明确观测，不能制造成功记录。
- 对 Provider 异常设置失败退避与熔断策略，限制重试叠加。请求已开始 SSE 返回后，不自动重放整个模型生成。

最低回归门槛沿用 `test_gateway_40_concurrent_requests_do_not_stall`（40 个请求全返回 200，20 秒测试超时内完成，健康检查最大延迟小于 2.5 秒；该阈值是测试条件），`test_gateway_20_concurrent_streams_complete`（20 个 SSE 正常完成），以及连接池耗尽 503 和鉴权时间戳节流测试。进一步使用真实 Uvicorn、多 Worker 与 PostgreSQL 跑混合压力测试；ASGITransport 回归结果不等同于网络层真实压测容量。

### 6.3 背压与任务公平性

在线流量达到配额时返回明确的 `429`，在系统暂时不可用时返回 `503`，并提供适用的重试信息。离线任务提交前检查工作区积压和预计预算，已提交任务超过可执行并发时保留排队状态。超过最大积压或存储高水位时拒绝新增任务并通知控制台，避免任务表和进程内待执行列表无界增长。

对大规模实验采用分批提交与工作区轮转调度。按活跃租约而非队列长度判断 Provider 与沙箱占用。离线任务按业务优先级分配可用资源，同时为低优先级任务保留有限处理机会，防止长期饥饿。

## 7. 数据库与高频事件存储

生产模式复用 P1 的 PostgreSQL 与 Alembic，以及启动迁移和初始化的互斥机制。保留 SQLite 本地兼容；生产环境可关闭自动迁移并由单独部署步骤升级。`jobs` 扩展采用增量 Alembic 迁移，旧数据和字段保留。迁移验证包括历史 Trace、密钥引用、Prompt/Skill 版本、任务结果与审计记录完整性。

| 数据类型 | 主要存储与处理方式 |
| --- | --- |
| 任务状态、实验、版本绑定、ToolGate 决策 | PostgreSQL 事务表，唯一约束、原子更新及短事务 |
| Trace、Skill/工具事件与审计记录 | PostgreSQL 索引分页；按时间和工作区评估分区、归档及保留策略 |
| Prompt/Skill 包、实验快照与大型轨迹 | 不可变文件或对象存储，由数据库保存校验哈希、版本引用及访问权限 |
| 任务队列与短期配额 | PostgreSQL `jobs` 及共享配额租约；SQLite 本地使用同一调度契约，单进程配额可内存实现 |
| 实时统计与看板 | 增量汇总或按时间窗口聚合，避免高频重复扫描完整 Trace 表 |

PostgreSQL 连接池按每类进程独立配置。实例数乘以单实例池大小的总连接预算必须小于数据库可用连接数，同时预留迁移、管理及恢复操作所需容量。API/Worker 连接池、队列积压与数据库写入耗时纳入同一容量监控。

数据模型采用工作区隔离，任务消息仅传引用及最小必要元数据。执行 Worker 读取不可变实验快照；在线版本解析继续按版本绑定和 `routing_revision` 工作。高并发环境中版本绑定、发布记录、资产引用、任务结果和聚合状态均依赖事务及唯一约束避免重复或覆盖。无证据的版本归属与安全事件保持未知状态。

现有飞书和 OTLP Outbox 逐步接入统一认领机制。多 Worker 并发查询时通过原子更新或行锁方式认领到期记录，提交认领事务后执行外部发送；租约到期按真实投递证据及幂等能力恢复。飞书表格追加等可能重复的外部写入需要稳定事件 ID 和核对策略。已有 Outbox 的重试状态与历史投递记录继续保留。

## 8. 与 Prompt/Skill 治理方案的集成

| 原方案阶段 | 高并发接入要求 |
| --- | --- |
| 10.1 资产与版本 | 不可变包引用、并发版本分配及事务完整性，Worker 通过版本 ID 读取快照 |
| 10.2 灰度与版本绑定 | 多 Gateway 共享数据库绑定和路由修订，验证并发首次绑定及紧急回滚缓存一致性 |
| 10.3 多步执行器 | 抽象 `execute_trial`，接入统一任务调度、ProviderLimiter、取消检查和独立 Trial 环境 |
| 10.4 消融评测 | 按实验组、Case、Trial 拆分任务、配对汇总，失败恢复不重复评分 |
| 10.5 控制台与门禁 | 任务进度、排队时间、失败和重试原因、资源用量；所有必要任务及有效证据齐备后生成最终报告 |

在 10.3 前固定以下跨模块契约，允许并行实现，不另建任务表、独立 Broker 或第二个评测调度器。

| 契约 | 输入与输出及实现归属 |
| --- | --- |
| `TrialJob` | `job_id`、`workspace_id`、`experiment_id`、`run_id`、`arm`、`mode`、`case_id`、`trial_index`、`snapshot_id`、任务预算与执行代数；引用冻结版本及评测协议 |
| `TaskScheduler.submit` | 接收业务运行 ID、任务 kind、幂等键、payload 和 priority，返回稳定 job ID；通过当前 `enqueue_job` 与业务记录使用同一事务 |
| `execute_trial(trial_job, execution_context)` | 异步执行一个完整 Trial，返回类型化 TrialResult，包含业务状态、分数、轨迹引用、Token、工具、安全与耗时；由 Prompt/Skill 评测模块实现 |
| `execution_context` | 注入停止标志、截止时间、ProviderLimiter、执行器、快照访问及受代数保护的持久化能力；由底座提供 |
| TrialResult 持久化与聚合 | 调度 Handler 负责校验当前代数并提交唯一评分，聚合器仅消费已确认的结果；统计归属 Prompt/Skill 评测模块 |

`execute_trial` 可以由本地适配器直接调用，也可注册到现有 P2 `HANDLERS` 供独立 Worker 执行。它不负责认领队列、直接启动 `BackgroundTasks` 或自行决定重试。处理外部工具等有副作用的步骤仍必须使用受控执行器、持久化证据和幂等/核对机制。扩容只改变调度并行度，保持冻结的数据集、版本、模型、策略及评分协议一致。

版本治理中的安全、触发和过程指标仍采用其定义的任务分母及证据口径。任务调度产生的重试、技术失败、排队耗时和额外系统成本单独报告。在线 A/B 的响应性能需将网关排队、上游模型执行与后台任务积压分别观测，避免将系统负载因素直接解释为 Prompt/Skill 内容变更的收益。

## 9. API、控制台与可观测性

P2 已有评测与安全探针创建接口的 `202 Accepted`、`job_id`、`/api/jobs` 列表和详情、取消接口及 `/api/health/workers`。下面在现有接口上渐进增加任务日志、重试与进度，保持旧客户端兼容。

| 接口 | 功能 |
| --- | --- |
| `GET /api/jobs` | 按工作区、任务类型、状态和时间查询任务 |
| `GET /api/jobs/{job_id}` | 查询状态、尝试记录、进度、关联实验及错误 |
| `POST /api/jobs/{job_id}/cancel` | 请求取消任务或实验下未完成的任务 |
| `POST /api/jobs/{job_id}/retry` | 重试符合条件的失败任务，保留历史尝试与幂等键 |
| `GET /api/jobs/{job_id}/events` | SSE 任务进度事件，数据库状态用于重连与补偿 |
| `GET /api/scheduler/metrics` | 有授权的调度器容量、积压和资源统计 |

任务管理与人工重试按工作区和操作权限授权。进度以预期 Trial 总数及唯一已完成结果数计算，不能因消息重复或重新认领超过 100%。实验级取消传播至后续所有未完成子任务，依赖已经取消的实验不能生成可用发布门禁。手动重试需满足预算和依赖条件，带审计原因及权限记录；对尚未完成的业务任务通过显式授权状态转换开启新的执行代数，保留原始尝试记录和唯一结果约束。`needs_review` 状态只有在核实外部操作结果后才能转换；已经生效的发布报告不能被重试结果静默覆盖，重新评测应创建新的报告版本或实验。

控制台建议提供任务中心及实验内进度面板，展示排队、执行、成功、失败、取消、重试、待核对的任务数量、运行时间和对应 Trace。进度通过 SSE 或有界轮询提供。

生产监控至少覆盖以下指标，按工作区/Provider 等低基数维度聚合，具体任务 ID 保留在 Trace 或结构化日志中。

| 指标领域 | 指标 |
| --- | --- |
| 在线服务 | 请求 QPS、活跃 SSE、成功率、TTFT P50/P95/P99、总响应延迟、429/503、网关排队时间 |
| Provider | 在途请求、RPM、TPM、上游 429/5xx、超时、Token 与费用 |
| 队列 | 各队列深度、最老消息等待时间、提交与完成速率、运行任务、重试率、租约回收数 |
| Worker | 活跃 Worker、执行并发、心跳、Trial 执行时间、资源占用与取消耗时 |
| PostgreSQL / Worker | 连接池等待、事务延迟、锁竞争、队列扫描与认领延迟、恢复延迟、内存 |
| 治理与完整性 | 丢失/重复 Trial 结果数、Outbox 待投递时长、错误归因、未确认外部执行事件 |

可以通过 OpenTelemetry 导出基础设施与任务调度指标，复用现有监督平台中的运行状态及错误展示。分布式调用记录 `job_id`、`experiment_id`、`run_id`、`trial_index`、`trace_id` 与执行代数，以便定位并发失败。

## 10. 容量估算与压力测试方案

### 10.1 任务规模与限流估算

设 `A` 为实验组数，`M` 为评测模式数，`N` 为独立任务数，`k` 为每个任务的重复次数，`s` 为每 Trial 平均模型调用数。

```text
Trial 总数 = A × M × N × k
模型调用总数 ≈ Trial 总数 × s + Judge 调用数 + 重试调用数
预计请求速率 = 有效在途模型请求数 / 平均模型请求耗时（秒）
稳态处理速率上限 ≈ min(并发上限 / 平均耗时, RPM / 60,
                     TPM / 60 / 平均单次 Token)
```

例如两种 Skill 模式各运行三组对照，使用 100 个任务、每任务 5 次重复、平均 5 次模型调用的示例配置，则有 3,000 个 Trial，约 15,000 次主模型调用，外加 Judge 和重试。实际步数由 Agent 执行情况决定；Trace、ToolGate 和审计事件数量也依具体轨迹变化。无 Skill 基线若采用协议一致的共享运行，可以减少重复任务，但必须避免两组统计误用同一独立样本。

假设某 Provider 的离线预留并发为 10、平均请求耗时 2 秒、RPM 限额为 300、TPM 限额为 120,000、平均每次使用 1,000 Token，则 Token 配额约束将离线速率限制在 2 请求/秒以内。本例 15,000 个模型请求的理论最短执行时间约 125 分钟，尚未包含调度、工具执行、Judge、失败和上游波动。单纯增加 Worker 无法突破这些资源预算。

以上均为规划示例，不能作为 ModelGuard 当前性能实测结果。正式容量由受控压力测试测定。

### 10.2 分阶段压力测试

| 测试 | 负载设计 | 核心验收 |
| --- | --- | --- |
| 网关基础并发 | mock Provider 注入固定延迟，逐步增加非流式与 SSE 并发 | 网关吞吐、连接池控制、事件循环、断开后计数归零 |
| 离线并行 | 固定快照与确定性工具，逐步提升 Worker 数量 | 单结果唯一性、吞吐变化、试验统计一致性 |
| 混合负载 | 在线恒定请求流量，持续提交评测、Probe 和 Skill 消融 | 在线预留容量有效，离线背压、任务公平性及 TTFT/延迟影响 |
| Provider 饱和 | 模拟 RPM、TPM、429、5xx 和长超时 | 限流不超预算、退避可恢复、重试不会造成请求风暴 |
| 数据库并发写入 | 多 Gateway/Worker 写入 Trace、任务、首次版本绑定、工具和审计数据 | 无重复有效绑定或结果、没有静默丢失的强制审计证据 |
| 故障注入 | 分别中止 API、Worker 或数据库连接，模拟旧 Worker 恢复及未知外部副作用 | 已提交任务可恢复、旧执行代数无法覆盖新结果、业务 Outbox 可恢复，未知副作用进入 `needs_review` |
| 告警和导出 | 重复消费、短时外部限流及批量积压 | 认领互斥、失败可追踪、外部幂等与未知副作用处理 |
| 多资产与灰度 | 并发解析同一会话，调整比例、紧急回滚、Promote | 原子绑定、实际版本归因、紧急覆盖后无新增失效版本解析 |
| 真实 Provider | 按其额度和既定成本预算渐进提升低风险负载 | 确定真实 Token/时延约束、评估可持续并发规模 |

先使用 mock Provider 和受控工具隔离应用自身开销，再评估真实 Provider。建议选择一组固定的工作区数、请求比例、实验规模、流式时长和资源配置，按 1、5、10、20、50、100 等阶梯试验并发，达到资源或延迟阈值时停止增压。对比单机与分布式、不同 Worker 数量及在线预留配额的结果。每组重复测试并记录硬件、镜像、版本、数据库配置和冷启动/稳态口径。

上线前根据实测确定 P95/P99 延迟、任务恢复时间、允许积压、在线业务延迟涨幅及可接受错误率等 SLO。示例验收约束为至少一次投递下无重复有效 Trial 结果、有效租约不冲突、已确认任务可追踪、配额内不超过设定的并发限制，以及完整门禁证据可复核。性能指标以测量结果和生产目标为准。

## 11. 实施顺序与交付验收

| 阶段 | 建设内容 | 验收 |
| --- | --- | --- |
| HC.0 / P0 | 优先验收已提交网关短事务、`last_used_at` 节流、HTTPX 连接池及真实混合负载 | 40 并发+健康检查、20 SSE、连接池耗尽可控、无事件循环停滞 |
| HC.1 / P1 | 复用 PostgreSQL、Alembic、多 API Worker、主实例选举；并行冻结接口契约 | 迁移校验、并发连接预算、`TaskScheduler`、`TrialJob`、`execute_trial` 对齐 |
| HC.2 / P2 增强 | 复用 `jobs`、独立 asyncio Worker；加入执行代数、幂等键、`needs_review` 和可靠状态恢复 | 多实例原子认领、旧 Worker 通过条件写入被拒绝、安全恢复与兼容旧任务 |
| HC.3 | ProviderLimiter、共享资源预算、在线/离线隔离与背压 | 多进程并发限制、RPM/TPM、流式资源释放、混合负载测试 |
| HC.4 | 评测与 Skill Trial 级调度、Probe、汇总及现有 Outbox 升级 | 评测指标一致、试验配对完整、并行度可调、导出认领及任务恢复 |
| HC.5 | 控制台任务中心、基础设施指标、负载测试与部署文档 | 完整任务可观测、SLO 基线、混合/故障/恢复测试及自动化 CI |

统一实施顺序为 P0 → P1 → P2 增强 → 全局配额和 Trial 并行 → 验收与扩容（HC.0 至 HC.5）。P0–P2 基础代码已提交，后续重点是验证及在原实现上增强。在接口约定明确后，Prompt/Skill 10.3 的 Trial 执行逻辑可与底座增强并行开发；在全局配额和可靠性保护通过验证之前，使用受控的本地执行器或有限并发。HC.4 调度改动兼容旧评测任务与发布门禁。

### 11.1 并行开发统一分工

| 工作 | 负责范围 | 协作边界 |
| --- | --- | --- |
| 高并发底座/压测 | P0–P2 及后续 HC.2–HC.3 增强、`jobs` schema、认领、恢复、配额与 Worker | 统一任务接口，负责对应 Alembic 增量迁移，提供 Handler 注册方式 |
| Prompt/Skill 实现 | 10.1–10.5 资产、版本、评测和控制台 | 负责 `execute_trial`、TrialResult、消融及统计；通过底座接口提交和执行，领域表迁移与底座协调 |
| 方案维护与集成验收 | 同步接口及状态定义、验证跨模块兼容性 | 以当前主分支实际实现为基准，核对双方测试及共享文件修改范围 |

统一对接前核对双方最新提交及 Alembic head，避免迁移分支冲突。Redis/arq 仅在实际负载证明需要时提出独立扩展，当前开发不引入 Celery、通用 Broker 或第二套任务表。

## 12. 设计结论

ModelGuard 的生产并发能力由在线网关实时处理、PostgreSQL `jobs` 持久化异步调度、共享资源配额与数据库事务共同支撑。离线评测通过独立 asyncio Worker 按 Trial 并行，在线流式推理保留实时响应路径。本地模式使用 SQLite 和有界执行器，核心接口及统计口径保持一致。Redis/arq 作为可选的远期扩展，在容量证据支持后单独评估。

本方案为待实施设计。具体硬件配置、Worker 数量、队列积压阈值、数据库连接数和生产 SLO 应由压力测试确定，并随 Provider 容量与实际负载调整。
