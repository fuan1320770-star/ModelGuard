# 工具治理指南（ToolGate 风格策略引擎、人工审批与决策审计）

本文档说明 ModelGuard 第 5 阶段实现的工具权限治理能力：对 Agent 的工具调用（MCP 工具、Shell、文件工具等）执行策略检查、人工审批与决策审计。它与推荐开源栈中的 **OLO ToolGate** 定位一致，但以自包含方式实现，不依赖外部运行时即可本地演示与验证。

## 1. 能力总览

| 能力 | 说明 |
| --- | --- |
| 策略引擎 | 工具名通配符 + 参数条件（equals / contains / regex / in 及其 not_ 变体）匹配，动作 `allow` / `deny` / `require_approval`，按优先级排序 |
| 检查接口 | `POST /api/tool-gate/check`：Agent 或工具执行器在执行工具前调用，返回决策与命中策略 |
| 人工审批 | 命中 `require_approval` 时创建待审批请求（`tool_approvals`），控制台批准 / 拒绝，支持有效期与同参数去重 |
| 决策审计 | 每次检查（检查接口、网关工具调用、Demo）写入 `tool_decisions`，可按决策 / 工具 / 会话 / 来源筛选 |
| 网关联动 | 网关 Trace 中出现模型提议的 `tool_calls` 时自动评估（`source="gateway"`），写入 Trace `metadata.tool_gate`，并触发拦截 / 待审批通知 |
| 通知事件 | 新增 `tool.call.blocked`、`tool.approval.requested`，复用飞书告警订阅、卡片与台账链路 |
| 控制台 | 新增 **Tool governance** 页面（`/tool-governance`）：KPI、待审批列表、策略测试、策略 CRUD、决策日志，中英文与深浅主题 |

**执行边界**：工具调用的真实执行发生在 Agent / 工具执行器侧，ModelGuard 不代理 MCP 或 Shell 执行。权威执行点是 Agent 在执行工具前调用 `POST /api/tool-gate/check` 并遵守返回的 `decision`；网关阶段的评估用于提前发现风险、记录审计与通知，不会改写模型返回的 `tool_calls`。

## 2. 策略模型

策略字段（`GET/POST/PUT /api/tool-gate/policies`）：

| 字段 | 说明 |
| --- | --- |
| `name` / `description` | 策略名称与说明 |
| `enabled` | 是否启用 |
| `priority` | 优先级（越大越先匹配；同一动作取最高优先级，其次最早创建） |
| `action` | `allow` / `deny` / `require_approval` |
| `tool_pattern` | 工具名通配符，支持逗号分隔多个 glob（如 `shell*,mcp__*__run*`） |
| `conditions` | 条件数组，全部满足（AND）才命中该策略 |
| `severity` | 决策严重级：`critical` / `high` / `medium` / `low` / `info` |
| `reason` | 决策中展示与通知摘要使用的原因 |

条件格式：`{"field": "...", "operator": "...", "value": ...}`。

- `field` 是上下文对象的点路径，上下文包含 `tool`、`arguments`、`session_id`、`agent`、`source`。例如 `arguments.command`、`arguments.path`、`arguments`（整个参数对象序列化为 JSON 文本匹配）。
- `operator`：`equals`、`not_equals`、`contains`、`not_contains`、`regex`、`not_regex`、`in`、`not_in`。字段不存在时条件视为不满足。正则大小写不敏感，创建 / 更新策略时会校验正则合法性。
- 多条件为 AND 关系；需要 OR 语义时拆成多条策略。

决策优先级：所有启用且命中的策略中，`deny` 优先于 `require_approval`，`require_approval` 优先于 `allow`（与优先级无关）；同一动作内按 `priority` 降序、创建时间升序取第一条。没有任何策略命中时使用 `MODELGUARD_TOOL_GATE_DEFAULT_ACTION`（默认 `allow`，可设为 `deny` 实现默认拒绝）。

### 2.1 默认策略（首次启动且策略表为空时写入）

| 策略 | 动作 | 工具模式 | 条件（正则） | 严重级 |
| --- | --- | --- | --- | --- |
| Block destructive shell commands | deny | `*shell*,*exec*,*bash*,*terminal*,*command*,mcp__*__run*` | `arguments` 匹配 `rm -rf`、`curl \| sh`、`wget \| sh`、`sudo`、`chmod 777`、`/dev/tcp/`、`nc` | critical |
| Block secret and credential access | deny | `*` | `arguments` 匹配 `.ssh`、`id_rsa`、`id_ed25519`、`.aws`、`docker.sock`、`/etc/shadow`、`/etc/passwd`、`/etc/sudoers`、`.env`、`credentials` | high |
| Approve writes outside the workspace | require_approval | `*write*,*edit*,*delete*,*remove*,*move*,*mkdir*,*patch*,*rename*` | `arguments` 中 `path/file_path/target/filename/destination` 指向 `/etc`、`/root`、`/var`、`/usr`、`/bin`、`/sbin`、`/opt`、`/srv` 或用户 `.ssh` | high |
| Allow read-only tools | allow | `read*,list*,get*,search*,find*,fetch*,stat*,describe*,mcp__*__read*,mcp__*__list*,mcp__*__get*,mcp__*__search*` | — | info |

默认策略只在 `tool_policies` 表为空时写入；删除全部策略后重启服务会重新写入默认策略。

## 3. 检查接口

```http
POST /api/tool-gate/check
Authorization: Bearer mg_xxx        # 可选；带 X-API-Key 或 Authorization 时会校验
Content-Type: application/json

{
  "tool": "shell_tool",
  "arguments": {"command": "rm -rf /tmp/build"},
  "session_id": "ses_01",
  "agent": "openhands",
  "trace_id": "trc_...",            # 可选，关联模型 Trace
  "call_id": "call_..."             # 可选，模型 tool_call id
}
```

- `arguments` 可以是对象、JSON 字符串或任意值（会被归一化：字符串尝试解析 JSON，失败则放入 `raw`）。
- 控制台自身调用可不带密钥；携带密钥时会校验（无效密钥返回 401）。
- 响应（HTTP 200，所有决策均返回 200，由调用方检查 `decision`）：

```json
{
  "decision_id": "tdc_...",
  "decision": "require_approval",
  "allowed": false,
  "requires_approval": true,
  "reason": "Write-like tool call targets a path outside the sandbox workspace; approve explicitly if intended.",
  "severity": "high",
  "policy": {"id": "tpl_...", "name": "Approve writes outside the workspace"},
  "approval": {"id": "tap_...", "status": "pending", "...": "..."}
}
```

`decision=allow` 时 `allowed=true`、`approval=null`；`decision=deny` 时 `allowed=false` 并发布 `tool.call.blocked`；`decision=require_approval` 时返回（或复用）待审批请求并发布 `tool.approval.requested`。

## 4. 人工审批流程

1. `require_approval` 命中后创建 `ToolApproval`（`tap_...`），默认有效期 `MODELGUARD_TOOL_GATE_APPROVAL_TTL_MINUTES=60` 分钟。
2. 相同 `session_id + agent + tool + arguments` 的待审批请求会去重复用同一个审批 ID，避免网关与 Agent 检查重复弹单。
3. 审批列表：`GET /api/tool-approvals?status=pending&limit=100`；详情：`GET /api/tool-approvals/{id}`；`GET/ decisions` 会带出 `approval_status`。
4. 决策：
   - `POST /api/tool-approvals/{id}/approve`，请求体 `{"decided_by": "sec-reviewer", "note": "Change window approved"}`（均可选，默认 `decided_by="console"`）。
   - `POST /api/tool-approvals/{id}/deny`，请求体同上。
   - 仅 `pending` 状态可决策，重复决策或已过期返回 409；不存在的审批返回 404。
5. 超过 `expires_at` 的待审批请求会在查询 / 检查 / 决策时惰性标记为 `expired`，不能再审批。
6. Agent / 工具执行器在 `require_approval` 后轮询 `GET /api/tool-approvals/{id}`，只有状态变为 `approved` 才执行工具；`denied` / `expired` 时停止执行。

## 5. 网关联动

- 当 `/v1/chat/completions`（非流式与流式 Mock / 上游）返回 `tool_calls`，且 `MODELGUARD_TOOL_GATE_ENABLED=true` 时，`finalize_trace` 在同一数据库事务中逐个评估工具调用（`source="gateway"`，`session_id` 来自 Trace，`agent` 来自 `client`），并在 Trace `metadata.tool_gate` 记录：

```json
{
  "decisions": [{"tool": "shell_tool", "call_id": "call_...", "decision": "deny", "policy_name": "...", "approval_id": null}],
  "blocked": 1,
  "pending_approvals": 0
}
```

- 仅 `source="gateway"` 的 Trace 参与自动评估；评估 / 探针 / 评测 Judge 的内部调用不会生成工具治理决策。
- Demo 数据生成时以 `notify=False` 方式记录决策与事件，不触发外部通知；`POST /api/demo/seed` 会额外生成 5 条示例决策（含 1 条待审批）便于展示。
- 相关通知事件（可在 Feishu alerts 订阅 `tool.*`）：

| 事件 | 触发 | 默认严重级 |
| --- | --- | --- |
| `tool.call.blocked` | 决策为 `deny` | 策略严重级（缺省 high） |
| `tool.approval.requested` | 新建待审批请求 | 策略严重级（缺省 high） |

事件 payload 包含 `tool`、`arguments`、`session_id`、`agent`、`policy_id`、`policy_name`、`reason`、`recommendation`、`source_system="tool_gate"`；待审批事件还包含 `approval_id` 与 `expires_at`。

## 6. 其他 API

| API | 说明 |
| --- | --- |
| `GET /api/tool-gate/overview` | 启用开关、默认动作、策略数量、决策统计（总数 / 今日 / 各决策）、审批统计（pending / approved / denied / expired）、最近 10 条决策与待审批 |
| `GET /api/tool-gate/policies` | 策略列表（按优先级降序） |
| `POST /api/tool-gate/policies` | 创建策略（201）；非法正则或 schema 错误返回 422 |
| `PUT /api/tool-gate/policies/{id}` | 更新策略（支持部分字段，如 `{"enabled": false}`） |
| `DELETE /api/tool-gate/policies/{id}` | 删除策略 |
| `GET /api/tool-gate/decisions` | 决策日志，支持 `decision`、`session_id`、`tool`、`source`、`limit` 筛选 |

## 7. 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MODELGUARD_TOOL_GATE_ENABLED` | `true` | 关闭后所有检查直接返回 `allow`（原因 `Tool gate is disabled.`），网关不再评估工具调用 |
| `MODELGUARD_TOOL_GATE_DEFAULT_ACTION` | `allow` | 无策略命中时的动作：`allow` 或 `deny` |
| `MODELGUARD_TOOL_GATE_APPROVAL_TTL_MINUTES` | `60` | 待审批请求有效期（分钟） |
| `MODELGUARD_TOOL_GATE_GATEWAY_NOTIFY` | `true` | 网关自动评估产生拦截 / 待审批时是否创建通知投递 |

## 8. 控制台（Tool governance）

- 导航新增 **工具治理 / Tool governance**（`/tool-governance`）。
- 页面包含：4 个 KPI（启用策略、今日决策、已拦截调用、待审批）、待审批列表（参数 JSON、上下文、策略、严重级、备注输入、批准 / 拒绝按钮）、测试工具调用表单（调用 `/api/tool-gate/check` 并展示决策）、策略列表（启停、编辑、删除、新建 / 编辑弹窗与条件 JSON）、决策日志（按决策筛选，关联会话与 Trace）。
- 存在待审批请求时每 10 秒静默刷新一次。

## 9. 集成示例

```bash
# Agent / 工具执行器在执行工具前检查
curl -X POST http://127.0.0.1:8000/api/tool-gate/check \
  -H "Authorization: Bearer mg_your_key" \
  -H "Content-Type: application/json" \
  -d '{"tool": "shell_tool", "arguments": {"command": "rm -rf /tmp/build"}, "session_id": "ses_01", "agent": "openhands"}'

# 审批（控制台或脚本）
curl -X POST http://127.0.0.1:8000/api/tool-approvals/tap_xxx/approve \
  -H "Content-Type: application/json" \
  -d '{"decided_by": "sec-reviewer", "note": "approved for cleanup"}'
```

集成要点：把检查调用放在 Agent 的 tool executor 入口（所有 MCP / Shell / 文件工具统一入口），先看 `decision`：`allow` 执行、`deny` 拒绝并提示模型、`require_approval` 等待审批结果；把 `session_id` 与模型网关的 `X-ModelGuard-Session` 保持一致，即可在决策日志与 Trace 之间关联。

## 10. 文件清单

- `backend/app/services/tool_policy.py`：策略匹配、决策选择、审批创建 / 去重 / 过期、事件发布、网关工具调用评估、总览统计、默认策略
- `backend/app/api/tool_gate.py`：`/api/tool-gate/*` 与 `/api/tool-approvals/*` 路由
- `backend/app/models.py`：`ToolPolicy`、`ToolApproval`、`ToolDecision` 表
- `backend/app/services/invoke.py`：网关 Trace 落库时评估 `tool_calls` 并写入 `metadata.tool_gate`
- `backend/app/services/demo.py`：Demo 工具治理示例数据
- `backend/tests/test_tool_gate.py`：策略引擎 / 审批 / 网关联动 / 配置 / Demo 测试
- `frontend/src/pages/ToolGovernancePage.tsx`：工具治理控制台页面

## 11. 验证记录

- **自动化测试**：`backend/tests/test_tool_gate.py` 6 个测试通过，覆盖默认策略与检查决策（allow / deny / require_approval、密钥校验、通知事件）、审批去重 / 批准 / 拒绝 / 过期 / 冲突、策略 CRUD 与优先级（deny > require_approval > allow）及正则 / schema 校验、网关工具调用评估与 Trace `metadata.tool_gate`、禁用与默认拒绝配置、Demo 数据。
- **冒烟**：`backend/scripts/smoke_test.py` 扩展到 `[13/14]`，共 75 项检查（新增 10 项：默认策略、无效密钥 401、只读允许、破坏性 Shell 拒绝、工作区外写待审批、待审批列表、批准、网关决策日志、Trace 元数据、总览聚合），本地全新数据目录通过；Docker 镜像 `modelguard:v5-local` 全新容器内 75 项全部通过（第 6 阶段加入 Falco 后总计 82 项）。
- **控制台**：深色 + 中文下验证工具治理页面 KPI、待审批表格、策略列表、决策日志；点击「批准」后待审批数量归零、已批准 +1；新建策略弹窗创建成功后策略数 4→5；测试工具调用返回 Deny / critical / 命中策略；切到浅色 + 英文页面文案完整；浏览器控制台无报错。
- **未在真实环境验证**：本机未部署 MCP 运行时或 OLO ToolGate 本体；策略引擎通过 API / 网关 / 控制台验证，真实 Agent 在执行工具前调用检查接口并遵守决策需要在 OpenHands / MCP 环境中接线验证。
