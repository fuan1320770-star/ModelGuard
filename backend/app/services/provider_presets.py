from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: str
    description: str
    kind: str = "openai"
    base_url: str = ""
    models: tuple[str, ...] = ()
    requires_api_key: bool = True
    local: bool = False
    docs_url: str = ""
    note: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "kind": self.kind,
            "base_url": self.base_url,
            "models": list(self.models),
            "requires_api_key": self.requires_api_key,
            "local": self.local,
            "docs_url": self.docs_url,
            "note": self.note,
        }


PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="openai",
        label="OpenAI",
        description="Official OpenAI API",
        base_url="https://api.openai.com/v1",
        models=("gpt-4.1-mini", "gpt-4o-mini"),
        docs_url="https://platform.openai.com/docs",
    ),
    ProviderPreset(
        id="deepseek",
        label="DeepSeek (OpenAI API)",
        description="DeepSeek OpenAI-compatible API",
        base_url="https://api.deepseek.com",
        models=("deepseek-chat", "deepseek-reasoner"),
        docs_url="https://api-docs.deepseek.com",
    ),
    ProviderPreset(
        id="deepseek-anthropic",
        label="DeepSeek (Anthropic API)",
        description="DeepSeek Anthropic Messages-compatible endpoint",
        kind="anthropic",
        base_url="https://api.deepseek.com/anthropic",
        models=("deepseek-chat", "deepseek-reasoner"),
        docs_url="https://api-docs.deepseek.com",
        note="DeepSeek does not expose /v1/models on this endpoint; keep the declared models.",
    ),
    ProviderPreset(
        id="anthropic",
        label="Anthropic",
        description="Official Anthropic Messages API",
        kind="anthropic",
        base_url="https://api.anthropic.com",
        models=("claude-sonnet-5-5", "claude-haiku-5-5"),
        docs_url="https://docs.anthropic.com/en/api/messages",
    ),
    ProviderPreset(
        id="dashscope",
        label="Alibaba Cloud Model Studio (Qwen)",
        description="DashScope OpenAI-compatible mode",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        models=("qwen-plus", "qwen-max"),
        docs_url="https://help.aliyun.com/zh/model-studio/",
    ),
    ProviderPreset(
        id="moonshot",
        label="Moonshot (Kimi)",
        description="Moonshot OpenAI-compatible API",
        base_url="https://api.moonshot.cn/v1",
        models=("moonshot-v1-8k",),
        docs_url="https://platform.moonshot.cn/docs",
    ),
    ProviderPreset(
        id="zhipu",
        label="Zhipu AI (GLM)",
        description="Zhipu OpenAI-compatible API",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        models=("glm-4-flash", "glm-4-plus"),
        docs_url="https://open.bigmodel.cn/dev/api",
    ),
    ProviderPreset(
        id="siliconflow",
        label="SiliconFlow",
        description="Hosted open-weight models",
        base_url="https://api.siliconflow.cn/v1",
        models=("deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct"),
        docs_url="https://docs.siliconflow.cn",
    ),
    ProviderPreset(
        id="openrouter",
        label="OpenRouter",
        description="Multi-vendor OpenAI-compatible router",
        base_url="https://openrouter.ai/api/v1",
        models=("openai/gpt-4.1-mini",),
        docs_url="https://openrouter.ai/docs",
    ),
    ProviderPreset(
        id="ollama",
        label="Ollama",
        description="Local Ollama server",
        base_url="http://127.0.0.1:11434/v1",
        models=("qwen2.5:7b",),
        requires_api_key=False,
        local=True,
        docs_url="https://ollama.com/blog/openai-compatibility",
    ),
    ProviderPreset(
        id="vllm",
        label="vLLM",
        description="Self-hosted vLLM server",
        base_url="http://127.0.0.1:8001/v1",
        models=("Qwen/Qwen2.5-Coder-32B-Instruct",),
        requires_api_key=False,
        local=True,
        note="vLLM defaults to port 8000, which ModelGuard also uses locally; run vLLM on 8001 or adjust the URL.",
        docs_url="https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html",
    ),
    ProviderPreset(
        id="litellm",
        label="LiteLLM",
        description="LiteLLM proxy as an upstream adapter",
        base_url="http://127.0.0.1:4000/v1",
        models=("gpt-4.1-mini",),
        requires_api_key=False,
        local=True,
        docs_url="https://docs.litellm.ai/docs/providers/openai_compatible",
    ),
    ProviderPreset(
        id="custom",
        label="Custom OpenAI-compatible",
        description="Any endpoint implementing /models and /chat/completions",
        requires_api_key=False,
        note="Declare at least one model, or enable 'Allow undeclared models' for pass-through routing.",
    ),
)


def list_provider_presets() -> list[dict[str, Any]]:
    return [preset.public() for preset in PROVIDER_PRESETS]


def get_provider_preset(preset_id: str) -> ProviderPreset | None:
    return next((preset for preset in PROVIDER_PRESETS if preset.id == preset_id), None)
