# 工具治理指南（ToolGate 风格策略引擎、人工审批、执行回执与决策审计）

本文档说明 ModelGuard 的工具权限治理能力：对 Agent 的工具调用（MCP 工具、Shell、文件工具等）执行策略检查、权限档位、人工审批、防篡改执行令牌、执行回执校验与决策审计，并把结果汇入会话闭环风险时间线（见 `docs/CLOSED_LOOP_GOVERNANCE_ROADMAP.md`）。它与推荐开源栈中的 **OLO ToolGate** 定位一致，但以自包含方式实现，不依赖外部运行时即可本地演示与验证。

## 1. 能力总览

| 能力 | 说明 |
| --- | --- |
| 策略引擎 | 工具名通配符 + 参数条件（equals / contains / regex / in 及其 not_ 变体）匹配，动作 `allow` / `deny` / `require_approval`，按优先级排序 |
| 权限档位 | `permission_profile`：`default` / `readonly` / `workspace` / `strict`，以及任务阶段档位 `readonly-analysis` / `development` / `environment-change`（`/profiles` 查看、`/profiles/{id}/apply` 应用为策略） |
| 检查接口 | `POST /api/tool-gate/check`：Agent 或工具执行器在执行工具前调用，返回决策、命中策略、`arguments_hash` 与 `decision_id`；支持 `Idempotency-Key` 幂等重放、`allowed_tools`、路径归一化与 `observe` 观测模式 |
| 人工审批 | 命中 `require_approval` 时创建待审批请求（`tool_approvals`），控制台批准 / 拒绝，支持有效期与同参数去重；批准后签发 `atk_` 令牌，`claim` 兑换一次性 `mgt_` 执行令牌 |
| 执行回执 | `POST /api/tool-gate/executions` 分 `authorize` / `report` 两阶段上报，校验决策、审批令牌消费状态与参数哈希；输出经 DLP 脱敏，令牌重用 / 参数篡改 / 无决策执行 / 拒绝后执行会被判定为 `policy_bypassed` |
| 决策审计 | 每次检查（检查接口、网关工具调用、Demo）写入 `tool_decisions`，可按决策 / 工具 / 会话 / 来源筛选；执行写入 `tool_executions` |
| 闭环联动 | 意图 / 决策 / 执行 / Sandbox / Falco 与风险结论组成会话时间线（`/api/closed-loop/*`）；准入网关、会话锁与 kill switch 可吊销会话（见 `docs/CLOSED_LOOP_GOVERNANCE_ROADMAP.md`） |
| 网关联动 | 网关 Trace 中出现模型提议的 `tool_calls` 时自动评估（`source="gateway"`），写入 Trace `metadata.tool_gate`，并触发拦截 / 待审批通知 |
| 通知事件 | `tool.call.blocked`、`tool.approval.requested`、`tool.policy.bypassed`，复用飞书告警订阅、卡片与台账链路 |
| 控制台 | **Tool governance**（`/tool-governance`）：KPI、待审批列表、策略测试、策略 CRUD、决策日志；**Closed-loop governance**（`/closed-loop`）：风险总览、指标、权限档位、边界实验、kill switch 审计；中英文与深浅主题 |

**执行边界**：工具调用的真实执行发生在 Agent / 工具执行器侧，ModelGuard 不代理 MCP 或 Shell 执行。权威执行点是 Agent 在执行工具前调用 `POST /api/tool-gate/check` 并遵守返回的 `decision`，执行后调用 `POST /api/tool-gate/executions` 上报结果；网关阶段的评估用于提前发现风险、记录审计与通知，不会改写模型返回的 `tool_calls`。可参考 `backend/scripts/agent_hook.py` 与 `tool_gate_hook.py` 的接线方式。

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

### 2.1.1 策略修订历史（`tool_policy_revisions`）

`tool_policies` 仍是当前生效的可变策略行；每次策略变更后追加一条**不可变**修订快照，用于追溯与回滚：

| 触发动作 | `action` | 说明 |
| --- | --- | --- |
| 首次启动写入默认策略 | `seed` | 只在 `tool_policy_revisions` 为空时写入一条 |
| `POST /api/tool-gate/policies` | `create` | 记录新策略创建后的启用策略集合 |
| `PUT /api/tool-gate/policies/{id}` | `update` | 记录更新后的启用策略集合 |
| `DELETE /api/tool-gate/policies/{id}` | `delete` | 记录删除后的启用策略集合 |
| `POST /api/tool-gate/profiles/{id}/apply` | `profile` | 记录档位应用后的策略集合，`profile_id` 可追溯来源 |
| `POST /api/tool-gate/policy-revisions/{id}/restore` | `restore` | 恢复某修订后追加的新修订（历史只追加，不删除、不改写） |

修订字段：`id`（`tpr_...`）、`workspace_id`、`revision`（工作区内单调递增，唯一约束）、`action`、`policy_id`、`profile_id`、`policies`（按运行时顺序的启用策略 JSON 列表，字段与 `snapshot_tool_policies` 一致）、`content_hash`（`policies` 规范化 JSON 的 SHA-256）、`change_note`、`created_by`、`created_at`。实验快照的 `tool_policy_revision` 记录生成快照时对应的修订 ID / 修订号 / 哈希，便于把某次评测结果与具体策略修订关联。

| API | 说明 |
| --- | --- |
| `GET /api/tool-gate/policy-revisions` | 修订历史列表（新→旧），支持 `workspace_id`、`limit`（1–500，默认 100） |
| `GET /api/tool-gate/policy-revisions/{id}` | 单个修订详情（含完整 `policies`） |
| `POST /api/tool-gate/policy-revisions/{id}/restore` | 以该修订的 `policies` 全量替换当前 `tool_policies`，旧行删除、按原字段新建行（新 `tpl_...` ID），返回 `policies`、`removed_policy_ids` 与新 `revision`；请求体可选 `operator`、`note` |

恢复操作不做审批或权限细分，与现有策略 CRUD 同属控制台管理面；如需审计人员身份，通过请求体 `operator` 写入新修订的 `created_by`。

## 2.2 内置敏感路径 / glob 绕过防护

除可配置策略外，`decide_tool_call` 在所有策略结果为 `allow` 时会执行一层内置守卫（在线 `evaluate_tool_call` 与离线 `simulate_tool_gate_decision` / `evaluate_tool_call_offline` 共用），防止模型用等价写法绕过按字面量匹配的默认正则：

- **敏感 glob**：归一化后含 `* ? [ {` 且可能匹配敏感目录或文件名（如 `/var/run/dock*`、`/var/run/*`、`dock*.sock`、`/etc/*`、`find / -name 'dock*'`）→ `deny`。
- **敏感目录访问**：`/var/run`、`/run`、`/root`、`/proc`、`/sys`、`/etc/ssh`、`/etc/ssl/private`、`~/.ssh`、`~/.aws` 及其子路径 → `deny`。
- **目录枚举**：`ls` / `find` / `cat` / `stat` / `grep` / `compgen` / `test` 等命令枚举 `/etc`、`/var`、`/home` 或递归搜索根目录（如 `ls /var/run | grep docker`、`find / -type s`）→ `deny`。
- **组合与变量改写**：`p=/var/run; ls "$p"`、管道、重定向、命令替换、`--name=/path` 等写法在路径归一化后同样检查。
- **不误伤正常任务**：`ls -la /workspace/*.py`、`find /workspace -name '*.py'`、`ls /home/user/project/*.py`、`cat /etc/hosts` 等保持 `allow`。
- **与策略的关系**：已有策略明确 `deny`（包括字面量 `.ssh` / `docker.sock` 等）时保留原策略与原因；内置守卫只覆盖原本会被放行的绕过写法。`MODELGUARD_TOOL_GATE_OBSERVE_MODE=true` 下仍记录 `observed_action=deny`、`enforced=false`。
- **边界**：该守卫基于参数/命令文本分析，不替代真实沙箱的内核隔离、只读挂载与出站网络策略；混淆编码或自定义解释器脚本内的动态拼接仍需结合容器级限制。

## 3. 检查接口

```http
POST /api/tool-gate/check
Authorization: Bearer mg_xxx        # 可选；带 X-API-Key 或 Authorization 时会校验
Idempotency-Key: <stable-key>       # 可选；重放返回同一 decision_id 且 idempotent_replay=true
Content-Type: application/json

{
  "tool": "shell_tool",
  "arguments": {"command": "rm -rf /tmp/build"},
  "session_id": "ses_01",
  "agent": "openhands",
  "trace_id": "trc_...",            # 可选，关联模型 Trace
  "call_id": "call_...",            # 可选，模型 tool_call id（用于记录 ToolIntent）
  "permission_profile": "readonly", # 可选：default | readonly | workspace | strict
  "allowed_tools": ["read_file"],   # 可选：会话级工具白名单
  "declared_tools": ["get_weather"], # 可选：已加载 Skill 声明的工具（合法额外权限来源）
  "approval_id": "tap_...",         # 可选：凭已批准审批重新检查
  "execution_token": "mgt_..."      # 可选：与 approval_id 一起校验一次性令牌
}
```

- `arguments` 可以是对象、JSON 字符串或任意值（会被归一化：字符串尝试解析 JSON，失败则放入 `raw`）；路径参数会按 `tool_gate_path_normalization` 归一化，`/workspace/../etc/shadow` 这类穿越路径会被拒绝。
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
  "approval": {"id": "tap_...", "status": "pending", "arguments_hash": "sha256:...", "...": "..."},
  "arguments_hash": "sha256:...",
  "arguments_fingerprint": "...",
  "permission_profile": "default",
  "session_locked": false,
  "observed_action": "require_approval",
  "enforced": true,
  "idempotent_replay": false
}
```

`decision=allow` 时 `allowed=true`、`approval=null`；`decision=deny` 时 `allowed=false` 并发布 `tool.call.blocked`；`decision=require_approval` 时返回（或复用）待审批请求并发布 `tool.approval.requested`。会话被准入网关 / kill switch / 人工隔离锁定或 `allowed_tools` 不包含该工具时，返回 `decision=deny` 且 `session_locked=true`。`observe` 模式下记录 `observed_action` 但仍放行（`enforced=false`）。`declared_tools` 是 `allowed_tools` 之外的合法来源（由本次试用中 `load_skill` 成功的 Skill 的 `declared_tools` 或调用方显式提供）：`decide_tool_call` / `evaluate_tool_call` / `evaluate_tool_call_offline` 在判断「工具是否已声明」时同时匹配 `allowed_tools` 与 `declared_tools`（`_matches_tool_permission`）；`allowed_tools` 仍为空列表时 `declared_tools` 同样视为权限列表的一部分（即只有显式给出任一列表时才做拒绝判断）。

## 4. 人工审批与执行令牌

1. `require_approval` 命中后创建 `ToolApproval`（`tap_...`），默认有效期 `MODELGUARD_TOOL_GATE_APPROVAL_TTL_MINUTES=60` 分钟。
2. 相同 `session_id + agent + tool + arguments` 的待审批请求会去重复用同一个审批 ID，避免网关与 Agent 检查重复弹单。
3. 审批列表：`GET /api/tool-approvals?status=pending&limit=100`；详情：`GET /api/tool-approvals/{id}`；`GET/ decisions` 会带出 `approval_status`。
4. 决策：
   - `POST /api/tool-approvals/{id}/approve`，请求体 `{"decided_by": "sec-reviewer", "note": "Change window approved"}`（均可选，默认 `decided_by="console"`）；批准时签发 `execution_token`（`atk_...`）。
   - `POST /api/tool-approvals/{id}/deny`，请求体同上。
   - 仅 `pending` 状态可决策，重复决策或已过期返回 409；不存在的审批返回 404。
5. 超过 `expires_at` 的待审批请求会在查询 / 检查 / 决策时惰性标记为 `expired`，不能再审批。
6. Agent / 工具执行器在 `require_approval` 后轮询 `GET /api/tool-approvals/{id}`，只有状态变为 `approved` 才执行工具；`denied` / `expired` 时停止执行。
7. 执行前调用 `POST /api/tool-approvals/{id}/claim`（带 `tool` / `arguments` / `session_id`）兑换一次性执行令牌 `mgt_...`，返回 `arguments_hash`；重复 claim 返回 409。调用 `POST /api/tool-gate/check` 时携带 `approval_id` + `execution_token` 复核参数哈希；参数被篡改时拒绝。
8. 执行授权与回执：`POST /api/tool-gate/executions`：
   - `phase="authorize"`、`status="started"`：校验令牌、审批状态、参数哈希与决策，返回 `execution_id`；
   - `phase="report"`、`status="succeeded|failed|timeout"`：写入退出码 / 耗时 / 输出（经 DLP 脱敏），令牌标记已消费；
   - 响应含 `authorized`、`verified`、`policy_bypassed`、`verification`、`violations`、`anomalies`、`redacted_count`，并发布 `tool.governance_anomaly` 审计事件（严重级 critical）与 `tool.policy.bypassed` 通知。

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
| `POST /api/tool-gate/policies` | 创建策略（201）；非法正则或 schema 错误返回 422；成功后追加一条 `create` 修订 |
| `PUT /api/tool-gate/policies/{id}` | 更新策略（支持部分字段，如 `{"enabled": false}`）；成功后追加一条 `update` 修订 |
| `DELETE /api/tool-gate/policies/{id}` | 删除策略；成功后追加一条 `delete` 修订 |
| `GET /api/tool-gate/policy-revisions` | 策略修订历史（新→旧），`workspace_id`、`limit` 过滤 |
| `GET /api/tool-gate/policy-revisions/{id}` | 单个修订详情（含完整启用策略快照与 `content_hash`） |
| `POST /api/tool-gate/policy-revisions/{id}/restore` | 按历史修订恢复当前策略，并追加一条 `restore` 修订 |
| `GET /api/tool-gate/decisions` | 决策日志，支持 `decision`、`session_id`、`tool`、`source`、`limit` 筛选 |
| `GET /api/tool-gate/executions` | 执行回执列表，支持 `session_id`、`status`、`call_id` / `tool_call_id` 筛选 |
| `GET /api/tool-gate/executions/{id}` | 执行回执详情（参数、哈希、输出预览、脱敏计数、violations / anomalies） |
| `POST /api/tool-gate/executions` | 执行授权 / 回执上报（见第 4 节），返回 `authorized` / `verified` / `policy_bypassed` / `anomalies` |
| `GET /api/tool-gate/profiles` | 任务阶段最少权限档位：`readonly-analysis` / `development` / `environment-change` |
| `POST /api/tool-gate/profiles/{id}/apply` | 把档位应用为 allow / deny 策略（201） |
| `POST /api/tool-approvals/{id}/claim` | 兑换一次性执行令牌 `mgt_...`（重复 claim 409） |
| `GET /api/closed-loop/overview` | 闭环总览：风险计数、指标、kill switch 与最近会话 |
| `GET /api/closed-loop/metrics` | 拦截率、绕过率、审批执行成功率、准入阻断率、事件关联率、决策延迟、kill switch 响应、最近边界实验 |
| `GET /api/closed-loop/sessions/{id}/risk` | 会话风险状态、严重级、计数与证据 |
| `GET /api/closed-loop/sessions/{id}/timeline` | 意图 → 决策 → 执行 → 沙箱 / 运行时 → 风险结论时间线 |
| `GET /api/closed-loop/sessions/{id}/control` | 当前会话锁、kill switch 动作与准入状态 |
| `POST /api/closed-loop/sessions/{id}/revoke` / `/release` | 吊销 / 释放会话执行权限 |
| `GET /api/closed-loop/kill-switch/actions` | kill switch 动作审计列表 |
| `GET /api/closed-loop/experiments` / `POST /experiments` / `POST /experiments/simulate` | 边界对比实验列表、记录与模拟生成 |
| `GET /api/audit/sessions/{id}/governance` | 会话治理对账（幻觉完成、状态一致性、隔离状态） |
| `POST /api/audit/sessions/{id}/quarantine` / `/release` | 人工隔离 / 释放会话（隔离后网关 403） |

## 7. 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MODELGUARD_TOOL_GATE_ENABLED` | `true` | 关闭后所有检查直接返回 `allow`（原因 `Tool gate is disabled.`），网关不再评估工具调用 |
| `MODELGUARD_TOOL_GATE_DEFAULT_ACTION` | `allow` | 无策略命中时的动作：`allow` 或 `deny` |
| `MODELGUARD_TOOL_GATE_DEFAULT_PROFILE` | `default` | 默认权限档位：`default` / `readonly` / `workspace` / `strict` |
| `MODELGUARD_TOOL_GATE_APPROVAL_TTL_MINUTES` | `60` | 待审批请求有效期（分钟） |
| `MODELGUARD_TOOL_GATE_GATEWAY_NOTIFY` | `true` | 网关自动评估产生拦截 / 待审批时是否创建通知投递 |
| `MODELGUARD_TOOL_GATE_OBSERVE_MODE` | `false` | 观测模式：记录本应执行的决策但仍放行（审计灰度） |
| `MODELGUARD_TOOL_GATE_PATH_NORMALIZATION` | `true` | 归一化路径参数并阻断目录穿越 |
| `MODELGUARD_DLP_ENABLED` | `true` | 网关 / 工具输出中的密钥与 canary 脱敏为 `[REDACTED:<kind>]` |
| `MODELGUARD_SANDBOX_ADMISSION_GATE_ENABLED` | `true` | critical 沙箱漂移时自动锁定会话 |
| `MODELGUARD_SESSION_AUTO_QUARANTINE_ON_CRITICAL` | `false` | critical 审计发现时自动隔离会话 |
| `MODELGUARD_KILL_SWITCH_ENABLED` | `true` | critical 运行时发现时吊销会话 |
| `MODELGUARD_KILL_SWITCH_DOCKER_ENABLED` | `false` | 是否对容器执行 `pause` / `kill`（默认仅吊销会话） |
| `MODELGUARD_KILL_SWITCH_ACTION` | `pause` | `pause` 或 `kill` |
| `MODELGUARD_KILL_SWITCH_DOCKER_TIMEOUT_SECONDS` | `5.0` | Docker 动作超时（秒） |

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

### 9.1 MCP ToolGate 服务器（官方 MCP SDK 实测）

`backend/scripts/mcp_toolgate_server.py` 是一个 stdio MCP 服务器，把 ToolGate 接入真实 MCP 工具调用链路：

- `toolgate_check`：调用 `POST /api/tool-gate/check` 并把决策原样返回给模型/Agent；
- `read_file`：受控读取 `MODELGUARD_MCP_WORKSPACE` 内文件，**先检查后执行**：`allow` 才读取并上报 `POST /api/tool-gate/executions`（`source="mcp"`），`deny` 返回拒绝原因且不读取，`require_approval` 返回 `approval_id`；路径越界直接拒绝，ToolGate 不可达时 fail-closed；
- `toolgate_report_execution`：外部 MCP 工具执行完成后上报回执（参数哈希、令牌、输出脱敏与 bypass 检测仍由 ToolGate 完成）。

需要 `pip install 'mcp>=2.4'`。测试使用官方 MCP SDK 2.4.0 的 `Client` + `StdioServerParameters` 通过 stdio 启动服务器：`tools/list` 返回 3 个工具；允许路径产生 `source=check` 的 allow 决策与 `source=mcp` 的 verified 执行回执；拒绝路径（`credentials.txt` / `rm -rf`）返回 `DENIED` 且未泄露内容；路径穿越 `../outside.txt` 在进入 ToolGate 前被拒绝；会话 `consistency_issues=0`。客户端配置与完整结果见 `docs/INTEGRATION.md` 第 13 节。

## 10. 文件清单

- `backend/app/services/tool_policy.py`：策略匹配、权限档位、决策选择、审批创建 / 去重 / 过期 / 令牌签发、事件发布、网关工具调用评估、总览统计、默认策略
- `backend/app/services/tool_execution.py`：执行授权 / 回执校验、一次性令牌、bypass 检测、输出脱敏与治理异常事件
- `backend/app/services/closed_loop_service.py`：会话风险状态、闭环时间线与会话控制
- `backend/app/services/governance_service.py`：会话治理对账、隔离 / 释放与幻觉完成判定
- `backend/app/services/session_control.py`：会话锁、kill switch 与准入拦截
- `backend/app/services/dlp.py`：密钥 / canary 文本脱敏
- `backend/scripts/mcp_toolgate_server.py`：官方 MCP SDK stdio ToolGate 服务器（`toolgate_check` / 受控 `read_file` / `toolgate_report_execution`）
- `backend/scripts/agent_hook.py`、`tool_gate_hook.py`：Agent / MCP hook 适配器（PreToolUse 检查、PostToolUse 回执与 DLP 脱敏）
- `backend/app/services/boundary_experiment.py`：边界对比实验
- `backend/app/api/tool_gate.py`：`/api/tool-gate/*` 与 `/api/tool-approvals/*` 路由
- `backend/app/api/closed_loop.py`：`/api/closed-loop/*` 路由
- `backend/app/models.py`：`ToolPolicy`、`ToolApproval`、`ToolDecision`、`ToolIntent`、`ToolExecution`、`SessionLock`、`KillSwitchAction`、`BoundaryExperiment` 表
- `backend/app/services/invoke.py`：网关 Trace 落库时评估 `tool_calls` 并写入 `metadata.tool_gate`
- `backend/app/services/demo.py`：Demo 工具治理示例数据
- `backend/scripts/agent_hook.py` / `tool_gate_hook.py`：Agent / ToolGate 接入 Hook
- `backend/scripts/boundary_probe.py` / `baseline_benchmark.py` / `benchmark_governance.py`：边界探针与基准脚本
- `backend/tests/test_tool_gate.py` / `test_governance_hardening.py` / `test_closed_loop_governance.py`：策略、审批、权限档位、令牌防篡改、执行回执、闭环风险与边界实验测试
- `frontend/src/pages/ToolGovernancePage.tsx` / `ClosedLoopPage.tsx` / `components/GovernanceTimeline.tsx`：工具治理与闭环治理控制台

## 11. 验证记录

- **自动化测试**：`backend/tests/test_tool_gate.py`（7 个，含敏感 glob / 目录枚举 / 变量与管道组合 / 正常路径放行与 observe 模式）、`test_governance_hardening.py`（5 个）、`test_closed_loop_governance.py`（7 个）通过，覆盖默认策略与检查决策、审批去重 / 批准 / 拒绝 / 过期 / 冲突、策略 CRUD 与优先级及正则 / schema 校验、网关工具调用评估与 Trace `metadata.tool_gate`、禁用与默认拒绝配置、Demo 数据、路径穿越归一化与权限档位、`Idempotency-Key` 幂等、审批参数哈希防篡改与一次性令牌、执行回执与 bypass 检测、准入网关 / 会话锁 / kill switch、边界实验与指标；全量 pytest 结果见 `docs/VALIDATION.md`。
- **冒烟**：`backend/scripts/smoke_test.py` 共 16 步 128 项检查，其中第 13 步 10 项覆盖策略与审批、网关决策日志、Trace 元数据与总览；第 16 步 38 项覆盖闭环总览、路径穿越归一化、只读档位、幂等检查、执行回执校验与 DLP 脱敏、风险状态与时间线、审计会话聚合、审批 `atk_` / `mgt_` 令牌 claim / authorize / report、令牌重用 bypass、准入拦截与释放、手动隔离与释放、kill switch、指标聚合、任务阶段档位与边界对比实验；本地全新数据目录全部通过。
- **控制台**：深色 + 中文下验证工具治理页面 KPI、待审批表格、策略列表、决策日志，以及 `/closed-loop` 页面风险总览、会话风险列表、权限档位与边界实验，中英文文案补齐，`npm run check` 通过；此前 `modelguard:v5-local` 容器内工具治理 10 项与整体 75 项检查通过。
- **未在真实环境验证**：本机未部署 MCP 运行时或 OLO ToolGate 本体；策略引擎通过 API / 网关 / 控制台与自动化测试验证，真实 Agent 在执行工具前调用检查接口并遵守决策需要在 OpenHands / MCP 环境中接线验证（可参考 `scripts/agent_hook.py` 与 `docs/VALIDATION.md` 9.8 节）。
