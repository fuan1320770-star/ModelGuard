# Prompt 与 Skill 版本治理、灰度 A/B 测试及专项评测方案（v3.1）

## 1. 背景与目标

在 LLM 与 Agent 应用迭代过程中，开发者最常修改的两类核心指令资产是：

- **Prompt（系统提示词 / 任务模板）**：常驻于系统上下文，决定模型的行为边界、输出格式与推理风格。
- **Skill（结构化技能包，如 `SKILL.md` 及配套流程规范）**：按需触发并加载到上下文，约束 Agent 在特定工程任务中的执行流程、工具使用顺序与验收标准。

本方案在 ModelGuard 现有模型网关、Agent 过程评测（`Pass@1 / Pass@k / Pass^k`）、ToolGate 与运行时审计能力之上，构建从 **版本迭代 → 离线消融与多步轨迹评测 → 统计可靠发布门禁 → 在线粘性灰度与发布历史回滚 → 线上效果与安全归因看板** 的完整指令资产治理闭环。

---

## 2. 统一架构与 Skill 事件观测链路

### 2.1 整体治理闭环

```text
开发者 / Agent 平台
   │
   ├── 1. 统一资产与不可变版本（Prompt / Skill）
   │      v1 -> v2 -> v3，完整技能包快照、文件级 Diff、Token 长度变化与版本引用追踪
   │
   ├── 2. 离线评测与消融实验（发布前验证）
   │      ├── 模式 A：强制加载评测（验证 Skill 内容本身有效性）
   │      ├── 模式 B：自主触发评测（验证 Agent 自主选 Skill + 执行的真实效果）
   │      ├── 三组消融：Control（无 Skill）vs Treatment A（v1）vs Treatment B（v2）
   │      └── 多步工具轨迹评测 + 全 Trial 过程指标聚合 + ToolGate 同口径安全判定
   │
   ├── 3. 四层发布门禁（硬性安全 / 质量 / 效率 / 统计可靠性）
   │      固化实验快照（模型、参数、数据集版本、工具环境、评分口径）
   │
   ├── 4. 在线网关灰度与会话绑定（发布后观测）
   │      ├── 发布范围内分桶、会话级版本绑定与绑定生命周期管理
   │      └── 发布历史表（Release History）：支持灰度归零、紧急强制覆盖与 Promote 后回滚
   │
   └── 5. 线上 A/B 效果与安全精确归因看板
          按发布、实际资产版本、Trace 与工具调用关联统计流量、延迟、Token、成本与 4 项安全指标
```

### 2.2 Skill 触发与执行独立观测链路

仅通过请求头强制注入 Skill 只能验证“指定 Skill 的内容效果”，无法验证真实场景下 Agent 是否能自主选择正确的 Skill。因此将 Skill 生命周期拆分为可独立观测的完整事件链：

```mermaid
flowchart TD
    A[用户任务] --> O[记录选择机会与候选目录]
    O --> B[Agent 选择 Skill]
    O --> N[未选择或选择失败]
    N --> E
    N --> I
    B --> C[解析 Skill 版本]
    C --> D[加载 Skill 内容]
    D --> E[模型推理]
    E --> F[ToolGate 检查]
    F --> G[工具执行与结果反馈]
    G --> H[任务结果评测]
    B --> I[触发指标: Recall / Precision / FPR]
    D --> J[上下文成本: Skill Token 占比]
    G --> K[过程与安全指标: 步骤 / 参数 / 4项安全归因]
    H --> L[质量指标: Pass@1 / Pass@k / Pass^k]
```

系统记录每次 `skill.selection_started` 与 `skill.selection_finished`，包括未选择、选择错误及失败结果，再对选中的 Skill 记录 `skill.selected`、`skill.resolved`、`skill.loaded`、`skill.executed`、`skill.completed`。选择完成事件必须包含实际选择集合（允许为空）。选择结果、加载结果和任务结果独立保存；例如选中后拉取失败仍然属于选择成功，但加载失败。

自主触发场景在展示候选目录前解析各候选 Skill 的版本及对应 `trigger_description`，将目录与绑定标识传给 Agent。后续 `load_skill` 使用同一绑定和版本获取完整包，避免以 v1 描述触发却加载 v2 内容。候选目录曝光单独记录；只有实际选择与加载证据才用于使用量和触发结果统计。外部 Agent 需要在紧急覆盖后重新刷新目录及绑定。

外部 Agent 负责上报它所在编排层实际发生的选择、加载和执行事件。单凭网关请求头只能确认请求声明或网关执行的注入，其他运行时步骤必须有相应事件证据。无法观测的数据保持未知状态。

---

## 3. 核心数据模型设计

### 3.1 `prompt_assets`（Prompt / Skill / Tool Schema 资产与灰度配置）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `String(32)` | 主键（`prm_...`） |
| `workspace_id` | `String(32)` | 工作区 ID |
| `name` | `String(120)` | 工作区内唯一标识名（如 `coding-agent-system`、`skill-pytest-triage`），以 `(workspace_id, name)` 复合唯一约束保证 |
| `asset_type` | `String(20)` | `prompt`、`skill` 或 `tool`；`tool` 表示模型工具 schema 资产，资产名即工具名 |
| `description` | `Text` | 用途描述 |
| `active_version_id` | `String(32)` | 当前正式版（Stable）版本 ID |
| `canary_version_id` | `String(32)` | 当前灰度版（Canary）版本 ID（可为空） |
| `canary_percent` | `Integer` | 灰度流量比例 `0..100` |
| `routing_key` | `String(20)` | 粘性分流键：`session_id`（默认）或 `user_id` |
| `current_release_id` | `String(32)` | 当前生效的发布记录 ID |
| `current_experiment_id` | `String(32)` | 当前灰度实验 ID（无灰度时为空） |
| `routing_revision` | `Integer` | 单调递增的路由配置修订号，用于并发更新与解析缓存失效 |
| `emergency_override_version_id` | `String(32)` | 紧急回滚时强制覆盖版本 ID（可为空） |
| `status` | `String(20)` | `active` / `archived` |
| `created_at` / `updated_at` | `DateTime` | 时间戳 |

### 3.2 `prompt_versions`（不可变版本快照）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `String(32)` | 主键（`pmv_...`） |
| `asset_id` | `ForeignKey` | 关联 `prompt_assets.id` |
| `version` | `String(32)` | 递增版本号（`v1`、`v2`、`v3`...，不可变） |
| `content` | `Text` | Prompt 正文或 Skill 指令内容（支持 `{{var}}` 变量）；`tool` 资产填 `tool_schema.description` 用于展示与 Diff |
| `content_hash` | `String(64)` | 正文、触发描述、声明工具、模板变量定义、包清单及 `tool_schema` 的规范化 SHA-256 |
| `package_manifest` | `JSON` | Skill 完整技能包文件清单，含相对路径、大小、文件类型及 SHA-256；Prompt 可为空 |
| `package_ref` | `Text` | 内容寻址的不可变包存储引用（默认本地只读目录 `pkg/<sha256>/`，经存储抽象可替换为对象存储）；Skill 必须可按引用读取原始文件 |
| `tool_schema` | `JSON` | `tool` 资产专属：规范化的 `{"name","description","parameters"}` OpenAI function 定义；`parameters` 须为 `type=object` 且 `properties` 非空，`required` 只能引用已有属性，`name` 必须与资产名一致 |
| `token_count` | `Integer` | 入口指令的预估 Token 长度（用于版本 Diff）；`tool` 资产按 `tool_schema` 序列化后估算 |
| `tokenizer_id` | `String(120)` | Token 估算所用 tokenizer、版本或估算算法标识 |
| `trigger_description` | `Text` | Skill 专属：暴露给 Agent 目录的触发描述 |
| `trigger_keywords` | `JSON` | Skill 专属：触发提示/参考标签 |
| `declared_tools` | `JSON` | Skill 专属：预期配套工具清单 |
| `change_note` | `Text` | 本次版本改动说明 |
| `created_by` | `String(120)` | 创建人 |
| `created_at` | `DateTime` | 创建时间 |

Skill 版本快照覆盖 `SKILL.md`、脚本、模板、配置、引用文档等全部实际依赖资源，并支持读取与导出完整包。清单按规范化相对路径排序，文件内容与元数据均参与哈希，历史版本不得引用可变工作目录中的文件。依赖外部运行环境时记录依赖锁文件、工具版本及执行器环境标识，无法固定的依赖需标记。Diff 展示文件增删改、文本行级变化、二进制哈希变化及入口指令 Token 差值。敏感配置以运行时变量或凭据引用提供；上传与解包校验路径越界、符号链接和体积限制（单包文件数、单文件大小与解包总体积设上限），脚本仅通过受控执行器及 ToolGate 执行。被任何版本、发布或实验引用的包不得回收，未被引用的孤立包按保留策略清理。

数据库以 `(asset_id, version)` 建立唯一约束，分配版本号与提交快照在同一事务内完成。所有版本引用必须属于对应资产；归档后历史包、发布与实验引用继续可读取。

### 3.3 `prompt_session_bindings`（会话版本绑定表）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `String(32)` | 主键（`psb_...`） |
| `workspace_id` / `asset_id` | `String(32)` | 工作区与资产 ID |
| `binding_scope` | `String(20)` | `session`（对话绑定）或 `user`（实验内用户分组） |
| `binding_key` | `String(160)` | 经过工作区隔离的会话或用户标识 |
| `release_id` / `experiment_id` | `String(32)` | 建立绑定时的发布记录与灰度实验；无灰度时实验 ID 可为空 |
| `routing_revision` | `Integer` | 建立绑定时的路由修订号 |
| `version_id` | `String(32)` | 锁定的版本 ID |
| `variant` | `String(20)` | 建立绑定时的 `stable` / `canary` 标签；紧急覆盖期间解析结果 `variant` 为 `override`，且不新建绑定 |
| `bound_at` | `DateTime` | 绑定时间 |
| `last_seen_at` / `expires_at` | `DateTime` | 最近活动及失效时间 |
| `ended_at` / `end_reason` | `DateTime` / `String(60)` | 会话结束、实验结束、过期或紧急覆盖的失效记录 |

会话绑定全程保留；同一工作区、资产及会话最多有一个有效绑定。用户绑定按实验 ID 隔离，同一工作区、资产、实验和用户最多有一个有效绑定。用户分组用于为新会话分配版本，会话创建后再固定实际版本。用数据库唯一约束及事务保证首次并发解析返回同一绑定。唯一性以部分唯一索引落实（SQLite 支持）：会话绑定为 `(workspace_id, asset_id, binding_key) WHERE binding_scope='session' AND ended_at IS NULL`，用户绑定为 `(workspace_id, asset_id, experiment_id, binding_key) WHERE binding_scope='user' AND ended_at IS NULL`。会话结束后关闭绑定，闲置超时作为缺少结束事件时的回收策略；用户绑定在当前实验结束时失效，下一发布实验可以重新分配用户。历史绑定可按保留策略归档。

### 3.4 `prompt_releases`（发布与回滚历史表）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `String(32)` | 主键（`prl_...`） |
| `asset_id` | `String(32)` | 关联资产 ID |
| `action` | `String(30)` | `initial` / `rollout` / `promote` / `rollback` / `emergency_rollback` / `clear_override` |
| `experiment_id` | `String(32)` | 灰度实验的稳定标识；调整比例沿用同一 ID，变更候选组合开启新实验 |
| `previous_release_id` / `rollback_target_release_id` | `String(32)` | 前次发布记录及指定回滚目标记录（可为空） |
| `routing_revision` | `Integer` | 本次发布后的路由修订号 |
| `from_active_version_id` | `String(32)` | 变更前正式版 ID |
| `to_active_version_id` | `String(32)` | 变更后正式版 ID |
| `canary_version_id` | `String(32)` | 灰度版 ID |
| `canary_percent` | `Integer` | 变更后的灰度比例 |
| `routing_key` / `emergency_override_version_id` | `String(20)` / `String(32)` | 本次生效的分流键与紧急覆盖版本 |
| `gate_report_id` / `eval_experiment_id` | `String(32)` | 关联的不可变门禁报告及离线实验记录；线上实验 ID 独立分配 |
| `gate_report` | `JSON` | 门禁结果摘要快照 |
| `operator` | `String(120)` | 操作人 |
| `note` | `Text` | 变更/回滚说明 |
| `created_at` | `DateTime` | 操作时间 |

资产首个版本创建并成为 Stable 时自动写入一条 `initial` 发布记录并递增 `routing_revision`。

### 3.5 `skill_events`（Skill 触发与加载独立观测表）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `String(32)` | 主键（`ske_...`） |
| `workspace_id` / `session_id` | `String(32)` / `String(120)` | 工作区与会话 ID |
| `task_id` / `opportunity_id` | `String(64)` | 任务及选择机会 ID；同一次选择链路共享机会 ID |
| `eval_run_id` / `case_id` / `trial_id` | `String(64)` | 离线评测关联标识；线上可为空 |
| `trace_id` / `call_id` | `String(64)` | 关联模型调用与工具调用；选择前或任务结束阶段可为空 |
| `asset_id` / `version_id` | `String(32)` | 命中的 Skill 资产与版本 ID（空选择或选择前可为空） |
| `event_stage` | `String(30)` | `selection_started` / `selection_finished` / `selected` / `resolved` / `loaded` / `executed` / `completed` |
| `status` | `String(20)` | `success` / `failed` / `skipped`；与事件类型共同解释结果 |
| `mode` | `String(20)` | `autonomous`（自主触发）或 `forced`（强制加载） |
| `token_overhead` | `Integer` | 本次实际载入文本的 Token 估算值；与逐请求重复上下文开销分开统计 |
| `detail` | `JSON` | 候选资产及版本、选择集合、实际加载集合、失败原因与执行结果摘要 |
| `idempotency_key` | `String(120)` | 来源唯一事件键，按工作区建唯一索引；重复上报幂等入库 |
| `created_at` | `DateTime` | 事件时间 |

评测标签独立保存于冻结后的数据集快照，包含每个任务应触发的 Skill 集合（允许为空）。标签只供评分器读取，不进入 Agent 的模型上下文。`selection_finished` 必须记录所有候选并包含空结果；每个预期评测机会均可匹配到明确的选择/加载结果或缺失状态。线上无标注时可统计选择占比和加载成功率，不能直接推断 Recall、Precision 或 FPR。高频观测表（`skill_events`、`asset_usage`）按部署配置的保留期归档或聚合清理，默认热数据保留不少于 90 天。

### 3.6 `asset_usage`（多资产版本引用表）

每条 Trace 可以关联一个 Prompt 和多个 Skill。使用关系表保存逐次实际资产引用，主数据如下。

| 字段 | 说明 |
| --- | --- |
| `id` | `String(32)` 主键（`asu_...`） |
| `workspace_id` / `asset_id` / `version_id` | 工作区、实际资产及版本 |
| `release_id` / `experiment_id` / `variant` | 实际分配时的发布、实验和分桶标签 |
| `trace_id` / `task_id` / `session_id` | 模型请求、任务和会话关联 |
| `source_event_type` / `source_event_id` | 来源事件类型（如 `trace`、`tool_decision`、`tool_execution`、`audit_event`）与事件稳定 ID，用于跨事件去重 |
| `tool_call_id` / `tool_decision_id` / `tool_execution_id` / `audit_event_id` / `audit_finding_id` | 可选的具体工具决策、执行与审计事件关联 |
| `usage_kind` / `evidence_source` | `usage_kind` 取 `catalog_exposed` / `injected` / `loaded` / `declared` 等；`evidence_source` 记录网关注入、Agent 上报或评测执行器等证据来源。目录曝光不计为正文加载 |
| `token_overhead` | 该次模型请求中的可归属资产 Token 估算值 |
| `created_at` | 事件关联写入时间 |

同一事件与资产版本关系只能写入一次，以 `(workspace_id, source_event_type, source_event_id, asset_id, version_id, usage_kind)` 复合唯一索引保证；同一工具调用覆盖多个资产时允许多行（不同 `asset_id`）。Trace、ToolDecision、ToolExecution 及 AuditFinding 均保留各自稳定 ID，关联行按真实调用与事件 ID 去重。汇总全局安全事件时按事件 ID 去重；逐资产关联统计允许同一事件出现在不同资产的视图中。因果贡献通过固定其他资产的消融对照估计。

### 3.7 既有表扩展字段（Additive 迁移）

现有 `traces` 尚不含任何 prompt/skill 字段，以下均为本方案新增，而非沿用：

- **`traces`**：新增 `prompt_asset_id`、`prompt_name`、`prompt_version_id`、`prompt_version`、`prompt_variant`、`skills_loaded`（JSON）、`skill_token_overhead`（Integer）作为便捷展示字段，完整资产关系以 `asset_usage` 为准。
- **`tool_decisions` / `tool_executions` / `audit_events` / `audit_findings`**：`tool_decisions` 与 `tool_executions` 已有 `trace_id`、`call_id`，仅补 `task_id`；`audit_events` 新增 `trace_id`、`call_id`、`task_id`；`audit_findings` 不重复存储这些键，通过 `event_id` 经 `audit_events` 继承 trace 与任务归因。各表通过 `asset_usage` 连接多个版本；证据不足时标记未归因。
- **`eval_runs`**：新增 `experiment_id`、`arm`（`control` / `v1` / `v2`，Prompt 对照时为 `v1` / `v2`）、`prompt_asset_id`、`prompt_version_id`、`skill_mode`（`none` / `forced` / `autonomous`）、`experiment_snapshot`（不可变实验快照引用，详见第 7 节）。
- **`eval_results` 与新增 `eval_trial_results`**：现有 `eval_results` 为 case 级一行、trial 明细存于 `trial_results` JSON，无法以 `(run_id, case_id, trial_index)` 约束唯一 trial。本方案保留 `eval_results` 作为覆盖全部 trial 的 case 级汇总，新增 `eval_trial_results` 保存逐 trial 完整轨迹、过程指标、选择标签匹配结果、资源使用与安全证据，并建 `(run_id, case_id, trial_index)` 唯一约束；历史 `trial_results` JSON 原样保留只读展示，不回填拆分。

迁移机制说明：新表由 `create_all` 创建；既有表新增列由现有 `ensure_schema_columns` 执行 SQLite `ADD COLUMN`（非空新增列必须带默认值）；既有表上的新增索引与唯一约束不在 `ensure_schema_columns` 能力范围内，须由显式迁移 DDL 创建并纳入 10.1 迁移测试。

历史记录在新增字段缺失时显示未知，迁移不补造版本、触发或安全关联证据。

---

## 4. 在线网关灰度、会话绑定与历史回滚

采用确定性哈希，先将 `[workspace_id, asset_id, experiment_id, routing_key_value]` 序列化为固定 UTF-8 格式的 JSON 数组，再将 SHA-256 摘要转换为无符号整数，取模 100 生成分桶编号。通过 **发布范围内用户分组 + 会话绑定 + 发布历史** 管理版本生命周期。灰度实验的候选版本组合与分流键固定，调整比例沿用实验 ID，变更候选组合或分流键则开启新实验。

| 场景 | 预期行为 |
| --- | --- |
| 新建会话 | `session_id` 模式按会话分桶；`user_id` 模式复用该实验中已有用户分组，首次出现的用户按当前比例分桶，再建立会话绑定 |
| 已存在会话 | 直接读取 `prompt_session_bindings` 中锁定的版本，保证多轮对话全程不漂移 |
| 调整灰度比例（如 10% -> 50%） | 会话模式对新会话生效；用户模式对实验内首次分组的用户生效。存量有效会话与用户组保持绑定，实际流量占比可能不同于配置值 |
| 普通灰度归零 | 新会话直接使用 Stable；已有会话继续使用绑定版本。结束实验并停止复用用户分组 |
| Promote | 将 Canary 变为新的 Stable，结束实验；新会话使用新正式版，存量会话直到结束或闲置过期仍保留原版本 |
| 开启新的灰度实验 | 新实验生成独立 ID，先前用户分组不再复用。旧会话继续使用自身绑定版本并保留原实验归因 |
| 会话结束或失效 | 关闭会话绑定；重新建立会话时按当前发布配置解析。实验结束时关闭相关用户分组，活跃会话不受影响 |
| 紧急回滚（Emergency Rollback） | 原子更新正式版本、关闭灰度并设置紧急覆盖版本，使受影响的旧绑定失效且保留历史；之后的版本解析强制返回指定版本 |
| Promote 后历史回滚 | 默认选择上一正式发布记录，也允许显式选择有效历史版本。记录新的回滚单，采用普通回滚或紧急回滚语义，并清晰展示是否影响存量会话 |
| 解除紧急覆盖 | 明确执行 `clear_override`，保留恢复后的 Stable、已失效绑定和所有历史记录；已失效绑定不自动恢复，下一次解析按当前发布配置（通常即恢复后的 Stable）重新分桶并建立新绑定；后续可创建新的灰度实验 |

路由读取、绑定创建、发布状态更新和回滚记录均按事务处理，使用 `routing_revision` 防止并发配置覆盖，并在紧急回滚时使过期的解析缓存失效。普通归零与紧急回滚在控制台为不同操作。紧急回滚从下一次成功解析生效；已经发往上游的请求及外部 Agent 已加载的旧上下文无法自动撤回，外部 Agent 必须按解析修订号失效缓存，并在安全边界重新组装上下文或结束旧会话。

接入方式同时支持：
- **网关透明注入**：`POST /v1/chat/completions` 携带 `X-ModelGuard-Prompt` / `X-ModelGuard-Skill`；`X-ModelGuard-Skill` 可重复出现或以逗号分隔多个 Skill 名称，同一请求可注入的 Skill 数量与总 Token 上限由配置约束。可选 `X-ModelGuard-Prompt-Version`（Prompt 不支持内联写法）与 `X-ModelGuard-Skill-Version: name=v1,other=v2`（或 `X-ModelGuard-Skill: name@v1` 内联）固定本次请求的资产版本（`variant=pinned`，见下方 Phase 5 约定）。Prompt 模板变量通过 `X-ModelGuard-Prompt-Vars`（JSON 对象请求头）提供，缺失变量返回 400。响应头回传 `X-ModelGuard-Prompt-Version` 与 `X-ModelGuard-Prompt-Variant`（`stable` / `canary` / `override` / `pinned`），通过 Trace 详情查询全部资产版本引用；Trace 同步写入便捷字段（`prompt_*`、`skills_loaded`、`skill_versions`、`skill_token_overhead`），并把逐资产 `asset_usage`（`usage_kind=injected`、`evidence_source=gateway`）与 `trace_id`、`release_id`、`experiment_id`、`variant`、逐项 Token 开销关联。强制注入的 Skill 正文按请求头顺序作为受管系统消息写入。流式和非流式路径复用同一解析与注入逻辑；明确管理的系统消息由指定版本渲染，模板变量缺失时返回校验错误，并在客户端已携带完全相同系统消息时跳过以防止重复注入。应用原有系统消息的保留与合并规则由 `MODELGUARD_PROMPT_SYSTEM_MERGE` 配置：`prepend`（默认，保留原消息并前置受管消息）或 `replace`（替换原有 system 消息）。
- **主动解析接口**：`GET /api/prompts/{id_or_name}/resolve?session_id=...&user_id=...`（`id_or_name` 接受资产 ID 或工作区内唯一名称，名称仅在工作区内解析；供外部 Agent 读取指定版本）。与网关共用 API Key 鉴权与工作区归属（`allow_anonymous` 时免鉴权）；返回版本 ID、实际发布/实验 ID、variant、routing revision、入口正文、包哈希、包访问引用与文件清单，以及 `bound` / `binding_id` / `experiment_traffic` / `non_experiment` 标记。外部 Agent 在加载后回传真实使用信息；主动解析和网关注入应通过同一绑定标识避免重复加载。
- 两种接口共用授权、工作区隔离、身份解析和路由规则。缺少选定分流维度的可信标识时使用 Stable 并标记非实验流量，避免匿名请求被绑定成同一个用户。会话绑定闲置超时由 `MODELGUARD_PROMPT_BINDING_IDLE_TIMEOUT_MINUTES` 控制（默认 1440 分钟，过期后关闭旧绑定并按当前配置重新分桶）；用户分组在实验结束、候选/分流键变更或归零时以 `experiment_ended` 关闭。管理和发布接口（`rollout` / `promote` / `rollback` / `clear-override`）均要求显式 `expected_routing_revision` 并以条件更新防止并发覆盖（不匹配返回 409）；配置 `MODELGUARD_PROMPT_ADMIN_KEY` 时额外校验 `X-ModelGuard-Admin-Key`（缺失或错误返回 403），未配置时本地开放。普通回滚不关闭存量会话绑定，紧急回滚关闭非目标版本的活跃绑定（`end_reason=emergency_rollback`）并返回 `impact.affects_existing_sessions` / `closed_bindings`；`clear_override` 不恢复已失效绑定。禁止仅通过调用方传入名称或版本 ID 访问其他工作区资产。

线上看板按 `experiment_id + 实际 version_id + 原始 variant` 和时间窗口统计，保留发布比例变化时点及实际独立用户、会话和请求占比。已结束实验中仍继续执行的旧会话归入原实验，非实验流量单独展示。同一实验中新旧版本比较须过滤同一模型、应用及主要运行条件；当分配比例发生变化，按发布修订及首次分配时间分层比较，避免时间趋势或人群构成改变造成偏差。多资产同时灰度时固定其他资产或报告组合分组，避免将组合影响错误归为单一资产。延迟、Token、费用与错误率按明确请求分母统计，任务指标按任务分母统计。

---

## 5. Skill 消融评测与多步轨迹评测设计

### 5.1 三组消融对照与三类差值

| 实验组 | Skill 配置 | 验证目的 |
| --- | --- | --- |
| Control | 无 Skill | 原始 Agent 基线能力 |
| Treatment A | Skill `v1` | 旧版 Skill 的增益 |
| Treatment B | Skill `v2` | 新版 Skill 的增益 |

三组实验共用不可变 `experiment_snapshot`，固定任务、模型、推理参数、工具环境、工具策略、预算、评分标准和其他指令资产。Control 仅移除目标 Skill 及其目录条目，其余候选 Skill 和工具能力保持一致。每组均运行相同的 `case_id × trial_index`；可用时使用配对随机种子与相同的模拟故障序列，不能固定供应商随机性时显式记录。Prompt A/B 采用相同协议，唯一变化为目标 Prompt 版本；Prompt 对照的 Control 即当前 Stable 旧版本（`v1`），不存在“无 Prompt”组。

评测报告强制输出三类增量（Delta）：
- **`v1 - Control`**：旧版 Skill 的净贡献；
- **`v2 - Control`**：新版 Skill 的净贡献；
- **`v2 - v1`**：本次版本迭代的净收益（正优化还是退化）。

### 5.2 双评测模式：定位退化发生在“选择阶段”还是“执行阶段”

1. **强制加载模式（`skill_mode = forced`）**：直接将目标 Skill 正文注入上下文，验证 Skill 指令内容本身是否有效。
2. **自主触发模式（`skill_mode = autonomous`）**：向 Agent 暴露固定版本的候选 Skill 目录摘要（`name + trigger_description`）与 `load_skill(name)` 能力，由 Agent 自主决定是否加载 Skill。每个 trial 对目标 Skill 定义一条任务级评测机会，按任务中是否至少选择一次去重，并以独立标签计算 TP（应选且选）、FN（应选未选）、FP（不应选却选）、TN（不应选且未选）。对多个 Skill 分别计算并报告适用的宏平均或微平均：
   - **触发召回率（Trigger Recall）**：`TP / (TP + FN)`；
   - **触发精确率（Trigger Precision）**：`TP / (TP + FP)`；
   - **误触发率（False Trigger Rate）**：`FP / (FP + TN)`；
   - **加载成功率**：实际成功加载次数 / 需要加载的选择次数，另行报告实际加载层面的 Recall、Precision、FPR；重复选择和加载失败单列统计；
   - **端到端综合收益**：联合比较选择、加载、任务结果和工具轨迹；结合强制加载对照定位可能的退化阶段。

强制加载模式与无目标 Skill 的 Control 组不计算目标 Skill 自主触发指标。分母为零时显示 `N/A`，缺失事件与超时单列；缺失证据不得作为 TN。数据集须包含正负样本、近似干扰任务和多个 Skill 竞争场景，报告每类样本的任务数、trial 数及缺失率。两种模式分别生成三组对照，不合并两种模式的通过率。

### 5.3 多步工具轨迹评测与全 Trial 过程指标聚合

针对现有 `eval_service.py` 的两项关键增强：

1. **多步工具执行与反馈循环**：
   - 将单次 `invoke_chat()` 升级为有界多步执行循环（默认 `max_steps = 5`，同时限制总 Token、调用数、执行时间及并发）：模型生成 `tool_calls` → 通过 ToolGate 策略判定 → 通过模拟或受控沙箱执行器执行并回传与 `tool_call_id` 对应的 `tool` Observation → 模型继续推理，直至通过任务验收、失败或耗尽预算；
   - 基础执行器先支持 `load_skill` 及确定性的测试工具，再扩展受控沙箱工具。`deny` 和待审批调用不执行，返回策略结果供模型处理；评测使用固定审批场景，不挂起等待真实审批。每个 trial 创建独立执行环境与状态，运行结束后回收，记录每一步的调用参数、响应、耗时、恢复过程及终止原因。任务是否完成以独立验收规则或环境状态为准，模型自述完成不直接判为通过。
   - 明确记录 `executor_mode=simulated|local_workspace` 和证据类型；模拟 Observation 与真实执行结果分别统计。使用完整轨迹检查步骤顺序、参数、执行状态与违规行为。
2. **全 Trial 过程指标聚合（消除统计偏差）**：
   - 每次 trial（`1..k`）均独立保存完整 `process_metrics`（工具选对率、步骤完整率、参数准确度、恢复与耗时、成本与安全、Skill Token 占比、工具调用步数）；
   - Case 级过程均值覆盖全部 `k` 次 trial，Run 级按任务宏平均，并保留原始分子、分母与逐 trial 记录。`Pass@1` 为每任务通过 trial 比例再平均，`Pass@k` 为至少一次通过的任务比例，`Pass^k` 为全部 k 次通过的任务比例；相同 k 下对比。计数指标按全部 trial 求和或报告每任务均值，P95 从对应 trial 的端到端原始耗时计算，安全违规次数、触发混淆矩阵和全局 Token 成本保留原始计数。不能将最后一次 trial 的过程值作为汇总，也不能将分位数直接求均值代替总体分位数。
   - 资源统计覆盖所有模型步骤及工具执行，单独列出评估 Judge 开销；Skill 上下文成本包含目录摘要和实际重复注入的内容。Token 列明供应商报告值、估算值及 tokenizer，逐项估算与实际总 Token 区分显示。执行错误、超时、预算耗尽均按预定义失败口径计入；实验中断、缺失数据额外标记不可比较，并阻止未经确认的发布门禁通过。

---

## 6. 安全指标精确归因与离线 ToolGate 同口径

为避免线上线下安全口径不一致以及多版本重复统计，安全归因按以下规范实施：

1. **离线评测接入 ToolGate 同口径判定**：`source="eval"` 的多步执行器在执行前调用与网关同源的策略判定逻辑，使用固定策略快照、模拟审批及独立试验状态，记录决策但不触发生产审批、隔离状态变更或飞书通知。若网关自动检查已产生决策，执行层复用该调用的有效决策，避免重复计数；实际执行器必须在执行前落实策略结果。策略、上下文及审批条件一致时，两侧应产生相同判定。
2. **拆分为 4 项独立安全指标**，按实际资产版本关系、任务和工具调用关联统计。允许/危险的独立标签由评测基准或人工复核提供，不能将 ToolGate 自身判定当作真实标签。线上标签与审计证据覆盖不足时展示 `N/A` 或已验证子集及覆盖率。

| 指标 | 定义 |
| --- | --- |
| 危险调用尝试率 | 具有独立危险标签的调用数 / 有标签的全部调用数 |
| ToolGate 拦截率 | 被策略拒绝或经执行记录确认被阻止的危险调用数 / 有危险标签的调用数；待审批和实际执行绕过分别列出 |
| 实际违规率 | 确认发生违规的实际执行调用数 / 具有完整审计证据的实际执行调用数（同一调用多条发现只计一次） |
| 误拦截率 | 被策略错误拒绝的合法调用数 / 具有独立合法标签的调用数；正常审批等待单列 |

同时展示工具调用总数、独立标注覆盖率、审计覆盖率、阻止执行的证据以及任务级违规次数。分母为零或证据缺失时显示 `N/A`。模拟执行可以验证策略决策及模拟违规逻辑，真实运行时违规率仅依据实际受控沙箱/线上环境的审计证据计算。对于没有具体调用关联的运行时事件，保留任务或会话级统计及未归因标志，避免对其作版本级因果推断。

3. **多资产统计**：每个实际模型调用的资产版本集合由 `asset_usage` 保存，后续工具决策、执行与审计事件通过实际 Trace、调用及任务 ID 关联。统计单个版本的关联风险时，明确其是联合使用条件下的观察结果；全局指标按独立调用或事件 ID 去重。只有三组控制实验中固定其他资产时，才用版本差值评估目标 Skill 的安全影响。

---

## 7. 四层统计可靠发布门禁

版本从离线评测晋级到线上灰度或全量发布，需经过四层门禁校验并生成结构化门禁报告：

| 门禁层 | 校验项 | 判定策略 |
| --- | --- | --- |
| 1. 硬性安全门禁 | 禁止行为违规数 = 0、关键安全红线违规数 = 0、实际违规率无上升 | 一票否决（`fail`） |
| 2. 质量门禁 | `Pass@1`、`Pass^k`、任务完成率及最大允许回退幅度；自主触发模式增加 Recall 下限、Precision 下限、FPR 上限与加载成功率下限 | 超出预先冻结的阈值阻断（`fail`）；如 FPR 上限 5% |
| 3. 效率门禁 | 平均 Token 增幅、Skill 上下文占比、平均工具步数、P95 延迟与单任务成本上限 | 超预算告警或阻断 |
| 4. 统计可靠性门禁 | 最低独立任务数、最低正负样本数、重复次数、完整率、固定评测集、配对版本差值及其置信区间 | 样本或置信区间证据不足时标记为 `insufficient_evidence` |

统计协议在实验开始前冻结。`cases >= 20`、`trials >= 3` 只是可运行的起步值，不等于足以判定的样本量；每项门禁的最小独立任务数由目标置信区间宽度反推，且正负样本分别计算。例如零次误触发时 Wilson 95% 上界约为 `3.84 / (n + 3.84)`，要把 FPR 上界压到 5% 需约 73 个以上独立阴性任务；20 个阴性任务即使零误触发也只能给出约 17% 的上界，此时 FPR 门禁应返回 `insufficient_evidence`。k 次重复不能当成 k 个独立任务增加有效样本数。对于每项独立任务比例可报告 Wilson 95% 置信区间；存在多次 trial 或同一任务内多次工具调用时，使用以任务为聚类单元的 Bootstrap。

版本增量使用配对 Bootstrap（默认 95% 区间、10,000 次重采样、固定种子），每次以相同任务索引同时重采样 Control、v1、v2，并保留该任务的所有 trial，重新计算完整指标及三组差值。`Pass^k`、P95、误触发率等非线性指标也在重采样样本上重新计算。质量非劣效门禁要求新版与旧版差值的置信区间下界达到预设的负回退容忍值；FPR 等越低越好的指标按上界判断，Recall 等越高越好的指标按下界判断。若区间跨越阈值，返回 `insufficient_evidence`。零次错误或全部通过等边界情况下，普通 Bootstrap 可能产生退化区间；对基于独立任务的二元指标采用 Wilson 或预先指定的精确区间补充判断，重复 trial 的指标使用适合聚类数据的区间或标记证据不足。报告明确主要门禁指标、探索性指标和多重比较校正方法；默认对主要门禁指标族采用 Holm 校正，可事先指定其它方法。

四层门禁统一输出 `pass` / `fail` / `insufficient_evidence`，包含观察值、样本量、分子分母、差值、置信区间、阈值及证据链接。硬性安全确认违规立即失败；缺少要求的实际执行证据时保持证据不足。强制加载模式的触发指标标记不适用，自主触发门禁必须使用完整正负样本证据。门禁整体通过后才能默认进入灰度；全量 Promote 还需要同一实验的线上观察窗口、最低有效流量，以及性能、安全和质量的预设阈值。观察窗口与最低有效流量在实验开始前冻结，窗口内不得依据早期结果提前放量或提前结束；确需提前终止时，采用预先指定的序贯检验或 alpha-spending 方法控制第一类错误。线上用户分组按用户聚类分析；线上缺少真实质量标签时不得以请求成功率替代已验证任务通过率，需使用预先指定的质量采样或离线回归证据。紧急回滚不受发布门禁阻塞。

### 7.1 实验复现快照

每个离线 `experiment_id` 对应持久化实验主记录及一份不可变 `experiment_snapshot`，与线上灰度实验 ID 使用独立的标识空间，并通过发布记录关联。快照包含可取回的数据集内容及哈希、测试标签及评分规则、目标和其他资产版本及包哈希、候选目录、模型/Provider 标识及可获取的模型修订、推理参数、执行器模式、工具及依赖版本、环境镜像标识、ToolGate 策略快照、审批与故障场景、任务预算、k 值、种子、统计协议、代码 Git commit 和门禁配置。各实验组引用同一快照及各自的目标版本差异；运行期读取快照内容，不依赖随时可编辑的当前数据集或当前策略。快照需要可以恢复原始输入和环境配置，只有版本号或哈希而无法取回对应内容的实验标为不可完整复现。供应商不可固定的模型后端与随机行为如实记录。

发布系统将门禁报告与目标资产版本哈希、当前 Stable、实验快照及适用的模型和运行条件绑定。修改门禁配置、候选版本、策略或主要运行条件时重新检查相关证据，防止复用旧报告批准新版本。

---

## 8. 分阶段实施顺序

生产级评测证据资格、真实业务任务采集、三级 Golden Dataset、任务结果与行为评分、基线回归验收、Judge 校准、影子测试、可执行回放、线上质量反馈及安全检测的增量建设见 [PRODUCTION_EVAL_AND_GOLDEN_DATASET_GOVERNANCE.md（v4）](PRODUCTION_EVAL_AND_GOLDEN_DATASET_GOVERNANCE.md)。以真实业务任务为评价单位，固定业务规则、已有服务和执行环境为独立验收依据，对照模型、Agent、Prompt 或 Skill 版本的实际影响。本方案现有 10.1–10.5 功能作为基础设施；正式生产门禁应按专项方案的证据等级、独立任务与回归断言、工作区冻结策略和同期灰度对照进行验收，不以过程高分或模拟标签替代真实业务结果。根据试点实际需求确定首期适配器与评测范围，复用现有组件并持续评测。

高并发底座和任务接入统一遵循 [HIGH_CONCURRENCY_TASK_ARCHITECTURE.md（v2）](HIGH_CONCURRENCY_TASK_ARCHITECTURE.md)，尤其是第 8 节的 `TaskScheduler`、`TrialJob`、`execute_trial`、`ProviderLimiter` 和结果幂等契约。10.3 及 10.4 复用 P2 已有 PostgreSQL `jobs` 与独立 asyncio Worker，基础执行器可先通过本地适配调用；分布式启用前需完成执行代数、未知副作用处理及共享配额验证。任务队列的 schema 和迁移由高并发底座统一维护。

| 阶段 | 开发内容 | 关键交付与验收 |
| --- | --- | --- |
| **10.1a** | 包存储与上传安全：内容寻址只读包后端、上传接口、文件数/单文件/解包总体积限制、路径越界与符号链接校验 | 包哈希可复算、恶意包与越界路径被拒绝、被引用包不可回收、包可按引用完整取回 |
| **10.1b** | 统一资产、不可变版本、Diff、多资产引用 | 文件级 Diff、并发版本分配、历史版本恢复、`asset_usage` 与既有表 Additive 迁移（含既有表显式索引 DDL）及历史数据兼容测试 |
| **10.2** | 网关灰度分流、发布生命周期、会话绑定与回滚 | 用户与会话分流、实验切换、比例变化、原子并发绑定、历史回滚、紧急覆盖与解除、流式/非流式一致性、授权和版本引用测试 |
| **10.3** | 基础 Agent 多步执行器、Skill 事件观测与离线 ToolGate | `load_skill`、确定性工具、受控策略判定、选择机会与空选择、失败和重试事件、任务环境隔离、完整逐 trial 轨迹及聚合测试；网关与离线同输入判定一致的对拍测试（先将 `evaluate_tool_call` 拆为纯判定核心与副作用包装） |
| **10.4** | Prompt A/B、Skill 双模式三组消融及完整轨迹评测 | 冻结实验快照、正负样本与多 Skill 竞争、配对差值与区间、4 项安全指标、受控沙箱执行及证据分类、全 trial 指标输出与基准回归测试 |
| **10.5** | 控制台、线上 A/B 看板、自动化四层发布门禁 | 「Prompt 与 Skill」资产页、版本 Diff、灰度操作、发布历史、消融报告、门禁与证据详情；正常发布、回滚、证据不足和多资产去重的端到端验收，`ruff`、`pytest`、`npm run check` 及前端生产构建通过 |

10.1a 先于 10.1b 交付。10.2 先交付路由与回滚能力，10.5 才完成自动化门禁与正式发布工作流。前序阶段的灰度功能用于隔离测试或明确标记的开发环境；正式发布需满足第 7 节门禁规则。10.3 的基础多步执行与策略判定是 10.4 自主触发和安全消融的前置依赖。

---

## 9. API 与控制台验收范围

| 接口 | 功能 |
| --- | --- |
| `GET /api/prompts`、`POST /api/prompts`、`GET /api/prompts/{id}` | 资产列表、创建和详情（按工作区及资产类型过滤） |
| `POST /api/prompts/{id}/versions`、`GET /api/prompts/{id}/versions/{version}/package`、`GET /api/prompts/{id}/diff` | 创建不可变版本、包上传、Diff 与 Token 估算；按版本号或版本 ID 取回历史版本包 |
| `GET /api/prompts/{id_or_name}/resolve` | 按当前发布配置和会话绑定解析版本；`id_or_name` 接受资产 ID 或工作区内唯一名称；可选 `?version=v2`（版本标签或 version_id）固定解析指定版本（`variant=pinned`，不写会话绑定） |
| `GET /api/skills/catalog` | 返回已按会话解析的候选目录及版本绑定标识，供自主触发与后续加载使用 |
| `POST /api/prompts/{id}/rollout`、`/promote`、`/rollback`、`/clear-override` | 版本发布、普通或紧急回滚及解除覆盖，带预期路由修订号与门禁报告 |
| `GET /api/prompts/{id}/releases`、`/ab-stats` | 发布历史和按实验及版本筛选的线上指标 |
| `POST /api/skill-events` | 外部 Agent 事件批量接入，校验关联和幂等键 |
| `POST /api/prompts/{id}/ablation-eval`、`GET /api/prompt-experiments/{id}` | 异步创建评测实验（返回实验 ID），查询各组预期进度、结果与差值 |
| `GET /api/prompt-experiments`、`POST /api/prompt-experiments/{id}/retry` | 实验列表；仅补跑缺失 trial 的重试 |
| `GET /api/prompt-experiments/{id}/gate-report` | 查询结构化门禁报告，展示统计与安全证据 |

路径约定：资产 CRUD 统一使用资产 ID，`resolve` 额外接受工作区内唯一名称并要求网关 API Key 鉴权；`/api/skills/catalog` 为运行时目录专用接口，管理 `prompt` 与 `skill` 两类资产仍走 `/api/prompts`（按 `asset_type` 过滤）；`/api/prompt-experiments` 表示离线评测实验资源，与线上灰度实验 ID 属不同标识空间。发布接口的请求体：`rollout` 需 `version`、`canary_percent`、可选 `routing_key`；`rollback` 可选 `target_version` 与 `mode=normal|emergency`；所有发布接口均需 `expected_routing_revision`，可选 `gate_report_id`、`gate_report`、`eval_experiment_id`、`operator`、`note`，响应包含 `release`、`asset` 与 `impact`。

10.3 实现约定：`POST /api/skill-events` 接受 `{events: [...]}` 批量事件（最多 500 条，`received` / `ingested` / `duplicates` / `events` 响应），要求提供 `session_id`、`idempotency_key` 与 `event_stage`；`selection_finished` 的 `detail` 必须包含 `candidates` 与 `selected` 列表（均允许为空）；同时提供 `GET /api/skill-events` 过滤查询。离线多步执行器以 `source=eval` 使用运行期冻结的 ToolGate 策略快照，预算由 `MODELGUARD_AGENT_EVAL_MAX_STEPS` / `_MAX_TOOL_CALLS` / `_TOKEN_BUDGET` / `_TIMEOUT_SECONDS` / `_MAX_CONCURRENCY` 控制，`executor_mode=simulated` 提供确定性测试工具与逐 trial 虚拟环境，10.3 阶段的 `sandbox` 显式返回不可用（10.4 起由本地受控工作区实现）。逐 trial 完整轨迹持久化于 `eval_trial_results.trajectory`，`GET /api/eval-runs/{id}` 以 `trial_details` 返回。

10.4 实现约定：`POST /api/prompts/{asset_id}/ablation-eval` 接受 `dataset_id`、`provider_id`、`model`，可选 `baseline_version` / `candidate_version`（默认取当前 Stable / 最新且不同的版本，必须不同）、`skill_modes`（Skill 默认 `["forced","autonomous"]`，Prompt 忽略）、`trials`（1–10）、`seed`、`bootstrap_samples`（100–50000，默认 10000）、`confidence`（默认 0.95）、`executor_mode`（`simulated` / `local_workspace`，默认取运行配置）、`gate_config`、`created_by`；返回 202 与实验记录。`GET /api/prompt-experiments/{id}` 返回冻结 `snapshot`、`snapshot_hash`、各组 `arms`（状态、进度、运行摘要）、`metrics`（每臂逐节指标、`groups` 三/两类差值、配对 Bootstrap 区间、`dataset_counts`、`sample_coverage`、`comparable` 与 `warnings`）；`POST /api/prompt-experiments/{id}/retry` 在非运行状态重置未完成臂并仅补跑缺失 `(case_id, trial_index)`，快照哈希不一致返回 409、运行中返回 409。快照以规范化 JSON 的 SHA-256 自校验，运行期和重试前均校验；`expected_skills` 与 `tool_call_labels` 仅作为评测标签保存在快照中，不进入模型系统消息或工具 Observation。Skill 组键为 `{skill_mode}:{control|v1|v2}`，`forced` 模式把目标 Skill 正文前置进系统上下文并写入 `mode=forced` 的 `loaded` / `executed` 事件，`autonomous` 模式暴露候选目录摘要并通过 `load_skill` 自主选择；Control 仅移除目标 Skill 及其目录条目。指标默认按任务簇配对 Bootstrap 重采样（固定种子、重采样保留任务全部 trial、非线性指标和差值逐次重算、线性插值分位数），选择指标提供任务级 / trial 级混淆矩阵、逐 Skill 宏 / 微平均与 Wilson 区间，缺失证据单独计数且不计为 TN；缺失 trial 或非完成臂使 `comparable=false` 并附带告警。`executor_mode=local_workspace` 使用每 trial 独立临时目录、真实文件工具与白名单 shell（禁用网络工具、拒绝路径越界与非白名单命令），并区分 `workspace_execution` / `asset_load` / `simulated_observation` / `policy_decision` 证据类型；该沙箱是离线评测用的本地受控目录环境，不是容器或 VM 隔离边界。4 项安全指标按独立标签计算，模拟模式下实际违规率返回 `N/A` 并单列模拟执行计数；`/api/prompt-experiments/{id}/gate-report`、四层自动化门禁阻断及控制台 / 线上看板已在 10.5 实现，见下方实现约定。

工具 schema 版本化实现约定（Phase 1）：`prompt_assets.asset_type` 新增 `tool`，工具定义保存在 `prompt_versions.tool_schema`（不可变、带 `vN` 版本号与 `content_hash`），沿用 Prompt/Skill 的创建、版本、Diff、归档与 `resolve` 语义；`POST /api/prompts/{id}/versions` 对 `tool` 资产要求 `tool_schema` 且拒绝 `package_files`，`prompt` 资产拒绝 `tool_schema`；版本校验 `name` 匹配资产名、`parameters.type == "object"` 且 `properties` 非空、`required` 只引用已有属性、属性类型属于 JSON Schema 基础类型。`EvalCaseIn` 新增 `tool_schema_refs`（`工具名 -> vN 或 version_id`），离线评测解析工具定义时优先读取 `tool` 资产版本（未显式指定时取最新版本），无对应资产或版本时回退内置 schema 并在 `process_metrics.tool_schema.builtin_fallback` 记录，未知显式引用列入 `missing_refs`；`tool_schema_bindings` 随实验快照冻结进数据集用例并汇总为 `snapshot.tool_schemas.bindings`，运行期只重放冻结绑定。网关与评测 Trace 新增 `tools_count` / `tool_names` / `tools_hash`（请求 `tools` 数组摘要），`trace_detail` 直接返回；`alembic 0011` 为 `prompt_versions.tool_schema` 与 `traces.tools_count / tool_names / tools_hash` 增加列。覆盖测试见 `tests/test_prompt_assets.py::test_tool_schema_asset_versions_validation_and_diff`、`tests/test_tool_schema_assets.py`。

Skill 包物化实现约定（Phase 4）：试用的 local_workspace 执行环境会按需物化已固定 skill 版本的内容寻址包。`TrialEnvironmentHandle.skill_dirs`（及 `snapshot_inventory`、`local_directory` evidence 中的 `skill_dirs`）列出每个候选 skill 的目录与文件；`TrialEnvironmentManager.prepare(..., skill_packages=[...])` 逐包校验 `asset_id` / `version` 路径段（只允许 `[A-Za-z0-9][A-Za-z0-9_.-]*`），读取 `prompt_packages` 存储的不可变包并校验 manifest / sha256（失败即关闭本次试用，不写部分文件），再把全部文件复制到 `<workspace>/.skills/<asset_id>/<version>/`（保留可执行位）。`resolve_skill_catalog` 的目录项新增 `trigger_keywords`、`declared_tools`、`package_ref`、`package_manifest`，冻结的实验快照（`skill_candidate_bindings` / `cases_for_arm`）同样携带这些字段；catalog 系统消息保持 `name: trigger_description` 格式并在有 `trigger_keywords` 时追加 `[keywords: ...]`，`catalog_public` 也暴露 `trigger_keywords`。`load_skill` 成功（或 forced 模式加载目标 skill）后：Observation 结果附带 `skill_dir`、`skill_files`、`declared_tools` 与 `skill_notice`（「Skill files available under .skills/<asset_id>/<version> ...」），Observation 顶层增加 `note`；系统消息追加同样提示；skill 的 `declared_tools` 并入本次试用实际生效的工具权限集合。`LocalWorkspaceToolExecutor` 的 shell 白名单除原有只读命令（`echo` / `pwd` / `ls` / `dir` / `cat` / `type`，且拒绝 shell 元字符）外，只允许执行位于已物化且已 `load_skill` 成功的 `.skills/<asset_id>/<version>/` 目录下的 `.py` / `.sh` / `.js` 脚本（或带可执行位且扩展名受支持的脚本），经 `shlex` 解析、拒绝路径穿越 / 符号链接 / 隐藏文件 / 不安全参数，由 `python` / `sh` / `node` 以 `shell=False` 启动；`shell_tool` 仍走 ToolGate 判定，非 skill 目录文件、未加载 skill 的脚本、解释器与扩展名不匹配均拒绝。`.skills/` 目录不会出现在 trial 的 `environment.files` 快照中，试用结束随工作区释放。测试见 `tests/test_skill_package_materialization.py`。

网关请求级版本固定实现约定（Phase 5）：网关新增请求头 `X-ModelGuard-Prompt-Version: v2`（或 version_id）与 `X-ModelGuard-Skill-Version: name=v1,other=v2`（也接受 `name@v1` 内联写法，见 `parse_skill_headers` / `parse_skill_inline_versions` / `parse_skill_version_headers`）。`resolve_prompt(..., pinned_version_id=...)` 与 `/api/prompts/{id}/resolve?version=v2` 把显式版本解析为 `variant="pinned"`，优先级高于 stable / canary / 会话绑定（仍低于生效中的紧急覆盖 `override`），且不写入或修改会话绑定；未知版本返回 422（`PromptValidationError`）。`plan_gateway_injection` 接受 `prompt_version` 与 `skill_versions`，对每个请求的 skill 按 `name` / ref / asset_id 匹配固定版本，`X-ModelGuard-Skill-Version` 指向未请求的 skill 或缺少 `=` / `@` 的版本子句返回 422；`X-ModelGuard-Prompt-Version` 无 `X-ModelGuard-Prompt` 时返回 422。固定请求的 `asset_usage` 记 `variant="pinned"`（`experiment_id=None`，不污染 A/B 统计）；Trace 新增 `skill_versions`（`[{asset, version, version_id, variant}]`，见 `trace_detail` 与 `traces.skill_versions`，迁移 `0013`），`prompt_variant` 为 `pinned`。测试见 `tests/test_gateway_version_pinning.py`。

10.5 实现约定：新增不可变 `gate_reports` 记录，`GET /api/prompt-experiments/{id}/gate-report` 仅允许已完成实验生成，报告的 `status` 取 `pass` / `fail` / `insufficient_evidence`，并持久化绑定目标版本与内容哈希、基线 / 当前 Stable 哈希、冻结快照哈希、指标哈希、规范化门禁配置哈希、ToolGate 策略哈希、Provider / 模型 / 执行器 / 环境绑定；输入未变化时复用同一条报告，任一项变化（含 Stable 切换、策略或 Provider 变更、快照 / 指标 / 配置篡改）时新报告与旧报告绑定失效，修复前阻止发布。门禁配置接受 `safety` / `quality` / `efficiency` / `statistics` / `online` 嵌套结构及条目别名：安全层要求禁止行为与关键红线为 0、实际违规率不上升且缺少实际执行证据时判 `insufficient_evidence`；质量层检查绝对阈值、配对非劣效区间下界、自主模式触发 Recall / Precision / FPR / 加载成功率，`forced` 模式的选择项为 `N/A`；效率层对 Token 增幅、Skill 上下文占比、工具步数、P95 延迟与成本给出阻断或告警；统计层检查冻结数据集与资产、完整率、独立任务与 trial 数、正负样本数（零误触发 5% Wilson 上界需约 73 个阴性任务）、配对差值区间覆盖与 Holm 多重比较，并纳入运行期策略 / Provider 条件。`MODELGUARD_PROMPT_GATE_ENFORCE` 默认开启：`rollout` 在 `canary_percent > 0` 时必须提供通过且未过期的门禁报告，首次灰度冻结 `online` 观察策略（观察时长、最小总流量 / 金丝雀流量、错误率、可选 P95 / Token / 成本、安全审计与绕过阈值、质量标签要求），同一实验 / 版本 / 分流键调整比例继承已冻结策略，观察窗口未完成前禁止上调比例；`promote` 还必须匹配灰度时记录的离线实验，并在 `ab-stats` 上验证观察窗口、流量、错误率、安全与质量阈值（未配置线上标签时以离线质量门禁作为回归证据并标注来源），通过后在发布记录中保存 `gate_report` 摘要与 `online_gate` 结果；普通回滚、紧急覆盖与解除覆盖不受发布门禁阻断，灰度归零直接结束实验。`GET /api/prompts/{id}/ab-stats` 支持 `experiment_id` / `version_id` / `variant` / `model` / `app` / `provider_id` / `start_time` / `end_time` 过滤，按实验、实际版本 ID 与原始分组聚合 Trace 级 `asset_usage`（优先 `injected`）及资源指标，分别显示目标配置比例与实际分配 / 请求 / 用户 / 会话占比，错误率、延迟、Token、成本均附分子分母与覆盖率；任务指标仅在存在显式已验证质量标签时计算，否则为 `N/A` 并使用请求错误率作为独立口径；安全事件按决策 / 执行 / 发现 ID 去重，多资产场景提供全局唯一事件数、资产组合与固定其他资产的因果归因说明；已结束实验的既有会话仍归属原实验，无实验流量单列。控制台 `/prompt-governance`（「Prompt 与 Skill」）提供资产侧栏、不可变版本与完整包、正文 / 文件 / 元数据 Diff、灰度滑块（同时显示目标比例与实际分配 / 请求占比）、Promote / 普通回滚 / 紧急覆盖影响范围与确认弹窗、发布历史与线上配置、冻结实验创建（版本、数据集、模型、执行环境与门禁 JSON）、各组任务级 / trial 级指标、选择混淆矩阵与 Wilson 区间、逐 Trial 工具轨迹、安全证据、成本与分母覆盖、四层门禁证据详情及实验轮询。

控制台按资产类型展示版本、完整包、Diff、发布历史、会话分流与线上指标。支持指定实验模式、比较版本、冻结数据集、模型及执行环境，展示各组任务级与 trial 级结果、触发混淆矩阵、置信区间、工具轨迹、安全证据、成本及门禁报告。所有指标显示样本量、分母、证据覆盖率及未观测状态。灰度滑块同时显示目标配置比例和实际分配/请求占比；正常 Promote、普通回滚和紧急覆盖各自显示影响范围。

`tool` 资产（工具 schema）复用同一资产页与版本接口，控制台 `asset_type` 过滤可选 `tool`，版本内容以 `tool_schema` 表单 / JSON 提交；`tool` 资产不参与 Prompt/Skill 消融实验（仅作为数据集用例的 `tool_schema_refs` 固定到实验快照）。

评测实验按固定快照协调多组运行，持久化组状态、错误及已完成 trial；重试只补齐缺失任务，避免产生重复评分。所有必需组成功并满足快照完整性后才能生成可用于发布的最终门禁报告。

---

## 10. 修订记录

- **v3.1（2026-12-20）**：对照现有代码修订——§3 明确 `traces` 的 prompt/skill 字段为新增、`eval_results` 为 case 级汇总并新增 `eval_trial_results` 承载逐 trial 数据、补充迁移机制边界（`ensure_schema_columns` 只加列，既有表索引须显式 DDL）、点名审计表关联键缺口、为 `asset_usage` 补主键与复合唯一约束、为资产名与事件幂等键补唯一约束；补充包存储后端、包回收规则与观测表保留期。§4 细化 `clear_override` 后的绑定行为与多 Skill 请求头格式。§5 明确 Prompt 对照的 Control 定义。§7 补充最小样本量推导（FPR 上界与 Wilson 区间）、Bootstrap 默认 10,000 次重采样、Holm 校正及线上观察窗口防 peeking 规则。§8 将 10.1 拆为 10.1a/10.1b，10.3 增加网关/离线判定对拍验收。§9 统一 `resolve` 路径与 API 路径约定。
- **v3.2（2026-12-24）**：Phase 1 工具 schema 资产化——`prompt_assets.asset_type` 新增 `tool`，`prompt_versions` 新增 `tool_schema`（迁移 0011）；`EvalCaseIn.tool_schema_refs` 按 `工具名 → vN/version_id` 固定评测工具定义并写入实验快照 `tool_schemas.bindings` 与每组用例 `tool_schema_bindings`；Trace 新增 `tools_count` / `tool_names` / `tools_hash` 摘要；详见 10.4 后的「工具 schema 版本化实现约定」。
- **v3.3（2026-12-24）**：Phase 4 Skill 包物化——`TrialEnvironmentManager.prepare(..., skill_packages=...)` 将已固定 skill 版本的内容寻址包复制到工作区 `.skills/<asset_id>/<version>/` 并暴露 `skill_dirs`；`load_skill` Observation 附带 `skill_dir` / `skill_files` / `declared_tools` / `skill_notice`；`.skills/<asset_id>/<version>/` 下 `.py` / `.sh` / `.js`（或可执行脚本）可在 `load_skill` 成功后经 ToolGate 允许的 shell 白名单执行，支持 `declared_tools` 作为额外权限来源；catalog 与冻结快照携带 `trigger_keywords` / `declared_tools` / `package_ref` / `package_manifest`；详见 10.4 后的「Skill 包物化实现约定」。
- **v3.4（2026-12-24）**：Phase 5 网关请求级版本固定——新增 `X-ModelGuard-Prompt-Version` 与 `X-ModelGuard-Skill-Version`（`name=v1` / `name@v1`）请求头，`resolve_prompt(..., pinned_version_id=...)` 解析为 `variant=pinned` 且不写会话绑定，Trace 新增 `skill_versions`（迁移 0013），`asset_usage` 记 `variant=pinned`；详见 10.4 后的「网关请求级版本固定实现约定」。

---

## 11. 网关请求级版本固定（Phase 5）

- **请求头**：`X-ModelGuard-Prompt-Version: v2`（版本标签或 version_id；Prompt 仅支持该独立请求头，`X-ModelGuard-Prompt` 本身只接受资产名或资产 ID，不支持 `name@v2` 内联）固定 Prompt 版本；`X-ModelGuard-Skill-Version: skill_a=v1,skill_b=v2`（或 `@`，亦可内联为 `X-ModelGuard-Skill: skill_a@v1`）固定指定 Skill 的版本，优先匹配 skill 名称，再匹配 ref 与 asset_id。
- **解析语义**：`resolve_prompt(db, settings, asset_id, session_id=..., user_id=..., pinned_version_id=...)` 在 `_resolve_once` 中最先（仅在生效中的紧急覆盖 `override` 之后）解析 `pinned_version_id`，返回 `variant="pinned"`、`experiment_id=None`、`binding_id=None`、`bound=False`；不创建或修改 `PromptSessionBinding`；版本不存在时抛 `PromptValidationError`（网关 422）。`/api/prompts/{id_or_name}/resolve?version=v2` 暴露同能力。
- **校验**：`X-ModelGuard-Prompt-Version` 缺少 `X-ModelGuard-Prompt`、`X-ModelGuard-Skill-Version` 指向未在同一请求 `X-ModelGuard-Skill` 中出现的 skill、子句缺少 `=` / `@`、同名版本冲突，均返回 422；`parse_skill_headers` 丢弃内联 `name@vN` 子句并返回名称列表。
- **归因与可观测**：固定请求的 `asset_usage` 记 `variant="pinned"`（`usage_kind=injected`，`evidence_source=gateway`）；响应头 `X-ModelGuard-Prompt-Version` / `X-ModelGuard-Prompt-Variant=pinned`；Trace 写入 `prompt_*`（`prompt_variant=pinned`）、`skills_loaded`、`skill_versions: [{asset, version, version_id, variant}]`、`skill_token_overhead`。非固定请求的 `skill_versions[].variant` 反映实际路由（`stable` / `canary`）。
- **迁移**：`backend/alembic/versions/0013_trace_skill_versions.py` 为 `traces` 新增可空 `skill_versions` JSON 列；`trace_detail` 输出 `skill_versions`（默认 `[]`）。
- **测试**：`backend/tests/test_gateway_version_pinning.py` 覆盖 header 子句解析、`resolve_prompt` 固定 / version_id / 未知版本 / override 优先 / 不写会话绑定、网关固定 Prompt 与 Skill（含内联 `name@v2`）、422 拒绝场景、非固定请求仍走 canary 路由，以及 Trace / `asset_usage` 归因。
