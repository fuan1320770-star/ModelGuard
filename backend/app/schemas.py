from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class ProviderCreate(BaseModel):
    name: str = Field(min_length=2, max_length=80, pattern=r"^[a-zA-Z0-9._-]+$")
    kind: Literal["openai", "mock"] = "openai"
    base_url: str | None = None
    api_key: str | None = None
    models: list[str] = Field(default_factory=list)
    options: dict[str, Any] = Field(default_factory=dict)
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0
    enabled: bool = True


class ProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80, pattern=r"^[a-zA-Z0-9._-]+$")
    base_url: str | None = None
    api_key: str | None = None
    clear_api_key: bool = False
    models: list[str] | None = None
    options: dict[str, Any] | None = None
    input_cost_per_1m: float | None = None
    output_cost_per_1m: float | None = None
    enabled: bool | None = None


class KeyCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)


class EvalCaseIn(BaseModel):
    id: str | None = None
    name: str = ""
    input: str = Field(min_length=1)
    expected: str = ""
    expected_keywords: list[str] = Field(default_factory=list)
    category: str = "general"


class DatasetCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    description: str = ""
    cases: list[EvalCaseIn] = Field(min_length=1)

    @field_validator("cases")
    @classmethod
    def _unique_inputs(cls, cases: list[EvalCaseIn]) -> list[EvalCaseIn]:
        if len(cases) > 200:
            raise ValueError("A dataset can contain at most 200 cases")
        return cases


class EvalRunCreate(BaseModel):
    dataset_id: str
    provider_id: str
    model: str
    judge_mode: Literal["heuristic", "llm"] = "heuristic"
    judge_provider_id: str | None = None
    judge_model: str | None = None


class ProbeRunCreate(BaseModel):
    suite: str = "core"
    provider_id: str
    model: str


class AuditEventIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=120)
    type: str = Field(min_length=1, max_length=60)
    ts: str | None = None
    source: str = "agent"
    actor: str | None = None
    target: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    severity: str = "info"
    agent: str | None = None
    status: str | None = None


class AuditEventsIn(BaseModel):
    events: list[AuditEventIn] = Field(min_length=1, max_length=500)


class DemoSeedIn(BaseModel):
    force: bool = False


class SubscriptionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    channel: Literal["feishu_webhook", "feishu_chat"] = "feishu_webhook"
    target: str = Field(min_length=1, max_length=1000)
    secret: str | None = Field(default=None, max_length=500)
    event_types: list[str] = Field(default_factory=lambda: ["trace.error", "security.*"])
    min_severity: Literal["critical", "high", "medium", "low", "info"] = "medium"
    enabled: bool = True


class SubscriptionUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    channel: Literal["feishu_webhook", "feishu_chat"] | None = None
    target: str | None = Field(default=None, min_length=1, max_length=1000)
    secret: str | None = Field(default=None, max_length=500)
    clear_secret: bool = False
    event_types: list[str] | None = None
    min_severity: Literal["critical", "high", "medium", "low", "info"] | None = None
    enabled: bool | None = None
