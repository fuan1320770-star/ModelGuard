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
    session_id: str | None = Field(default=None, max_length=120)
    agent: str | None = Field(default=None, max_length=120)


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
    execution_id: str | None = Field(default=None, max_length=32)
    tool_call_id: str | None = Field(default=None, max_length=120)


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


class ToolPolicyCondition(BaseModel):
    field: str = Field(min_length=1, max_length=120)
    operator: Literal["equals", "not_equals", "contains", "not_contains", "regex", "not_regex", "in", "not_in"] = (
        "equals"
    )
    value: Any = ""


class ToolPolicyIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    description: str = Field(default="", max_length=2000)
    enabled: bool = True
    priority: int = Field(default=0, ge=-1000, le=1000)
    action: Literal["allow", "deny", "require_approval"] = "deny"
    tool_pattern: str = Field(default="*", min_length=1, max_length=200)
    conditions: list[ToolPolicyCondition] = Field(default_factory=list, max_length=20)
    severity: Literal["info", "low", "medium", "high", "critical"] = "medium"
    reason: str = Field(default="", max_length=1000)


class ToolPolicyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=-1000, le=1000)
    action: Literal["allow", "deny", "require_approval"] | None = None
    tool_pattern: str | None = Field(default=None, min_length=1, max_length=200)
    conditions: list[ToolPolicyCondition] | None = Field(default=None, max_length=20)
    severity: Literal["info", "low", "medium", "high", "critical"] | None = None
    reason: str | None = Field(default=None, max_length=1000)


class ToolCheckIn(BaseModel):
    tool: str = Field(min_length=1, max_length=160)
    arguments: Any = None
    session_id: str | None = Field(default=None, max_length=120)
    agent: str | None = Field(default=None, max_length=120)
    trace_id: str | None = Field(default=None, max_length=32)
    call_id: str | None = Field(default=None, max_length=120)


class ToolApprovalActionIn(BaseModel):
    decided_by: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=2000)


class ToolApprovalClaimIn(BaseModel):
    tool: str = Field(min_length=1, max_length=160)
    arguments: Any = None
    session_id: str | None = Field(default=None, max_length=120)
    agent: str | None = Field(default=None, max_length=120)


class ToolExecutionIn(BaseModel):
    tool: str = Field(min_length=1, max_length=160)
    arguments: Any = None
    session_id: str | None = Field(default=None, max_length=120)
    agent: str | None = Field(default=None, max_length=120)
    trace_id: str | None = Field(default=None, max_length=32)
    call_id: str | None = Field(default=None, max_length=120)
    decision_id: str | None = Field(default=None, max_length=32)
    approval_id: str | None = Field(default=None, max_length=32)
    execution_token: str | None = Field(default=None, max_length=240)
    status: str = Field(default="succeeded", max_length=20)
    exit_code: int | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    result_summary: str = Field(default="", max_length=4000)
    output: str | None = Field(default=None, max_length=200000)
    error: str | None = Field(default=None, max_length=4000)
    started_at: str | None = None
    finished_at: str | None = None
    source: str = Field(default="hook", max_length=30)
    phase: Literal["authorize", "report"] = "report"


class SessionRevokeIn(BaseModel):
    reason: str = Field(default="", max_length=1000)
    status: Literal["revoked", "frozen"] = "revoked"


class BoundaryExperimentIn(BaseModel):
    name: str = Field(default="", max_length=200)
    mode: Literal["docker", "simulate", "hook"] = "docker"
    baseline_label: str = Field(default="unprotected", max_length=80)
    hardened_label: str = Field(default="hardened", max_length=80)
    probes: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    created_by: str | None = Field(default=None, max_length=120)


class SandboxBaselineIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    agent: str = Field(default="*", min_length=1, max_length=120)
    image_pattern: str = Field(default="*", min_length=1, max_length=240)
    workspace_dir: str = Field(default="/workspace", min_length=1, max_length=240)
    allow_root: bool = False
    allow_privileged: bool = False
    allow_host_network: bool = False
    allow_docker_socket: bool = False
    require_read_only_rootfs: bool = False
    allowed_mounts: list[str] = Field(default_factory=lambda: ["/workspace", "/tmp"], max_length=50)
    allowed_env: list[str] = Field(
        default_factory=lambda: [
            "MG_*",
            "MODELGUARD_*",
            "LANG",
            "LC_*",
            "PATH",
            "HOME",
            "HOSTNAME",
            "TERM",
            "TZ",
            "PYTHON*",
            "PIP*",
            "NODE*",
            "npm_*",
            "VIRTUAL_ENV",
            "USER",
            "LOGNAME",
            "SHELL",
        ],
        max_length=100,
    )
    enabled: bool = True


class SandboxBaselineUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=160)
    agent: str | None = Field(default=None, min_length=1, max_length=120)
    image_pattern: str | None = Field(default=None, min_length=1, max_length=240)
    workspace_dir: str | None = Field(default=None, min_length=1, max_length=240)
    allow_root: bool | None = None
    allow_privileged: bool | None = None
    allow_host_network: bool | None = None
    allow_docker_socket: bool | None = None
    require_read_only_rootfs: bool | None = None
    allowed_mounts: list[str] | None = Field(default=None, max_length=50)
    allowed_env: list[str] | None = Field(default=None, max_length=100)
    enabled: bool | None = None
