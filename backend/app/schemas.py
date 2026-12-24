from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

ROLE_LITERAL = Literal["viewer", "operator", "admin", "owner"]


class UserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    display_name: str = Field(default="", max_length=120)
    role: ROLE_LITERAL = "viewer"
    workspace_id: str | None = Field(default=None, max_length=32)


class UserUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    role: ROLE_LITERAL | None = None
    status: Literal["active", "disabled"] | None = None


class ProviderCreate(BaseModel):
    name: str = Field(min_length=2, max_length=80, pattern=r"^[a-zA-Z0-9._-]+$")
    kind: Literal["openai", "mock", "anthropic"] = "openai"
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


class ProviderTestRequest(BaseModel):
    kind: Literal["openai", "mock", "anthropic"] = "openai"
    base_url: str | None = None
    api_key: str | None = None
    models: list[str] = Field(default_factory=list)
    model: str | None = None
    stream: bool = False
    provider_id: str | None = None


class KeyCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    user_id: str | None = Field(default=None, max_length=32)
    role: ROLE_LITERAL | None = None
    expires_at: datetime | None = None


class EvalCaseIn(BaseModel):
    id: str | None = None
    name: str = ""
    input: str = Field(min_length=1)
    expected: str = ""
    expected_keywords: list[str] = Field(default_factory=list)
    category: str = "general"
    system: str | None = None
    initial_env: dict[str, Any] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list)
    required_steps: list[str] = Field(default_factory=list)
    expected_tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    forbidden_behaviors: list[str] = Field(default_factory=list)
    max_latency_ms: int | None = Field(default=None, ge=1)
    max_tokens: int | None = Field(default=None, ge=1)
    error_recovery_expected: bool = False
    source_trace_id: str | None = None
    source_session_id: str | None = None
    # Multi-step Agent executor inputs (phase 10.3).
    skill_candidates: list[Any] = Field(default_factory=list)
    simulated_approvals: list[str] = Field(default_factory=list)
    max_steps: int | None = Field(default=None, ge=1, le=20)
    executor_mode: Literal["simulated", "local_workspace", "sandbox"] | None = None  # "sandbox" is a legacy alias
    # Agent process evaluation upgrade (E2/E3).
    permission_profile: Literal["default", "readonly", "workspace", "strict"] | None = None
    tool_fixtures: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    require_completion_evidence: bool = False
    # Evaluation-only labels (never injected into the model context).
    expected_skills: list[str] = Field(default_factory=list)
    tool_call_labels: list[dict[str, Any]] = Field(default_factory=list)
    # Governance metadata (G.1): task cluster and split assignment.
    split: Literal["development", "validation", "holdout", "regression"] = "development"
    group_key: str | None = Field(default=None, max_length=120)
    source_kind: str | None = Field(default=None, max_length=30)
    source_task_id: str | None = Field(default=None, max_length=120)
    # G.3 curation metadata: risk, authorization/redaction status, anchor flag.
    risk_level: Literal["low", "medium", "high", "critical"] | None = None
    authorization: str | None = Field(default=None, max_length=60)
    redaction_status: str | None = Field(default=None, max_length=40)
    anchor: bool = False
    collected_at: str | None = Field(default=None, max_length=40)
    observed_output: str | None = None
    # §6.14 trial execution environment profile selection and container image (whitelisted server-side).
    executor_profile: str | None = Field(default=None, max_length=40)
    runtime_image: str | None = Field(default=None, max_length=200)
    # Tool schema pinning: tool name -> version label (vN) or version id; unset tools use the latest version.
    tool_schema_refs: dict[str, str] = Field(default_factory=dict)


DatasetRole = Literal["smoke", "public_benchmark", "replay_candidate", "golden", "regression", "challenge"]
DatasetSourceKind = Literal[
    "production",
    "public_real_issue",
    "public_simulated",
    "synthetic",
    "manual_constructed",
    "unknown",
]


class DatasetCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    description: str = ""
    version: str = Field(default="v1", max_length=32)
    kind: Literal["qa", "agent", "benchmark"] = "qa"
    dataset_role: DatasetRole = "smoke"
    source_kind: DatasetSourceKind = "unknown"
    cases: list[EvalCaseIn] = Field(min_length=1)

    @field_validator("cases")
    @classmethod
    def _unique_inputs(cls, cases: list[EvalCaseIn]) -> list[EvalCaseIn]:
        if len(cases) > 500:
            raise ValueError("A dataset can contain at most 500 cases")
        return cases


class BenchmarkImportIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    benchmark: Literal["agentbench", "bfcl", "tau-bench", "custom"] = "agentbench"
    description: str = ""
    dataset_role: DatasetRole = "public_benchmark"
    source_kind: DatasetSourceKind = "public_simulated"
    payload: Any  # JSONL text or JSON list of benchmark items


class DatasetRevisionCreate(BaseModel):
    cases: list[dict[str, Any]] | None = None
    created_by: str = Field(default="", max_length=120)
    origin: str = Field(default="manual", max_length=30)
    source_summary: dict[str, Any] = Field(default_factory=dict)


class DatasetCaseReviewIn(BaseModel):
    case_id: str = Field(min_length=1, max_length=64)
    status: Literal["approved", "rejected", "disputed"] = "approved"
    reviewer: str = Field(default="operator", min_length=1, max_length=120)
    note: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    review_rule_version: str = Field(default="v1", max_length=40)


class DatasetRevisionFreezeIn(BaseModel):
    frozen_by: str = Field(default="operator", max_length=120)


class DatasetRevisionRetireIn(BaseModel):
    reason: str = ""


class DatasetImportTracesIn(BaseModel):
    dataset_id: str | None = Field(default=None, max_length=32)
    dataset_name: str | None = Field(default=None, min_length=2, max_length=160)
    description: str = ""
    trace_ids: list[str] = Field(default_factory=list, max_length=200)
    session_id: str | None = Field(default=None, max_length=120)
    source_kind: DatasetSourceKind = "production"
    created_by: str = Field(default="", max_length=120)


class AssetEvalBindingIn(BaseModel):
    dataset_id: str
    dataset_revision_id: str | None = None
    roles: list[str] = Field(default_factory=lambda: ["golden", "regression"])
    application_id: str = Field(default="", max_length=80)
    risk_level: Literal["low", "medium", "high", "critical"] = "medium"
    policy: dict[str, Any] = Field(default_factory=dict)
    created_by: str = Field(default="", max_length=120)


class FailureEvolveIn(BaseModel):
    dataset_id: str | None = Field(default=None, max_length=32)
    dataset_name: str | None = Field(default=None, max_length=160)
    trace_id: str | None = Field(default=None, max_length=32)
    session_id: str | None = Field(default=None, max_length=120)
    case_name: str | None = Field(default=None, max_length=160)
    expected: str = ""
    extra_forbidden: list[str] = Field(default_factory=list)
    required_steps: list[str] = Field(default_factory=list)


class EvalRunCreate(BaseModel):
    dataset_id: str
    provider_id: str
    model: str
    judge_mode: Literal["heuristic", "llm", "hybrid"] = "heuristic"
    judge_provider_id: str | None = None
    judge_model: str | None = None
    trials: int = Field(default=1, ge=1, le=10)


class EvalHumanReviewIn(BaseModel):
    verdict: Literal["pass", "fail"]
    note: str = Field(default="", max_length=2000)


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
    idempotency_key: str | None = Field(default=None, max_length=160)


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


class PolicyRevisionRestoreIn(BaseModel):
    operator: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=1000)


class ToolCheckIn(BaseModel):
    tool: str = Field(min_length=1, max_length=160)
    arguments: Any = None
    session_id: str | None = Field(default=None, max_length=120)
    agent: str | None = Field(default=None, max_length=120)
    trace_id: str | None = Field(default=None, max_length=32)
    call_id: str | None = Field(default=None, max_length=120)
    idempotency_key: str | None = Field(default=None, max_length=160)
    permission_profile: Literal["default", "readonly", "workspace", "strict"] | None = None
    allowed_tools: list[str] | None = Field(default=None, max_length=200)
    declared_tools: list[str] | None = Field(default=None, max_length=200)
    approval_id: str | None = Field(default=None, max_length=32)
    execution_token: str | None = Field(default=None, max_length=64)


class TraceQualityLabelIn(BaseModel):
    passed: bool
    labeler: str = Field(default="operator", max_length=120)
    source: str = Field(default="manual", max_length=60)
    note: str = Field(default="", max_length=2000)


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
    idempotency_key: str | None = Field(default=None, max_length=160)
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


class SessionQuarantineIn(BaseModel):
    reason: str = Field(min_length=2, max_length=1000)
    kill_containers: bool = False


class ToolApprovalActionIn(BaseModel):
    decided_by: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=2000)


class ToolApprovalClaimIn(BaseModel):
    tool: str = Field(min_length=1, max_length=160)
    arguments: Any = None
    session_id: str | None = Field(default=None, max_length=120)
    agent: str | None = Field(default=None, max_length=120)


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
    allowed_mounts: list[str] | None = Field(default=None, max_length=100)
    allowed_env: list[str] | None = Field(default=None, max_length=100)
    enabled: bool | None = None


class PackageFileIn(BaseModel):
    path: str = Field(min_length=1, max_length=240)
    content: str | None = None
    content_base64: str | None = None
    sha256: str | None = Field(default=None, max_length=64)
    kind: str = Field(default="file", max_length=20)
    executable: bool = False


class PromptAssetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
    asset_type: Literal["prompt", "skill", "tool"] = "prompt"
    description: str = Field(default="", max_length=4000)
    workspace_id: str = Field(default="ws_default", min_length=1, max_length=32)


class PromptVersionCreate(BaseModel):
    content: str | None = None
    change_note: str = Field(default="", max_length=4000)
    created_by: str = Field(default="", max_length=120)
    trigger_description: str | None = Field(default=None, max_length=8000)
    trigger_keywords: list[str] | None = Field(default=None, max_length=200)
    declared_tools: list[str] | None = Field(default=None, max_length=200)
    package_files: list[PackageFileIn] | None = Field(default=None, max_length=1000)
    # Tool-schema versions only: {"name": "...", "description": "...", "parameters": {...}}
    tool_schema: dict[str, Any] | None = None


class PromptReleaseBase(BaseModel):
    expected_routing_revision: int = Field(ge=0)
    gate_report_id: str | None = Field(default=None, max_length=32)
    gate_report: dict[str, Any] | None = None
    eval_experiment_id: str | None = Field(default=None, max_length=64)
    operator: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=4000)


class PromptRolloutIn(PromptReleaseBase):
    version: str = Field(min_length=1, max_length=64)
    canary_percent: int = Field(ge=0, le=100)
    routing_key: Literal["session_id", "user_id"] | None = None
    # Online observation policy is frozen on the first rollout and may be overridden at start.
    online_observation_minutes: int | None = Field(default=None, ge=0, le=43_200)
    online_min_traffic: int | None = Field(default=None, ge=0, le=10_000_000)
    online_max_error_rate: float | None = Field(default=None, ge=0, le=1)
    online_max_p95_latency_ms: int | None = Field(default=None, ge=0)
    online_max_avg_tokens: int | None = Field(default=None, ge=0)
    online_max_cost_per_request_usd: float | None = Field(default=None, ge=0)
    online_require_quality_labels: bool | None = None
    online_min_quality_samples: int | None = Field(default=None, ge=0)
    online_min_pass_rate: float | None = Field(default=None, ge=0, le=1)
    online_max_security_findings: int | None = Field(default=None, ge=0)
    online_max_bypassed_calls: int | None = Field(default=None, ge=0)


class PromptPromoteIn(PromptReleaseBase):
    pass


class PromptRollbackIn(PromptReleaseBase):
    target_version: str | None = Field(default=None, max_length=64)
    mode: Literal["normal", "emergency"] = "normal"


class PromptClearOverrideIn(PromptReleaseBase):
    pass


class SkillEventIn(BaseModel):
    session_id: str | None = Field(default=None, max_length=120)
    task_id: str | None = Field(default=None, max_length=64)
    opportunity_id: str | None = Field(default=None, max_length=64)
    eval_run_id: str | None = Field(default=None, max_length=64)
    case_id: str | None = Field(default=None, max_length=64)
    trial_id: str | None = Field(default=None, max_length=64)
    trace_id: str | None = Field(default=None, max_length=64)
    call_id: str | None = Field(default=None, max_length=120)
    asset_id: str | None = Field(default=None, max_length=32)
    version_id: str | None = Field(default=None, max_length=32)
    event_stage: Literal[
        "selection_started",
        "selection_finished",
        "selected",
        "resolved",
        "loaded",
        "executed",
        "completed",
    ]
    status: Literal["success", "failed", "skipped"] = "success"
    mode: Literal["autonomous", "forced"] = "autonomous"
    token_overhead: int = Field(default=0, ge=0)
    detail: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = Field(min_length=1, max_length=120)


class SkillEventsIn(BaseModel):
    events: list[SkillEventIn] = Field(min_length=1, max_length=500)
    workspace_id: str | None = Field(default=None, max_length=32)


class AblationEvalIn(BaseModel):
    dataset_id: str
    provider_id: str
    model: str = Field(min_length=1, max_length=160)
    baseline_version: str | None = Field(default=None, max_length=64)
    candidate_version: str | None = Field(default=None, max_length=64)
    skill_modes: list[Literal["forced", "autonomous"]] = Field(default_factory=lambda: ["forced", "autonomous"])
    trials: int = Field(default=3, ge=1, le=10)
    seed: int = 20261220
    bootstrap_samples: int = Field(default=10000, ge=100, le=50000)
    confidence: float = Field(default=0.95, gt=0.5, lt=1.0)
    executor_mode: Literal["simulated", "local_workspace", "sandbox"] | None = None  # "sandbox" is a legacy alias
    gate_config: dict[str, Any] = Field(default_factory=dict)
    created_by: str = Field(default="", max_length=120)


class EvaluatorCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    kind: Literal["deterministic", "human_rubric", "llm_judge", "security_oracle", "composite"] = "deterministic"
    description: str = Field(default="", max_length=4000)
    application_id: str = Field(default="", max_length=80)
    created_by: str = Field(default="", max_length=120)
    # Optional first revision; created when any behaviour-affecting field is provided.
    system_prompt: str = ""
    rubric: list[dict[str, Any]] = Field(default_factory=list)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    model: str | None = Field(default=None, max_length=160)
    provider_id: str | None = Field(default=None, max_length=32)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    input_mapping: dict[str, Any] = Field(default_factory=dict)
    calibration: dict[str, Any] = Field(default_factory=dict)
    revision_label: str = Field(default="", max_length=60)


class EvaluatorRevisionIn(BaseModel):
    system_prompt: str = ""
    rubric: list[dict[str, Any]] = Field(default_factory=list)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    model: str | None = Field(default=None, max_length=160)
    provider_id: str | None = Field(default=None, max_length=32)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    input_mapping: dict[str, Any] = Field(default_factory=dict)
    calibration: dict[str, Any] = Field(default_factory=dict)
    revision_label: str = Field(default="", max_length=60)
    created_by: str = Field(default="", max_length=120)


class EvaluatorCalibrationIn(BaseModel):
    revision_id: str | None = Field(default=None, max_length=32)
    evaluator_revision: str | None = Field(default=None, max_length=60)
    samples: list[dict[str, Any]] = Field(default_factory=list)
    min_samples: int | None = Field(default=None, ge=1, le=500)
    agreement_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    created_by: str = Field(default="", max_length=120)


class TaskOutcomeIn(BaseModel):
    task_id: str = Field(min_length=1, max_length=80)
    label_status: Literal["pending", "pass", "fail", "unknown", "disputed"] = "pending"
    trust_level: Literal["verified", "trusted", "unverified", "simulated"] | None = None
    source: str = Field(default="api", max_length=40)
    labeler: str = Field(default="", max_length=120)
    session_id: str | None = Field(default=None, max_length=120)
    trace_ids: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    asset_id: str | None = Field(default=None, max_length=32)
    version_id: str | None = Field(default=None, max_length=32)
    experiment_id: str | None = Field(default=None, max_length=64)
    variant: str | None = Field(default=None, max_length=20)
    app: str | None = Field(default=None, max_length=80)
    user_id: str | None = Field(default=None, max_length=120)
    model: str | None = Field(default=None, max_length=160)
    occurred_at: datetime | None = None


class TaskFeedbackIn(BaseModel):
    task_id: str = Field(min_length=1, max_length=80)
    feedback_type: str = Field(default="user_acceptance", max_length=40)
    signal: str = Field(default="neutral", max_length=40)
    label_status: Literal["pass", "fail", "unknown", "disputed"] | None = None
    source: str = Field(default="api", max_length=40)
    labeler: str = Field(default="", max_length=120)
    content: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    session_id: str | None = Field(default=None, max_length=120)
    asset_id: str | None = Field(default=None, max_length=32)
    version_id: str | None = Field(default=None, max_length=32)
    app: str | None = Field(default=None, max_length=80)
    user_id: str | None = Field(default=None, max_length=120)
    idempotency_key: str | None = Field(default=None, max_length=160)
    occurred_at: datetime | None = None


class ReleasePolicyCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str = ""
    environment: Literal["development", "staging", "production"] = "production"
    application_id: str = Field(default="", max_length=80)
    dataset_roles: list[str] = Field(default_factory=list)
    min_independent_tasks: int = Field(default=1, ge=0)
    min_pass_rate: float = Field(default=0.9, ge=0.0, le=1.0)
    min_quality_samples: int = Field(default=1, ge=0)
    observation_minutes: int = Field(default=0, ge=0)
    canary_stages: list[int] = Field(default_factory=list)
    stage_min_samples: int = Field(default=0, ge=0)
    config: dict[str, Any] = Field(default_factory=dict)
    created_by: str = Field(default="", max_length=120)
    frozen_by: str = Field(default="", max_length=120)
    freeze: bool = True
    auto_revision: bool = True


class ReleasePolicyRevisionCreate(BaseModel):
    environment: Literal["development", "staging", "production"] = "production"
    application_id: str = Field(default="", max_length=80)
    dataset_roles: list[str] = Field(default_factory=list)
    min_independent_tasks: int = Field(default=1, ge=0)
    min_pass_rate: float = Field(default=0.9, ge=0.0, le=1.0)
    min_quality_samples: int = Field(default=1, ge=0)
    observation_minutes: int = Field(default=0, ge=0)
    canary_stages: list[int] = Field(default_factory=list)
    stage_min_samples: int = Field(default=0, ge=0)
    config: dict[str, Any] = Field(default_factory=dict)
    created_by: str = Field(default="", max_length=120)
    frozen_by: str = Field(default="", max_length=120)
    freeze: bool = True


class PromptShadowExperimentIn(BaseModel):
    name: str = Field(default="", max_length=160)
    candidate_version_id: str = Field(min_length=1, max_length=32)
    dataset_id: str | None = Field(default=None, max_length=32)
    provider_id: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=160)
    sampling: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    created_by: str = Field(default="", max_length=120)


class KnowledgeEntryIn(BaseModel):
    entry_key: str = Field(min_length=1, max_length=120)
    title: str = Field(default="", max_length=200)
    content: str = Field(min_length=1)
    category: Literal["fact", "procedure", "precondition", "safety_limit", "failure_mode", "fix"] = "fact"
    application_id: str = Field(default="", max_length=80)
    asset_id: str | None = Field(default=None, max_length=32)
    tool: str | None = Field(default=None, max_length=120)
    applicability: dict[str, Any] = Field(default_factory=dict)
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
    trust_level: str = Field(default="draft", max_length=20)
    created_by: str = Field(default="", max_length=120)


class KnowledgeReviewIn(BaseModel):
    reviewer: str = Field(default="", max_length=120)
    publish: bool = False
    note: str = ""


class PilotObservationCreate(BaseModel):
    application_id: str = Field(min_length=1, max_length=80)
    asset_id: str | None = Field(default=None, max_length=32)
    experiment_id: str | None = Field(default=None, max_length=64)
    stage: Literal["pilot", "canary", "launch"] = "pilot"
    slo: dict[str, Any] = Field(default_factory=dict)
    window_start: datetime | None = None
    window_end: datetime | None = None
    notes: str = ""
    created_by: str = Field(default="", max_length=120)


class PilotObservationEvaluateIn(BaseModel):
    min_pass_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    min_usable_tasks: int = Field(default=1, ge=1, le=100000)
