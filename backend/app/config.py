from __future__ import annotations

import base64
import json
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Runtime configuration. Everything can be overridden with MODELGUARD_* env vars."""

    model_config = SettingsConfigDict(
        env_prefix="MODELGUARD_",
        env_file=str(BASE_DIR / ".env"),
        extra="ignore",
    )

    app_name: str = "ModelGuard"
    version: str = "0.1.0"
    data_dir: Path = BASE_DIR / "data"
    database_url: str | None = None
    # Apply Alembic migrations at startup for non-SQLite databases (SQLite keeps the additive bootstrap).
    db_auto_migrate: bool = True
    # Connection pool sizing (None = dialect defaults: SQLite 20+40, others 5+10).
    db_pool_size: int | None = None
    db_max_overflow: int | None = None
    db_pool_timeout_seconds: float = 5.0
    # Throttle api_keys.last_used_at writes to at most once per interval.
    api_key_last_used_interval_seconds: float = 60.0
    # Background jobs: embedded mode runs outbox loops in the API process and executes
    # queued jobs inline via BackgroundTasks. Disable it when a dedicated worker
    # process (`python -m app.worker`) is running.
    embedded_worker_enabled: bool = True
    worker_poll_interval_seconds: float = 0.5
    worker_job_lease_seconds: float = 120.0
    worker_job_max_attempts: int = 3
    worker_heartbeat_interval_seconds: float = 5.0
    worker_heartbeat_stale_seconds: float = 30.0
    secret_key: str | None = None
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    allow_anonymous: bool = False
    # Keep unknown models strict by default; opt into silent mock fallback only in demos.
    mock_fallback: bool = False
    # RBAC: viewer < operator < admin < owner. Disabled keeps the local single-user console.
    rbac_enabled: bool = False
    rbac_default_role: str = "operator"  # role for legacy keys without an explicit role
    rbac_anonymous_role: str = "owner"  # used only when allow_anonymous is enabled
    rbac_bootstrap_email: str = "owner@local"
    # Retention sweep: operational telemetry uses retention_days; audit, jobs and
    # governance artifacts have their own horizons. Enabled by default for production.
    retention_enabled: bool = True
    retention_days: int = 30
    retention_audit_days: int = 90
    retention_job_days: int = 7
    retention_governance_days: int = 365
    retention_interval_seconds: float = 3600.0
    retention_batch_size: int = 5000
    stale_run_minutes: int = 30
    upstream_timeout_seconds: float = 120.0
    provider_probe_timeout_seconds: float = 20.0
    frontend_dist: Path = BASE_DIR.parent / "frontend" / "dist"

    # Feishu integration (credentials follow the same Feishu Open API app model as the local bitable skill).
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_api_base: str = "https://open.feishu.cn"
    feishu_timeout_seconds: float = 10.0

    # Feishu Bitable sink: every qualifying event becomes one row in ModelGuard's own alert ledger table.
    feishu_bitable_enabled: bool = True
    feishu_bitable_app_token: str = ""
    feishu_bitable_table_id: str = ""
    feishu_bitable_table_name: str = "ModelGuard 告警与事件台账"
    feishu_bitable_auto_provision: bool = True
    feishu_bitable_event_types: str = "trace.error,security.*"
    feishu_bitable_min_severity: str = "high"

    # Feishu Sheets sink (spreadsheet token from a wiki node of type "sheet").
    # When both a sheet token and a Bitable are configured, the sheet takes precedence.
    feishu_sheet_enabled: bool = True
    feishu_sheet_token: str = ""
    feishu_sheet_name: str = "ModelGuard 告警台账"
    feishu_sheet_event_types: str = "trace.error,security.*"
    feishu_sheet_min_severity: str = "high"

    # Public console URL used to build deep links in cards and ledger rows.
    public_base_url: str = ""

    # Event dispatcher (outbox worker).
    notification_worker_enabled: bool = True
    notification_worker_interval_seconds: float = 5.0
    notification_batch_size: int = 50
    notification_max_attempts: int = 3
    notification_retry_seconds: float = 30.0

    # Langfuse / OpenTelemetry (OTLP/HTTP JSON) trace export.
    otlp_enabled: bool = True
    otlp_endpoint: str = ""  # Full traces URL, e.g. http://langfuse:3000/api/public/otel/v1/traces
    otlp_headers: str = ""  # Extra headers: "Key=Value;Key2=Value2" or a JSON object
    otlp_service_name: str = "modelguard"
    otlp_timeout_seconds: float = 10.0
    otlp_worker_enabled: bool = True
    otlp_export_interval_seconds: float = 5.0
    otlp_export_batch_size: int = 50
    otlp_max_attempts: int = 5
    otlp_retry_seconds: float = 10.0
    # Inbound OTLP/HTTP ingestion: any platform with an OpenTelemetry exporter can
    # point its traces endpoint at http://modelguard:8000/v1/traces.
    otlp_ingest_enabled: bool = True
    otlp_ingest_require_auth: bool = True
    otlp_ingest_max_spans: int = 5000
    otlp_ingest_max_logs: int = 5000
    otlp_ingest_max_metric_points: int = 10000
    otlp_ingest_max_body_bytes: int = 20_000_000
    otlp_ingest_workspace_id: str = "ws_default"
    # OTLP/gRPC receiver for traces, logs and metrics (default port 4317).
    otlp_grpc_enabled: bool = True
    otlp_grpc_host: str = "0.0.0.0"
    otlp_grpc_port: int = 4317
    # Langfuse shortcuts: langfuse_host derives the endpoint and the key pair adds Basic auth.
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    # LiteLLM log ingestion (POST /api/integrations/litellm/logs).
    litellm_ingest_enabled: bool = True
    litellm_ingest_max_batch: int = 200

    # Garak report import (POST /api/integrations/garak/import).
    garak_import_enabled: bool = True
    garak_import_max_entries: int = 5000

    # DeepEval evaluation-result import (POST /api/integrations/deepeval/import).
    deepeval_import_enabled: bool = True
    deepeval_import_max_cases: int = 5000

    # Tool permission gate: policy engine, approvals and gateway tool-call checks.
    tool_gate_enabled: bool = True
    tool_gate_default_action: str = "allow"  # action when no policy matches: allow | deny
    tool_gate_default_profile: str = "default"  # default | readonly | workspace | strict
    tool_gate_approval_ttl_minutes: int = 60
    tool_gate_gateway_notify: bool = True
    tool_gate_observe_mode: bool = False  # record would-be decisions but allow execution (audit-only rollout)
    tool_gate_path_normalization: bool = True

    # Gateway output DLP: redact secret-like values and canary markers before replies reach callers.
    dlp_enabled: bool = True

    # Falco runtime alert ingestion (POST /api/integrations/falco/alerts).
    falco_ingest_enabled: bool = True
    falco_ingest_max_alerts: int = 500

    # Sandbox environment consistency snapshots (POST /api/sandbox/snapshots).
    sandbox_consistency_enabled: bool = True
    sandbox_max_env_vars: int = 200
    sandbox_max_mounts: int = 100
    sandbox_admission_gate_enabled: bool = True  # block sessions whose snapshot has critical drift
    session_auto_quarantine_on_critical: bool = False

    # TrialEnvironmentManager / ToolExecutionAdapter (v4 §6.14): per-trial execution
    # environment profile selection and trusted container runner configuration. These are
    # evaluation execution environments (distinct from the external sandbox consistency
    # snapshots above). Container profiles stay unavailable unless an operator explicitly
    # enables the docker runner and allowlists images.
    agent_eval_trial_profile: str = ""  # optional default executor_profile for local_workspace trials
    agent_eval_trial_docker_enabled: bool = False
    agent_eval_trial_images: str = ""  # comma-separated allowlisted image references
    agent_eval_trial_max_memory_bytes: int = 0  # 0 = no explicit cap in local mode
    agent_eval_trial_max_workspace_bytes: int = 0
    agent_eval_trial_max_cpu: float = 1.0
    agent_eval_trial_record_receipts: bool = True  # persist eval ToolExecution receipts

    # Runtime kill switch: freeze/terminate container and revoke session on critical runtime findings.
    kill_switch_enabled: bool = True
    kill_switch_docker_enabled: bool = False
    kill_switch_action: str = "pause"  # pause | kill
    kill_switch_docker_timeout_seconds: float = 5.0

    # Prompt / Skill instruction assets: immutable version snapshots and skill packages.
    prompt_content_max_chars: int = 200_000
    prompt_package_max_files: int = 200
    prompt_package_max_file_bytes: int = 2_000_000
    prompt_package_max_total_bytes: int = 5_000_000
    prompt_package_max_path_length: int = 240
    prompt_package_orphan_min_age_seconds: int = 3600
    # Operator key for release management endpoints (empty = local dev, no extra check).
    prompt_admin_key: str = ""
    # Session/user binding idle timeout used when no explicit session-end event arrives.
    prompt_binding_idle_timeout_minutes: int = 1440
    # How managed gateway system messages merge with caller-supplied system messages: prepend | replace.
    prompt_system_merge: str = "prepend"
    # Bounded multi-step Agent evaluation executor.
    eval_case_concurrency: int = 4
    agent_eval_max_steps: int = 5
    agent_eval_max_tool_calls: int = 10
    agent_eval_token_budget: int = 0  # 0 disables the per-trial token cutoff
    agent_eval_timeout_seconds: float = 30.0
    agent_eval_max_concurrency: int = 2
    agent_eval_executor_mode: str = "simulated"  # simulated (deterministic) | local_workspace (per-trial workspace)
    # Evaluation evidence environment: development | staging | production.
    # Production gates require an approved golden/regression dataset, a real provider and
    # a non-simulated executor; development/staging keep demo and regression runs usable.
    evaluation_environment: str = "development"
    # Automated four-layer release gate and online observation window (phase 10.5).
    # When disabled, rollout/promote only run structural validation (isolated routing development/tests).
    prompt_gate_enforce: bool = True
    prompt_online_min_observation_minutes: int = 0
    prompt_online_min_traffic: int = 1
    prompt_online_max_error_rate: float = 0.05
    prompt_online_max_p95_latency_ms: int = 0  # 0 disables the latency ceiling
    prompt_online_max_avg_tokens: int = 0  # 0 disables the token ceiling
    prompt_online_max_cost_per_request_usd: float = 0.0  # 0 disables the cost ceiling
    prompt_online_max_security_findings: int = 0
    prompt_online_max_bypassed_calls: int = 0
    prompt_online_require_quality_labels: bool = False
    prompt_online_min_quality_samples: int = 0
    prompt_online_min_pass_rate: float = 0.0

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'modelguard.db').as_posix()}"

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def feishu_credentials_ready(self) -> bool:
        return bool(self.feishu_app_id.strip() and self.feishu_app_secret.strip())

    @property
    def bitable_configured(self) -> bool:
        return bool(
            self.feishu_bitable_enabled
            and self.feishu_credentials_ready
            and self.feishu_bitable_app_token.strip()
            and (self.feishu_bitable_table_id.strip() or self.feishu_bitable_table_name.strip())
        )

    @property
    def bitable_event_pattern_list(self) -> list[str]:
        return [item.strip() for item in self.feishu_bitable_event_types.split(",") if item.strip()]

    @property
    def sheet_configured(self) -> bool:
        return bool(
            self.feishu_sheet_enabled
            and self.feishu_credentials_ready
            and self.feishu_sheet_token.strip()
            and self.feishu_sheet_name.strip()
        )

    @property
    def sheet_event_pattern_list(self) -> list[str]:
        return [item.strip() for item in self.feishu_sheet_event_types.split(",") if item.strip()]

    @property
    def ledger_target(self) -> str | None:
        if self.sheet_configured:
            return "sheet"
        if self.bitable_configured:
            return "bitable"
        return None

    @property
    def ledger_configured(self) -> bool:
        return self.ledger_target is not None

    @property
    def ledger_event_patterns(self) -> list[str]:
        if self.ledger_target == "sheet":
            return self.sheet_event_pattern_list
        return self.bitable_event_pattern_list

    @property
    def ledger_min_severity(self) -> str:
        if self.ledger_target == "sheet":
            return self.feishu_sheet_min_severity
        return self.feishu_bitable_min_severity

    @property
    def ledger_container_id(self) -> str:
        if self.ledger_target == "sheet":
            return self.feishu_sheet_token.strip()
        return self.feishu_bitable_table_id.strip()

    @property
    def public_url(self) -> str:
        return self.public_base_url.rstrip("/")

    @property
    def resolved_otlp_endpoint(self) -> str:
        endpoint = self.otlp_endpoint.strip()
        if endpoint:
            return endpoint
        host = self.langfuse_host.strip()
        if not host:
            return ""
        base = host.rstrip("/")
        if base.endswith("/v1/traces"):
            return base
        if base.endswith("/api/public/otel"):
            return f"{base}/v1/traces"
        return f"{base}/api/public/otel/v1/traces"

    @property
    def otlp_export_enabled(self) -> bool:
        return bool(self.otlp_enabled and self.resolved_otlp_endpoint)

    @property
    def otlp_extra_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        raw = self.otlp_headers.strip()
        if raw.startswith("{"):
            try:
                data = json.loads(raw)
            except ValueError:
                data = {}
            if isinstance(data, dict):
                headers.update({str(key): str(value) for key, value in data.items()})
        else:
            for pair in raw.split(";"):
                if "=" not in pair:
                    continue
                key, value = pair.split("=", 1)
                if key.strip():
                    headers[key.strip()] = value.strip()
        if (
            self.langfuse_public_key.strip()
            and self.langfuse_secret_key.strip()
            and "authorization" not in {key.lower() for key in headers}
        ):
            token = base64.b64encode(
                f"{self.langfuse_public_key.strip()}:{self.langfuse_secret_key.strip()}".encode()
            ).decode()
            headers["Authorization"] = f"Basic {token}"
        return headers


@lru_cache
def get_settings() -> Settings:
    return Settings()
