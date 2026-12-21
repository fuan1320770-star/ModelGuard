# P1 压测数据：PostgreSQL + 多 worker（与 P0 SQLite 基线对比）

## 1. 被测版本与环境

- 仓库：`https://github.com/fuan1320770-star/ModelGuard`
- 被测版本：P1 commit `24aafb1`（P0 基线为 `9c3ef25`）
  - P1 关键改动：`backend/alembic/versions/0001_initial_schema.py`（Alembic 初始迁移，28 表）；`backend/app/bootstrap.py`（PostgreSQL 启动自动迁移 + `pg_advisory_lock` 串行化迁移/种子）；`backend/app/services/leader.py`（outbox 循环选主）；`backend/app/db.py`（连接池）；`backend/app/gateway.py`、`backend/app/services/gateway_request.py`、`backend/app/services/upstream_http.py`（P0 的短事务/共享 HTTP 客户端延续）。
- 机器：单台 Windows 11，12 个逻辑核；压测客户端与服务端在同一台机器上（loopback）。
- 服务端拓扑（P1）：Python 3.11.9 + uvicorn 0.58.0，`uvicorn app.main:app --workers 2`（2 个独立进程，各 1 个事件循环）；PostgreSQL 16.16（`postgres:16-alpine` 容器，监听 `127.0.0.1:55432`）；每 worker 连接池 `pool_size=10, max_overflow=20, pool_timeout=2s`；`access log` 开启（uvicorn 默认 INFO）；通知后台循环开启（advisory lock 选主，仅一个 worker 运行），OTLP 导出未配置因此未启动。
- P0 基线拓扑（对比组）：同一机器、同一压测脚本；uvicorn 单进程 + SQLite（WAL，pool 20+40），其余默认配置。
- 模型：内置 Mock Provider，`mock-orion-small` 非流式带固定 `await asyncio.sleep(0.035)`（35ms），`mock-orion-large` 为 50ms；流式 mock 先 sleep 20ms，再逐块 sleep 10ms/4ms。不访问任何外部上游。

## 2. 压测方法

- 压测脚本为临时本地脚本（未入库）：Python 线程 + 每线程一条持久 `http.client.HTTPConnection`，闭环（收到响应立即发下一个请求，无 think time），因此「并发数 = 在途请求数」。
- 每个场景持续时间：health 5s，其余 6s，混合 8s；场景间间隔 0.4s；每轮开始前做一次 `/api/health` 预热。
- 延迟为客户端侧测得（含服务端处理 + 本机回环）。
- `服务端 CPU`：对 2 个 uvicorn worker 进程的 CPU 时间求和 / 墙钟时间 ×100（100 = 占满 1 个逻辑核）；`客户端 CPU` 同法只统计压测脚本进程；`RSS` 为 2 个 worker 进程工作集之和。
- 场景定义：
  - `health_read`：`GET /api/health`（不访问数据库）
  - `gateway_chat`：`POST /v1/chat/completions`（非流式，mock-orion-small）
  - `gateway_stream`：`POST /v1/chat/completions`（`stream=true` SSE）
  - `tool_check`：`POST /api/tool-gate/check`（读文件类工具，写 tool_decisions 等）
  - `audit_ingest`：`POST /api/audit/events`（每请求 3 条审计事件）
  - `mixed_c60`：20 并发 chat + 20 并发 tool + 20 并发 audit 同时跑

## 3. P1 原始结果（PostgreSQL 16 + 2 worker，干净全量重跑，0 错误、0 ASGI 异常）

| 场景 | 并发 | 请求数（2xx） | 非 2xx | 吞吐 RPS | p50 ms | p90 ms | p99 ms | max ms | 服务端 CPU 均值/峰值 | 客户端 CPU 均值 | 服务端 RSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| health_read | 20 | 7287 | 0 | 1453.9 | 12.9 | 18.6 | 25.6 | 68.9 | 212.4% / 262.0% | 43.9% | 219.3 MB |
| gateway_chat_c10 | 10 | 537 | 0 | 85.7 | 111.9 | 140.9 | 171.2 | 184.9 | 135.5% / 212.3% | 6.0% | 219.3 MB |
| gateway_chat_c40 | 40 | 651 | 0 | 103.7 | 361.2 | 516.3 | 658.0 | 755.6 | 243.3% / 311.2% | 8.1% | 220.8 MB |
| gateway_chat_c80 | 80 | 703 | 0 | 107.8 | 712.2 | 853.6 | 1013.1 | 1042.2 | 261.2% / 336.6% | 8.7% | 226.2 MB |
| gateway_stream_c20 | 20 | 598 | 0 | 95.5 | 165.1 | 310.5 | 369.1 | 439.4 | 222.7% / 280.9% | 10.1% | 226.4 MB |
| gateway_stream_c60 | 60 | 509 | 0 | 77.4 | 709.6 | 976.6 | 1259.2 | 1408.4 | 215.1% / 286.9% | 10.0% | 226.2 MB |
| tool_check_c10 | 10 | 803 | 0 | 128.2 | 73.5 | 89.1 | 106.7 | 120.5 | 217.6% / 268.2% | 7.5% | 225.9 MB |
| tool_check_c40 | 40 | 656 | 0 | 100.6 | 371.6 | 490.6 | 559.4 | 603.7 | 233.1% / 299.3% | 10.2% | 225.6 MB |
| tool_check_c80 | 80 | 641 | 0 | 101.9 | 728.4 | 1072.9 | 1153.2 | 1250.9 | 237.6% / 311.6% | 9.0% | 228.3 MB |
| audit_ingest_c10 | 10 | 908 | 0 | 145.0 | 66.2 | 79.9 | 134.1 | 146.0 | 206.2% / 255.9% | 13.3% | 228.3 MB |
| audit_ingest_c40 | 40 | 669 | 0 | 102.6 | 389.5 | 532.7 | 605.2 | 681.1 | 231.5% / 312.1% | 11.5% | 227.2 MB |
| audit_ingest_c80 | 80 | 762 | 0 | 116.8 | 684.5 | 771.7 | 867.0 | 913.2 | 266.7% / 386.8% | 11.8% | 230.1 MB |

`mixed_c60`（总时长 8.81s，合计 710 请求，0 错误，合计 80.6 RPS；服务端 CPU 均值 214.6% / 峰值 335.8%，客户端 CPU 8.0%，RSS 229.5 MB）：

| 子场景 | 并发 | 请求数 | 吞吐 RPS | p50 ms | p99 ms | max ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| chat | 20 | 201 | 22.8 | 816.3 | 1438.6 | 1441.2 |
| tool | 20 | 257 | 29.2 | 692.4 | 947.6 | 1016.5 |
| audit | 20 | 252 | 28.6 | 697.9 | 975.1 | 1082.7 |

## 4. 与 P0 基线对比（同机、同脚本）

| 场景 | P0（SQLite 单进程）吞吐 | P0 p99 | P0 错误 | P1（PG+2 worker）吞吐 | P1 p99 | P1 错误 |
| --- | ---: | ---: | --- | ---: | ---: | --- |
| health_read | 546.5 RPS | 108.8 ms | 0 | 1453.9 RPS | 25.6 ms | 0 |
| gateway_chat_c10 | 68.4 | 1131.9 ms | 0 | 85.7 | 171.2 ms | 0 |
| gateway_chat_c40 | 62.2 | 4559.1 ms | 0 | 103.7 | 658.0 ms | 0 |
| gateway_chat_c80 | 70.9 | 5857.8 ms | 2×500 | 107.8 | 1013.1 ms | 0 |
| gateway_stream_c20 | 57.7 | 2025.0 ms | 0 | 95.5 | 369.1 ms | 0 |
| gateway_stream_c60 | 62.4 | 3700.0 ms | 0 | 77.4 | 1259.2 ms | 0 |
| tool_check_c10 | 66.2 | 1671.2 ms | 0 | 128.2 | 106.7 ms | 0 |
| tool_check_c40 | 69.3 | 5279.5 ms | 2×500 | 100.6 | 559.4 ms | 0 |
| tool_check_c80 | 64.2 | 5700.3 ms | 4×500 | 101.9 | 1153.2 ms | 0 |
| audit_ingest_c10 | 64.8 | 2098.1 ms | 1×500 + 1×599 | 145.0 | 134.1 ms | 0 |
| audit_ingest_c40 | 59.4 | 5442.4 ms | 2×500 + 1×599 | 102.6 | 605.2 ms | 0 |
| audit_ingest_c80 | 63.2 | 5685.1 ms | 6×500 + 4×599 | 116.8 | 867.0 ms | 0 |
| mixed_c60（合计） | 67.8 RPS | chat 6041 / tool 3853 / audit 5859 ms | 有 500/599 | 80.6 RPS | chat 1439 / tool 948 / audit 975 ms | 0 |

P0 补充上下文：P0 之前的初始代码在 40 并发网关下会连接池死锁（0.8 RPS、38/48 超时、连 `/api/health` 也无响应），P0 修复死锁后 p99 仍为 4.56s、500 均为 SQLite `database is locked`；P1 换 PostgreSQL 后写锁类 500 消失。P0 服务端 CPU 均值约 97%–124%，RSS 约 93–123 MB。

## 5. 关键观察（供分析）

1. **吞吐平台约 100–110 RPS**：网关非流式/工具检查/审计写入在并发 40 与 80 时吞吐几乎相同（100.6→101.9、102.6→116.8、103.7→107.8 RPS），延迟随并发线性上升（chat p50：c10 112ms → c40 361ms → c80 712ms），符合「某处串行化 + 闭环排队」的特征；但此时 2 个 worker 合计 CPU 仅约 2.3–2.7 核（12 逻辑核中），压测客户端 CPU 约 8–12%，两者都未饱和。按 Little's law，c40 下 40 / 0.361s ≈ 111 RPS，与实测一致。
2. **mock 35ms 睡眠不是当前上限的解释**：40 并发 ÷ 0.035s = 1142 RPS 理论值，远高于实测 ~104 RPS。
3. **health 端点 1454 RPS、p99 25.6ms**（不访问数据库），远高于任何带 DB 的接口。
4. **2 worker 后 CPU 仍有余量**：高负载场景平均仅用 2.4–2.7 核、峰值 3.1–3.9 核；P1 相比 P0 单进程 CPU 利用率从 ~1 核提高到 ~2.5 核、吞吐提升约 1.5–2 倍（health 2.7 倍），但未测 4 worker 的扩展性。
5. **流式**吞吐低于非流式（77–96 RPS），c60 下 p99 1.26s。
6. **内存**：2 worker 合计 RSS 稳定在 ~220–230 MB，随负载变化很小。
7. **P0→P1 的最大修复**是错误率：P0 在 c40–c80 的 `database is locked` 500/超时在 P1 全部消失，p99 下降约 5–7 倍。

## 6. 数据口径与注意事项

- **一次异常未复现**：P1 第一次完整压测中，`gateway_chat_c10`（紧接在 5s 的 `health_read` 之后）出现 5 个客户端 60s 超时（服务端日志只有客户端断开引起的 `ClientDisconnect`，无业务异常）；随后 3 次温启动复跑 c10（630/596/580 请求，0 错误，p99 134–146ms）、2 次 health→c10 连跑、以及一次重建数据库冷重启复跑均未复现。上表数据来自之后 0 错误、0 ASGI 异常的完整重跑。
- 每场景仅 6s、单次运行；温启动重跑显示 c10 在 85.7–101 RPS、c40 在 101–104 RPS 之间波动（约 ±10%）。
- 客户端与服务端同机，PostgreSQL 运行在 Windows 上的 Docker 容器里，经 `127.0.0.1` loopback（Windows Docker 网络转发可能引入额外往返延迟）；每条网关/工具/审计请求会做多次 DB 往返（鉴权、Provider 解析、trace 写入/收尾、审计写入等）。
- 仅采了进程级 CPU/RSS，没有 py-spy/perf 火焰图，也没有拆分 DB 往返耗时、事件循环阻塞、客户端 GIL 等因素；压测脚本未入库，也不是标准工具（如 k6/wrk）。
- 只测了 2 个 uvicorn worker，未测 4/8 worker 的线性扩展；P1 时未包含 P2 的 jobs/worker 改动（P2 在 P1 数据采集之后提交）。

## 7. 希望其他 AI 重点回答的问题

1. 约 100–110 RPS 的平台期最可能卡在哪一层（每 worker 单事件循环？每请求 DB 往返次数 × Windows Docker loopback 延迟？Starlette 线程池/同步路由的线程切换？GIL？压测客户端线程模型的隐性限制？），如何用最小实验区分？
2. 2 worker 只用掉 12 核中的 ~2.5 核却不再扩容，是应该加 worker（4/8 个）、减少每请求 DB 查询次数，还是需要把压测客户端换到独立机器/换工具后重测？
3. 从数据看下一步优化优先级应该是什么（例如连接池/查询合并、连接复用、P2 任务外移、还是先做 profiling 定位）。
