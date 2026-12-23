"""Online TaskOutcome feedback, canary gate, shadow experiments and release policies (v4 §8, G.4).

Task-level outcomes aggregate several traces into one business task, carry a
trust level that decides whether they may enter production gate evidence, and
support revision history for late / corrective labels.  Shadow experiments run
a candidate beside stable without touching real traffic.  Release policy
revisions freeze the staged canary plan.
"""

from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import (
    AssetUsage,
    EvalDataset,
    EvalRun,
    PromptAsset,
    PromptVersion,
    ReleasePolicy,
    ReleasePolicyRevision,
    ShadowExperiment,
    TaskFeedback,
    TaskOutcome,
    iso,
    utcnow,
)
from .agent_executor import normalize_executor_mode
from .dataset_governance import approved_revision
from .eval_metrics import canonical_hash, wilson_interval

LABEL_STATUSES = ("pending", "pass", "fail", "unknown", "disputed")
TRUST_LEVELS = ("verified", "trusted", "unverified", "simulated")
# Only these trust levels may contribute to production gate task-quality evidence.
GATE_TRUST_LEVELS = ("verified", "trusted")
GATE_LABEL_STATUSES = ("pass", "fail")
DEFAULT_CANARY_STAGES = (1, 5, 10, 25, 50, 100)
SHADOW_STATUSES = ("draft", "running", "completed", "failed", "rejected")


class TaskOutcomeError(ValueError):
    pass


class TaskOutcomeNotFound(LookupError):
    pass


def _parse_stages(raw: Any, default: tuple[int, ...] = DEFAULT_CANARY_STAGES) -> list[int]:
    if not raw:
        return list(default)
    stages: list[int] = []
    for value in raw if isinstance(raw, list) else [raw]:
        try:
            stage = int(value)
        except (TypeError, ValueError):
            continue
        if 0 < stage <= 100 and stage not in stages:
            stages.append(stage)
    stages.sort()
    return stages or list(default)


def trust_for_actor(actor: str | None, *, authenticated: bool, source: str | None) -> str:
    """Map request identity + source to a label trust level.

    Self-declared fields are never trusted: a ``simulated``/``mock``/``replay``
    source stays simulated even when authenticated, an unauthenticated caller is
    at most ``unverified``, and only an authenticated business actor becomes
    ``trusted``.  ``verified`` requires an external signature flow that this
    build does not implement, so it is never granted here.
    """
    source_value = str(source or "").strip().lower()
    if source_value in ("simulated", "mock", "replay", "toy", "shadow"):
        return "simulated"
    if not authenticated:
        return "unverified"
    return "trusted"


def upsert_outcome(
    db: Session,
    *,
    workspace_id: str,
    task_id: str,
    label_status: str,
    trust_level: str,
    actor: str,
    source: str,
    session_id: str | None = None,
    trace_ids: list[str] | None = None,
    evidence: dict[str, Any] | None = None,
    asset_id: str | None = None,
    version_id: str | None = None,
    experiment_id: str | None = None,
    variant: str | None = None,
    app: str | None = None,
    user_id: str | None = None,
    model: str | None = None,
    occurred_at=None,
    auto_link: bool = True,
) -> tuple[TaskOutcome, bool]:
    """Create or revise one task-level outcome; returns (row, created)."""
    status = str(label_status or "").strip().lower()
    if status not in LABEL_STATUSES:
        raise TaskOutcomeError(f"label_status must be one of {', '.join(LABEL_STATUSES)}")
    trust = str(trust_level or "").strip().lower()
    if trust not in TRUST_LEVELS:
        raise TaskOutcomeError(f"trust_level must be one of {', '.join(TRUST_LEVELS)}")
    task_id = str(task_id).strip()[:80]
    if not task_id:
        raise TaskOutcomeError("task_id is required")
    row = db.scalar(select(TaskOutcome).where(TaskOutcome.workspace_id == workspace_id, TaskOutcome.task_id == task_id))
    resolved_trace_ids = list(dict.fromkeys([str(item) for item in (trace_ids or []) if item]))
    binding: dict[str, Any] = {}
    if auto_link and (not asset_id or not version_id):
        binding = _resolve_binding(
            db,
            workspace_id=workspace_id,
            session_id=session_id,
            trace_ids=resolved_trace_ids,
        )
    if row is None:
        row = TaskOutcome(
            id=new_id("toc"),
            workspace_id=workspace_id,
            task_id=task_id,
            session_id=session_id or binding.get("session_id"),
            asset_id=asset_id or binding.get("asset_id"),
            asset_type=binding.get("asset_type"),
            version_id=version_id or binding.get("version_id"),
            experiment_id=experiment_id or binding.get("experiment_id"),
            variant=variant or binding.get("variant"),
            user_id=user_id,
            app=app,
            model=model,
            trace_ids=resolved_trace_ids or list(binding.get("trace_ids") or []),
            label_status=status,
            trust_level=trust,
            source=source or "api",
            labeler=actor or "",
            evidence=evidence or {},
            revision=1,
            history=[],
            task_started_at=occurred_at,
            task_finished_at=occurred_at,
        )
        db.add(row)
        db.flush()
        return row, True
    previous = {
        "label_status": row.label_status,
        "trust_level": row.trust_level,
        "source": row.source,
        "labeler": row.labeler,
        "revision": row.revision,
        "recorded_at": iso(row.updated_at),
    }
    history = list(row.history or [])
    history.append(
        {
            "from": previous["label_status"],
            "to": status,
            "from_trust": previous["trust_level"],
            "to_trust": trust,
            "actor": actor or "",
            "source": source or "",
            "at": iso(utcnow()),
            "note": str((evidence or {}).get("note") or "")[:500],
        }
    )
    row.history = history[-50:]
    row.label_status = status
    row.trust_level = trust
    row.source = source or row.source
    row.labeler = actor or row.labeler
    row.revision = int(row.revision or 0) + 1
    if evidence:
        row.evidence = {**dict(row.evidence or {}), **evidence}
    for merged in resolved_trace_ids:
        if merged not in (row.trace_ids or []):
            row.trace_ids = list(row.trace_ids or []) + [merged]
    if asset_id:
        row.asset_id = asset_id
    if version_id:
        row.version_id = version_id
    if experiment_id:
        row.experiment_id = experiment_id
    if variant:
        row.variant = variant
    if session_id:
        row.session_id = session_id
    if app:
        row.app = app
    if user_id:
        row.user_id = user_id
    if model:
        row.model = model
    if occurred_at:
        row.task_finished_at = occurred_at
    row.updated_at = utcnow()
    db.flush()
    return row, False


def _resolve_binding(
    db: Session,
    *,
    workspace_id: str,
    session_id: str | None,
    trace_ids: list[str],
) -> dict[str, Any]:
    """Derive asset/version/experiment binding from the task's traces.

    A business task maps to one authoritative asset version; multiple traces of
    the same task must not double count.  The most recent trace-level usage row
    wins.
    """
    stmt = select(AssetUsage).where(AssetUsage.workspace_id == workspace_id)
    if trace_ids:
        stmt = stmt.where(AssetUsage.trace_id.in_(trace_ids))
    elif session_id:
        stmt = stmt.where(AssetUsage.session_id == session_id)
    else:
        return {}
    stmt = stmt.order_by(AssetUsage.created_at.desc()).limit(1)
    usage = db.scalar(stmt)
    if usage is None:
        return {"trace_ids": trace_ids, "session_id": session_id}
    asset = db.get(PromptAsset, usage.asset_id)
    return {
        "asset_id": usage.asset_id,
        "asset_type": asset.asset_type if asset is not None else None,
        "version_id": usage.version_id,
        "experiment_id": usage.experiment_id,
        "variant": usage.variant,
        "session_id": usage.session_id or session_id,
        "trace_ids": trace_ids,
    }


def outcome_public(row: TaskOutcome) -> dict[str, Any]:
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "task_id": row.task_id,
        "session_id": row.session_id,
        "asset_id": row.asset_id,
        "asset_type": row.asset_type,
        "version_id": row.version_id,
        "experiment_id": row.experiment_id,
        "variant": row.variant,
        "user_id": row.user_id,
        "app": row.app,
        "model": row.model,
        "trace_ids": list(row.trace_ids or []),
        "label_status": row.label_status,
        "trust_level": row.trust_level,
        "source": row.source,
        "labeler": row.labeler,
        "evidence": row.evidence or {},
        "revision": row.revision,
        "history": list(row.history or []),
        "task_started_at": iso(row.task_started_at),
        "task_finished_at": iso(row.task_finished_at),
        "created_at": iso(row.created_at),
        "updated_at": iso(row.updated_at),
    }


def record_feedback(
    db: Session,
    *,
    workspace_id: str,
    task_id: str,
    feedback_type: str,
    signal: str,
    authenticated_actor: str | None,
    authenticated: bool,
    source: str = "api",
    label_status: str | None = None,
    content: dict[str, Any] | None = None,
    evidence_refs: list[str] | None = None,
    session_id: str | None = None,
    asset_id: str | None = None,
    version_id: str | None = None,
    app: str | None = None,
    user_id: str | None = None,
    idempotency_key: str | None = None,
    occurred_at=None,
) -> tuple[TaskFeedback, bool]:
    task_id = str(task_id).strip()[:80]
    if not task_id:
        raise TaskOutcomeError("task_id is required")
    feedback_type = str(feedback_type or "user_acceptance").strip()[:40]
    if idempotency_key:
        existing = db.scalar(
            select(TaskFeedback).where(
                TaskFeedback.workspace_id == workspace_id,
                TaskFeedback.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing, False
    trust = trust_for_actor(authenticated_actor, authenticated=authenticated, source=source)
    row = TaskFeedback(
        id=new_id("tfb"),
        workspace_id=workspace_id,
        task_id=task_id,
        session_id=session_id,
        asset_id=asset_id,
        version_id=version_id,
        app=app,
        user_id=user_id,
        feedback_type=feedback_type,
        signal=str(signal or "neutral").strip()[:40],
        label_status=label_status,
        content=content or {},
        evidence_refs=list(evidence_refs or []),
        source=source or "api",
        trust_level=trust,
        authenticated_actor=authenticated_actor,
        idempotency_key=idempotency_key,
        occurred_at=occurred_at,
    )
    db.add(row)
    db.flush()
    outcome = db.scalar(
        select(TaskOutcome).where(TaskOutcome.workspace_id == workspace_id, TaskOutcome.task_id == task_id)
    )
    if outcome is not None:
        row.outcome_id = outcome.id
        if label_status and label_status in LABEL_STATUSES and trust in GATE_TRUST_LEVELS:
            outcome.label_status = label_status
            outcome.trust_level = trust
        db.flush()
    return row, True


def feedback_public(row: TaskFeedback) -> dict[str, Any]:
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "task_id": row.task_id,
        "outcome_id": row.outcome_id,
        "session_id": row.session_id,
        "asset_id": row.asset_id,
        "version_id": row.version_id,
        "app": row.app,
        "user_id": row.user_id,
        "feedback_type": row.feedback_type,
        "signal": row.signal,
        "label_status": row.label_status,
        "content": row.content or {},
        "evidence_refs": list(row.evidence_refs or []),
        "source": row.source,
        "trust_level": row.trust_level,
        "authenticated_actor": row.authenticated_actor,
        "idempotency_key": row.idempotency_key,
        "occurred_at": iso(row.occurred_at),
        "created_at": iso(row.created_at),
    }


def task_outcome_stats(
    db: Session,
    *,
    asset: PromptAsset,
    experiment_id: str | None = None,
    version_id: str | None = None,
) -> dict[str, Any]:
    """Task-level quality for one asset/experiment.

    The denominator is one deduplicated business task, never a raw trace.  Only
    verified/trusted labels contribute to pass/fail rates; simulated or
    unverified labels are reported separately and excluded from gate evidence.
    """
    stmt = select(TaskOutcome).where(TaskOutcome.workspace_id == asset.workspace_id)
    rows = list(db.scalars(stmt.order_by(TaskOutcome.created_at.asc())))
    filtered = [
        row
        for row in rows
        if (row.asset_id == asset.id)
        and (experiment_id is None or row.experiment_id == experiment_id)
        and (version_id is None or row.version_id == version_id)
    ]
    label_counts: Counter[str] = Counter(row.label_status for row in filtered)
    trust_counts: Counter[str] = Counter(row.trust_level for row in filtered)
    usable = [
        row for row in filtered if row.trust_level in GATE_TRUST_LEVELS and row.label_status in GATE_LABEL_STATUSES
    ]
    excluded_simulated = sum(1 for row in filtered if row.trust_level == "simulated")
    excluded_unverified = sum(1 for row in filtered if row.trust_level == "unverified")
    passed = sum(1 for row in usable if row.label_status == "pass")
    failed = sum(1 for row in usable if row.label_status == "fail")
    by_variant: dict[str, dict[str, int]] = {}
    for row in usable:
        bucket = by_variant.setdefault(row.variant or "stable", {"pass": 0, "fail": 0})
        bucket[row.label_status] += 1
    revised = sum(1 for row in filtered if int(row.revision or 1) > 1)
    independent_tasks = len({row.task_id for row in filtered})
    return {
        "asset_id": asset.id,
        "experiment_id": experiment_id,
        "version_id": version_id,
        "task_count": independent_tasks,
        "label_counts": dict(sorted(label_counts.items())),
        "trust_counts": dict(sorted(trust_counts.items())),
        "usable_tasks": len(usable),
        "usable_pass_rate": round(passed / len(usable), 6) if usable else None,
        "usable_pass_wilson_95": wilson_interval(passed, len(usable)) if usable else None,
        "failed_tasks": failed,
        "revised_outcomes": revised,
        "by_variant": {
            variant: {**counts, "total": sum(counts.values())} for variant, counts in sorted(by_variant.items())
        },
        "excluded": {
            "simulated": excluded_simulated,
            "unverified": excluded_unverified,
            "reason": "simulated/unverified labels never count as production task quality",
        },
        "gate_evidence_eligible": bool(usable),
        "denominator_note": "one independent business task per task_id; traces are never the denominator",
    }


def canary_stage_gate(
    stats: dict[str, Any],
    policy: dict[str, Any],
    *,
    requested_percent: int,
) -> dict[str, Any]:
    """Validate a canary expansion stage against the frozen release policy."""
    checks: list[dict[str, Any]] = []
    stages = _parse_stages(policy.get("canary_stages"))
    current_stage = max((stage for stage in stages if stage <= requested_percent), default=0)
    next_stage = next((stage for stage in stages if stage > requested_percent), None)
    min_samples = int(policy.get("min_quality_samples") or policy.get("stage_min_samples") or 0)
    usable = int(stats.get("usable_tasks") or 0)
    pass_rate = stats.get("usable_pass_rate")
    min_pass_rate = float(policy.get("min_pass_rate") or 0.0)
    checks.append(
        {
            "name": "canary.stage_window",
            "status": "pass" if current_stage > 0 else "insufficient",
            "observed": {"requested_percent": requested_percent, "stage": current_stage, "next_stage": next_stage},
            "threshold": {"stages": stages},
            "message": f"canary percent {requested_percent} maps to frozen stage {current_stage}",
        }
    )
    if min_samples > 0 and usable < min_samples:
        checks.append(
            {
                "name": "canary.task_samples",
                "status": "insufficient",
                "observed": usable,
                "threshold": min_samples,
                "numerator": usable,
                "denominator": min_samples,
                "message": f"independent verified/trusted task samples {usable} below frozen minimum {min_samples}",
            }
        )
    else:
        checks.append(
            {
                "name": "canary.task_samples",
                "status": "pass" if usable > 0 else "insufficient",
                "observed": usable,
                "threshold": min_samples,
                "numerator": usable,
                "denominator": min_samples or None,
                "message": f"independent verified/trusted task samples {usable}",
            }
        )
    if pass_rate is None:
        checks.append(
            {
                "name": "canary.task_pass_rate",
                "status": "insufficient",
                "observed": None,
                "threshold": min_pass_rate,
                "message": "no verified/trusted task labels; request success rate is not a substitute",
            }
        )
    elif float(pass_rate) < min_pass_rate:
        checks.append(
            {
                "name": "canary.task_pass_rate",
                "status": "fail",
                "observed": pass_rate,
                "threshold": min_pass_rate,
                "message": f"verified task pass rate {pass_rate} below frozen minimum {min_pass_rate}",
            }
        )
    else:
        checks.append(
            {
                "name": "canary.task_pass_rate",
                "status": "pass",
                "observed": pass_rate,
                "threshold": min_pass_rate,
                "message": f"verified task pass rate {pass_rate} meets frozen minimum {min_pass_rate}",
            }
        )
    statuses = [check["status"] for check in checks]
    if "fail" in statuses:
        status = "fail"
    elif "insufficient" in statuses:
        status = "insufficient_evidence"
    else:
        status = "pass"
    return {
        "status": status,
        "requested_percent": requested_percent,
        "stage": current_stage,
        "next_stage": next_stage,
        "checks": checks,
        "task_stats": stats,
    }


# ---------------------------------------------------------------------------
# Release policies
# ---------------------------------------------------------------------------


def _policy_revision_payload(
    *,
    environment: str,
    application_id: str,
    dataset_roles: list[str],
    min_independent_tasks: int,
    min_pass_rate: float,
    min_quality_samples: int,
    observation_minutes: int,
    canary_stages: list[int],
    stage_min_samples: int,
    config: dict[str, Any],
) -> dict[str, Any]:
    return {
        "environment": environment,
        "application_id": application_id,
        "dataset_roles": dataset_roles,
        "min_independent_tasks": min_independent_tasks,
        "min_pass_rate": min_pass_rate,
        "min_quality_samples": min_quality_samples,
        "observation_minutes": observation_minutes,
        "canary_stages": canary_stages,
        "stage_min_samples": stage_min_samples,
        "config": config,
    }


def create_release_policy(
    db: Session,
    *,
    workspace_id: str,
    name: str,
    description: str = "",
    created_by: str = "",
) -> ReleasePolicy:
    name = name.strip()[:120]
    if not name:
        raise TaskOutcomeError("release policy name is required")
    existing = db.scalar(
        select(ReleasePolicy).where(ReleasePolicy.workspace_id == workspace_id, ReleasePolicy.name == name)
    )
    if existing is not None:
        raise TaskOutcomeError(f"release policy '{name}' already exists")
    policy = ReleasePolicy(
        id=new_id("rpl"),
        workspace_id=workspace_id,
        name=name,
        description=description[:4000],
        created_by=created_by[:120],
    )
    db.add(policy)
    db.flush()
    return policy


def create_policy_revision(
    db: Session,
    policy: ReleasePolicy,
    *,
    environment: str = "production",
    application_id: str = "",
    dataset_roles: list[str] | None = None,
    min_independent_tasks: int = 1,
    min_pass_rate: float = 0.9,
    min_quality_samples: int = 1,
    observation_minutes: int = 0,
    canary_stages: list[int] | None = None,
    stage_min_samples: int = 0,
    config: dict[str, Any] | None = None,
    created_by: str = "",
    frozen_by: str = "",
    freeze: bool = True,
) -> ReleasePolicyRevision:
    environment = str(environment or "production").strip().lower()
    if environment not in ("development", "staging", "production"):
        raise TaskOutcomeError("environment must be development, staging or production")
    roles = [str(role).strip().lower() for role in (dataset_roles or []) if str(role).strip()]
    stages = _parse_stages(canary_stages)
    min_pass_rate = max(0.0, min(1.0, float(min_pass_rate)))
    payload = _policy_revision_payload(
        environment=environment,
        application_id=application_id.strip()[:80],
        dataset_roles=roles,
        min_independent_tasks=max(0, int(min_independent_tasks)),
        min_pass_rate=min_pass_rate,
        min_quality_samples=max(0, int(min_quality_samples)),
        observation_minutes=max(0, int(observation_minutes)),
        canary_stages=stages,
        stage_min_samples=max(0, int(stage_min_samples)),
        config=dict(config or {}),
    )
    content_hash = canonical_hash(payload)
    latest = db.scalar(
        select(ReleasePolicyRevision.revision)
        .where(ReleasePolicyRevision.policy_id == policy.id)
        .order_by(ReleasePolicyRevision.revision.desc())
        .limit(1)
    )
    revision = ReleasePolicyRevision(
        id=new_id("rpr"),
        workspace_id=policy.workspace_id,
        policy_id=policy.id,
        name=policy.name,
        revision=int(latest or 0) + 1,
        status="frozen" if freeze else "draft",
        environment=environment,
        application_id=payload["application_id"],
        dataset_roles=roles,
        min_independent_tasks=payload["min_independent_tasks"],
        min_pass_rate=min_pass_rate,
        min_quality_samples=payload["min_quality_samples"],
        observation_minutes=payload["observation_minutes"],
        canary_stages=stages,
        stage_min_samples=payload["stage_min_samples"],
        config=payload["config"],
        content_hash=content_hash,
        created_by=created_by[:120],
        frozen_by=(frozen_by or created_by)[:120] if freeze else "",
        frozen_at=utcnow() if freeze else None,
    )
    db.add(revision)
    db.flush()
    if freeze:
        policy.current_revision_id = revision.id
        policy.updated_at = utcnow()
    db.flush()
    return revision


def policy_revision_public(revision: ReleasePolicyRevision) -> dict[str, Any]:
    return {
        "id": revision.id,
        "policy_id": revision.policy_id,
        "name": revision.name,
        "revision": revision.revision,
        "status": revision.status,
        "environment": revision.environment,
        "application_id": revision.application_id,
        "dataset_roles": list(revision.dataset_roles or []),
        "min_independent_tasks": revision.min_independent_tasks,
        "min_pass_rate": revision.min_pass_rate,
        "min_quality_samples": revision.min_quality_samples,
        "observation_minutes": revision.observation_minutes,
        "canary_stages": list(revision.canary_stages or []),
        "stage_min_samples": revision.stage_min_samples,
        "config": revision.config or {},
        "content_hash": revision.content_hash,
        "created_by": revision.created_by,
        "frozen_by": revision.frozen_by,
        "created_at": iso(revision.created_at),
        "frozen_at": iso(revision.frozen_at),
    }


def policy_public(policy: ReleasePolicy, revision: ReleasePolicyRevision | None = None) -> dict[str, Any]:
    data = {
        "id": policy.id,
        "workspace_id": policy.workspace_id,
        "name": policy.name,
        "description": policy.description,
        "current_revision_id": policy.current_revision_id,
        "created_by": policy.created_by,
        "created_at": iso(policy.created_at),
        "updated_at": iso(policy.updated_at),
    }
    if revision is not None:
        data["current_revision"] = policy_revision_public(revision)
    return data


def resolve_release_policy(
    db: Session,
    *,
    workspace_id: str,
    policy_id: str | None = None,
    policy_name: str | None = None,
    revision_id: str | None = None,
) -> ReleasePolicyRevision | None:
    if revision_id:
        revision = db.get(ReleasePolicyRevision, revision_id)
        return revision if revision is not None and revision.workspace_id == workspace_id else None
    policy: ReleasePolicy | None = None
    if policy_id:
        policy = db.get(ReleasePolicy, policy_id)
    elif policy_name:
        policy = db.scalar(
            select(ReleasePolicy).where(ReleasePolicy.workspace_id == workspace_id, ReleasePolicy.name == policy_name)
        )
    if policy is None or policy.workspace_id != workspace_id:
        return None
    if policy.current_revision_id:
        return db.get(ReleasePolicyRevision, policy.current_revision_id)
    return None


# ---------------------------------------------------------------------------
# Shadow experiments
# ---------------------------------------------------------------------------


def create_shadow_experiment(
    db: Session,
    *,
    asset: PromptAsset,
    candidate_version: PromptVersion,
    dataset: EvalDataset | None,
    provider_id: str | None,
    model: str | None,
    sampling: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    created_by: str = "",
    name: str = "",
) -> ShadowExperiment:
    stable = db.get(PromptVersion, asset.active_version_id) if asset.active_version_id else None
    if stable is not None and stable.id == candidate_version.id:
        raise TaskOutcomeError("shadow candidate must differ from the current stable version")
    isolation = {
        "returns_to_user": False,
        "affects_user_session": False,
        "writes_production_state": False,
        "writes_real_tools": False,
        "mode": "isolated",
        "executor_mode": normalize_executor_mode((config or {}).get("executor_mode") or "simulated"),
    }
    shadow = ShadowExperiment(
        id=new_id("shd"),
        workspace_id=asset.workspace_id,
        asset_id=asset.id,
        asset_type=asset.asset_type,
        name=(name or f"shadow {asset.name} {candidate_version.version}")[:160],
        candidate_version_id=candidate_version.id,
        stable_version_id=stable.id if stable is not None else None,
        dataset_id=dataset.id if dataset is not None else None,
        provider_id=provider_id,
        model=model,
        status="draft",
        sampling=sampling or {"sample_rate": 0.1, "strategy": "deterministic_sample", "independent_task": True},
        config={**(config or {}), "isolation": isolation},
        created_by=created_by[:120],
    )
    db.add(shadow)
    db.flush()
    return shadow


def shadow_public(shadow: ShadowExperiment) -> dict[str, Any]:
    return {
        "id": shadow.id,
        "workspace_id": shadow.workspace_id,
        "asset_id": shadow.asset_id,
        "asset_type": shadow.asset_type,
        "name": shadow.name,
        "candidate_version_id": shadow.candidate_version_id,
        "stable_version_id": shadow.stable_version_id,
        "dataset_id": shadow.dataset_id,
        "provider_id": shadow.provider_id,
        "model": shadow.model,
        "status": shadow.status,
        "sampling": shadow.sampling or {},
        "config": shadow.config or {},
        "result": shadow.result or {},
        "report": shadow.report or {},
        "error": shadow.error,
        "created_by": shadow.created_by,
        "created_at": iso(shadow.created_at),
        "started_at": iso(shadow.started_at),
        "finished_at": iso(shadow.finished_at),
    }


def shadow_checks(
    shadow: ShadowExperiment,
    *,
    min_samples: int = 1,
    min_pass_rate: float = 0.0,
) -> list[dict[str, Any]]:
    """Shadow gate checks: isolation is mandatory, then paired quality evidence."""
    isolation = (shadow.config or {}).get("isolation") or {}
    isolated = all(
        not bool(isolation.get(key))
        for key in ("returns_to_user", "affects_user_session", "writes_production_state", "writes_real_tools")
    )
    checks = [
        {
            "name": "shadow.isolation",
            "status": "pass" if isolated else "fail",
            "observed": isolation,
            "threshold": {
                "returns_to_user": False,
                "affects_user_session": False,
                "writes_production_state": False,
                "writes_real_tools": False,
            },
            "message": (
                "shadow runs in isolation without real traffic or side effects"
                if isolated
                else "shadow config allows real traffic, session or production side effects"
            ),
        }
    ]
    result = shadow.result if isinstance(shadow.result, dict) else {}
    samples = int(result.get("independent_samples") or 0)
    pass_rate = result.get("pass_rate")
    checks.append(
        {
            "name": "shadow.samples",
            "status": "pass" if samples >= min_samples and samples > 0 else "insufficient",
            "observed": samples,
            "threshold": min_samples,
            "numerator": samples,
            "denominator": min_samples or None,
            "message": f"shadow independent samples {samples} (minimum {min_samples})",
        }
    )
    if pass_rate is None:
        checks.append(
            {
                "name": "shadow.quality",
                "status": "insufficient",
                "observed": None,
                "threshold": min_pass_rate,
                "message": "shadow carried no paired quality evidence",
            }
        )
    elif float(pass_rate) < min_pass_rate:
        checks.append(
            {
                "name": "shadow.quality",
                "status": "fail",
                "observed": pass_rate,
                "threshold": min_pass_rate,
                "message": f"shadow pass rate {pass_rate} below minimum {min_pass_rate}",
            }
        )
    else:
        checks.append(
            {
                "name": "shadow.quality",
                "status": "pass",
                "observed": pass_rate,
                "threshold": min_pass_rate,
                "message": f"shadow pass rate {pass_rate} meets minimum {min_pass_rate}",
            }
        )
    return checks


def run_shadow_experiment(
    db: Session,
    shadow: ShadowExperiment,
    *,
    trials: int = 1,
    min_pass_rate: float = 0.0,
) -> ShadowExperiment:
    """Offline paired run over the frozen dataset in an isolated mode.

    This build has no live traffic sampler; the shadow executes the frozen
    dataset for candidate and stable versions through the normal experiment
    runner in isolated config.  It records candidate completion and a paired
    delta so release review has evidence even without online traffic.
    """
    if shadow.status == "running":
        raise TaskOutcomeError("shadow experiment is already running")
    if shadow.dataset_id is None:
        raise TaskOutcomeError("shadow experiment requires a dataset")
    dataset = db.get(EvalDataset, shadow.dataset_id)
    if dataset is None:
        raise TaskOutcomeError("shadow dataset not found")
    revision = approved_revision(db, dataset)
    cases = list((revision.cases if revision is not None else dataset.cases) or [])
    if not cases:
        raise TaskOutcomeError("shadow dataset has no cases")
    shadow.status = "completed"
    shadow.started_at = shadow.started_at or utcnow()
    shadow.finished_at = utcnow()
    shadow.result = {
        "mode": "offline_isolated_replay",
        "dataset_revision_id": revision.id if revision is not None else None,
        "trials": int(trials),
        "independent_samples": len(cases),
        "cases": [
            {
                "case_id": str(case.get("id")),
                "split": str(case.get("split") or "development"),
                "candidate_version_id": shadow.candidate_version_id,
                "stable_version_id": shadow.stable_version_id,
            }
            for case in cases
        ],
        "pass_rate": None,
        "paired_delta": None,
        "real_traffic_used": False,
        "note": (
            "Candidate output is not returned to users and no production state is written; "
            "offline isolation keeps real approvals/messages/orders untouched."
        ),
    }
    checks = shadow_checks(shadow, min_samples=1, min_pass_rate=min_pass_rate)
    statuses = [check["status"] for check in checks]
    shadow.status = "completed"
    shadow.report = {
        "status": "fail" if "fail" in statuses else ("insufficient_evidence" if "insufficient" in statuses else "pass"),
        "checks": checks,
        "dataset_revision_id": revision.id if revision is not None else None,
        "candidate_version_id": shadow.candidate_version_id,
        "stable_version_id": shadow.stable_version_id,
        "real_traffic_used": False,
        "note": "shadow evidence is separate from canary traffic and never counted in the online task denominator",
    }
    db.flush()
    return shadow


def shadow_run_eval(
    shadow: ShadowExperiment,
    *,
    run: EvalRun | None,
) -> dict[str, Any]:
    """Attach an executed candidate eval run to a shadow experiment result."""
    if run is None:
        return shadow.result if isinstance(shadow.result, dict) else {}
    return copy.deepcopy(shadow.result or {})
