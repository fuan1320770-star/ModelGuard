# 高并发压测与分布式 Worker 故障接管报告（PostgreSQL 16 + 4 Worker）

> 测试日期：2026-12-26｜代码基线：`dda5fd6` + 热路径单次写 Trace / 连接池 / `audit_sessions` 竞态修复｜复现脚本：[high_concurrency_benchmark.py](../backend/scripts/high_concurrency_benchmark.py)

## 1. 优化项与测试环境

### 本次压测前实施的热路径优化

1. **非流式网关 Trace 单事务写入**（`backend/app/services/invoke.py`）：将非流式调用的 `INSERT(running)` + `SELECT` + `UPDATE`（2 次事务提交 + 立即产生 PostgreSQL MVCC 死元组）合并为 `record_completed_trace` 单次 `INSERT` 提交，数据库连接借出次数减半、写入事务减半。
2. **连接池预检与回收策略**（`backend/app/config.py`、`backend/app/db.py`）：将 `pool_pre_ping` 改为可配置（默认关闭，改由 `pool_recycle=1800` 清理长连接），消除每次 `with factory() as db:` 借出连接的额外 `SELECT 1` 往返。
3. **热行写竞争与事件循环解耦**（`backend/app/services/gateway_request.py`、`backend/app/gateway.py`、`backend/app/services/rbac.py`）：为 `users.last_seen_at` 增加同口径写入节流，并将 Prompt 路由解析与 RBAC 鉴权移入 `run_in_threadpool`。
4. **200 并发审计会话创建竞态修复**（`backend/app/services/audit_service.py`）：首轮 200 并发压测暴露同一 `session_id` 并发写入 `audit_sessions` 时的先查后插 `UniqueViolation`；改为 `begin_nested()` SAVEPOINT 捕获主键冲突后回查复用，200 并发与 240 混合并发错误数归零。

### 测试拓扑

- **硬件**：单机 Windows 11，Intel Core i7-11800H（8 核 16 线程），客户端与服务端同机回环。
- **服务端**：Python 3.13.9 + `uvicorn app.main:app --workers 4 --backlog 2048 --no-access-log`；`MODELGUARD_EMBEDDED_WORKER_ENABLED=false`。
- **数据库**：PostgreSQL 16（`postgres:16-alpine`，`max_connections=400`，`shared_buffers=256MB`，`synchronous_commit=on`），单 Worker 连接池 `pool_size=20, max_overflow=30`。
- **压测客户端**：异步 `aiohttp`（`TCPConnector(limit=0)`，持久连接复用，闭环压测）；模拟模型 `mock-orion-small` 含固定 `35ms` 异步上游等待。

---

## 2. 高并发 HTTP 压测结果（总计 41,667 请求，0 错误）

| 场景 | 并发数 | 2xx 请求数 | 错误数 | 吞吐 RPS | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) | 服务端 CPU | 服务端 RSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `health_c100` | 100 | 14,148 | 0 | **2,823.4** | 20.4 | 56.4 | 125.7 | 137.9 | 224.2% | 555.1 MB |
| `gateway_chat_c40` | 40 | 2,359 | 0 | **292.1** | 145.0 | 201.0 | 369.7 | 380.9 | 200.8% | 560.4 MB |
| `gateway_chat_c100` | 100 | 3,197 | 0 | **391.5** | 232.3 | 430.7 | 485.8 | 519.4 | 261.5% | 563.7 MB |
| `gateway_chat_c200` | 200 | 4,258 | 0 | **512.4** | 361.4 | 632.6 | 672.1 | 733.9 | 537.4% | 588.5 MB |
| `gateway_chat_c300` | 300 | 3,963 | 0 | **470.3** | 634.7 | 788.9 | 825.3 | 908.0 | 515.5% | 596.9 MB |
| `gateway_stream_c100`（SSE） | 100 | 2,378 | 0 | **287.5** | 352.5 | 537.9 | 632.3 | 657.7 | 339.3% | 597.8 MB |
| `tool_check_c200` | 200 | 3,092 | 0 | **370.3** | 532.7 | 793.8 | 888.1 | 928.7 | 525.1% | 600.1 MB |
| `audit_ingest_c200`（3 条/次） | 200 | 3,891 | 0 | **470.5**（1,411.5 条/秒） | 421.4 | 620.6 | 742.9 | 1,082.5 | 497.8% | 603.6 MB |
| `mixed_c240`（80+80+80） | 240 | 4,381 | 0 | **425.7** | 542–575 | 729–795 | 814–864 | 959.8 | 509.5% | 604.6 MB |

### 与历史阶段（初始版本 → P0 → P1 → 当前）纵向对比

| 对比维度 | 初始架构 | P0（SQLite 1W） | P1（PG16 2W） | 当前（PG16 4W + 热路径优化） |
| --- | --- | --- | --- | --- |
| 网关 40 并发 | 0.8 RPS（连接池自死锁，38/48 超时） | 62.2 RPS / P99 4559 ms | 103.7 RPS / P99 658 ms | **292.1 RPS / P99 369.7 ms（0 错误）** |
| 网关峰值并发与吞吐 | 40 并发即崩溃 | 80 并发 70.9 RPS（锁错 500） | 80 并发 107.8 RPS / P99 1013 ms | **200 并发 512.4 RPS / P99 672 ms；300 并发 470.3 RPS / P99 825 ms（0 错误）** |
| 混合读写场景 | — | 60 并发 67.8 RPS（有 500/599） | 60 并发 80.6 RPS / P99 1439 ms | **240 并发 425.7 RPS / P99 814–864 ms（0 错误）** |

---

## 3. 分布式异步 Worker 并发与故障接管压测

- **配置**：4 个独立 `python -m app.worker` 进程，共享 PostgreSQL 16 `jobs` 表（`FOR UPDATE SKIP LOCKED`），租约 5s / 心跳 1.5s，并发提交 40 个 `eval_run` 任务（共 240 个评测用例），执行中途对活跃 Worker（PID `15236`）注入 `SIGKILL` 模拟宕机。
- **实测结果**：
  - **任务完成率**：**40 / 40 全部成功（0 失败）**，总耗时 **7.25 s**（吞吐 **331.0 jobs/min**、**33.1 cases/sec**）；
  - **故障接管**：被强杀 Worker 持有的在途任务在租约过期后由存活 Worker 自动重领（`execution_generation: 1 → 2`），故障后 **5.64 s** 完成全量收敛；
  - **数据一致性**：`eval_results` 共写入 **240 条、去重后 240 条（0 重复行）**；
  - **防僵尸写覆盖**：旧执行代数（`execution_generation=0`）心跳与完成回写均被原子校验拒绝（`fencing_stale_write_rejected=true`）。

## 4. 边界说明

- 以上结果在单机回环 + 内置 `mock-orion-small`（固定 35ms 延迟）上测得，反映的是 ModelGuard 自身网关、ToolGate、审计与任务调度平面的并发承载能力，不含外部大模型上游推理时延与跨机房网络延迟。
