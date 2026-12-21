# 模型网关 Provider 接入指南

本文对应模型网关可用性改造第一阶段：预设接入、真实推理测试、模型发现与严格路由。目标是让新用户不读源码，也能在控制台把真实 OpenAI-compatible Provider 接进来并验证可用。

## 1. 支持范围

当前 Provider 类型：

- `openai`：任何实现 `GET {base_url}/models` 与 `POST {base_url}/chat/completions` 的 OpenAI-compatible 服务，使用 `Authorization: Bearer <api_key>`（无 key 时可不带）。
- `anthropic`：Anthropic Messages API 兼容服务，使用 `x-api-key` + `anthropic-version: 2023-06-01`，调用 `POST {base_url}/v1/messages`，模型发现尝试 `GET {base_url}/v1/models`。支持官方 Anthropic 与 DeepSeek 的 `https://api.deepseek.com/anthropic` 端点。
- `mock`：内置确定性 Mock Target，用于离线演示与评测，不代表真实模型。

网关对外始终暴露 OpenAI 兼容的 `/v1/chat/completions` 与 `/v1/models`；`anthropic` 上游的请求、响应、工具调用、SSE 流式与 usage 由 `services/anthropic_adapter.py` 双向转换。

内置预设（`GET /api/providers/presets`）：OpenAI、DeepSeek（OpenAI API，`https://api.deepseek.com`）、DeepSeek（Anthropic API，`https://api.deepseek.com/anthropic`）、Anthropic、阿里云百炼（通义千问兼容模式）、Moonshot、智谱、SiliconFlow、OpenRouter、Ollama、vLLM、LiteLLM、Custom。

尚未原生支持：Azure OpenAI（`api-key` + `api-version` + deployment 路径）、Gemini 原生接口、`/v1/responses`、embeddings、rerank、图片/音频端点。这些能力可先通过 LiteLLM、OpenRouter 等兼容层接入，或等待后续适配器阶段。

## 2. 控制台接入流程

1. **Model gateway → Add provider**
2. 选择 **Provider preset**，自动填入 Base URL 与示例模型，可按需修改。
3. 填写 API key（本地 Ollama / vLLM 可留空；服务端使用 Fernet 加密保存）。
4. 点击 **Test connection**：
   - 第 1 步：模型发现。OpenAI 调用 `GET {base_url}/models`；Anthropic 尝试 `GET {base_url}/v1/models`（DeepSeek 的 Anthropic 端点返回 404，界面会提示不可用并继续使用已声明模型）。
   - 第 2 步：使用第一个声明模型（没有声明时自动从发现结果中挑选聊天模型）发起真实最小对话请求（OpenAI `/chat/completions` 或 Anthropic `/v1/messages`），校验返回内容，记录延迟、回复预览与 usage。推理模型不支持 `max_tokens` / `temperature` 时（OpenAI 路径）自动简化参数重试一次。
   - 可选勾选 **Also test streaming**，再发起一次 SSE 请求，记录首 token 时间并确认收到 `data:` 块；Anthropic 路径会把 `message_start` / `content_block_delta` 等事件转成 OpenAI chunk 验证。
   - 草稿测试不会写入数据库；编辑已有 Provider 且 API key 留空时，服务端会复用已保存的加密密钥测试当前草稿的 Base URL / 模型。
5. 如果发现模型列表，点击 **Use discovered models** 填入模型。模型字段支持逗号或换行分隔，后端会去重并限制最多 200 个。
6. 保存后可在 Provider 卡片上：
   - **Test**：对已保存配置执行同样的真实探测（不使用流式检查，除非 API 显式传 `{"stream": true}`）。
   - **Sync models**：调用 `POST /api/providers/{id}/sync-models`，用上游 `/models` 结果替换本地模型列表；发现失败或返回空列表时保留原列表。

## 3. 路由规则与严格模式

1. `provider-name/model` 显式路由：前缀匹配启用 Provider 名称，剩余部分作为上游模型名。
2. 声明模型匹配：模型名出现在某个启用 Provider 的 `models` 中；真实 Provider 优先于 Mock。
3. 显式透传：Provider `options.accept_any_model=true` 时，未声明的模型名会透传给第一个启用且开启该选项的真实 Provider。
4. `MODELGUARD_MOCK_FALLBACK=true` 且存在 Mock Provider 时，未匹配模型落到 Mock。**默认值为 `false`**。
5. 其余情况返回 `404`，不再根据“只有一个真实 Provider”猜测路由。

生产环境不要开启 `accept_any_model` 与 `mock_fallback`，除非明确需要兼容动态模型名或本地演示。

### 网关错误格式

`/v1/*` 下的 HTTP 错误统一为：

```json
{
  "error": {
    "message": "No provider is configured to serve model 'typo-model'...",
    "type": "not_found_error",
    "code": 404
  },
  "detail": "No provider is configured to serve model 'typo-model'..."
}
```

`detail` 为兼容旧客户端保留；标准 OpenAI SDK 读取 `error`。

## 4. API 示例

### 列出预设

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/providers/presets | ConvertTo-Json -Depth 6
```

### 保存前测试草稿

```powershell
$body = @{
  kind = "openai"
  base_url = "https://api.deepseek.com/v1"
  api_key = "sk-..."
  models = @("deepseek-chat")
  stream = $true
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/providers/test-connection `
  -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 8
```

返回示例（字段简化）：

```json
{
  "ok": true,
  "status_code": 200,
  "latency_ms": 1840,
  "models": ["deepseek-chat", "deepseek-reasoner"],
  "model_tested": "deepseek-chat",
  "detail": "",
  "steps": [
    {"name": "models", "ok": true, "status_code": 200, "latency_ms": 210, "detail": "", "models_count": 2},
    {"name": "chat", "ok": true, "status_code": 200, "latency_ms": 1410, "detail": "", "model": "deepseek-chat", "reply_preview": "OK"},
    {"name": "stream", "ok": true, "status_code": 200, "latency_ms": 220, "detail": "", "model": "deepseek-chat", "first_token_ms": 190}
  ]
}
```

### 创建 Provider 并同步模型

```powershell
$provider = @{
  name = "deepseek-prod"
  kind = "openai"
  base_url = "https://api.deepseek.com/v1"
  api_key = "sk-..."
  models = @("deepseek-chat")
  enabled = $true
} | ConvertTo-Json
$created = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/providers `
  -ContentType "application/json" -Body $provider
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/providers/$($created.id)/sync-models" |
  ConvertTo-Json -Depth 6
```

### 发起网关请求

```powershell
$key = Get-Content backend\data\gateway_key.txt -Raw
$chat = @{
  model = "deepseek-prod/deepseek-chat"
  messages = @(@{ role = "user"; content = "Reply with OK." })
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/chat/completions `
  -Headers @{ Authorization = "Bearer $($key.Trim())" } `
  -ContentType "application/json" -Body $chat | ConvertTo-Json -Depth 8
```

### 使用 DeepSeek Anthropic API

```powershell
$body = @{
  name = "deepseek-anthropic"
  kind = "anthropic"
  base_url = "https://api.deepseek.com/anthropic"
  api_key = "sk-..."
  models = @("deepseek-chat", "deepseek-reasoner")
  enabled = $true
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/providers `
  -ContentType "application/json" -Body $body
```

DeepSeek 的 Anthropic 端点没有 `/v1/models`，不要对它执行模型同步；保留声明的 `models` 即可。网关调用方式与 OpenAI 上游完全一致：

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/chat/completions `
  -Headers @{ Authorization = "Bearer $($key.Trim())" } `
  -ContentType "application/json" -Body (@{
    model = "deepseek-anthropic/deepseek-chat"
    messages = @(@{ role = "user"; content = "Reply with OK." })
  } | ConvertTo-Json -Depth 5)
```

## 5. 边界与下一步

本阶段未包含：

- 原生 Azure OpenAI / Gemini 协议适配与 `/v1/responses`、embeddings 等端点；
- 自动重试、备用模型 Fallback 链、熔断、按 Key/模型的速率限制、预算与配额；
- Provider 出站网段白名单（当前仅校验 `http(s)`、禁止内嵌凭据与 URL fragment）；
- Provider 多密钥轮换、控制台 RBAC/SSO 与审计。

这些属于后续稳定性与生产化阶段。
