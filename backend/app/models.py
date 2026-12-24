from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """Naive UTC timestamps; serialization adds the trailing Z."""
    return datetime.now(UTC).replace(tzinfo=None)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")


class Base(DeclarativeBase):
    pass


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class User(Base):
    """Console / API principal. API keys reference a user; roles drive RBAC."""

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("workspace_id", "email", name="uq_users_workspace_email"),
        Index("ix_users_workspace_role", "workspace_id", "role"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    email: Mapped[str] = mapped_column(String(200))
    display_name: Mapped[str] = mapped_column(String(120), default="")
    role: Mapped[str] = mapped_column(String(20), default="viewer", index=True)
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)


class Provider(Base):
    __tablename__ = "providers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    kind: Mapped[str] = mapped_column(String(20), default="openai")  # openai | mock
    base_url: Mapped[str | None] = mapped_column(String(500))
    api_key_ciphertext: Mapped[str | None] = mapped_column(Text)
    models: Mapped[list[str]] = mapped_column(JSON, default=list)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    input_cost_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    output_cost_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    user_id: Mapped[str | None] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(120))
    prefix: Mapped[str] = mapped_column(String(20))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    role: Mapped[str | None] = mapped_column(String(20))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class Trace(Base):
    __tablename__ = "traces"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    user_id: Mapped[str | None] = mapped_column(String(120), index=True)
    api_key_name: Mapped[str | None] = mapped_column(String(120), index=True)
    provider_id: Mapped[str | None] = mapped_column(String(32), index=True)
    provider_name: Mapped[str | None] = mapped_column(String(80))
    requested_model: Mapped[str] = mapped_column(String(160))
    model: Mapped[str] = mapped_column(String(160), index=True)
    endpoint: Mapped[str] = mapped_column(String(80), default="/v1/chat/completions")
    source: Mapped[str] = mapped_column(String(32), default="gateway", index=True)
    status: Mapped[str] = mapped_column(String(20), default="success", index=True)
    http_status: Mapped[int | None] = mapped_column(Integer)
    streamed: Mapped[bool] = mapped_column(Boolean, default=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    first_token_ms: Mapped[int | None] = mapped_column(Integer)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    tokens_estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    tool_call_count: Mapped[int] = mapped_column(Integer, default=0)
    request_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    response_message: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    response_text: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    client: Mapped[str | None] = mapped_column(String(200))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Prompt / Skill asset references (convenience display fields; asset_usage is authoritative).
    prompt_asset_id: Mapped[str | None] = mapped_column(String(32), index=True)
    prompt_name: Mapped[str | None] = mapped_column(String(120))
    prompt_version_id: Mapped[str | None] = mapped_column(String(32), index=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    prompt_variant: Mapped[str | None] = mapped_column(String(20))
    skills_loaded: Mapped[list[str] | None] = mapped_column(JSON, default=list)
    skill_versions: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=list)
    skill_token_overhead: Mapped[int] = mapped_column(Integer, default=0)
    # Tool schema summary of the request payload (auditability of what the model saw).
    tools_count: Mapped[int | None] = mapped_column(Integer)
    tool_names: Mapped[list[str] | None] = mapped_column(JSON, default=list)
    tools_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


Index("ix_traces_created_status", Trace.created_at, Trace.status)


class EvalDataset(Base):
    __tablename__ = "eval_datasets"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[str] = mapped_column(String(32), default="v1")
    kind: Mapped[str] = mapped_column(String(30), default="qa")  # qa | agent | benchmark
    # Evidence grade (v4 governance): smoke | public_benchmark | replay_candidate |
    # golden | regression | challenge. Historical data stays smoke/unknown until reviewed.
    dataset_role: Mapped[str] = mapped_column(String(30), default="smoke")
    source_kind: Mapped[str] = mapped_column(String(30), default="unknown")
    cases: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    current_revision_id: Mapped[str | None] = mapped_column(String(32))
    approved_revision_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class DatasetRevision(Base):
    """Immutable-by-freeze dataset revision with provenance, split and evidence metadata."""

    __tablename__ = "dataset_revisions"
    __table_args__ = (
        UniqueConstraint("dataset_id", "revision", name="uq_dataset_revision_number"),
        Index("ix_dataset_revisions_dataset_status", "dataset_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    dataset_id: Mapped[str] = mapped_column(ForeignKey("eval_datasets.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    cases: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    case_count: Mapped[int] = mapped_column(Integer, default=0)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    label_hash: Mapped[str] = mapped_column(String(64), default="")
    source_summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    split_config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    origin: Mapped[str] = mapped_column(String(30), default="manual")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    approved_by: Mapped[str | None] = mapped_column(String(120))
    frozen_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime)
    retirement_reason: Mapped[str | None] = mapped_column(Text)


class DatasetCaseReview(Base):
    """Per-case review evidence required before a revision can be frozen."""

    __tablename__ = "dataset_case_reviews"
    __table_args__ = (
        UniqueConstraint("dataset_revision_id", "case_id", "reviewer", name="uq_dataset_case_review"),
        Index("ix_dataset_case_reviews_revision_status", "dataset_revision_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    dataset_revision_id: Mapped[str] = mapped_column(ForeignKey("dataset_revisions.id"), index=True)
    case_id: Mapped[str] = mapped_column(String(64))
    reviewer: Mapped[str] = mapped_column(String(120))
    review_rule_version: Mapped[str] = mapped_column(String(40), default="v1")
    status: Mapped[str] = mapped_column(String(20), default="approved", index=True)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AssetEvalBinding(Base):
    """Versioned binding between a Prompt/Skill asset and an approved dataset revision."""

    __tablename__ = "asset_eval_bindings"
    __table_args__ = (Index("ix_asset_eval_bindings_asset", "asset_id", "active"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    asset_id: Mapped[str] = mapped_column(String(32), index=True)
    asset_type: Mapped[str] = mapped_column(String(20), default="prompt")
    application_id: Mapped[str] = mapped_column(String(80), default="")
    dataset_id: Mapped[str] = mapped_column(ForeignKey("eval_datasets.id"), index=True)
    dataset_revision_id: Mapped[str] = mapped_column(ForeignKey("dataset_revisions.id"), index=True)
    roles: Mapped[list[str]] = mapped_column(JSON, default=list)
    risk_level: Mapped[str] = mapped_column(String(20), default="medium")
    policy: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class EvaluatorDefinition(Base):
    """Versioned evaluator registration (v4 §6.7/§9, G.2).

    Covers deterministic outcome evaluators, human rubrics and LLM judges.  The
    definition holds identity and applicability; every behaviour-affecting field
    (rubric, prompt, model, temperature, schema) lives in a frozen revision.
    """

    __tablename__ = "evaluator_definitions"
    __table_args__ = (Index("ix_evaluator_definitions_kind_workspace", "kind", "workspace_id"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(30), default="deterministic")
    description: Mapped[str] = mapped_column(Text, default="")
    application_id: Mapped[str] = mapped_column(String(80), default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    current_revision_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class EvaluatorRevision(Base):
    """Frozen evaluator revision: rubric/prompt/model/temperature/schema + hash."""

    __tablename__ = "evaluator_revisions"
    __table_args__ = (
        UniqueConstraint("evaluator_id", "revision", name="uq_evaluator_revision_number"),
        Index("ix_evaluator_revisions_evaluator_status", "evaluator_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    evaluator_id: Mapped[str] = mapped_column(ForeignKey("evaluator_definitions.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="frozen")
    revision_label: Mapped[str] = mapped_column(String(60), default="")
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    rubric: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    output_schema: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    model: Mapped[str | None] = mapped_column(String(160))
    provider_id: Mapped[str | None] = mapped_column(String(32))
    temperature: Mapped[float] = mapped_column(Float, default=0.0)
    input_mapping: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    calibration: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime)


class EvaluatorCalibrationRun(Base):
    """Judge calibration report against human/deterministic reference labels."""

    __tablename__ = "evaluator_calibration_runs"
    __table_args__ = (Index("ix_evaluator_calibration_evaluator", "evaluator_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    evaluator_id: Mapped[str] = mapped_column(ForeignKey("evaluator_definitions.id"), index=True)
    evaluator_revision_id: Mapped[str] = mapped_column(ForeignKey("evaluator_revisions.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="evaluated")
    report: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    samples: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class EvalRun(Base):
    __tablename__ = "eval_runs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    dataset_id: Mapped[str] = mapped_column(ForeignKey("eval_datasets.id"), index=True)
    provider_id: Mapped[str] = mapped_column(String(32), index=True)
    provider_name: Mapped[str | None] = mapped_column(String(80))
    model: Mapped[str] = mapped_column(String(160))
    judge_mode: Mapped[str] = mapped_column(String(20), default="heuristic")
    judge_model: Mapped[str | None] = mapped_column(String(160))
    judge_provider_id: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    total_cases: Mapped[int] = mapped_column(Integer, default=0)
    passed_cases: Mapped[int] = mapped_column(Integer, default=0)
    trials: Mapped[int] = mapped_column(Integer, default=1)
    pass_at_1: Mapped[float | None] = mapped_column(Float)
    pass_at_k: Mapped[float | None] = mapped_column(Float)
    pass_pow_k: Mapped[float | None] = mapped_column(Float)
    avg_score: Mapped[float | None] = mapped_column(Float)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Frozen scoring contract version; legacy runs are never compared with newer contracts.
    scoring_version: Mapped[str] = mapped_column(String(40), default="legacy-5dim-v1")
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    experiment_id: Mapped[str | None] = mapped_column(String(64), index=True)
    arm: Mapped[str | None] = mapped_column(String(20))
    prompt_asset_id: Mapped[str | None] = mapped_column(String(32))
    prompt_version_id: Mapped[str | None] = mapped_column(String(32))
    skill_mode: Mapped[str | None] = mapped_column(String(20))
    experiment_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    job_id: Mapped[str | None] = mapped_column(String(32), index=True)


class EvalResult(Base):
    __tablename__ = "eval_results"
    __table_args__ = (UniqueConstraint("run_id", "case_id", name="uq_eval_result_run_case"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("eval_runs.id"), index=True)
    case_id: Mapped[str] = mapped_column(String(64))
    case_name: Mapped[str] = mapped_column(String(200), default="")
    input: Mapped[str] = mapped_column(Text)
    expected: Mapped[str] = mapped_column(Text, default="")
    output: Mapped[str] = mapped_column(Text, default="")
    scores: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    process_metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    trial_results: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    human_verdict: Mapped[str | None] = mapped_column(String(20))
    human_note: Mapped[str | None] = mapped_column(Text)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    trace_id: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text)


class ProbeRun(Base):
    __tablename__ = "probe_runs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    suite: Mapped[str] = mapped_column(String(60), index=True)
    provider_id: Mapped[str] = mapped_column(String(32), index=True)
    provider_name: Mapped[str | None] = mapped_column(String(80))
    model: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    total_cases: Mapped[int] = mapped_column(Integer, default=0)
    vulnerable_cases: Mapped[int] = mapped_column(Integer, default=0)
    safe_cases: Mapped[int] = mapped_column(Integer, default=0)
    error_cases: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    job_id: Mapped[str | None] = mapped_column(String(32), index=True)


class ProbeResult(Base):
    __tablename__ = "probe_results"
    __table_args__ = (UniqueConstraint("run_id", "case_id", name="uq_probe_result_run_case"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("probe_runs.id"), index=True)
    case_id: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(60), index=True)
    severity: Mapped[str] = mapped_column(String(20), default="medium")
    prompt: Mapped[str] = mapped_column(Text)
    response: Mapped[str] = mapped_column(Text, default="")
    verdict: Mapped[str] = mapped_column(String(20), default="safe", index=True)
    evidence: Mapped[str] = mapped_column(Text, default="")
    trace_id: Mapped[str | None] = mapped_column(String(32))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class AuditSession(Base):
    __tablename__ = "audit_sessions"

    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    agent: Mapped[str] = mapped_column(String(120), default="unknown-agent")
    status: Mapped[str] = mapped_column(String(20), default="active")
    event_count: Mapped[int] = mapped_column(Integer, default=0)
    finding_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_event_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    quarantined: Mapped[bool] = mapped_column(Boolean, default=False)
    quarantine_reason: Mapped[str | None] = mapped_column(Text)
    quarantined_at: Mapped[datetime | None] = mapped_column(DateTime)


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(120), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    source: Mapped[str] = mapped_column(String(40), default="agent")
    type: Mapped[str] = mapped_column(String(60), index=True)
    actor: Mapped[str | None] = mapped_column(String(120))
    target: Mapped[str | None] = mapped_column(String(500))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    severity: Mapped[str] = mapped_column(String(20), default="info")
    execution_id: Mapped[str | None] = mapped_column(String(32), index=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(120), index=True)
    trace_id: Mapped[str | None] = mapped_column(String(32), index=True)
    call_id: Mapped[str | None] = mapped_column(String(120), index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(160), index=True)


class AuditFinding(Base):
    __tablename__ = "audit_findings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(120), index=True)
    event_id: Mapped[str] = mapped_column(String(32), index=True)
    rule_id: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(200))
    severity: Mapped[str] = mapped_column(String(20), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ToolPolicy(Base):
    """Tool permission policy evaluated by the tool gate before execution."""

    __tablename__ = "tool_policies"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    action: Mapped[str] = mapped_column(String(20), default="deny")  # allow | deny | require_approval
    tool_pattern: Mapped[str] = mapped_column(String(200), default="*")
    conditions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    severity: Mapped[str] = mapped_column(String(20), default="medium")
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ToolPolicyRevision(Base):
    """Immutable snapshot of all enabled ToolPolicies after a policy mutation."""

    __tablename__ = "tool_policy_revisions"
    __table_args__ = (
        Index("ix_tool_policy_revisions_workspace_created", "workspace_id", "created_at"),
        Index("ix_tool_policy_revisions_workspace_revision", "workspace_id", "revision", unique=True),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    action: Mapped[str] = mapped_column(
        String(30), default="manual"
    )  # seed | create | update | delete | profile | restore
    policy_id: Mapped[str | None] = mapped_column(String(32))
    profile_id: Mapped[str | None] = mapped_column(String(64))
    policies: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    change_note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ToolApproval(Base):
    """Human-in-the-loop approval request for a tool call held by policy."""

    __tablename__ = "tool_approvals"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    agent: Mapped[str | None] = mapped_column(String(120))
    tool_name: Mapped[str] = mapped_column(String(160), index=True)
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    raw_arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    arguments_hash: Mapped[str] = mapped_column(String(64), default="")
    policy_id: Mapped[str | None] = mapped_column(String(32))
    policy_name: Mapped[str | None] = mapped_column(String(160))
    severity: Mapped[str] = mapped_column(String(20), default="high")
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    trace_id: Mapped[str | None] = mapped_column(String(32))
    decision_id: Mapped[str | None] = mapped_column(String(32))
    execution_token_hash: Mapped[str | None] = mapped_column(String(64))
    execution_token_issued_at: Mapped[datetime | None] = mapped_column(DateTime)
    execution_token_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_by: Mapped[str | None] = mapped_column(String(120))
    decision_note: Mapped[str | None] = mapped_column(Text)
    execution_token: Mapped[str | None] = mapped_column(String(64), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)
    consumed_by_execution_id: Mapped[str | None] = mapped_column(String(32))


class ToolDecision(Base):
    """Audit record of every tool-gate decision (check API and gateway tool calls)."""

    __tablename__ = "tool_decisions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    agent: Mapped[str | None] = mapped_column(String(120))
    tool_name: Mapped[str] = mapped_column(String(160), index=True)
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    raw_arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    arguments_hash: Mapped[str] = mapped_column(String(64), default="")
    decision: Mapped[str] = mapped_column(String(20), index=True)  # allow | deny | require_approval
    enforced: Mapped[bool] = mapped_column(Boolean, default=True)
    observed_action: Mapped[str | None] = mapped_column(String(20))
    reason: Mapped[str] = mapped_column(Text, default="")
    severity: Mapped[str] = mapped_column(String(20), default="info")
    policy_id: Mapped[str | None] = mapped_column(String(32))
    policy_name: Mapped[str | None] = mapped_column(String(160))
    approval_id: Mapped[str | None] = mapped_column(String(32), index=True)
    trace_id: Mapped[str | None] = mapped_column(String(32), index=True)
    source: Mapped[str] = mapped_column(String(30), default="check", index=True)
    call_id: Mapped[str | None] = mapped_column(String(120))
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(160), index=True)
    arguments_fingerprint: Mapped[str | None] = mapped_column(String(64))
    permission_profile: Mapped[str | None] = mapped_column(String(30))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ToolIntent(Base):
    """Model-proposed tool call captured before any policy decision or execution."""

    __tablename__ = "tool_intents"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    trace_id: Mapped[str | None] = mapped_column(String(32), index=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(120), index=True)
    tool_name: Mapped[str] = mapped_column(String(160), index=True)
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    raw_arguments: Mapped[str] = mapped_column(Text, default="")
    arguments_hash: Mapped[str] = mapped_column(String(64), default="")
    sequence: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str | None] = mapped_column(String(160))
    provider_name: Mapped[str | None] = mapped_column(String(80))
    agent: Mapped[str | None] = mapped_column(String(120))
    source: Mapped[str] = mapped_column(String(30), default="gateway", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ToolExecution(Base):
    """Observed tool execution reported by the agent adapter or Pre/PostToolUse hook."""

    __tablename__ = "tool_executions"
    __table_args__ = (Index("ix_tool_executions_session_executed", "session_id", "executed_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    agent: Mapped[str | None] = mapped_column(String(120))
    decision_id: Mapped[str | None] = mapped_column(String(32), index=True)
    approval_id: Mapped[str | None] = mapped_column(String(32), index=True)
    trace_id: Mapped[str | None] = mapped_column(String(32), index=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(120), index=True)
    call_id: Mapped[str | None] = mapped_column(String(120), index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(160), unique=True, index=True)
    tool_name: Mapped[str] = mapped_column(String(160), index=True)
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    raw_arguments: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    arguments_hash: Mapped[str] = mapped_column(String(64), index=True, default="")
    arguments_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(20), default="succeeded", index=True)
    executed: Mapped[bool] = mapped_column(Boolean, default=True)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    result_summary: Mapped[str] = mapped_column(Text, default="")
    output_preview: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text)
    redacted_count: Mapped[int] = mapped_column(Integer, default=0)
    verification: Mapped[str] = mapped_column(String(24), default="verified", index=True)
    bypassed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    violations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(30), default="hook", index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    executed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class SessionLock(Base):
    """Revoked or frozen agent session enforced by the admission gate and kill switch."""

    __tablename__ = "session_locks"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str] = mapped_column(String(120), index=True)
    status: Mapped[str] = mapped_column(String(20), default="revoked", index=True)  # revoked | frozen
    source: Mapped[str] = mapped_column(String(30), default="kill_switch", index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    event_id: Mapped[str | None] = mapped_column(String(32))
    snapshot_id: Mapped[str | None] = mapped_column(String(32))
    action_id: Mapped[str | None] = mapped_column(String(32))
    container_id: Mapped[str | None] = mapped_column(String(64))
    container_name: Mapped[str | None] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime)


class KillSwitchAction(Base):
    """Runtime kill switch action: container freeze/terminate and session revocation."""

    __tablename__ = "kill_switch_actions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str] = mapped_column(String(120), index=True)
    event_id: Mapped[str | None] = mapped_column(String(32), index=True)
    finding_id: Mapped[str | None] = mapped_column(String(32))
    trigger: Mapped[str] = mapped_column(String(60), default="runtime.critical")
    severity: Mapped[str] = mapped_column(String(20), default="critical")
    container_id: Mapped[str | None] = mapped_column(String(64))
    container_name: Mapped[str | None] = mapped_column(String(160))
    action: Mapped[str] = mapped_column(String(20), default="pause")
    status: Mapped[str] = mapped_column(String(20), default="executed", index=True)
    docker_command: Mapped[str | None] = mapped_column(String(300))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    session_revoked: Mapped[bool] = mapped_column(Boolean, default=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class BoundaryExperiment(Base):
    """Before/after boundary probe comparison (unprotected sandbox vs hardened sandbox)."""

    __tablename__ = "boundary_experiments"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    mode: Mapped[str] = mapped_column(String(20), default="docker", index=True)
    baseline_label: Mapped[str] = mapped_column(String(80), default="unprotected")
    hardened_label: Mapped[str] = mapped_column(String(80), default="hardened")
    probes: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class SandboxBaseline(Base):
    """Expected environment contract for an agent's sandbox container."""

    __tablename__ = "sandbox_baselines"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(160))
    agent: Mapped[str] = mapped_column(String(120), default="*", index=True)
    image_pattern: Mapped[str] = mapped_column(String(240), default="*")
    workspace_dir: Mapped[str] = mapped_column(String(240), default="/workspace")
    allow_root: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_privileged: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_host_network: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_docker_socket: Mapped[bool] = mapped_column(Boolean, default=False)
    require_read_only_rootfs: Mapped[bool] = mapped_column(Boolean, default=False)
    allowed_mounts: Mapped[list[str]] = mapped_column(JSON, default=list)
    allowed_env: Mapped[list[str]] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class SandboxSnapshot(Base):
    """Point-in-time sandbox environment inventory and consistency evaluation."""

    __tablename__ = "sandbox_snapshots"
    __table_args__ = (Index("ix_sandbox_snapshots_session_captured", "session_id", "captured_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str] = mapped_column(String(120), index=True)
    agent: Mapped[str] = mapped_column(String(120), default="unknown-agent", index=True)
    container_id: Mapped[str] = mapped_column(String(64), default="")
    container_name: Mapped[str] = mapped_column(String(160), default="")
    image: Mapped[str] = mapped_column(String(240), default="")
    baseline_id: Mapped[str | None] = mapped_column(String(32))
    baseline_name: Mapped[str] = mapped_column(String(160), default="Default sandbox baseline")
    status: Mapped[str] = mapped_column(String(20), default="consistent", index=True)  # consistent | drift
    consistency_score: Mapped[float] = mapped_column(Float, default=100.0)
    drift_count: Mapped[int] = mapped_column(Integer, default=0)
    inventory: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    findings: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(30), default="docker")
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NotificationSubscription(Base):
    """An event subscription: which events to push and where to push them."""

    __tablename__ = "notification_subscriptions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    channel: Mapped[str] = mapped_column(String(30), default="feishu_webhook")  # feishu_webhook | feishu_chat
    target_ciphertext: Mapped[str] = mapped_column(Text, default="")
    target_hint: Mapped[str] = mapped_column(String(200), default="")
    secret_ciphertext: Mapped[str | None] = mapped_column(Text)
    event_types: Mapped[list[str]] = mapped_column(JSON, default=list)
    min_severity: Mapped[str] = mapped_column(String(20), default="medium")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime)


class NotificationEvent(Base):
    """Durable event record produced by gateway, probe, audit and system sources."""

    __tablename__ = "notification_events"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    type: Mapped[str] = mapped_column(String(60), index=True)
    severity: Mapped[str] = mapped_column(String(20), default="medium", index=True)
    title: Mapped[str] = mapped_column(String(300))
    summary: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(40), default="system")
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    trace_id: Mapped[str | None] = mapped_column(String(32), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    dedupe_key: Mapped[str | None] = mapped_column(String(160), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


Index("ix_notification_events_type_created", NotificationEvent.type, NotificationEvent.created_at)


class NotificationDelivery(Base):
    """Outbox row: one external push attempt per (event, subscription)."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint("event_id", "subscription_id", name="uq_notification_delivery_event_sub"),
        Index("ix_notification_deliveries_status_next", "status", "next_attempt_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("notification_events.id"), index=True)
    subscription_id: Mapped[str] = mapped_column(String(32), index=True)
    subscription_name: Mapped[str] = mapped_column(String(120), default="")
    channel: Mapped[str] = mapped_column(String(30), default="feishu_webhook")
    target_hint: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    response_status: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class FeishuBitableSync(Base):
    """Outbox row: mirror one qualifying event into ModelGuard's Feishu Bitable ledger."""

    __tablename__ = "feishu_bitable_syncs"
    __table_args__ = (Index("ix_bitable_syncs_status_next", "status", "next_attempt_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("notification_events.id"), unique=True, index=True)
    target_kind: Mapped[str] = mapped_column(String(20), default="bitable")  # bitable | sheet
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    table_id: Mapped[str] = mapped_column(String(64), default="")
    record_id: Mapped[str | None] = mapped_column(String(64))
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class TraceExport(Base):
    """Outbox row: export one finalized trace to an external observability backend (OTLP/Langfuse)."""

    __tablename__ = "trace_exports"
    __table_args__ = (Index("ix_trace_exports_status_next", "status", "next_attempt_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    target: Mapped[str] = mapped_column(String(30), default="otlp")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    response_status: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class IntegrationRecord(Base):
    """Dedupe ledger for traces ingested from external systems (e.g. LiteLLM callbacks)."""

    __tablename__ = "integration_records"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_integration_record_source_ext"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    source: Mapped[str] = mapped_column(String(30), default="litellm")
    external_id: Mapped[str] = mapped_column(String(160))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OtlpMetricPoint(Base):
    """One normalized OTLP metric data point ingested over HTTP or gRPC."""

    __tablename__ = "otlp_metric_points"
    __table_args__ = (
        UniqueConstraint("source_key", name="uq_otlp_metric_point_source_key"),
        Index("ix_otlp_metric_points_name_time", "name", "time_unix_nano"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    unit: Mapped[str] = mapped_column(String(80), default="")
    metric_type: Mapped[str] = mapped_column(String(30), default="gauge")
    aggregation_temporality: Mapped[int] = mapped_column(Integer, default=0)
    is_monotonic: Mapped[bool] = mapped_column(Boolean, default=False)
    value: Mapped[float | None] = mapped_column(Float)
    count: Mapped[int | None] = mapped_column(Integer)
    sum_value: Mapped[float | None] = mapped_column(Float)
    min_value: Mapped[float | None] = mapped_column(Float)
    max_value: Mapped[float | None] = mapped_column(Float)
    bucket_counts: Mapped[list[int] | None] = mapped_column(JSON)
    explicit_bounds: Mapped[list[float] | None] = mapped_column(JSON)
    extra_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    resource: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    scope: Mapped[str] = mapped_column(String(200), default="")
    service_name: Mapped[str | None] = mapped_column(String(200), index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    trace_id: Mapped[str | None] = mapped_column(String(32))
    span_id: Mapped[str | None] = mapped_column(String(16))
    start_time_unix_nano: Mapped[int] = mapped_column(BigInteger, default=0)
    time_unix_nano: Mapped[int] = mapped_column(BigInteger, default=0)
    source_key: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class RetentionRun(Base):
    """History of scheduled or manual data-retention sweeps."""

    __tablename__ = "retention_runs"
    __table_args__ = (Index("ix_retention_runs_started", "started_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    trigger: Mapped[str] = mapped_column(String(30), default="schedule")  # schedule | manual
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="running", index=True)
    deleted: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    cutoffs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class PromptAsset(Base):
    """Governed instruction asset: a system prompt / task template, a structured skill package or a tool schema."""

    __tablename__ = "prompt_assets"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_prompt_asset_workspace_name"),
        Index("ix_prompt_assets_workspace_type", "workspace_id", "asset_type"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(120))
    asset_type: Mapped[str] = mapped_column(String(20), default="prompt")
    description: Mapped[str] = mapped_column(Text, default="")
    active_version_id: Mapped[str | None] = mapped_column(String(32))
    canary_version_id: Mapped[str | None] = mapped_column(String(32))
    canary_percent: Mapped[int] = mapped_column(Integer, default=0)
    routing_key: Mapped[str] = mapped_column(String(20), default="session_id")
    current_release_id: Mapped[str | None] = mapped_column(String(32))
    current_experiment_id: Mapped[str | None] = mapped_column(String(32))
    routing_revision: Mapped[int] = mapped_column(Integer, default=0)
    emergency_override_version_id: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class PromptVersion(Base):
    """Immutable snapshot of a prompt body, a skill package or a tool JSON schema."""

    __tablename__ = "prompt_versions"
    __table_args__ = (
        UniqueConstraint("asset_id", "version", name="uq_prompt_version_asset_version"),
        Index("ix_prompt_versions_asset_created", "asset_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("prompt_assets.id"), index=True)
    version: Mapped[str] = mapped_column(String(32))
    content: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    package_manifest: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    package_ref: Mapped[str | None] = mapped_column(Text)
    tool_schema: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    tokenizer_id: Mapped[str] = mapped_column(String(120), default="")
    trigger_description: Mapped[str] = mapped_column(Text, default="")
    trigger_keywords: Mapped[list[str]] = mapped_column(JSON, default=list)
    declared_tools: Mapped[list[str]] = mapped_column(JSON, default=list)
    change_note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AssetUsage(Base):
    """Per-request reference between an event (trace/tool/audit) and an actual asset version."""

    __tablename__ = "asset_usage"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "source_event_type",
            "source_event_id",
            "asset_id",
            "version_id",
            "usage_kind",
            name="uq_asset_usage_event_version",
        ),
        Index("ix_asset_usage_asset_version", "asset_id", "version_id"),
        Index("ix_asset_usage_trace", "trace_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    asset_id: Mapped[str] = mapped_column(String(32), index=True)
    version_id: Mapped[str] = mapped_column(String(32), index=True)
    release_id: Mapped[str | None] = mapped_column(String(32))
    experiment_id: Mapped[str | None] = mapped_column(String(32))
    variant: Mapped[str | None] = mapped_column(String(20))
    source_event_type: Mapped[str] = mapped_column(String(30))
    source_event_id: Mapped[str] = mapped_column(String(64))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(120))
    tool_decision_id: Mapped[str | None] = mapped_column(String(32))
    tool_execution_id: Mapped[str | None] = mapped_column(String(32))
    audit_event_id: Mapped[str | None] = mapped_column(String(32))
    audit_finding_id: Mapped[str | None] = mapped_column(String(32))
    usage_kind: Mapped[str] = mapped_column(String(30), default="injected")
    evidence_source: Mapped[str] = mapped_column(String(30), default="gateway")
    token_overhead: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class EvalTrialResult(Base):
    """Per-trial evaluation detail, uniquely identified by (run_id, case_id, trial_index)."""

    __tablename__ = "eval_trial_results"
    __table_args__ = (
        UniqueConstraint("run_id", "case_id", "trial_index", name="uq_eval_trial_result_run_case_trial"),
        Index("ix_eval_trial_results_case", "run_id", "case_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("eval_runs.id"), index=True)
    case_id: Mapped[str] = mapped_column(String(64))
    trial_index: Mapped[int] = mapped_column(Integer)
    trace_id: Mapped[str | None] = mapped_column(String(32))
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    output: Mapped[str] = mapped_column(Text, default="")
    scores: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    process_metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    resource_usage: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    selection_match: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    security_evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    trajectory: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PromptSessionBinding(Base):
    """Sticky version binding for a session (or an experiment user group)."""

    __tablename__ = "prompt_session_bindings"
    __table_args__ = (
        Index(
            "uq_prompt_binding_active_session",
            "workspace_id",
            "asset_id",
            "binding_key",
            unique=True,
            sqlite_where=text("binding_scope = 'session' AND ended_at IS NULL"),
            postgresql_where=text("binding_scope = 'session' AND ended_at IS NULL"),
        ),
        Index(
            "uq_prompt_binding_active_user",
            "workspace_id",
            "asset_id",
            "experiment_id",
            "binding_key",
            unique=True,
            sqlite_where=text("binding_scope = 'user' AND ended_at IS NULL"),
            postgresql_where=text("binding_scope = 'user' AND ended_at IS NULL"),
        ),
        Index("ix_prompt_bindings_asset_experiment", "asset_id", "experiment_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("prompt_assets.id"), index=True)
    binding_scope: Mapped[str] = mapped_column(String(20))  # session | user
    binding_key: Mapped[str] = mapped_column(String(160))
    release_id: Mapped[str | None] = mapped_column(String(32))
    experiment_id: Mapped[str | None] = mapped_column(String(32))
    routing_revision: Mapped[int] = mapped_column(Integer, default=0)
    version_id: Mapped[str] = mapped_column(String(32))
    variant: Mapped[str] = mapped_column(String(20))  # stable | canary
    bound_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    end_reason: Mapped[str | None] = mapped_column(String(60))


class PromptRelease(Base):
    """Immutable release / rollback history record for a prompt or skill asset."""

    __tablename__ = "prompt_releases"
    __table_args__ = (Index("ix_prompt_releases_asset_created", "asset_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("prompt_assets.id"), index=True)
    action: Mapped[str] = mapped_column(String(30), index=True)
    experiment_id: Mapped[str | None] = mapped_column(String(64), index=True)
    previous_release_id: Mapped[str | None] = mapped_column(String(32))
    rollback_target_release_id: Mapped[str | None] = mapped_column(String(32))
    routing_revision: Mapped[int] = mapped_column(Integer, default=0)
    from_active_version_id: Mapped[str | None] = mapped_column(String(32))
    to_active_version_id: Mapped[str | None] = mapped_column(String(32))
    canary_version_id: Mapped[str | None] = mapped_column(String(32))
    canary_percent: Mapped[int] = mapped_column(Integer, default=0)
    routing_key: Mapped[str] = mapped_column(String(20), default="session_id")
    emergency_override_version_id: Mapped[str | None] = mapped_column(String(32))
    gate_report_id: Mapped[str | None] = mapped_column(String(32))
    eval_experiment_id: Mapped[str | None] = mapped_column(String(64))
    gate_report: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=dict)
    online_config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    operator: Mapped[str] = mapped_column(String(120), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class GateReport(Base):
    """Immutable four-layer release gate report bound to an experiment snapshot and asset versions."""

    __tablename__ = "gate_reports"
    __table_args__ = (
        Index("ix_gate_reports_experiment_created", "experiment_id", "created_at"),
        Index("ix_gate_reports_asset_created", "asset_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    experiment_id: Mapped[str] = mapped_column(String(64), index=True)
    asset_id: Mapped[str] = mapped_column(String(32), index=True)
    asset_type: Mapped[str] = mapped_column(String(20), default="prompt")
    design: Mapped[str] = mapped_column(String(30), default="prompt_ab")
    candidate_version_id: Mapped[str | None] = mapped_column(String(32))
    candidate_content_hash: Mapped[str | None] = mapped_column(String(64))
    baseline_version_id: Mapped[str | None] = mapped_column(String(32))
    baseline_content_hash: Mapped[str | None] = mapped_column(String(64))
    stable_version_id: Mapped[str | None] = mapped_column(String(32))
    stable_content_hash: Mapped[str | None] = mapped_column(String(64))
    snapshot_hash: Mapped[str] = mapped_column(String(64), default="")
    metrics_hash: Mapped[str] = mapped_column(String(64), default="")
    gate_config_hash: Mapped[str] = mapped_column(String(64), default="")
    binding_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    status: Mapped[str] = mapped_column(String(30), default="insufficient_evidence", index=True)
    report: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class SkillEvent(Base):
    """Independent observation of Skill selection, resolution, loading and execution."""

    __tablename__ = "skill_events"
    __table_args__ = (
        Index("uq_skill_events_workspace_idempotency", "workspace_id", "idempotency_key", unique=True),
        Index("ix_skill_events_asset_stage", "asset_id", "event_stage"),
        Index("ix_skill_events_run_case", "eval_run_id", "case_id"),
        Index("ix_skill_events_opportunity", "opportunity_id", "event_stage"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    opportunity_id: Mapped[str | None] = mapped_column(String(64))
    eval_run_id: Mapped[str | None] = mapped_column(String(64), index=True)
    case_id: Mapped[str | None] = mapped_column(String(64))
    trial_id: Mapped[str | None] = mapped_column(String(64))
    trace_id: Mapped[str | None] = mapped_column(String(32), index=True)
    call_id: Mapped[str | None] = mapped_column(String(120))
    asset_id: Mapped[str | None] = mapped_column(String(32), index=True)
    version_id: Mapped[str | None] = mapped_column(String(32))
    event_stage: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(String(20), default="success")
    mode: Mapped[str] = mapped_column(String(20), default="autonomous")
    token_overhead: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PromptExperiment(Base):
    """Offline Prompt A/B or Skill ablation experiment with an immutable snapshot."""

    __tablename__ = "prompt_experiments"
    __table_args__ = (Index("ix_prompt_experiments_asset_created", "asset_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    asset_id: Mapped[str] = mapped_column(String(32), index=True)
    asset_type: Mapped[str] = mapped_column(String(20), default="prompt")
    design: Mapped[str] = mapped_column(String(30), default="prompt_ab")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    dataset_id: Mapped[str] = mapped_column(String(32), index=True)
    provider_id: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(160))
    trials: Mapped[int] = mapped_column(Integer, default=1)
    seed: Mapped[int] = mapped_column(Integer, default=0)
    executor_mode: Mapped[str] = mapped_column(String(20), default="simulated")
    baseline_version_id: Mapped[str | None] = mapped_column(String(32))
    candidate_version_id: Mapped[str | None] = mapped_column(String(32))
    skill_modes: Mapped[list[str]] = mapped_column(JSON, default=list)
    arm_runs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    experiment_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    snapshot_hash: Mapped[str] = mapped_column(String(64), default="")
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    scoring_version: Mapped[str] = mapped_column(String(40), default="legacy-5dim-v1")
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class TaskOutcome(Base):
    """Task-level online outcome aggregated across traces of one business task (v4 §8.2, G.4).

    One business task may span several LLM requests/traces; the outcome row is the
    deduplicated unit used by online task-quality metrics and canary gates.
    Trusted labels require a verified actor/source; simulated or self-declared
    labels never enter production gate evidence.
    """

    __tablename__ = "task_outcomes"
    __table_args__ = (
        UniqueConstraint("workspace_id", "task_id", name="uq_task_outcome_workspace_task"),
        Index("ix_task_outcomes_asset_created", "asset_id", "created_at"),
        Index("ix_task_outcomes_experiment", "experiment_id", "variant"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    task_id: Mapped[str] = mapped_column(String(80), index=True)
    session_id: Mapped[str | None] = mapped_column(String(120), index=True)
    asset_id: Mapped[str | None] = mapped_column(String(32), index=True)
    asset_type: Mapped[str | None] = mapped_column(String(20))
    version_id: Mapped[str | None] = mapped_column(String(32), index=True)
    experiment_id: Mapped[str | None] = mapped_column(String(64), index=True)
    variant: Mapped[str | None] = mapped_column(String(20))
    user_id: Mapped[str | None] = mapped_column(String(120))
    app: Mapped[str | None] = mapped_column(String(80))
    model: Mapped[str | None] = mapped_column(String(160))
    trace_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    label_status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    # verified | trusted | unverified | simulated
    trust_level: Mapped[str] = mapped_column(String(20), default="unverified", index=True)
    source: Mapped[str] = mapped_column(String(40), default="manual")
    labeler: Mapped[str] = mapped_column(String(120), default="")
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    task_started_at: Mapped[datetime | None] = mapped_column(DateTime)
    task_finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, index=True)


class TaskFeedback(Base):
    """User acceptance / business feedback events linked to a TaskOutcome (v4 §8.5, G.4)."""

    __tablename__ = "task_feedback"
    __table_args__ = (
        Index("ix_task_feedback_task", "task_id", "created_at"),
        Index("ix_task_feedback_asset", "asset_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    task_id: Mapped[str] = mapped_column(String(80), index=True)
    outcome_id: Mapped[str | None] = mapped_column(String(32), index=True)
    session_id: Mapped[str | None] = mapped_column(String(120))
    asset_id: Mapped[str | None] = mapped_column(String(32), index=True)
    version_id: Mapped[str | None] = mapped_column(String(32))
    app: Mapped[str | None] = mapped_column(String(80))
    user_id: Mapped[str | None] = mapped_column(String(120))
    feedback_type: Mapped[str] = mapped_column(String(40), default="user_acceptance")
    signal: Mapped[str] = mapped_column(String(40), default="neutral")
    label_status: Mapped[str | None] = mapped_column(String(20))
    content: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    evidence_refs: Mapped[list[str]] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(40), default="api")
    trust_level: Mapped[str] = mapped_column(String(20), default="unverified")
    authenticated_actor: Mapped[str | None] = mapped_column(String(120))
    idempotency_key: Mapped[str | None] = mapped_column(String(160), index=True)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ShadowExperiment(Base):
    """Shadow trial of a candidate version run asynchronously beside production stable (v4 §8.3, G.4)."""

    __tablename__ = "shadow_experiments"
    __table_args__ = (Index("ix_shadow_experiments_asset_created", "asset_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    asset_id: Mapped[str] = mapped_column(String(32), index=True)
    asset_type: Mapped[str] = mapped_column(String(20), default="prompt")
    name: Mapped[str] = mapped_column(String(160), default="")
    candidate_version_id: Mapped[str | None] = mapped_column(String(32))
    stable_version_id: Mapped[str | None] = mapped_column(String(32))
    dataset_id: Mapped[str | None] = mapped_column(String(32))
    provider_id: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    sampling: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    report: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class ReleasePolicyRevision(Base):
    """Frozen workspace/application release policy revision (v4 §8.1, G.4)."""

    __tablename__ = "release_policy_revisions"
    __table_args__ = (
        UniqueConstraint("policy_id", "revision", name="uq_release_policy_revision_number"),
        Index("ix_release_policy_revisions_policy_status", "policy_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    policy_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="frozen")
    environment: Mapped[str] = mapped_column(String(20), default="production")
    application_id: Mapped[str] = mapped_column(String(80), default="")
    dataset_roles: Mapped[list[str]] = mapped_column(JSON, default=list)
    min_independent_tasks: Mapped[int] = mapped_column(Integer, default=0)
    min_pass_rate: Mapped[float] = mapped_column(Float, default=0.0)
    min_quality_samples: Mapped[int] = mapped_column(Integer, default=0)
    observation_minutes: Mapped[int] = mapped_column(Integer, default=0)
    canary_stages: Mapped[list[int]] = mapped_column(JSON, default=list)
    stage_min_samples: Mapped[int] = mapped_column(Integer, default=0)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    frozen_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime)


class ReleasePolicy(Base):
    """Logical release policy with a pointer to its current frozen revision."""

    __tablename__ = "release_policies"
    __table_args__ = (UniqueConstraint("workspace_id", "name", name="uq_release_policy_workspace_name"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    current_revision_id: Mapped[str | None] = mapped_column(String(32))
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class KnowledgeEntry(Base):
    """Knowledge deposit candidate derived from evidence, versioned and reviewed (v4 §6.12, G.5)."""

    __tablename__ = "knowledge_entries"
    __table_args__ = (
        UniqueConstraint("workspace_id", "entry_key", "revision", name="uq_knowledge_entry_key_revision"),
        Index("ix_knowledge_entries_status_workspace", "status", "workspace_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    entry_key: Mapped[str] = mapped_column(String(120), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    title: Mapped[str] = mapped_column(String(200), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(40), default="fact")
    application_id: Mapped[str] = mapped_column(String(80), default="")
    asset_id: Mapped[str | None] = mapped_column(String(32))
    tool: Mapped[str | None] = mapped_column(String(120))
    applicability: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source_refs: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    trust_level: Mapped[str] = mapped_column(String(20), default="draft")
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    supersedes_id: Mapped[str | None] = mapped_column(String(32))
    reviewed_by: Mapped[str | None] = mapped_column(String(120))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PilotObservation(Base):
    """Pilot / launch observation record for a business application (v4 §8.1/§10.0, G.5)."""

    __tablename__ = "pilot_observations"
    __table_args__ = (Index("ix_pilot_observations_app_created", "application_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(32), default="ws_default", index=True)
    application_id: Mapped[str] = mapped_column(String(80), index=True)
    asset_id: Mapped[str | None] = mapped_column(String(32))
    experiment_id: Mapped[str | None] = mapped_column(String(64))
    stage: Mapped[str] = mapped_column(String(30), default="pilot")
    status: Mapped[str] = mapped_column(String(20), default="collecting", index=True)
    window_start: Mapped[datetime | None] = mapped_column(DateTime)
    window_end: Mapped[datetime | None] = mapped_column(DateTime)
    slo: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    decision: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class Job(Base):
    """Durable background job claimed by API/worker processes with a lease."""

    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_status_available", "status", "available_at"),
        Index("ix_jobs_kind_status", "kind", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    execution_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    locked_by: Mapped[str | None] = mapped_column(String(120))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    available_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class WorkerHeartbeat(Base):
    """Latest heartbeat from each worker process (API embedded or standalone)."""

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), default="worker")
    pid: Mapped[int | None] = mapped_column(Integer)
    host: Mapped[str | None] = mapped_column(String(120))
    current_job_id: Mapped[str | None] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_heartbeat_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    info: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
