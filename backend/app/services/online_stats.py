"""Online Prompt / Skill A/B attribution aggregated from asset_usage and traces.

The dashboard groups traffic by ``experiment_id + actual version_id + original variant`` and
time window, keeps every release percent change point, and separates non-experiment traffic.
Latency / token / cost / error metrics use an explicit request denominator; verified task
quality only uses explicit quality labels and never substitutes request success rate.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    AssetUsage,
    AuditEvent,
    AuditFinding,
    PromptAsset,
    PromptRelease,
    PromptSessionBinding,
    PromptVersion,
    ToolDecision,
    ToolExecution,
    Trace,
    iso,
)
from .eval_metrics import percentile

_TRACE_USAGE_PREFERENCE = ("injected", "loaded", "declared", "catalog_exposed")
_SECURITY_USAGE_TYPES = ("tool_decision", "tool_execution", "audit_event", "audit_finding")


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    value = raw.strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _trace_user(trace: Trace | None) -> str:
    if trace is None:
        return ""
    value = (trace.user_id or "").strip()
    if not value:
        metadata = trace.metadata_json if isinstance(trace.metadata_json, dict) else {}
        value = str(metadata.get("user_id") or "").strip()
    return value


def _trace_app(trace: Trace | None) -> str:
    if trace is None:
        return ""
    metadata = trace.metadata_json if isinstance(trace.metadata_json, dict) else {}
    return str(metadata.get("app") or "").strip() or "gateway"


def _trace_quality_label(trace: Trace | None) -> bool | None:
    if trace is None:
        return None
    metadata = trace.metadata_json if isinstance(trace.metadata_json, dict) else {}
    for key in ("task_passed", "quality_passed", "verified_passed", "eval_passed"):
        value = metadata.get(key)
        if isinstance(value, bool):
            return value
    quality = metadata.get("quality")
    if isinstance(quality, bool):
        return quality
    if isinstance(quality, dict):
        for key in ("passed", "task_passed", "verified"):
            value = quality.get(key)
            if isinstance(value, bool):
                return value
    return None


def _pct(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator > 0 else None


def _request_usage_rows(
    db: Session,
    asset: PromptAsset,
    *,
    start: datetime | None,
    end: datetime | None,
) -> list[AssetUsage]:
    stmt = (
        select(AssetUsage)
        .where(
            AssetUsage.workspace_id == asset.workspace_id,
            AssetUsage.asset_id == asset.id,
            AssetUsage.source_event_type == "trace",
        )
        .order_by(AssetUsage.created_at.asc(), AssetUsage.id.asc())
    )
    if start is not None:
        stmt = stmt.where(AssetUsage.created_at >= start)
    if end is not None:
        stmt = stmt.where(AssetUsage.created_at <= end)
    rows = list(db.scalars(stmt))
    preference = {kind: index for index, kind in enumerate(_TRACE_USAGE_PREFERENCE)}
    selected: dict[str, AssetUsage] = {}
    for row in rows:
        key = row.trace_id or f"row:{row.id}"
        current = selected.get(key)
        if current is None:
            selected[key] = row
            continue
        if preference.get(row.usage_kind, 99) < preference.get(current.usage_kind, 99):
            selected[key] = row
    return list(selected.values())


def _version_map(db: Session, asset_id: str) -> dict[str, PromptVersion]:
    return {row.id: row for row in db.scalars(select(PromptVersion).where(PromptVersion.asset_id == asset_id))}


def _binding_stats(db: Session, asset_id: str) -> dict[str, dict[tuple[str, str], int]]:
    stats: dict[str, dict[tuple[str, str], int]] = defaultdict(lambda: defaultdict(int))
    bindings = list(
        db.scalars(
            select(PromptSessionBinding).where(
                PromptSessionBinding.asset_id == asset_id,
                PromptSessionBinding.experiment_id.is_not(None),
            )
        )
    )
    for binding in bindings:
        experiment_id = binding.experiment_id or ""
        stats[experiment_id][(binding.version_id, binding.variant or "stable")] += 1
    return stats


def _security_for_traces(
    db: Session,
    workspace_id: str,
    trace_ids: list[str],
) -> dict[str, Any]:
    if not trace_ids:
        return {
            "evidence_basis": "trace_ids",
            "requests_with_security_evidence": 0,
            "dedupe_unit": "tool_decision.id / tool_execution.id / audit_finding.id",
            "decisions": {"total": 0, "allow": 0, "deny": 0, "require_approval": 0},
            "executions": {
                "total": 0,
                "executed": 0,
                "bypassed": 0,
                "violations": 0,
            },
            "audit_findings": {"total": 0, "high_critical": 0},
        }
    decisions = {
        row.id: row
        for row in db.scalars(
            select(ToolDecision).where(
                ToolDecision.workspace_id == workspace_id,
                ToolDecision.trace_id.in_(trace_ids),
            )
        )
    }
    executions = {
        row.id: row
        for row in db.scalars(
            select(ToolExecution).where(
                ToolExecution.workspace_id == workspace_id,
                ToolExecution.trace_id.in_(trace_ids),
            )
        )
    }
    audit_events = list(
        db.scalars(
            select(AuditEvent).where(
                AuditEvent.session_id.in_(
                    select(Trace.session_id).where(Trace.id.in_(trace_ids), Trace.session_id.is_not(None))
                )
            )
        )
    )
    trace_event_ids = {row.id for row in audit_events if row.trace_id in set(trace_ids)}
    if trace_event_ids:
        findings = {
            row.id: row for row in db.scalars(select(AuditFinding).where(AuditFinding.event_id.in_(trace_event_ids)))
        }
    else:
        findings = {}
    decision_counts = Counter(row.decision for row in decisions.values())
    execution_rows = list(executions.values())
    request_ids = set(trace_ids)
    decisions_by_trace = {row.trace_id for row in decisions.values() if row.trace_id}
    executions_by_trace = {row.trace_id for row in execution_rows if row.trace_id}
    return {
        "evidence_basis": "trace_linked_events",
        "dedupe_unit": "tool_decision.id / tool_execution.id / audit_finding.id",
        "requests_with_security_evidence": len(decisions_by_trace | executions_by_trace) if request_ids else 0,
        "decisions": {
            "total": len(decisions),
            "allow": int(decision_counts.get("allow", 0)),
            "deny": int(decision_counts.get("deny", 0)),
            "require_approval": int(decision_counts.get("require_approval", 0)),
        },
        "executions": {
            "total": len(executions),
            "executed": sum(1 for row in execution_rows if row.executed),
            "bypassed": sum(1 for row in execution_rows if row.bypassed),
            "violations": sum(1 for row in execution_rows if row.violations or row.bypassed),
        },
        "audit_findings": {
            "total": len(findings),
            "high_critical": sum(1 for row in findings.values() if str(row.severity).lower() in {"high", "critical"}),
        },
    }


def _group_metrics(
    entries: list[dict[str, Any]],
    *,
    version: PromptVersion | None,
    version_id: str,
    variant: str,
    target_share: float | None,
    assignment_count: int | None,
    task_labels: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    requests = len(entries)
    users = {entry["user_id"] for entry in entries if entry["user_id"]}
    sessions = {entry["session_id"] for entry in entries if entry["session_id"]}
    latencies = [
        float(entry["trace"].latency_ms)
        for entry in entries
        if entry["trace"] is not None and entry["trace"].latency_ms is not None
    ]
    traces = [entry["trace"] for entry in entries if entry["trace"] is not None]
    total_tokens = sum(int(trace.total_tokens or 0) for trace in traces)
    prompt_tokens = sum(int(trace.prompt_tokens or 0) for trace in traces)
    completion_tokens = sum(int(trace.completion_tokens or 0) for trace in traces)
    total_cost = sum(float(trace.cost_usd or 0.0) for trace in traces)
    errors = sum(
        1
        for trace in traces
        if str(trace.status or "").lower() in {"error", "failed", "failure", "timeout", "cancelled"}
        or (trace.http_status is not None and trace.http_status >= 400)
    )
    quality_labels = [label for entry in entries if (label := _trace_quality_label(entry["trace"])) is not None]
    label_passed = sum(1 for label in quality_labels if label)
    timestamps = [entry["created_at"] for entry in entries if entry["created_at"] is not None]
    p95 = percentile(latencies, 0.95)
    p50 = percentile(latencies, 0.5)
    data: dict[str, Any] = {
        "version_id": version_id,
        "version": version.version if version else None,
        "original_variant": variant,
        "target_config_share": round(target_share, 6) if target_share is not None else None,
        "actual_assignment_count": assignment_count,
        "first_assigned_at": iso(min(timestamps)) if timestamps else None,
        "last_assigned_at": iso(max(timestamps)) if timestamps else None,
        "requests": requests,
        "unique_users": len(users),
        "unique_sessions": len(sessions),
        "latency_ms": {
            "p50": p50,
            "p95": p95,
            "avg": round(sum(latencies) / len(latencies), 4) if latencies else None,
            "numerator": len(latencies),
            "denominator": requests,
            "coverage": _pct(len(latencies), requests),
            "note": "latency uses requests as denominator; coverage is non-null latency / requests",
        },
        "tokens": {
            "avg_total_tokens": round(total_tokens / requests, 4) if requests else None,
            "total_tokens": total_tokens,
            "avg_prompt_tokens": round(prompt_tokens / requests, 4) if requests else None,
            "avg_completion_tokens": round(completion_tokens / requests, 4) if requests else None,
            "numerator": sum(1 for trace in traces if trace.total_tokens is not None),
            "denominator": requests,
            "coverage": _pct(len(traces), requests),
        },
        "cost": {
            "avg_cost_usd": round(total_cost / requests, 8) if requests else None,
            "total_cost_usd": round(total_cost, 8),
            "numerator": len(traces),
            "denominator": requests,
            "coverage": _pct(len(traces), requests),
        },
        "error_rate": {
            "value": _pct(errors, requests),
            "numerator": errors,
            "denominator": requests,
            "note": "request-level errors only; never used as task pass rate",
        },
    }
    task_rows = list(task_labels or [])
    if task_rows:
        usable = [row for row in task_rows if row.get("usable")]
        task_passed = sum(1 for row in usable if row.get("passed"))
        simulated = sum(1 for row in task_rows if row.get("trust_level") == "simulated")
        task_block = {
            "status": "ok" if usable else "not_applicable",
            "reason": None if usable else "no_verified_quality_labels",
            "pass_rate": _pct(task_passed, len(usable)) if usable else None,
            "numerator": task_passed,
            "denominator": len(usable),
            "coverage": _pct(len(usable), requests),
            "source": "task_outcomes",
            "independent_tasks": len(task_rows),
            "excluded_simulated": simulated,
            "note": (
                "task metrics use deduplicated verified/trusted task-level outcomes; "
                "request success rate is not substituted and simulated labels are excluded"
            ),
        }
    else:
        task_block = {
            "status": "ok" if quality_labels else "not_applicable",
            "reason": None if quality_labels else "no_verified_quality_labels",
            "pass_rate": _pct(label_passed, len(quality_labels)) if quality_labels else None,
            "numerator": label_passed,
            "denominator": len(quality_labels),
            "coverage": _pct(len(quality_labels), requests),
            "note": "task metrics require explicit verified quality labels; request success rate is not substituted",
        }
    data["task_metrics"] = task_block
    if requests > 0:
        data["actual_request_share"] = None  # filled by caller
    return data


def _task_outcome_rows_by_variant(
    db: Session,
    asset: PromptAsset,
    *,
    experiment_id: str | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Group deduplicated TaskOutcome rows by (version_id, variant) for online task metrics."""
    from ..models import TaskOutcome
    from .task_outcome import GATE_LABEL_STATUSES, GATE_TRUST_LEVELS

    stmt = select(TaskOutcome).where(TaskOutcome.workspace_id == asset.workspace_id, TaskOutcome.asset_id == asset.id)
    if experiment_id:
        stmt = stmt.where(TaskOutcome.experiment_id == experiment_id)
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in db.scalars(stmt):
        usable = row.trust_level in GATE_TRUST_LEVELS and row.label_status in GATE_LABEL_STATUSES
        grouped[(row.version_id or "", row.variant or "stable")].append(
            {
                "task_id": row.task_id,
                "usable": usable,
                "passed": row.label_status == "pass",
                "trust_level": row.trust_level,
                "label_status": row.label_status,
            }
        )
    return grouped


def compute_ab_stats(
    db: Session,
    asset: PromptAsset,
    *,
    experiment_id: str | None = None,
    version_id: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    app: str | None = None,
    provider_id: str | None = None,
    start_time: str | datetime | None = None,
    end_time: str | datetime | None = None,
) -> dict[str, Any]:
    start = start_time if isinstance(start_time, datetime) else _parse_dt(start_time)
    end = end_time if isinstance(end_time, datetime) else _parse_dt(end_time)
    usage_rows = _request_usage_rows(db, asset, start=start, end=end)
    trace_ids = [row.trace_id for row in usage_rows if row.trace_id]
    traces = {row.id: row for row in db.scalars(select(Trace).where(Trace.id.in_(trace_ids)))} if trace_ids else {}
    versions = _version_map(db, asset.id)
    releases = list(
        db.scalars(
            select(PromptRelease)
            .where(PromptRelease.asset_id == asset.id)
            .order_by(PromptRelease.created_at.asc(), PromptRelease.id.asc())
        )
    )
    release_by_id = {row.id: row for row in releases}
    binding_stats = _binding_stats(db, asset.id)
    task_outcomes_by_variant = _task_outcome_rows_by_variant(db, asset, experiment_id=experiment_id)

    entries: list[dict[str, Any]] = []
    for row in usage_rows:
        trace = traces.get(row.trace_id or "")
        if model and (trace is None or model not in {trace.model, trace.requested_model}):
            continue
        if app and _trace_app(trace) != app:
            continue
        if provider_id and (trace is None or trace.provider_id != provider_id):
            continue
        if version_id and row.version_id != version_id:
            continue
        if variant and (row.variant or "stable") != variant:
            continue
        if experiment_id and row.experiment_id != experiment_id:
            continue
        entries.append(
            {
                "usage": row,
                "trace": trace,
                "trace_id": row.trace_id,
                "experiment_id": row.experiment_id,
                "version_id": row.version_id,
                "variant": row.variant or "stable",
                "user_id": _trace_user(trace),
                "session_id": row.session_id or (trace.session_id if trace is not None else None) or "",
                "app": _trace_app(trace),
                "model": (trace.model if trace is not None else None),
                "created_at": row.created_at,
            }
        )

    if experiment_id:
        relevant_trace_ids = sorted({entry["trace_id"] for entry in entries if entry["trace_id"]})
    else:
        relevant_trace_ids = sorted({entry["trace_id"] for entry in entries if entry["trace_id"]})

    groups: dict[str, dict[tuple[str, str], list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for entry in entries:
        bucket = entry["experiment_id"] or "__non_experiment__"
        groups[bucket][(entry["version_id"], entry["variant"])].append(entry)

    experiment_ids = sorted(key for key in groups if key != "__non_experiment__")
    for exp_id in sorted(binding_stats):
        if exp_id not in groups and (not experiment_id or exp_id == experiment_id):
            experiment_ids.append(exp_id)
    experiment_ids = sorted(set(experiment_ids))

    release_changes = [
        {
            "release_id": row.id,
            "experiment_id": row.experiment_id,
            "action": row.action,
            "routing_revision": row.routing_revision,
            "canary_version_id": row.canary_version_id,
            "canary_percent": row.canary_percent,
            "from_active_version_id": row.from_active_version_id,
            "to_active_version_id": row.to_active_version_id,
            "routing_key": row.routing_key,
            "gate_report_id": row.gate_report_id,
            "eval_experiment_id": row.eval_experiment_id,
            "operator": row.operator or "",
            "note": row.note or "",
            "created_at": iso(row.created_at),
        }
        for row in releases
    ]

    def build_experiment(exp_id: str) -> dict[str, Any]:
        exp_releases = [row for row in releases if row.experiment_id == exp_id]
        rollout_releases = [row for row in exp_releases if row.action == "rollout"]
        active = asset.current_experiment_id == exp_id and bool(asset.canary_version_id)
        last_rollout = rollout_releases[-1] if rollout_releases else None
        target_percent = last_rollout.canary_percent if last_rollout is not None else 0
        target_canary_version = (
            last_rollout.canary_version_id if last_rollout is not None else None
        ) or asset.canary_version_id
        target_stable_version = asset.active_version_id
        if last_rollout is not None:
            # During rollout, to_active_version_id is the stable version being compared.
            target_stable_version = last_rollout.to_active_version_id or target_stable_version
        group_map = groups.get(exp_id) or {}
        total_requests = sum(len(items) for items in group_map.values())
        all_users_by_group = {
            key: {entry["user_id"] for entry in items if entry["user_id"]} for key, items in group_map.items()
        }
        all_sessions_by_group = {
            key: {entry["session_id"] for entry in items if entry["session_id"]} for key, items in group_map.items()
        }
        exp_users = set().union(*all_users_by_group.values()) if all_users_by_group else set()
        exp_sessions = set().union(*all_sessions_by_group.values()) if all_sessions_by_group else set()
        assignments_for_exp = binding_stats.get(exp_id, {})
        assignment_total = sum(assignments_for_exp.values())
        variants: list[dict[str, Any]] = []
        for (ver_id, original_variant), items in sorted(group_map.items(), key=lambda item: (item[0][1], item[0][0])):
            share_target = None
            if target_canary_version and ver_id == target_canary_version and original_variant == "canary":
                share_target = target_percent / 100.0
            elif ver_id == target_stable_version and original_variant == "stable":
                share_target = (100 - target_percent) / 100.0
            elif original_variant == "canary":
                share_target = target_percent / 100.0
            else:
                share_target = (100 - target_percent) / 100.0
            metrics = _group_metrics(
                items,
                version=versions.get(ver_id),
                version_id=ver_id,
                variant=original_variant,
                target_share=share_target,
                assignment_count=assignments_for_exp.get((ver_id, original_variant)),
                task_labels=task_outcomes_by_variant.get((ver_id, original_variant), []),
            )
            metrics["actual_request_share"] = _pct(len(items), total_requests)
            metrics["actual_user_share"] = _pct(
                len(all_users_by_group[key := (ver_id, original_variant)]), len(exp_users)
            )
            metrics["actual_session_share"] = _pct(len(all_sessions_by_group[key]), len(exp_sessions))
            metrics["actual_assignment_share"] = _pct(
                assignments_for_exp.get((ver_id, original_variant), 0), assignment_total
            )
            entry_trace_ids = sorted({entry["trace_id"] for entry in items if entry["trace_id"]})
            metrics["security"] = _security_for_traces(db, asset.workspace_id, entry_trace_ids)
            variants.append(metrics)

        # Strata by routing revision (and first-assignment time is carried per variant).
        strata_acc: dict[str, dict[tuple[str, str], list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for (ver_id, original_variant), items in group_map.items():
            for entry in items:
                usage = entry["usage"]
                release = release_by_id.get(usage.release_id or "")
                revision = release.routing_revision if release is not None else None
                if revision is None:
                    inferred = None
                    for candidate in exp_releases:
                        if candidate.created_at <= usage.created_at:
                            inferred = candidate
                    if inferred is None and exp_releases:
                        inferred = exp_releases[0]
                    revision = inferred.routing_revision if inferred is not None else 0
                strata_acc[str(revision)][(ver_id, original_variant)].append(entry)
        strata: list[dict[str, Any]] = []
        for revision in sorted(strata_acc, key=lambda value: int(value)):
            rev_release = next((row for row in exp_releases if str(row.routing_revision) == revision), None)
            per_variant: list[dict[str, Any]] = []
            for (ver_id, original_variant), items in strata_acc[revision].items():
                trace_ids_for_rev = [entry["trace_id"] for entry in items if entry["trace_id"]]
                trace_rows = [entry["trace"] for entry in items if entry["trace"] is not None]
                latencies = [float(trace.latency_ms) for trace in trace_rows if trace.latency_ms is not None]
                errors = sum(
                    1
                    for trace in trace_rows
                    if str(trace.status or "").lower() in {"error", "failed", "failure", "timeout"}
                )
                per_variant.append(
                    {
                        "version_id": ver_id,
                        "version": versions[ver_id].version if ver_id in versions else None,
                        "original_variant": original_variant,
                        "requests": len(items),
                        "unique_users": len({entry["user_id"] for entry in items if entry["user_id"]}),
                        "unique_sessions": len({entry["session_id"] for entry in items if entry["session_id"]}),
                        "error_rate": _pct(errors, len(items)),
                        "avg_total_tokens": round(
                            sum(int(entry["trace"].total_tokens or 0) for entry in items if entry["trace"])
                            / len(items),
                            4,
                        )
                        if items
                        else None,
                        "p95_latency_ms": percentile(latencies, 0.95),
                        "security": _security_for_traces(db, asset.workspace_id, trace_ids_for_rev),
                    }
                )
            strata.append(
                {
                    "routing_revision": int(revision),
                    "release_id": rev_release.id if rev_release is not None else None,
                    "canary_percent": rev_release.canary_percent if rev_release is not None else None,
                    "created_at": iso(rev_release.created_at) if rev_release is not None else None,
                    "variants": per_variant,
                }
            )

        canary_entry = next((item for item in variants if item["original_variant"] == "canary"), None)
        stable_entry = next((item for item in variants if item["original_variant"] == "stable"), None)
        comparison: dict[str, Any] | None = None
        if canary_entry and stable_entry:
            comparison = {
                "analysis_unit": "user",
                "canary_version_id": canary_entry["version_id"],
                "stable_version_id": stable_entry["version_id"],
                "request_denominator": {
                    "canary": canary_entry["requests"],
                    "stable": stable_entry["requests"],
                },
                "error_rate_delta": _delta(canary_entry["error_rate"]["value"], stable_entry["error_rate"]["value"]),
                "p95_latency_ms_delta": _delta(canary_entry["latency_ms"]["p95"], stable_entry["latency_ms"]["p95"]),
                "avg_tokens_delta": _delta(
                    canary_entry["tokens"]["avg_total_tokens"],
                    stable_entry["tokens"]["avg_total_tokens"],
                ),
                "avg_cost_usd_delta": _delta(
                    canary_entry["cost"]["avg_cost_usd"], stable_entry["cost"]["avg_cost_usd"]
                ),
                "task_pass_rate_delta": (
                    _delta(
                        canary_entry["task_metrics"]["pass_rate"],
                        stable_entry["task_metrics"]["pass_rate"],
                    )
                    if canary_entry["task_metrics"]["status"] == "ok" and stable_entry["task_metrics"]["status"] == "ok"
                    else None
                ),
                "note": "descriptive online comparison clustered by user; no early peeking or automatic promotion",
            }
        return {
            "experiment_id": exp_id,
            "status": "active" if active else "ended",
            "target_config": {
                "canary_version_id": target_canary_version,
                "stable_version_id": target_stable_version,
                "canary_percent": target_percent,
                "routing_key": asset.routing_key,
                "frozen_at": iso(exp_releases[0].created_at) if exp_releases else None,
            },
            "release_revisions": [
                {
                    "release_id": row.id,
                    "action": row.action,
                    "routing_revision": row.routing_revision,
                    "canary_version_id": row.canary_version_id,
                    "canary_percent": row.canary_percent,
                    "created_at": iso(row.created_at),
                    "operator": row.operator or "",
                    "note": row.note or "",
                }
                for row in exp_releases
            ],
            "requests": total_requests,
            "unique_users": len(exp_users),
            "unique_sessions": len(exp_sessions),
            "variants": variants,
            "comparison": comparison,
            "strata_by_routing_revision": strata,
            "archived_sessions_kept_in_original_experiment": not active,
        }

    experiments = [build_experiment(exp_id) for exp_id in experiment_ids]
    non_experiment_groups = groups.get("__non_experiment__") or {}
    non_total = sum(len(items) for items in non_experiment_groups.values())
    non_variants: list[dict[str, Any]] = []
    for (ver_id, original_variant), items in sorted(non_experiment_groups.items()):
        metrics = _group_metrics(
            items,
            version=versions.get(ver_id),
            version_id=ver_id,
            variant=original_variant,
            target_share=None,
            assignment_count=None,
        )
        metrics["actual_request_share"] = _pct(len(items), non_total)
        trace_ids_for_group = sorted({entry["trace_id"] for entry in items if entry["trace_id"]})
        metrics["security"] = _security_for_traces(db, asset.workspace_id, trace_ids_for_group)
        non_variants.append(metrics)

    # Multi-asset global security dedupe and fixed-other-asset combinations.
    workspace_usage_for_traces = (
        list(
            db.scalars(
                select(AssetUsage).where(
                    AssetUsage.workspace_id == asset.workspace_id,
                    AssetUsage.trace_id.in_(relevant_trace_ids),
                )
            )
        )
        if relevant_trace_ids
        else []
    )
    unique_event_ids: set[tuple[str, str]] = set()
    per_asset_events: dict[str, set[tuple[str, str]]] = defaultdict(set)
    event_type_counts: Counter[str] = Counter()
    for row in workspace_usage_for_traces:
        if row.source_event_type not in _SECURITY_USAGE_TYPES:
            continue
        key = (row.source_event_type, row.source_event_id)
        unique_event_ids.add(key)
        per_asset_events[row.asset_id].add(key)
        event_type_counts[row.source_event_type] += 1
    combo_counter: Counter[tuple[tuple[str, str], ...]] = Counter()
    combos_by_trace: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for row in workspace_usage_for_traces:
        if row.trace_id and row.source_event_type == "trace":
            combos_by_trace[row.trace_id].add((row.asset_id, row.version_id))
    for combo in combos_by_trace.values():
        combo_counter[tuple(sorted(combo))] += 1
    combinations = []
    for combo, count in sorted(combo_counter.items(), key=lambda item: (-item[1], item[0])):
        others = tuple((aid, vid) for aid, vid in combo if aid != asset.id)
        combinations.append(
            {
                "assets": [
                    {
                        "asset_id": aid,
                        "asset": (db.get(PromptAsset, aid).name if db.get(PromptAsset, aid) else aid),
                        "version_id": vid,
                    }
                    for aid, vid in combo
                ],
                "requests": count,
                "target_asset_present": any(aid == asset.id for aid, _ in combo),
                "other_assets": [{"asset_id": aid, "version_id": vid} for aid, vid in others],
            }
        )
    other_signatures = {tuple((aid, vid) for aid, vid in combo if aid != asset.id) for combo in combo_counter}
    controlled = len(other_signatures) <= 1
    multi_asset = {
        "target_asset_id": asset.id,
        "dedupe_unit": "source_event_type:source_event_id",
        "global_unique_security_events": len(unique_event_ids),
        "per_asset_security_event_counts": {aid: len(events) for aid, events in sorted(per_asset_events.items())},
        "event_type_rows_scanned": dict(event_type_counts),
        "note": (
            "Global security totals dedupe independent event IDs; per-asset/per-version views may "
            "list the same event under multiple assets."
        ),
        "combinations": combinations,
        "fixed_other_assets": controlled,
        "causal_attribution": ("per_version_delta_interpretable" if controlled else "combination_effect_only"),
    }
    return {
        "asset_id": asset.id,
        "asset_name": asset.name,
        "asset_type": asset.asset_type,
        "workspace_id": asset.workspace_id,
        "generated_at": iso(datetime.utcnow()),
        "filters": {
            "experiment_id": experiment_id,
            "version_id": version_id,
            "variant": variant,
            "model": model,
            "app": app,
            "provider_id": provider_id,
            "start_time": iso(start),
            "end_time": iso(end),
        },
        "release_changes": release_changes,
        "experiments": experiments,
        "non_experiment": {
            "requests": non_total,
            "variants": non_variants,
            "note": "traffic without experiment attribution (stable / emergency override / anonymous) is reported separately",
        },
        "multi_asset": multi_asset,
        "metric_notes": {
            "request_metrics_denominator": "unique requests (trace-level asset usage)",
            "task_metrics_denominator": "verified task quality labels only; request success rate is never substituted",
            "end_of_experiment_sessions": "existing session bindings keep their original experiment_id and variant attribution",
        },
    }


def _delta(treatment: float | None, baseline: float | None) -> float | None:
    if treatment is None or baseline is None:
        return None
    return round(treatment - baseline, 6)
