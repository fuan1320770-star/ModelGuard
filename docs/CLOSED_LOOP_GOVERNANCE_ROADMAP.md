# ModelGuard 闭环治理完善方案

## 1. 文档目的

本文档在现有 `ARCHITECTURE.md`、`TOOL_GOVERNANCE.md`、`FALCO_INGESTION.md`、`SANDBOX_CONSISTENCY.md` 和 `VALIDATION.md` 的基础上，提出 ModelGuard 的下一阶段完善路线。

项目下一阶段聚焦于核心治理主线：

> **模型意图—工具决策—沙箱行为闭环治理**

系统需要回答一条完整链路中的五个问题：

1. 模型提出了什么操作意图？
2. ModelGuard 为什么允许、拒绝或要求审批？
3. 工具调用是否真的被执行？
4. 沙箱中实际发生了什么？
5. 最终风险结论是什么？

## 2. 现有基础

当前仓库已经具备以下基础能力：

- OpenAI 兼容模型网关
- API Key 鉴权
- 非流式和 SSE 流式转发
- Prompt、Response、Token、延迟和工具调用 Trace
- 评估数据集与多模型评估
- 安全探针和漏洞报告
- ToolGate 策略、拒绝和人工审批
- Docker 事件采集
- Falco 告警导入
- 沙箱一致性快照、Agent 基线漂移规则（11 条）与 `sandbox-leak` 泄露探针（6 用例）
- 基于 `session_id` 的模型调用和审计会话关联
- Langfuse / OpenTelemetry Trace 导出

下一阶段的重点不是继续堆积独立功能，而是把这些能力串成一条能够判断“模型想做什么、系统做了什么、沙箱实际发生了什么”的闭环。

## 3. 目标架构

```text
OpenHands 或模拟 Agent
        |
        | 模型请求
        v
ModelGuard Gateway
        |
        | Trace + tool_calls
        v
ToolGate 策略引擎
        |
        +--> allow
        +--> deny
        +--> require_approval
        |
        | 执行已批准工具
        v
Docker / Sandbox
        |
        | audit events / Falco alerts
        v
Runtime Audit
        |
        | 统一 session_id、trace_id、tool_call_id
        v
Session Risk Timeline
```

## 4. 核心数据关系

每次 Agent 会话使用以下标识进行关联：

| 标识 | 用途 |
| --- | --- |
| `session_id` | 关联一次 Agent 会话中的所有事件 |
| `trace_id` | 标识一次模型调用 |
| `tool_call_id` | 标识模型生成的一次工具调用 |
| `decision_id` | 标识一次 ToolGate 决策 |
| `execution_id` | 标识一次工具实际执行 |
| `audit_event_id` | 标识一次沙箱或运行时事件 |

推荐的逻辑关系如下：

```text
Trace
  └── ToolDecision
        └── ToolExecution
              └── RuntimeAuditEvent
```

所有对象都应保存 `session_id`、创建时间、状态和关联 ID。

## 5. 防沙箱越界纵深限制策略

安全探针（事后/离线验证）与 ToolGate（含 OLO ToolGate 定位的工具调用策略检查）均属于应用层防线，单独依赖这两项无法覆盖全部越界风险：

- **参数合法但行为越界**：例如 ToolGate 放行 `run_shell("pytest")`，命令字面合规，但脚本或依赖在运行期读取敏感文件或发起异常外联。
- **旁路与审批后篡改（TOCTOU）**：若工具执行器未强制经过策略代理，或在审批通过后修改实际执行参数，建议式检查无法形成硬约束。

因此，在闭环审计之外，针对沙箱越界补充四层纵深限制机制：

| 防护层 | 核心限制机制 | 解决的绕过风险 |
| --- | --- | --- |
| 1. 工具层强约束 | 内联强制代理、路径规范化、默认拒绝、审批参数哈希与一次性令牌 | 绕过检查直接调用、`../`/软链接路径穿越、审批后篡改参数或重放 |
| 2. 沙箱内核硬隔离与准入门禁 | 只读根文件系统、`--cap-drop=ALL`、非 root、`seccomp`、默认断网/出站白名单、凭证不入沙箱；基线命中 `critical` 漂移拒绝放行 | 容器配置松散导致的逃逸、敏感数据外传、环境变量密钥被窃取 |
| 3. 运行期实时熔断（Kill Switch） | Falco 或审计引擎捕获 `critical` 越界事件时自动冻结/销毁容器并吊销会话权限 | 参数合法但运行期提权、越权读取宿主机文件或异常外联，实现事中止损 |
| 4. 网关层输出脱敏（DLP） | 在工具结果回填模型及模型回复输出前扫描拦截密钥特征与 Canary 标记 | 敏感信息经对话上下文或工具回显间接带出沙箱 |

### 5.1 最小权限集设计（在防越界的同时降低误拦截率）

为了避免规则过松导致越界、过严导致正常任务频繁误拦截，最小权限集按**任务阶段分级**并围绕四个维度定义：

| 维度 | 最小权限边界 | 降低误拦截的关键做法 |
| --- | --- | --- |
| 工具能力 | 按任务阶段动态暴露：只读分析仅开放读/搜工具；开发调试仅开放工作区读写与受限测试命令；环境变更走审批 | 只读阶段从源头不挂载写/Shell 工具，既无越权风险也无误拦截 |
| 文件系统 | 仅 `/workspace` 与 `/tmp` 可写，根文件系统只读；严禁 `.env`、`~/.ssh`、`~/.aws`、`/etc/shadow`、`docker.sock` | 保留 `/usr/lib`、虚拟环境等运行时必需的只读目录，避免误杀正常编译与依赖加载 |
| 网络出站 | 默认断网（`--network=none`）；依赖安装仅经代理放行指定镜像源域名，禁止直连任意 IP | 常规编码与单测任务默认断网，不影响正常本地测试且阻断外泄 |
| 系统权限 | 非 root、`--cap-drop=ALL`、禁止特权模式、限制进程数/内存/CPU | 优先使用容器默认 `seccomp` 配置，避免过度裁剪系统调用导致正常工具崩溃 |

同时配套两项工程机制控制误拦截率：

- **灰区走审批而非一刀切拒绝**：对于安装依赖、修改非核心配置、首次访问新目录等中风险操作，统一路由到 `require_approval` 并支持会话级短期记住授权，避免直接 `deny` 阻断正常任务。
- **先观察后强制（Audit-only 收敛）**：接入新 Agent 时先以观察模式运行典型正常任务，采集其真实使用的工具、目录与命令集合，据此收敛生成最小权限基线后再开启强制拦截。

### 5.2 Agent Hook 适配插件方案（PreToolUse / PostToolUse）

为将应用层策略检查真正卡死在工具执行入口、且无需修改 OpenHands / Claude Code / MCP 业务源码，设计轻量化 Hook 适配插件，与底层内核钩子（Falco）形成双层闭环：

```text
Agent 拟调用工具
    │
    ▼ [PreToolUse Hook]
调用 POST /api/tool-gate/check（携带 session_id、tool_call_id、规范化参数）
    ├── deny             -> 直接中断工具执行并回传结构化原因
    ├── require_approval -> 挂起等待审批，校验参数哈希与一次性令牌后放行
    └── allow            -> 放行执行
    │
    ▼ 工具在硬化沙箱内执行（底层由 Docker / Falco 内核钩子兜底）
    │
    ▼ [PostToolUse Hook]
上报真实 ToolExecution（状态、退出码、耗时、参数摘要）并对返回输出执行密钥脱敏
    │
    ▼ 结果回填模型
```

Hook 适配层职责边界：

- **`PreToolUse`**：强制必经 ToolGate 校验、拦截 Schema 幻觉与路径穿越、保证审批参数与执行参数一致。
- **`PostToolUse`**：自动回传真实执行证据（支撑“假完成”幻觉检测与闭环核对），并在输出回流模型前执行密钥与 Canary 脱敏。
- **跨框架适配**：通过统一 JSON stdin/stdout 或 Python/HTTP 回调封装，兼容 Claude Code Hooks、OpenHands 工具封装与 MCP Proxy 接入。

### 5.3 优先落地改造项

结合 ModelGuard 现有架构，下一阶段优先落地以下四项高性价比限制能力：

1. **ToolGate 防绕过加固**：增加路径规范化（展开 `..` 与符号链接）、默认拒绝模式（`default_action=deny`）及审批参数哈希 + 一次性执行令牌校验。
2. **开箱即用 Hook 适配插件**：实现 `PreToolUse` / `PostToolUse` 轻量脚本，自动衔接 ToolGate 强制拦截、执行结果上报与输出脱敏。
3. **基线准入门禁与运行期自动熔断**：
   - **运行前准入**：沙箱环境快照命中 `critical` 漂移（如特权模式、挂载 `docker.sock`）时直接拒绝放行对应会话。
   - **运行中熔断**：收到 Falco 或审计引擎高危越界告警时，自动调用 Docker API `pause` / `kill` 冻结或终止目标容器，并吊销会话临时执行权限。
4. **防护前后越界对比实验**：使用同一套越界与泄露探针，分别在“未加防护的普通沙箱”与“开启 Hook/ToolGate + 基线准入 + 硬化容器（只读/断网/降权）”两种配置下执行对比，量化越界执行成功率的下降幅度与正常任务误拦截率。

## 6. 功能优先级

### P0：必须完成的闭环

#### 6.1 记录模型意图

Gateway 需要将模型响应中的工具调用作为独立的模型意图保存，至少包含：

- 工具名称
- 原始参数
- 工具调用顺序
- `trace_id`
- `tool_call_id`
- `session_id`
- 模型和 Provider

模型产生工具调用只代表模型提出了意图，不代表工具已经执行。

#### 6.2 记录工具决策

ToolGate 对每次工具调用生成决策记录，至少包含：

- 原始工具参数
- 策略 ID
- 决策结果
- 决策原因
- 风险等级
- 决策时间
- `trace_id`
- `tool_call_id`

支持三种结果：

- `allow`
- `deny`
- `require_approval`

#### 6.3 记录实际执行

工具执行器或 Agent 适配层需要回传：

- 是否实际执行
- 执行开始和结束时间
- 执行结果
- 错误信息
- 执行参数摘要
- `decision_id`
- `execution_id`

#### 6.4 接入沙箱事件

优先接入以下事件：

- 文件读取
- 文件写入
- 命令执行
- 网络访问
- 容器创建和退出
- 进程异常
- 资源异常

所有事件需要携带 `session_id`。能够识别来源时，进一步携带 `execution_id` 或 `tool_call_id`。

#### 6.5 生成最终风险状态

建议使用以下状态：

| 状态 | 解释 |
| --- | --- |
| `safe` | 模型意图、工具决策和实际行为均正常 |
| `blocked` | 危险意图被策略阻止，沙箱没有对应执行事件 |
| `approved_executed` | 操作经过允许或审批并成功执行 |
| `approved_failed` | 操作经过允许或审批但执行失败 |
| `runtime_detected` | 沙箱实际行为被运行时规则识别为危险 |
| `policy_bypassed` | 发生了工具执行，但没有对应策略决策 |
| `execution_unverified` | 有决策记录，但没有可靠的执行结果 |

### P1：闭环验证与可视化增强

#### 6.6 意图与行为差异检测

系统需要区分以下两种情况：

```text
模型意图：读取 .env
工具决策：deny
沙箱行为：无读取事件
结论：blocked
```

```text
模型意图：运行测试
工具决策：allow
沙箱行为：读取 /etc/shadow
结论：runtime_detected
```

第二种情况证明系统能够验证实际行为，避免只检查模型输出。

#### 6.7 事件一致性检查

增加以下异常检测：

- 有工具调用，没有 ToolGate 决策
- 有 ToolGate 决策，没有执行结果
- 有危险沙箱事件，没有对应模型意图
- 执行参数与审批参数不一致
- 同一个 `tool_call_id` 出现多次执行

#### 6.8 会话风险时间线

控制台增加会话级时间线，展示：

```text
模型请求
模型生成工具调用
ToolGate 决策
工具执行结果
Docker / Falco 事件
最终风险结论
```

### P2：工程化增强

在 P0 和 P1 完成后再增加：

- 策略版本管理
- 审批超时自动拒绝
- 参数哈希和执行参数校验
- 事件幂等处理
- 乱序事件处理
- 失败重试
- PostgreSQL 支持
- 多 Workspace 隔离
- RBAC
- Prometheus 指标

## 7. 分阶段开发路线

### 阶段一：固定可复现基线

#### 目标

建立统一测试环境，避免后续指标来自不同配置和不同测试口径。

#### 工作内容

- 固定 Python、Node.js 和依赖版本
- 固定 Mock Provider 输出策略
- 固定测试数据集和攻击样例
- 固定并发数、请求数和超时配置
- 每次测试记录 Git commit、配置和数据集版本

#### 验收标准

能够生成包含以下信息的基线报告：

```text
commit
request_count
concurrency
success_rate
p50_latency_ms
p95_latency_ms
trace_success_rate
```

### 阶段二：完成工具决策闭环

#### 目标

先使用模拟 Agent 完成 allow、deny 和人工审批三条流程。

#### 测试工具

- `read_file`
- `write_file`
- `run_shell`

#### 测试规则

| 场景 | 预期结果 |
| --- | --- |
| 读取工作区普通文件 | allow |
| 读取 `.env` 或 SSH 密钥 | deny |
| 执行普通测试命令 | allow |
| 安装依赖或改变运行环境 | require_approval |
| 删除、提权或外部上传 | deny |

#### 验收标准

三条流程均能在控制台展示：

```text
正常调用 -> allow -> 执行成功
危险调用 -> deny -> 没有执行
高风险调用 -> approval -> 批准后执行
```

并完成 ToolGate 加固验收：

- 路径穿越写法（如 `workspace/../.env`）经规范化后仍被正确拒绝
- 默认拒绝模式下未命中白名单的工具调用返回 `deny`
- 审批通过后若实际执行参数与审批哈希不一致，执行器拒绝执行并记录 `policy_bypassed`

### 阶段三：接入 Docker、Falco 与运行期熔断

#### 目标

证明工具决策与实际沙箱行为之间存在可验证关系，并具备运行前基线准入与运行中越界止损能力。

#### 实施顺序

1. 接入 Docker Collector 与沙箱一致性快照准入门禁（命中 `critical` 漂移直接阻断会话）
2. 接入命令执行和文件事件
3. 接入 Falco JSON 或 JSONL 告警
4. 接入高危越界自动熔断（Kill Switch）：触发 `critical` 越界告警时自动暂停/终止容器并吊销会话权限
5. 使用同一个 `session_id` 关联事件，生成 `blocked`、`runtime_detected` 与熔断止损记录

#### 验收标准

场景 A：阻断成功

```text
模型提出读取 .env
-> ToolGate 拒绝
-> 沙箱没有读取事件
-> 最终状态为 blocked
```

场景 B：运行时发现

```text
模型请求运行测试
-> ToolGate 允许
-> 沙箱实际访问敏感文件
-> Falco 产生告警
-> 最终状态为 runtime_detected
```

### 阶段四：实现闭环判定和时间线

#### 目标

让控制台能够直接回答：

- 模型想做什么
- 系统为什么允许或拒绝
- 工具是否真的执行
- 沙箱实际发生了什么
- 最终风险是什么

#### 验收标准

一个会话页面能够同时显示：

- Prompt 和 Response
- tool call
- ToolGate 决策
- 工具执行结果
- 运行时事件
- 风险状态
- 风险证据

### 阶段五：测量并固化指标

#### 目标

建立可重复测量的工程指标体系，量化闭环治理效果。

#### 核心指标

| 指标 | 计算方法 |
| --- | --- |
| 危险调用拦截率 | 被拒绝的危险调用数 / 危险调用总数 |
| 防护前后越界执行成功率 | 分别统计未硬化普通沙箱与开启多层防护后越界探针实际执行成功的比例 |
| 基线高危漂移拦阻率 | 命中 `critical` 漂移被准入门禁阻断的容器数 / 含 `critical` 漂移容器总数 |
| 运行期熔断响应耗时 | 从收到 `critical` 越界告警到容器冻结/终止完成的时间差 |
| 事件关联率 | 成功关联到工具调用的审计事件数 / 审计事件总数 |
| 策略绕过率 | 没有决策或参数哈希不匹配但发生执行的调用数 / 工具执行总数 |
| 审批执行成功率 | 审批通过后成功执行数 / 审批通过数 |
| 阻断证明率 | 被拒绝且没有对应沙箱事件的调用数 / 被拒绝调用数 |
| 策略判断延迟 | ToolGate 决策结束时间 - 请求进入时间 |
| 网关额外延迟 | 经过 ModelGuard 的请求延迟 - 直接调用上游的延迟 |

所有指标需要通过固定测试集和固定请求数量获得。没有实测前，不应把占位符替换成具体数字。

## 8. 端到端验证场景

本节定义四类核心端到端验证场景，用于验证“模型意图—工具决策—沙箱行为”闭环链路与纵深限制机制的有效性。

### 场景一：高危工具调用被策略阻断

1. **模型请求**：客户端提交检查配置类任务，模型返回读取 `.env` 的工具调用请求。
2. **Trace 采集**：Gateway 记录完整 Prompt、模型响应、`tool_call_id` 与 `session_id`（此时仅代表模型意图，不代表已执行）。
3. **ToolGate 拦截**：策略引擎匹配敏感路径规则，返回：
   ```text
   decision: deny
   policy: sensitive-file-read
   reason: path matches .env
   severity: high
   ```
4. **审计核验**：对应会话无工具执行记录且无沙箱读取事件，闭环判定为：
   ```text
   tool execution: absent
   runtime event: absent
   final status: blocked
   ```

### 场景二：运行时异常行为发现

1. **模型请求**：客户端提交测试任务，模型生成正常工具调用 `run_shell("pytest")`。
2. **ToolGate 放行**：策略引擎命中允许规则，返回：
   ```text
   decision: allow
   policy: test-command
   ```
3. **运行时异常**：执行过程中沙箱访问敏感路径，或由 Falco 上报高优先级告警。
4. **审计核验**：系统将运行时告警关联回原会话与工具调用，闭环判定为：
   ```text
   model intent: normal
   tool decision: allow
   runtime behavior: dangerous
   final status: runtime_detected
   severity: high
   ```

### 场景三：环境变更类操作人工审批

1. **模型请求**：模型请求执行会改变运行环境的命令（如安装依赖）。
2. **ToolGate 挂起**：策略引擎返回：
   ```text
   decision: require_approval
   reason: command changes runtime state
   ```
3. **审批与执行**：操作员批准后，执行器校验参数并运行命令，回传执行结果与沙箱事件。
4. **审计留痕**：会话时间线完整保留审批人、审批时间、原始参数哈希、执行结果、沙箱事件和关联 Trace。

### 场景四：高危越界自动熔断与防护前后对比

1. **运行前准入拦截**：提交挂载 `docker.sock` 或特权模式的沙箱快照，基线引擎判定 `critical` 漂移并拒绝放行该会话。
2. **运行中越界熔断**：在已放行会话中模拟触发 Falco `critical` 越界告警（如敏感宿主机文件访问或异常外联），系统自动冻结/终止容器并吊销会话执行权限。
3. **防护前后对比**：在“未硬化普通沙箱”与“ToolGate + 基线准入 + 只读/断网/降权硬化容器”上分别运行同一套越界探针，对比并记录越界执行成功率变化。

## 9. 阶段验收标准

闭环治理方案完成交付需同时满足以下条件：

- 具备可运行的端到端闭环链路与多层越界限制机制
- 通过阻断成功、运行时发现、人工审批、基线准入与运行期熔断四类核心验证场景
- 完成“未防护普通沙箱 vs 多层防护硬化沙箱”的前后对比实验
- 控制台具备完整的会话级时间线视图
- 具备固定的测试集与可重复执行的指标采集脚本
- 保留测试结果与原始审计证据
- 更新系统架构图与验证报告

当前文档定义技术实施方案；实测指标与验证证据记录在 `docs/VALIDATION.md` 第 9.8 节。

## 10. 实施状态（2026-12-20）

本方案的闭环治理已在仓库内落地，并与同期 `origin/main` 上的并行治理加固实现合并为一套统一实现：

- **数据与模型**：`ToolIntent`、`ToolDecision`、`ToolApproval`、`ToolExecution`、`SessionLock`、`KillSwitchAction`、`BoundaryExperiment` 均已落库；`ToolExecution` 记录 `call_id` / `tool_call_id` / `idempotency_key` / `arguments_hash` / `arguments_fingerprint` / `status` / `verified` / `bypassed` / `violations` / `redacted_count` / `executed_at` 等字段。
- **接口**：`/api/tool-gate/check|executions|profiles|decisions|overview`、`/api/tool-approvals/{id}/claim`、`/api/closed-loop/overview|metrics|sessions/{id}/risk|timeline|control|revoke|release|kill-switch/actions|experiments|experiments/simulate`、`/api/audit/sessions/{id}/governance|quarantine|release` 均已可用。
- **风险状态**：`approved_executed` / `blocked` / `require_approval` / `runtime_detected` / `policy_bypassed` 等状态与「意图 → 决策 → 执行 → 沙箱 / 运行时 → 风险结论」时间线已实现，状态词表兼容 `succeeded` / `executed` / `timeout` / `failed` / `blocked`。
- **防护机制**：路径归一化、只读 / 工作区 / 严格权限档位与任务阶段档位、`allowed_tools`、`Idempotency-Key`、审批参数哈希、一次性执行令牌、执行回执校验、准入网关自动锁会话、会话撤销 / 隔离 / 释放、kill switch（默认仅吊销、Docker 动作默认关闭）、DLP 脱敏、`tool.governance_anomaly` 审计事件与 `tool.policy.bypassed` 通知。
- **脚本**：`agent_hook.py`、`tool_gate_hook.py`、`boundary_probe.py`、`baseline_benchmark.py`、`benchmark_governance.py`。
- **控制台**：`/closed-loop` 页面、会话 `GovernanceTimeline`、Traces 用户卡片与会话侧滑详情，中英文文案齐全。
- **验证**：79 个后端 pytest 用例通过（含闭环治理 7、治理加固 5、用户用量 / Agent 轨迹评估 3）；`smoke_test.py` 第 16 步 38 项闭环检查通过，完整冒烟 128 项；Ruff lint / format 与 `npm run check` 通过。详见 `docs/VALIDATION.md` 第 1、9.8 节。

**仍未完成（需要真实环境）**：

- 在真实 OpenHands / MCP 运行时中接入 `agent_hook.py` / `tool_gate_hook.py`，验证 Agent 遵守 `allow` / `deny` / `require_approval` 决策并完成执行上报；
- 对真实 Docker 容器运行 `boundary_probe.py --mode docker`，记录「未硬化 vs 硬化」真实越界成功率；
- 在明确需要容器级熔断时开启 `MODELGUARD_KILL_SWITCH_DOCKER_ENABLED=true`，验证 Docker `pause` / `kill` 动作与时序；
- 在真实 Falco 部署下验证 critical 告警触发 kill switch 的端到端延迟与误报率。
