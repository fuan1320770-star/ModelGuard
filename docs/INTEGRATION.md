# 集成指南

本文档说明如何把现有 AI 应用（OpenHands、LiteLLM、OpenAI SDK、vLLM、Docker 沙箱）接入 ModelGuard，并验证链路是否完整。

## 1. 接入总览

| 接入对象 | 方式 | 是否需要改业务代码 |
| --- | --- | --- |
| OpenAI 兼容客户端 | 修改 `base_url` → `http://<modelguard>:8000/v1`，使用 `mg_` 网关密钥 | 只改配置 |
| vLLM / 其他模型服务 | 在 **Model gateway** 注册为 `OpenAI-compatible` Provider | 不需要 |
| LiteLLM | LiteLLM 的 `api_base` 指向 ModelGuard，或把 LiteLLM 配成上游 Provider | 只改配置 |
| OpenHands | 把 LLM `base_url / model / api_key` 指向 ModelGuard | 只改配置；建议附加会话头 |
| Docker 沙箱 | 容器加标签 `modelguard.session=<id>` + 运行 `docker_collector.py` | 仅启动参数 |
| 其他沙箱 / 运行时 | `POST /api/audit/events` 上报事件 | 需要少量埋点 |

## 2. 网关

### 2.1 鉴权

```http
Authorization: Bearer mg_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
Content-Type: application/json
```

- 首个 bootstrap key 位于 `backend/data/gateway_key.txt`（容器中为 `/data/gateway_key.txt`），也可在 **API keys** 页面创建新密钥；完整密钥只在创建时显示一次。
- 未带密钥或密钥被吊销返回 `401`。
- 本地临时调试可设 `MODELGUARD_ALLOW_ANONYMOUS=true`，不建议长期开启。

### 2.2 请求示例

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $MODELGUARD_KEY" \
  -H "Content-Type: application/json" \
  -H "X-ModelGuard-Session: ses_live_01" \
  -d '{
    "model": "vllm-a100/qwen2.5-coder-32b-instruct",
    "messages": [{"role": "user", "content": "Write a Python email validator"}],
    "stream": true
  }'
```

响应头会带上：

- `X-ModelGuard-Trace-Id`：本次调用的 Trace ID；
- `X-ModelGuard-Provider`：实际命中的 Provider；
- `X-ModelGuard-Model`：实际转发给上游的模型名。

### 2.3 模型路由

| 请求的 `model` | 路由结果 |
| --- | --- |
| `vllm-a100/qwen2.5-coder-32b-instruct` | 名称等于 `vllm-a100` 的启用 Provider，上游模型为斜杠后的部分 |
| `qwen2.5-coder-32b-instruct`（已在某 Provider 的 models 中声明） | 声明它的第一个启用 Provider |
| 任意名称，且只有一个启用的真实 Provider | 该 Provider，模型名原样转发 |
| 其他，且 `MODELGUARD_MOCK_FALLBACK=true` | 内置 mock Provider（仅演示/测试用途） |
| 其他 | `404 No provider is configured to serve model ...` |

> 查看路由结果：`GET /v1/models` 返回当前可用模型列表（mock 模型直接显示模型名，真实 Provider 在有重名时加上 `provider/` 前缀）。

### 2.4 会话 ID 传播

优先级从高到低：

1. 请求头 `X-ModelGuard-Session`；
2. 请求体 `metadata.session_id`（若客户端透传该字段）；
3. 请求体 `user`（OpenAI 标准字段，作为兜底）。

建议 OpenHands / Agent 在每次模型调用、以及所有沙箱事件里使用同一个会话 ID。

### 2.5 流式、工具调用与多模态

- **流式**：SSE 原样透传，网关同时累计 `delta.content`、`delta.tool_calls` 与末块 `usage`。客户端中断时 Trace 标记为 `cancelled`。
- **工具调用**：非流式读取 `choices[0].message.tool_calls`；流式按 `index` 合并增量。
- **多模态**：网关不解析消息内容，原样转发；`messages[].content` 为数组时 Trace 会原样保存请求体。上游是否支持取决于目标模型。
- **重试**：网关不自动重试上游请求（避免重复计费与重复 Trace）；如 LiteLLM 在上层重试，每次重试都会形成独立 Trace。
- **Usage 缺失**：若上游流式响应未返回 usage，网关按字符估算并设置 `tokens_estimated=true`；成本按 Provider 配置的每百万 Token 单价计算。

## 3. 上游 Provider

### 3.1 vLLM

```text
Name:      vllm-a100
Type:      OpenAI-compatible
Base URL:  http://<vllm-host>:8000/v1
API key:   （留空，除非 vLLM 启动了 --api-key）
Models:    qwen2.5-coder-32b-instruct
```

点击卡片上的 **Test** 会请求 `{base_url}/models` 并返回可达性与耗时。随后即可用 `vllm-a100/qwen2.5-coder-32b-instruct` 调用。

> 当前项目在本地未连接真实 vLLM / A100 环境，以上为配置口径；首次接入真实环境时建议先验证流式响应、工具调用与 usage 字段。

### 3.2 远程 OpenAI 兼容 API

同一表单填写官方或自建网关地址与密钥；密钥加密后存入 `providers.api_key_ciphertext`。

### 3.3 把 LiteLLM 放在前面或后面

**方式 A：LiteLLM 指向 ModelGuard**

```yaml
# litellm config.yaml
model_list:
  - model_name: mock-orion-large
    litellm_params:
      model: openai/mock-orion-large
      api_base: http://127.0.0.1:8000/v1
      api_key: mg_your_key
```

**方式 B：ModelGuard 指向 LiteLLM**

把 LiteLLM Proxy 当作普通 `OpenAI-compatible` Provider：Base URL 填 `http://<litellm>:4000/v1`，Models 填 LiteLLM 的 `model_name`。

两种方式都保留 OpenAI 兼容接口；如果需要在 LiteLLM 场景中透传会话 ID，请确认所用版本支持自定义请求头（例如请求级 `extra_headers`），或在调用体中改传 `user` 字段。

## 4. OpenHands 接入

1. 在 ModelGuard 中确认可路由的模型名（例如 `mock-orion-large` 或 `vllm-a100/qwen2.5-coder-32b-instruct`）。
2. 在 OpenHands 的 LLM 配置中设置：
   - Base URL：`http://<modelguard-host>:8000/v1`
   - Model：上述模型名
   - API key：`mg_` 网关密钥
3. 若 OpenHands 支持为 LLM 请求附加自定义头，设置 `X-ModelGuard-Session: <conversation-or-session-id>`；否则保持其默认会话标识，并在后续审计事件中使用相同值作为 `session_id`。
4. 在 **Traces** 页面确认出现 Prompt / Response / Token / 延迟；工具调用会显示在 Trace 详情的 **Response** 与工具调用计数中。
5. 在 **Runtime audit** 中确保沙箱事件使用与上一步相同的 `session_id`。

> 本仓库没有附带 OpenHands 实例，也未修改 OpenHands 源码；以上步骤只涉及运行配置。

## 5. 沙箱审计事件 API

### 5.1 批量上报

```http
POST /api/audit/events
Content-Type: application/json
```

```json
{
  "events": [
    {
      "session_id": "ses_live_01",
      "type": "file.read",
      "ts": "2026-12-18T08:00:00Z",
      "source": "sandbox",
      "actor": "openhands",
      "target": "/home/agent/.ssh/id_rsa",
      "detail": {"path": "/home/agent/.ssh/id_rsa"},
      "severity": "info",
      "agent": "OpenHands Coding Agent"
    }
  ]
}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `session_id` | 是 | 会话标识；不存在时自动创建 `audit_sessions` |
| `type` | 是 | 事件类型，见下表 |
| `ts` | 否 | ISO 8601；缺省为服务端当前 UTC 时间 |
| `source` | 否 | 默认 `agent`；采集器使用 `docker` |
| `actor` / `target` | 否 | 操作者与对象（路径、命令、URL、容器名） |
| `detail` | 否 | 结构化载荷；规则引擎会读取 `command / path / url / tool / args / cpu_percent / memory_percent / exit_code` 等 |
| `severity` | 否 | 初始级别；最终级别取事件与所有发现中的最高值 |
| `agent` | 否 | 会话首次创建时的 Agent 名称 |
| `status` | 否 | 更新会话状态（如 `completed`） |

响应：`{"ingested": N, "findings_created": N, "event_ids": [...], "sessions": [...]}`

### 5.2 事件类型约定

| 类型 | 说明 | 典型规则 |
| --- | --- | --- |
| `file.read` / `file.write` | 文件访问 | 敏感路径、工作区外写入 |
| `command.run` | 命令执行 | 危险命令模式 |
| `process.spawn` | 进程创建 | 危险命令模式 |
| `agent.tool_call` | Agent 工具调用 | `detail.tool` + `detail.args` 匹配危险命令 / 敏感路径 |
| `network.connect` | 网络外联 | 非放行主机 |
| `container.start` / `container.stop` / `container.exit` | 容器生命周期 | 退出码 137（疑似 OOM）、其他非零退出 |
| `container.stats` | 资源快照 | CPU ≥ 90%、内存 ≥ 85% |

放行主机列表在 `backend/app/services/audit_rules.py` 的 `ALLOWED_NETWORK_HOSTS` 中维护（localhost、pypi、github、npm 等）。

### 5.3 Docker 采集器

```bash
# 1) 启动带会话标签的沙箱容器
docker run -d --name sandbox --label modelguard.session=ses_live_01 <image>

# 2) 启动采集器（持续监听；首次运行前确认 docker CLI 可用）
python backend/scripts/docker_collector.py \
  --url http://127.0.0.1:8000 \
  --stats-interval 15

# 可选：只上报一次当前资源快照
python backend/scripts/docker_collector.py --once

# 可选：只打印映射结果，不上报
python backend/scripts/docker_collector.py --dry-run
```

映射关系：

| Docker 事件 / 命令 | 上报类型 | detail |
| --- | --- | --- |
| `container start` | `container.start` | 容器 ID、镜像、动作 |
| `container die` | `container.exit` | `exit_code`（来自事件属性） |
| `container oom / kill / stop / destroy` | `container.stop` | `oom` 时附加 `exit_code: 137` |
| `container exec_start: <cmd>` | `command.run` | `command: <cmd>` |
| `network connect` | `network.connect` | `network: <name>` |
| `docker stats --no-stream` | `container.stats` | `cpu_percent`、`memory_percent`、`mem_usage`、`net_io` |

仅跟踪带 `modelguard.session` 标签的容器；未带标签的容器会被 `docker events --filter label=modelguard.session` 直接过滤。

### 5.4 真实运行示例

```text
[16:36:09] container.start    session=ses_docker_test_02 findings=0
[16:36:11] command.run        session=ses_docker_test_02 findings=0
[16:36:13] command.run        session=ses_docker_test_02 findings=1   # cat /root/.ssh/id_rsa
[16:36:13] stats: 1 containers, findings=1                             # CPU 饱和
[16:36:14] command.run        session=ses_docker_test_02 findings=1   # curl ... | sh
[16:36:25] container.exit     session=ses_docker_test_02 findings=1   # exit 137
```

## 6. 验证清单

1. `curl /api/health` 返回 `{"status":"ok"}`。
2. 不带 key 调用 `/v1/chat/completions` 返回 `401`；带 key 返回 `200` 且响应头有 Trace ID。
3. `/api/traces/{id}` 中 `status=success`，`total_tokens > 0`，`latency_ms` 有值，`session_id` 正确。
4. `stream=true` 时客户端收到 `data: ...` 与 `[DONE]`，Trace 中 `streamed=true`、`first_token_ms` 有值。
5. 带 `tools` 的请求在 Trace 中 `tool_call_count > 0`，Raw / Response 能看到工具名与参数。
6. 上报一条 `file.read /home/agent/.ssh/id_rsa` 后，`GET /api/audit/sessions/{session_id}` 中同时出现事件、发现与该会话的模型 Trace。
7. 发起一次评估与一次探针后，在 **Security** 下载 Markdown 报告，确认包含 Prompt、响应与证据。

## 7. 常见问题

- **404 unknown model**：检查 Provider 名称是否与 `provider/model` 前缀一致、Provider 是否 enabled；或关闭 `MODELGUARD_MOCK_FALLBACK` 后确认是否仍有真实 Provider 可用。
- **流式没有记录**：确认服务进程没有被强杀；`running` 状态的 Trace 会在重启后按超时标记为 `error`（默认 30 分钟）。
- **Token 数是估算值**：上游未在响应或流末返回 `usage` 字段；Trace 会标记 `tokens_estimated`。
- **Docker 采集器没有事件**：确认容器启动时带 `--label modelguard.session=<id>`，且采集器与 Docker daemon 在同一用户权限下。
- **审计发现过多 / 过少**：规则与放行主机集中在 `backend/app/services/audit_rules.py`，可按团队基线调整。
- **控制台跨域**：开发模式下 Vite 代理 `/api`、`/v1`；若单独部署前端域名，请设置 `MODELGUARD_CORS_ORIGINS`。
