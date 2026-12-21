# 访问控制（RBAC）与数据保留

本文说明 ModelGuard 生产部署所需的多用户访问控制、工作空间隔离与自动数据保留清理。默认本地单用户模式保持不变；设置 `MODELGUARD_RBAC_ENABLED=true` 即启用完整能力。

## 1. 角色模型

| 角色 | 等级 | 能力 |
| --- | --- | --- |
| `viewer` | 0 | 读取 Traces、评估、探针、审计、集成状态与保留策略 |
| `operator` | 1 | viewer + 运行评估 / 探针、上报审计与工具事件、发布 Prompt / Skill 等业务写入 |
| `admin` | 2 | operator + 用户管理、API 密钥管理、工作空间管理、手动保留清理 |
| `owner` | 3 | 全部能力，包括创建 / 提升 `owner` 与跨工作空间管理 |

权限由 HTTP 方法与路径共同决定：

- `GET` / `HEAD` 默认 `viewer`；`/api/users`、`/api/keys`、`/api/system/retention/runs` 要求 `admin`。
- `POST` / `PUT` / `PATCH` 默认 `operator`；`/api/users`、`/api/keys`、`/api/workspaces`、`/api/system/retention` 要求 `admin`。
- `DELETE` 要求 `admin`。
- `/api/health` 与 CORS 预检不鉴权；`/v1/*` 网关请求复用 `mg_` 密钥，并由中间件解析工作空间。

认证头与网关一致：`Authorization: Bearer mg_...` 或 `X-API-Key`。API 密钥可以绑定用户、角色与过期时间；密钥过期、被吊销或用户被停用都会立即拒绝。

## 2. 工作空间隔离

- 每个 `User`、`ApiKey`、`Trace`、`AuditSession`、`Provider`、`PromptAsset`、`EvalRun`、`ProbeRun`、`GateReport` 等模型都有 `workspace_id`。
- 启用 RBAC 后，请求作用域内的 ORM 会话自动为所有含 `workspace_id` 的查询追加 `workspace_id = <当前工作空间>` 条件，并在插入时继承当前工作空间。
- `Session.get` 同样校验工作空间，避免通过 ID 直接读取其他租户数据。
- 需要跨工作空间的特权操作（例如 owner 为其他工作空间用户签发密钥）通过 `skip_workspace_scope` 执行选项显式放行。

## 3. 用户与密钥管理

```http
GET    /api/auth/me                  # 当前用户、角色、工作空间
GET    /api/users                    # admin
POST   /api/users                    # admin；owner 可创建 owner / admin
PATCH  /api/users/{id}               # 角色、显示名、状态
DELETE /api/users/{id}               # 停用并吊销该用户全部密钥
GET    /api/users/{id}/keys          # 该用户的密钥
GET    /api/keys                     # admin
POST   /api/keys                     # 可指定 user_id / role / expires_at
DELETE /api/keys/{id}
```

保护规则：

- 不能停用或降级最后一个 active `owner`。
- 不能停用自己的账号。
- `admin` 不能授予或修改 `owner` / `admin`；只有 `owner` 可以。
- 停用用户会立即吊销其全部 API 密钥。

控制台启用 RBAC 后会显示登录页，输入 `mg_` 密钥后密钥保存在浏览器 `localStorage`，所有 API 请求自动携带 `Authorization`。没有 `admin` 角色的用户不会看到「API 密钥」与「用户与权限」入口。

## 4. 数据保留策略

| 表 / 数据 | 默认保留 | 配置 |
| --- | --- | --- |
| `traces`、`trace_exports`、`integration_records`、`otlp_metric_points` | 30 天 | `MODELGUARD_RETENTION_DAYS` |
| `audit_events`（含 findings） | 90 天 | `MODELGUARD_RETENTION_AUDIT_DAYS` |
| 终态 `jobs` | 7 天 | `MODELGUARD_RETENTION_JOB_DAYS` |
| `eval_runs` / `probe_runs`（含结果）、`asset_usage`、`skill_events` | 365 天 | `MODELGUARD_RETENTION_GOVERNANCE_DAYS` |
| `notification_events` / deliveries | 30 天 | `MODELGUARD_RETENTION_DAYS` |

- `MODELGUARD_RETENTION_ENABLED=true`（默认）启动后台清理循环；`MODELGUARD_RETENTION_INTERVAL_SECONDS` 默认 3600 秒，`MODELGUARD_RETENTION_BATCH_SIZE` 默认 5000 行。
- PostgreSQL 多进程部署通过 advisory lock 保证同一时刻只有一个实例执行清理；独立 Worker 进程同样会运行。
- 每次清理写入 `retention_runs`，并生成 `system.retention` 审计事件；清理只删除早于阈值的终态数据，不删除 active 任务或未完成导出。
- 手动接口：

```http
GET  /api/system/retention              # 当前策略与最近一次清理
GET  /api/system/retention/runs         # 清理历史（admin）
POST /api/system/retention/run?dry_run=true   # 预演（admin）
POST /api/system/retention/run                 # 立即清理（admin）
```

控制台「集成」页新增数据保留卡片，可查看四个保留窗口、最近清理与调度周期，并执行预演或立即清理。

## 5. 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MODELGUARD_RBAC_ENABLED` | `false` | 启用角色与工作空间隔离 |
| `MODELGUARD_RBAC_DEFAULT_ROLE` | `operator` | 历史密钥未显式设置角色时的默认角色 |
| `MODELGUARD_RBAC_ANONYMOUS_ROLE` | `owner` | `MODELGUARD_ALLOW_ANONYMOUS=true` 时匿名请求的角色 |
| `MODELGUARD_RBAC_BOOTSTRAP_EMAIL` | `owner@local` | 自动创建的本地 owner 邮箱 |
| `MODELGUARD_RETENTION_ENABLED` | `true` | 是否启用后台清理 |
| `MODELGUARD_RETENTION_DAYS` | `30` | 运行期遥测保留天数 |
| `MODELGUARD_RETENTION_AUDIT_DAYS` | `90` | 审计事件保留天数 |
| `MODELGUARD_RETENTION_JOB_DAYS` | `7` | 终态任务保留天数 |
| `MODELGUARD_RETENTION_GOVERNANCE_DAYS` | `365` | 评估 / 探针 / 资产证据保留天数 |
| `MODELGUARD_RETENTION_INTERVAL_SECONDS` | `3600` | 清理周期 |
| `MODELGUARD_RETENTION_BATCH_SIZE` | `5000` | 单批删除行数 |

## 6. 升级与迁移

- 迁移 `0006_rbac_users_and_retention` 创建 `users`、`retention_runs`，并为 `api_keys` 增加 `user_id`、`role`、`expires_at`。
- SQLite 旧库通过 `ensure_schema_columns` 自动补列；PostgreSQL 启动时自动执行 Alembic。
- 首次启用 RBAC 时，启动流程会创建本地 owner 用户，并把历史密钥绑定到该用户：`bootstrap-local` 为 `owner`，其他历史密钥使用 `MODELGUARD_RBAC_DEFAULT_ROLE`。
- 启用前建议先调用 `GET /api/system/retention` 并执行一次 `dry_run`，确认各表待删除数量。

## 7. 验证

- `backend/tests/test_rbac_retention.py` 覆盖角色矩阵、过期 / 停用密钥、最后一个 owner 保护、跨工作空间读取隔离、保留清理 dry-run / 实删 / 历史记录 / API 权限。
- 全量 `pytest`、Ruff、`npm run check` 与生产构建通过。
