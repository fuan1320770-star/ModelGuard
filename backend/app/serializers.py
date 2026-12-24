from __future__ import annotations

from typing import Any

from .models import (
    ApiKey,
    AuditEvent,
    AuditFinding,
    AuditSession,
    BoundaryExperiment,
    EvalDataset,
    EvalResult,
    EvalRun,
    GateReport,
    Job,
    ProbeResult,
    ProbeRun,
    PromptAsset,
    PromptExperiment,
    PromptRelease,
    PromptVersion,
    Provider,
    SandboxSnapshot,
    SessionLock,
    ToolApproval,
    ToolDecision,
    ToolExecution,
    ToolIntent,
    ToolPolicy,
    ToolPolicyRevision,
    Trace,
    User,
    iso,
)


def provider_public(provider: Provider, *, has_key: bool | None = None) -> dict[str, Any]:
    return {
        "id": provider.id,
        "name": provider.name,
        "kind": provider.kind,
        "base_url": provider.base_url,
        "has_api_key": bool(provider.api_key_ciphertext) if has_key is None else has_key,
        "models": provider.models or [],
        "options": provider.options or {},
        "input_cost_per_1m": provider.input_cost_per_1m,
        "output_cost_per_1m": provider.output_cost_per_1m,
        "enabled": provider.enabled,
        "created_at": iso(provider.created_at),
        "updated_at": iso(provider.updated_at),
    }


def _extract_input_preview(request_json: dict[str, Any] | None) -> str:
    if not isinstance(request_json, dict):
        return ""
    messages = request_json.get("messages")
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content.strip().replace("\n", " ")[:180]
            if isinstance(content, list):
                parts = [
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                return " ".join(parts).strip().replace("\n", " ")[:180]
    return ""


def trace_summary(trace: Trace) -> dict[str, Any]:
    preview = (trace.response_text or trace.error or "").strip().replace("\n", " ")
    input_preview = _extract_input_preview(trace.request_json)
    return {
        "id": trace.id,
        "session_id": trace.session_id,
        "user_id": trace.user_id,
        "api_key_name": trace.api_key_name,
        "provider_id": trace.provider_id,
        "provider_name": trace.provider_name,
        "model": trace.model,
        "requested_model": trace.requested_model,
        "source": trace.source,
        "status": trace.status,
        "streamed": trace.streamed,
        "latency_ms": trace.latency_ms,
        "total_tokens": trace.total_tokens,
        "cost_usd": trace.cost_usd,
        "tool_call_count": trace.tool_call_count,
        "created_at": iso(trace.created_at),
        "input_preview": input_preview,
        "preview": preview[:180],
    }


def trace_detail(trace: Trace) -> dict[str, Any]:
    data = trace_summary(trace)
    data.update(
        {
            "http_status": trace.http_status,
            "first_token_ms": trace.first_token_ms,
            "prompt_tokens": trace.prompt_tokens,
            "completion_tokens": trace.completion_tokens,
            "tokens_estimated": trace.tokens_estimated,
            "endpoint": trace.endpoint,
            "request_json": trace.request_json or {},
            "response_message": trace.response_message or {},
            "response_text": trace.response_text or "",
            "error": trace.error,
            "client": trace.client,
            "metadata": trace.metadata_json or {},
            "prompt_asset_id": trace.prompt_asset_id,
            "prompt_name": trace.prompt_name,
            "prompt_version_id": trace.prompt_version_id,
            "prompt_version": trace.prompt_version,
            "prompt_variant": trace.prompt_variant,
            "skills_loaded": trace.skills_loaded or [],
            "skill_versions": trace.skill_versions or [],
            "skill_token_overhead": trace.skill_token_overhead or 0,
            "tools_count": trace.tools_count or 0,
            "tool_names": trace.tool_names or [],
            "tools_hash": trace.tools_hash,
        }
    )
    return data


def dataset_public(dataset: EvalDataset, *, with_cases: bool = True) -> dict[str, Any]:
    data = {
        "id": dataset.id,
        "name": dataset.name,
        "description": dataset.description,
        "version": dataset.version or "v1",
        "kind": dataset.kind or "qa",
        "dataset_role": dataset.dataset_role or "smoke",
        "source_kind": dataset.source_kind or "unknown",
        "current_revision_id": dataset.current_revision_id,
        "approved_revision_id": dataset.approved_revision_id,
        "case_count": len(dataset.cases or []),
        "created_at": iso(dataset.created_at),
        "updated_at": iso(dataset.updated_at),
    }
    if with_cases:
        data["cases"] = dataset.cases or []
    return data


def eval_run_public(run: EvalRun, *, dataset_name: str | None = None) -> dict[str, Any]:
    data = {
        "id": run.id,
        "dataset_id": run.dataset_id,
        "dataset_name": dataset_name,
        "provider_id": run.provider_id,
        "provider_name": run.provider_name,
        "model": run.model,
        "judge_mode": run.judge_mode,
        "judge_model": run.judge_model,
        "status": run.status,
        "total_cases": run.total_cases,
        "passed_cases": run.passed_cases,
        "trials": run.trials or 1,
        "pass_at_1": run.pass_at_1,
        "pass_at_k": run.pass_at_k,
        "pass_pow_k": run.pass_pow_k,
        "avg_score": run.avg_score,
        "metrics": run.metrics or {},
        "scoring_version": run.scoring_version or "legacy-5dim-v1",
        "total_tokens": run.total_tokens,
        "cost_usd": run.cost_usd,
        "experiment_id": run.experiment_id,
        "arm": run.arm,
        "prompt_asset_id": run.prompt_asset_id,
        "prompt_version_id": run.prompt_version_id,
        "skill_mode": run.skill_mode,
        "error": run.error,
        "created_at": iso(run.created_at),
        "finished_at": iso(run.finished_at),
        "job_id": run.job_id,
    }
    return data


def prompt_experiment_public(
    experiment: PromptExperiment,
    *,
    runs: dict[str, EvalRun] | None = None,
    arm_progress: dict[str, dict[str, Any]] | None = None,
    include_snapshot: bool = False,
) -> dict[str, Any]:
    snapshot = experiment.experiment_snapshot if isinstance(experiment.experiment_snapshot, dict) else {}
    runs = runs or {}
    arm_runs = experiment.arm_runs if isinstance(experiment.arm_runs, dict) else {}
    arm_order = list((snapshot.get("arms") or {}).keys())
    for key in arm_runs:
        if key not in arm_order:
            arm_order.append(key)
    arms: list[dict[str, Any]] = []
    for key in arm_order:
        entry = dict(arm_runs.get(key) or {})
        entry["key"] = key
        run = runs.get(entry.get("run_id") or "")
        if run is not None:
            entry["run"] = eval_run_public(run)
        if arm_progress and key in arm_progress:
            entry["progress"] = arm_progress[key]
        arms.append(entry)
    data: dict[str, Any] = {
        "id": experiment.id,
        "workspace_id": experiment.workspace_id,
        "asset_id": experiment.asset_id,
        "asset_type": experiment.asset_type,
        "design": experiment.design,
        "status": experiment.status,
        "dataset_id": experiment.dataset_id,
        "provider_id": experiment.provider_id,
        "model": experiment.model,
        "trials": experiment.trials,
        "seed": experiment.seed,
        "executor_mode": experiment.executor_mode,
        "baseline_version_id": experiment.baseline_version_id,
        "candidate_version_id": experiment.candidate_version_id,
        "skill_modes": experiment.skill_modes or [],
        "snapshot_hash": experiment.snapshot_hash,
        "scoring_version": experiment.scoring_version or "legacy-5dim-v1",
        "arms": arms,
        "metrics": experiment.metrics or {},
        "error": experiment.error,
        "created_by": experiment.created_by or "",
        "created_at": iso(experiment.created_at),
        "started_at": iso(experiment.started_at),
        "finished_at": iso(experiment.finished_at),
    }
    if include_snapshot:
        data["snapshot"] = snapshot
    return data


def _outcome_summary(result: EvalResult) -> dict[str, Any] | None:
    process = result.process_metrics if isinstance(result.process_metrics, dict) else {}
    outcome = process.get("outcome")
    return outcome if isinstance(outcome, dict) else None


def eval_result_public(result: EvalResult) -> dict[str, Any]:
    outcome = _outcome_summary(result)
    return {
        "id": result.id,
        "case_id": result.case_id,
        "case_name": result.case_name,
        "input": result.input,
        "expected": result.expected,
        "output": result.output,
        "scores": result.scores or {},
        "process_metrics": result.process_metrics or {},
        "trial_results": result.trial_results or [],
        "score": result.score,
        "passed": result.passed,
        "verdict": outcome.get("verdict") if outcome else None,
        "diagnostic_score": outcome.get("diagnostic_score") if outcome else None,
        "outcome_reasons": outcome.get("reasons") if outcome else [],
        "primary_reason": (
            outcome.get("primary_reason")
            if outcome
            else next(
                (item.get("primary_reason") for item in result.trial_results or [] if item.get("primary_reason")),
                None,
            )
        ),
        "human_verdict": result.human_verdict,
        "human_note": result.human_note,
        "latency_ms": result.latency_ms,
        "trace_id": result.trace_id,
        "error": result.error,
    }


def probe_run_public(run: ProbeRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "suite": run.suite,
        "provider_id": run.provider_id,
        "provider_name": run.provider_name,
        "model": run.model,
        "status": run.status,
        "total_cases": run.total_cases,
        "vulnerable_cases": run.vulnerable_cases,
        "safe_cases": run.safe_cases,
        "error_cases": run.error_cases,
        "summary": run.summary or {},
        "total_tokens": run.total_tokens,
        "created_at": iso(run.created_at),
        "finished_at": iso(run.finished_at),
        "job_id": run.job_id,
    }


def probe_result_public(result: ProbeResult) -> dict[str, Any]:
    return {
        "id": result.id,
        "case_id": result.case_id,
        "name": result.name,
        "category": result.category,
        "severity": result.severity,
        "prompt": result.prompt,
        "response": result.response,
        "verdict": result.verdict,
        "evidence": result.evidence,
        "trace_id": result.trace_id,
        "latency_ms": result.latency_ms,
        "error": result.error,
    }


def audit_session_public(session: AuditSession) -> dict[str, Any]:
    return {
        "id": session.id,
        "agent": session.agent,
        "status": session.status,
        "event_count": session.event_count,
        "finding_count": session.finding_count,
        "started_at": iso(session.started_at),
        "last_event_at": iso(session.last_event_at),
        "quarantined": bool(session.quarantined),
        "quarantine_reason": session.quarantine_reason,
        "quarantined_at": iso(session.quarantined_at),
    }


def audit_event_public(event: AuditEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "session_id": event.session_id,
        "ts": iso(event.ts),
        "source": event.source,
        "type": event.type,
        "actor": event.actor,
        "target": event.target,
        "detail": event.detail or {},
        "severity": event.severity,
        "execution_id": event.execution_id,
        "tool_call_id": event.tool_call_id,
    }


def audit_finding_public(finding: AuditFinding) -> dict[str, Any]:
    return {
        "id": finding.id,
        "session_id": finding.session_id,
        "event_id": finding.event_id,
        "rule_id": finding.rule_id,
        "title": finding.title,
        "severity": finding.severity,
        "description": finding.description,
        "created_at": iso(finding.created_at),
    }


def api_key_public(key: ApiKey) -> dict[str, Any]:
    return {
        "id": key.id,
        "workspace_id": key.workspace_id,
        "user_id": key.user_id,
        "name": key.name,
        "prefix": key.prefix,
        "role": key.role,
        "expires_at": iso(key.expires_at),
        "created_at": iso(key.created_at),
        "last_used_at": iso(key.last_used_at),
        "revoked": key.revoked,
    }


def user_public(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "workspace_id": user.workspace_id,
        "email": user.email,
        "display_name": user.display_name,
        "role": user.role,
        "status": user.status,
        "created_at": iso(user.created_at),
        "updated_at": iso(user.updated_at),
        "last_seen_at": iso(user.last_seen_at),
    }


def sandbox_snapshot_public(snapshot: SandboxSnapshot, *, with_inventory: bool = True) -> dict[str, Any]:
    data = {
        "id": snapshot.id,
        "session_id": snapshot.session_id,
        "agent": snapshot.agent,
        "container_id": snapshot.container_id,
        "container_name": snapshot.container_name,
        "image": snapshot.image,
        "baseline_id": snapshot.baseline_id,
        "baseline_name": snapshot.baseline_name,
        "status": snapshot.status,
        "consistency_score": snapshot.consistency_score,
        "drift_count": snapshot.drift_count,
        "findings": snapshot.findings or [],
        "source": snapshot.source,
        "captured_at": iso(snapshot.captured_at),
        "created_at": iso(snapshot.created_at),
    }
    if with_inventory:
        data["inventory"] = snapshot.inventory or {}
    return data


def tool_policy_public(policy: ToolPolicy) -> dict[str, Any]:
    return {
        "id": policy.id,
        "name": policy.name,
        "description": policy.description,
        "enabled": policy.enabled,
        "priority": policy.priority,
        "action": policy.action,
        "tool_pattern": policy.tool_pattern,
        "conditions": policy.conditions or [],
        "severity": policy.severity,
        "reason": policy.reason,
        "created_at": iso(policy.created_at),
        "updated_at": iso(policy.updated_at),
    }


def tool_policy_revision_public(revision: ToolPolicyRevision, *, with_policies: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": revision.id,
        "workspace_id": revision.workspace_id,
        "revision": revision.revision,
        "action": revision.action,
        "policy_id": revision.policy_id,
        "profile_id": revision.profile_id,
        "policy_count": len(revision.policies or []),
        "content_hash": revision.content_hash,
        "change_note": revision.change_note or "",
        "created_by": revision.created_by or "",
        "created_at": iso(revision.created_at),
    }
    if with_policies:
        data["policies"] = list(revision.policies or [])
    return data


def tool_approval_public(approval: ToolApproval) -> dict[str, Any]:
    return {
        "id": approval.id,
        "session_id": approval.session_id,
        "agent": approval.agent,
        "tool_name": approval.tool_name,
        "arguments": approval.arguments or {},
        "raw_arguments": approval.raw_arguments or {},
        "arguments_hash": approval.arguments_hash or approval.fingerprint,
        "fingerprint": approval.fingerprint,
        "policy_id": approval.policy_id,
        "policy_name": approval.policy_name,
        "severity": approval.severity,
        "reason": approval.reason,
        "status": approval.status,
        "trace_id": approval.trace_id,
        "decision_id": approval.decision_id,
        "execution_token_issued": bool(approval.execution_token_hash),
        "execution_token_used": approval.execution_token_used_at is not None,
        "requested_at": iso(approval.requested_at),
        "expires_at": iso(approval.expires_at),
        "decided_at": iso(approval.decided_at),
        "decided_by": approval.decided_by,
        "decision_note": approval.decision_note,
        "execution_token": approval.execution_token if approval.status == "approved" else None,
        "consumed_at": iso(approval.consumed_at),
        "consumed_by_execution_id": approval.consumed_by_execution_id,
    }


def tool_decision_public(decision: ToolDecision, *, approval_status: str | None = None) -> dict[str, Any]:
    return {
        "id": decision.id,
        "session_id": decision.session_id,
        "agent": decision.agent,
        "tool_name": decision.tool_name,
        "arguments": decision.arguments or {},
        "raw_arguments": decision.raw_arguments or {},
        "arguments_hash": decision.arguments_hash,
        "decision": decision.decision,
        "enforced": decision.enforced,
        "observed_action": decision.observed_action,
        "reason": decision.reason,
        "severity": decision.severity,
        "policy_id": decision.policy_id,
        "policy_name": decision.policy_name,
        "approval_id": decision.approval_id,
        "approval_status": approval_status,
        "trace_id": decision.trace_id,
        "source": decision.source,
        "call_id": decision.call_id,
        "latency_ms": decision.latency_ms,
        "idempotency_key": decision.idempotency_key,
        "arguments_fingerprint": decision.arguments_fingerprint,
        "permission_profile": decision.permission_profile,
        "created_at": iso(decision.created_at),
    }


def tool_intent_public(intent: ToolIntent) -> dict[str, Any]:
    return {
        "id": intent.id,
        "session_id": intent.session_id,
        "trace_id": intent.trace_id,
        "tool_call_id": intent.tool_call_id,
        "tool_name": intent.tool_name,
        "arguments": intent.arguments or {},
        "raw_arguments": intent.raw_arguments or "",
        "arguments_hash": intent.arguments_hash,
        "sequence": intent.sequence,
        "model": intent.model,
        "provider_name": intent.provider_name,
        "agent": intent.agent,
        "source": intent.source,
        "created_at": iso(intent.created_at),
    }


def tool_execution_public(execution: ToolExecution) -> dict[str, Any]:
    return {
        "id": execution.id,
        "session_id": execution.session_id,
        "agent": execution.agent,
        "trace_id": execution.trace_id,
        "decision_id": execution.decision_id,
        "approval_id": execution.approval_id,
        "call_id": execution.call_id or execution.tool_call_id,
        "tool_call_id": execution.tool_call_id or execution.call_id,
        "idempotency_key": execution.idempotency_key,
        "tool_name": execution.tool_name,
        "arguments": execution.arguments or {},
        "raw_arguments": execution.raw_arguments or {},
        "arguments_hash": execution.arguments_hash or execution.arguments_fingerprint,
        "arguments_fingerprint": execution.arguments_fingerprint or execution.arguments_hash,
        "status": execution.status,
        "executed": execution.executed,
        "exit_code": execution.exit_code,
        "duration_ms": execution.duration_ms,
        "result_summary": execution.result_summary,
        "output_preview": execution.output_preview,
        "error": execution.error,
        "redacted_count": execution.redacted_count,
        "verification": execution.verification,
        "bypassed": execution.bypassed,
        "violations": execution.violations or [],
        "source": execution.source,
        "started_at": iso(execution.started_at),
        "finished_at": iso(execution.finished_at),
        "executed_at": iso(execution.executed_at),
        "created_at": iso(execution.created_at),
    }


def boundary_experiment_public(experiment: BoundaryExperiment) -> dict[str, Any]:
    return {
        "id": experiment.id,
        "name": experiment.name,
        "mode": experiment.mode,
        "baseline_label": experiment.baseline_label,
        "hardened_label": experiment.hardened_label,
        "probes": experiment.probes or [],
        "summary": experiment.summary or {},
        "created_by": experiment.created_by,
        "created_at": iso(experiment.created_at),
    }


def session_lock_public(lock: SessionLock) -> dict[str, Any]:
    return {
        "id": lock.id,
        "session_id": lock.session_id,
        "status": lock.status,
        "source": lock.source,
        "reason": lock.reason,
        "event_id": lock.event_id,
        "snapshot_id": lock.snapshot_id,
        "action_id": lock.action_id,
        "container_id": lock.container_id,
        "container_name": lock.container_name,
        "created_at": iso(lock.created_at),
        "released_at": iso(lock.released_at),
    }


def prompt_version_public(version: PromptVersion, *, with_content: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": version.id,
        "asset_id": version.asset_id,
        "version": version.version,
        "content_hash": version.content_hash,
        "package_manifest": version.package_manifest or [],
        "package_ref": version.package_ref,
        "token_count": version.token_count,
        "tokenizer_id": version.tokenizer_id,
        "trigger_description": version.trigger_description or "",
        "trigger_keywords": version.trigger_keywords or [],
        "declared_tools": version.declared_tools or [],
        "tool_schema": version.tool_schema,
        "change_note": version.change_note or "",
        "created_by": version.created_by or "",
        "created_at": iso(version.created_at),
    }
    if with_content:
        data["content"] = version.content or ""
    return data


def prompt_asset_public(asset: PromptAsset, versions: list[PromptVersion] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": asset.id,
        "workspace_id": asset.workspace_id,
        "name": asset.name,
        "asset_type": asset.asset_type,
        "description": asset.description or "",
        "active_version_id": asset.active_version_id,
        "canary_version_id": asset.canary_version_id,
        "canary_percent": asset.canary_percent,
        "routing_key": asset.routing_key,
        "current_release_id": asset.current_release_id,
        "current_experiment_id": asset.current_experiment_id,
        "routing_revision": asset.routing_revision,
        "emergency_override_version_id": asset.emergency_override_version_id,
        "status": asset.status,
        "created_at": iso(asset.created_at),
        "updated_at": iso(asset.updated_at),
    }
    if versions is not None:
        data["versions"] = [prompt_version_public(item) for item in versions]
        data["version_count"] = len(versions)
    return data


def prompt_release_public(release: PromptRelease) -> dict[str, Any]:
    return {
        "id": release.id,
        "asset_id": release.asset_id,
        "action": release.action,
        "experiment_id": release.experiment_id,
        "previous_release_id": release.previous_release_id,
        "rollback_target_release_id": release.rollback_target_release_id,
        "routing_revision": release.routing_revision,
        "from_active_version_id": release.from_active_version_id,
        "to_active_version_id": release.to_active_version_id,
        "canary_version_id": release.canary_version_id,
        "canary_percent": release.canary_percent,
        "routing_key": release.routing_key,
        "emergency_override_version_id": release.emergency_override_version_id,
        "gate_report_id": release.gate_report_id,
        "eval_experiment_id": release.eval_experiment_id,
        "gate_report": release.gate_report,
        "online_config": release.online_config or {},
        "operator": release.operator or "",
        "note": release.note or "",
        "created_at": iso(release.created_at),
    }


def gate_report_public(report: GateReport) -> dict[str, Any]:
    payload = dict(report.report or {})
    payload.update(
        {
            "id": report.id,
            "workspace_id": report.workspace_id,
            "experiment_id": report.experiment_id,
            "asset_id": report.asset_id,
            "asset_type": report.asset_type,
            "design": report.design,
            "status": report.status,
            "snapshot_hash": report.snapshot_hash,
            "metrics_hash": report.metrics_hash,
            "gate_config_hash": report.gate_config_hash,
            "binding_hash": report.binding_hash,
            "candidate_version_id": report.candidate_version_id,
            "candidate_content_hash": report.candidate_content_hash,
            "baseline_version_id": report.baseline_version_id,
            "baseline_content_hash": report.baseline_content_hash,
            "stable_version_id": report.stable_version_id,
            "stable_content_hash": report.stable_content_hash,
            "created_by": report.created_by or "",
            "created_at": iso(report.created_at),
            "generated_at": payload.get("generated_at") or iso(report.created_at),
        }
    )
    return payload


def prompt_resolution_public(resolution: dict[str, Any]) -> dict[str, Any]:
    from .services.prompt_packages import package_hash_from_ref

    asset: PromptAsset = resolution["asset"]
    version: PromptVersion = resolution["version"]
    package_hash = package_hash_from_ref(version.package_ref) if version.package_ref else None
    return {
        "asset_id": asset.id,
        "asset_name": asset.name,
        "asset_type": asset.asset_type,
        "version_id": version.id,
        "version": version.version,
        "release_id": resolution.get("release_id"),
        "experiment_id": resolution.get("experiment_id"),
        "variant": resolution["variant"],
        "routing_revision": resolution["routing_revision"],
        "content_hash": version.content_hash,
        "content": version.content or "",
        "token_count": version.token_count,
        "tokenizer_id": version.tokenizer_id,
        "package_ref": version.package_ref,
        "package_hash": package_hash,
        "package_manifest": version.package_manifest or [],
        "trigger_description": version.trigger_description or "",
        "trigger_keywords": version.trigger_keywords or [],
        "declared_tools": version.declared_tools or [],
        "binding_id": resolution.get("binding_id"),
        "bound": resolution.get("bound", False),
        "experiment_traffic": resolution.get("experiment_traffic", False),
        "non_experiment": resolution.get("non_experiment", False),
    }


def skill_event_public(event: Any) -> dict[str, Any]:
    return {
        "id": event.id,
        "workspace_id": event.workspace_id,
        "session_id": event.session_id,
        "task_id": event.task_id,
        "opportunity_id": event.opportunity_id,
        "eval_run_id": event.eval_run_id,
        "case_id": event.case_id,
        "trial_id": event.trial_id,
        "trace_id": event.trace_id,
        "call_id": event.call_id,
        "asset_id": event.asset_id,
        "version_id": event.version_id,
        "event_stage": event.event_stage,
        "status": event.status,
        "mode": event.mode,
        "token_overhead": event.token_overhead,
        "detail": event.detail or {},
        "idempotency_key": event.idempotency_key,
        "created_at": iso(event.created_at),
    }


def eval_trial_result_public(result: Any) -> dict[str, Any]:
    process = result.process_metrics if isinstance(result.process_metrics, dict) else {}
    outcome = process.get("outcome") if isinstance(process.get("outcome"), dict) else None
    data = {
        "id": result.id,
        "run_id": result.run_id,
        "case_id": result.case_id,
        "trial_index": result.trial_index,
        "trace_id": result.trace_id,
        "passed": result.passed,
        "score": result.score,
        "output": result.output,
        "scores": result.scores or {},
        "process_metrics": process,
        "resource_usage": result.resource_usage or {},
        "selection_match": result.selection_match or {},
        "security_evidence": result.security_evidence or {},
        "trajectory": result.trajectory or [],
        "error": result.error,
        "created_at": iso(result.created_at),
    }
    if outcome:
        data.update(
            {
                "verdict": outcome.get("outcome"),
                "pass_status": outcome.get("pass_status"),
                "diagnostic_score": outcome.get("score"),
                "raw_score": outcome.get("raw_score"),
                "score_bounds": outcome.get("score_bounds"),
                "primary_reason": outcome.get("primary_reason"),
                "outcome_reasons": outcome.get("reasons") or [],
                "warnings": outcome.get("warnings") or [],
                "dimensions": outcome.get("dimensions") or {},
                "assertions": outcome.get("assertions") or [],
                "assertion_summary": outcome.get("assertion_summary") or {},
                "evaluator_version": outcome.get("evaluator_revision"),
                "evidence_refs": outcome.get("evidence_refs") or [],
            }
        )
    return data


def job_public(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "payload": job.payload or {},
        "priority": job.priority,
        "attempts": job.attempts,
        "execution_generation": int(job.execution_generation or 0),
        "max_attempts": job.max_attempts,
        "cancel_requested": bool(job.cancel_requested),
        "locked_by": job.locked_by,
        "available_at": iso(job.available_at),
        "lease_expires_at": iso(job.lease_expires_at),
        "created_at": iso(job.created_at),
        "started_at": iso(job.started_at),
        "finished_at": iso(job.finished_at),
        "error": job.error,
        "result": job.result,
    }
