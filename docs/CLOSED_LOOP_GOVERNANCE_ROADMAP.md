# ModelGuard 闭环治理完善方案

## 1. 文档目的

本文档在现有 `ARCHITECTURE.md`、`TOOL_GOVERNANCE.md`、`FALCO_INGESTION.md` 和 `VALIDATION.md` 的基础上，提出 ModelGuard 的下一阶段完善路线。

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

## 5. 功能优先级

### P0：必须完成的闭环

#### 5.1 记录模型意图

Gateway 需要将模型响应中的工具调用作为独立的模型意图保存，至少包含：

- 工具名称
- 原始参数
- 工具调用顺序
- `trace_id`
- `tool_call_id`
- `session_id`
- 模型和 Provider

模型产生工具调用只代表模型提出了意图，不代表工具已经执行。

#### 5.2 记录工具决策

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

#### 5.3 记录实际执行

工具执行器或 Agent 适配层需要回传：

- 是否实际执行
- 执行开始和结束时间
- 执行结果
- 错误信息
- 执行参数摘要
- `decision_id`
- `execution_id`

#### 5.4 接入沙箱事件

优先接入以下事件：

- 文件读取
- 文件写入
- 命令执行
- 网络访问
- 容器创建和退出
- 进程异常
- 资源异常

所有事件需要携带 `session_id`。能够识别来源时，进一步携带 `execution_id` 或 `tool_call_id`。

#### 5.5 生成最终风险状态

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

#### 5.6 意图与行为差异检测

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

#### 5.7 事件一致性检查

增加以下异常检测：

- 有工具调用，没有 ToolGate 决策
- 有 ToolGate 决策，没有执行结果
- 有危险沙箱事件，没有对应模型意图
- 执行参数与审批参数不一致
- 同一个 `tool_call_id` 出现多次执行

#### 5.8 会话风险时间线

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

## 6. 分阶段开发路线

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

### 阶段三：接入 Docker 和 Falco 事件

#### 目标

证明工具决策与实际沙箱行为之间存在可验证关系。

#### 实施顺序

1. 接入 Docker Collector
2. 接入命令执行和文件事件
3. 接入 Falco JSON 或 JSONL 告警
4. 使用同一个 `session_id` 关联事件
5. 生成 `blocked` 和 `runtime_detected` 两类结果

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
| 事件关联率 | 成功关联到工具调用的审计事件数 / 审计事件总数 |
| 策略绕过率 | 没有决策但发生执行的调用数 / 工具执行总数 |
| 审批执行成功率 | 审批通过后成功执行数 / 审批通过数 |
| 阻断证明率 | 被拒绝且没有对应沙箱事件的调用数 / 被拒绝调用数 |
| 策略判断延迟 | ToolGate 决策结束时间 - 请求进入时间 |
| 网关额外延迟 | 经过 ModelGuard 的请求延迟 - 直接调用上游的延迟 |

所有指标需要通过固定测试集和固定请求数量获得。没有实测前，不应把占位符替换成具体数字。

## 7. 端到端验证场景

本节定义三类核心端到端验证场景，用于验证“模型意图—工具决策—沙箱行为”闭环链路的有效性。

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
4. **审计留痕**：会话时间线完整保留审批人、审批时间、原始参数、执行结果、沙箱事件和关联 Trace。

## 8. 阶段验收标准

闭环治理方案完成交付需同时满足以下条件：

- 具备可运行的端到端闭环链路
- 通过阻断成功、运行时发现、人工审批三类核心验证场景
- 控制台具备完整的会话级时间线视图
- 具备固定的测试集与可重复执行的指标采集脚本
- 保留测试结果与原始审计证据
- 更新系统架构图与验证报告

当前文档仅定义技术实施方案，不包含尚未实测的性能、安全或准确率数据。实测指标将在阶段五完成后统一记录至 `docs/VALIDATION.md`。
