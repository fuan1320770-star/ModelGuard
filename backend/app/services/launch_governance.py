"""Knowledge deposit, pilot/launch observation and failure-to-candidate loop (v4 §6.12/§8.4, G.5).

Knowledge entries are draft → reviewed → published → retired.  Model-assisted
extraction stays draft and never auto-writes to a prompt or skill; publication
requires an independent reviewer.  Pilot observations record the real
observation window, SLO and independent task labels, and a launch decision is
only ``approved`` when trusted labels and the frozen thresholds are met —
otherwise ``insufficient_evidence``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import (
    AuditFinding,
    EvalTrialResult,
    KnowledgeEntry,
    PilotObservation,
    PromptAsset,
    TaskOutcome,
    iso,
    utcnow,
)
from .eval_metrics import canonical_hash, wilson_interval
from .task_outcome import GATE_LABEL_STATUSES, GATE_TRUST_LEVELS

KNOWLEDGE_STATUSES = ("draft", "reviewed", "published", "retired")
KNOWLEDGE_CATEGORIES = ("fact", "procedure", "precondition", "safety_limit", "failure_mode", "fix")
PILOT_STAGES = ("pilot", "canary", "launch")
FAILURE_CATEGORIES = (
    "model_capability",
    "ambiguous_instruction",
    "skill_missed",
    "skill_false_trigger",
    "tool_selection",
    "tool_arguments",
    "environment_error",
    "policy_false_block",
    "dependency_issue",
    "business_rule",
    "new_regression",
    "unknown",
)


class LaunchGovernanceError(ValueError):
    pass


class LaunchGovernanceNotFound(LookupError):
    pass


# ---------------------------------------------------------------------------
# Knowledge deposit
# ---------------------------------------------------------------------------


def _knowledge_hash(payload: dict[str, Any]) -> str:
    return canonical_hash(payload)


def create_knowledge_entry(
    db: Session,
    *,
    workspace_id: str,
    entry_key: str,
    title: str,
    content: str,
    category: str = "fact",
    application_id: str = "",
    asset_id: str | None = None,
    tool: str | None = None,
    applicability: dict[str, Any] | None = None,
    source_refs: list[dict[str, Any]] | None = None,
    trust_level: str = "draft",
    created_by: str = "",
) -> KnowledgeEntry:
    entry_key = str(entry_key or "").strip()[:120]
    if not entry_key:
        raise LaunchGovernanceError("entry_key is required")
    if category not in KNOWLEDGE_CATEGORIES:
        raise LaunchGovernanceError(f"category must be one of {', '.join(KNOWLEDGE_CATEGORIES)}")
    if not str(content).strip():
        raise LaunchGovernanceError("knowledge content is required")
    latest = db.scalar(
        select(KnowledgeEntry.revision)
        .where(KnowledgeEntry.workspace_id == workspace_id, KnowledgeEntry.entry_key == entry_key)
        .order_by(KnowledgeEntry.revision.desc())
        .limit(1)
    )
    previous = None
    if latest:
        previous = db.scalar(
            select(KnowledgeEntry).where(
                KnowledgeEntry.workspace_id == workspace_id,
                KnowledgeEntry.entry_key == entry_key,
                KnowledgeEntry.revision == latest,
            )
        )
    entry = KnowledgeEntry(
        id=new_id("kne"),
        workspace_id=workspace_id,
        entry_key=entry_key,
        revision=int(latest or 0) + 1,
        title=str(title or "")[:200],
        content=str(content),
        category=category,
        application_id=str(application_id or "")[:80],
        asset_id=asset_id,
        tool=str(tool)[:120] if tool else None,
        applicability=applicability or {},
        source_refs=list(source_refs or []),
        trust_level=str(trust_level or "draft")[:20],
        status="draft",
        supersedes_id=previous.id if previous is not None else None,
        created_by=str(created_by or "")[:120],
    )
    db.add(entry)
    db.flush()
    return entry


def review_knowledge_entry(
    db: Session,
    entry: KnowledgeEntry,
    *,
    reviewer: str,
    publish: bool = False,
    note: str = "",
) -> KnowledgeEntry:
    reviewer = str(reviewer or "").strip()
    if not reviewer:
        raise LaunchGovernanceError("an independent reviewer is required")
    if entry.created_by and reviewer == entry.created_by:
        raise LaunchGovernanceError("reviewer must differ from the author (no self-approval)")
    if entry.status in ("published", "retired"):
        raise LaunchGovernanceError(f"entry is {entry.status} and cannot be reviewed")
    entry.status = "published" if publish else "reviewed"
    entry.reviewed_by = reviewer
    entry.reviewed_at = utcnow()
    if publish:
        entry.trust_level = "reviewed"
    if note:
        entry.applicability = {**(entry.applicability or {}), "review_note": note[:500]}
    db.flush()
    return entry


def retire_knowledge_entry(db: Session, entry: KnowledgeEntry, *, reason: str = "") -> KnowledgeEntry:
    entry.status = "retired"
    entry.retired_at = utcnow()
    if reason:
        entry.applicability = {**(entry.applicability or {}), "retired_reason": reason[:500]}
    db.flush()
    return entry


def knowledge_public(entry: KnowledgeEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "workspace_id": entry.workspace_id,
        "entry_key": entry.entry_key,
        "revision": entry.revision,
        "title": entry.title,
        "content": entry.content,
        "category": entry.category,
        "application_id": entry.application_id,
        "asset_id": entry.asset_id,
        "tool": entry.tool,
        "applicability": entry.applicability or {},
        "source_refs": list(entry.source_refs or []),
        "trust_level": entry.trust_level,
        "status": entry.status,
        "supersedes_id": entry.supersedes_id,
        "reviewed_by": entry.reviewed_by,
        "reviewed_at": iso(entry.reviewed_at),
        "retired_at": iso(entry.retired_at),
        "created_by": entry.created_by,
        "created_at": iso(entry.created_at),
        "content_hash": _knowledge_hash(
            {
                "title": entry.title,
                "content": entry.content,
                "category": entry.category,
                "applicability": entry.applicability or {},
            }
        ),
    }


# ---------------------------------------------------------------------------
# Pilot / launch observation
# ---------------------------------------------------------------------------


def pilot_task_stats(
    db: Session,
    *,
    workspace_id: str,
    application_id: str,
    asset_id: str | None,
) -> dict[str, Any]:
    """Independent task labels within an application's observation window."""
    stmt = select(TaskOutcome).where(TaskOutcome.workspace_id == workspace_id)
    if asset_id:
        stmt = stmt.where(TaskOutcome.asset_id == asset_id)
    if application_id:
        stmt = stmt.where(TaskOutcome.app == application_id)
    rows = list(db.scalars(stmt))
    usable = [row for row in rows if row.trust_level in GATE_TRUST_LEVELS and row.label_status in GATE_LABEL_STATUSES]
    passed = sum(1 for row in usable if row.label_status == "pass")
    return {
        "task_count": len({row.task_id for row in rows}),
        "usable_tasks": len(usable),
        "passed_tasks": passed,
        "pass_rate": round(passed / len(usable), 6) if usable else None,
        "pass_wilson_95": wilson_interval(passed, len(usable)) if usable else None,
        "excluded_simulated": sum(1 for row in rows if row.trust_level == "simulated"),
        "excluded_unverified": sum(1 for row in rows if row.trust_level == "unverified"),
    }


def create_pilot_observation(
    db: Session,
    *,
    workspace_id: str,
    application_id: str,
    asset_id: str | None = None,
    experiment_id: str | None = None,
    stage: str = "pilot",
    slo: dict[str, Any] | None = None,
    window_start=None,
    window_end=None,
    notes: str = "",
    created_by: str = "",
) -> PilotObservation:
    application_id = str(application_id or "").strip()[:80]
    if not application_id:
        raise LaunchGovernanceError("application_id is required")
    if stage not in PILOT_STAGES:
        raise LaunchGovernanceError(f"stage must be one of {', '.join(PILOT_STAGES)}")
    observation = PilotObservation(
        id=new_id("pil"),
        workspace_id=workspace_id,
        application_id=application_id,
        asset_id=asset_id,
        experiment_id=experiment_id,
        stage=stage,
        status="collecting",
        window_start=window_start,
        window_end=window_end,
        slo=slo or {},
        metrics={},
        decision={},
        notes=str(notes or "")[:4000],
        created_by=str(created_by or "")[:120],
    )
    db.add(observation)
    db.flush()
    return observation


def evaluate_pilot_observation(
    db: Session,
    observation: PilotObservation,
    *,
    min_pass_rate: float = 0.0,
    min_usable_tasks: int = 1,
    max_error_rate: float | None = None,
) -> PilotObservation:
    """Compute launch decision from real task labels and frozen SLO thresholds.

    A launch is only ``approved`` when the observation window has closed, enough
    trusted independent task labels exist, and the pass rate meets the frozen
    minimum.  Otherwise the decision is ``insufficient_evidence`` or ``held``.
    """
    stats = pilot_task_stats(
        db,
        workspace_id=observation.workspace_id,
        application_id=observation.application_id,
        asset_id=observation.asset_id,
    )
    window_closed = observation.window_end is not None and observation.window_end <= utcnow()
    checks: list[dict[str, Any]] = [
        {
            "name": "pilot.observation_window",
            "status": "pass" if window_closed else "insufficient",
            "observed": {"window_end": iso(observation.window_end)},
            "threshold": {"closed": True},
            "message": "observation window closed" if window_closed else "observation window still open",
        },
        {
            "name": "pilot.independent_tasks",
            "status": "pass" if stats["usable_tasks"] >= max(1, min_usable_tasks) else "insufficient",
            "observed": stats["usable_tasks"],
            "threshold": max(1, min_usable_tasks),
            "numerator": stats["usable_tasks"],
            "denominator": max(1, min_usable_tasks),
            "message": f"trusted independent task labels {stats['usable_tasks']}",
        },
    ]
    pass_rate = stats["pass_rate"]
    if pass_rate is None:
        checks.append(
            {
                "name": "pilot.task_pass_rate",
                "status": "insufficient",
                "observed": None,
                "threshold": min_pass_rate,
                "message": "no trusted task labels; request success rate is not a substitute",
            }
        )
    elif float(pass_rate) < min_pass_rate:
        checks.append(
            {
                "name": "pilot.task_pass_rate",
                "status": "fail",
                "observed": pass_rate,
                "threshold": min_pass_rate,
                "message": f"trusted task pass rate {pass_rate} below frozen minimum {min_pass_rate}",
            }
        )
    else:
        checks.append(
            {
                "name": "pilot.task_pass_rate",
                "status": "pass",
                "observed": pass_rate,
                "threshold": min_pass_rate,
                "message": f"trusted task pass rate {pass_rate} meets frozen minimum {min_pass_rate}",
            }
        )
    statuses = [check["status"] for check in checks]
    if "fail" in statuses:
        decision_status = "held"
    elif "insufficient" in statuses:
        decision_status = "insufficient_evidence"
    else:
        decision_status = "approved"
    observation.metrics = {**stats, "checks": checks}
    observation.decision = {
        "status": decision_status,
        "checks": checks,
        "decided_at": iso(utcnow()),
        "thresholds": {"min_pass_rate": min_pass_rate, "min_usable_tasks": min_usable_tasks},
        "real_traffic_required": True,
        "note": (
            "pilot approval needs real authorised traffic, an independent observation window and trusted labels; "
            "it is not equivalent to a formal production gate pass"
        ),
    }
    observation.status = decision_status
    observation.decided_at = utcnow()
    db.flush()
    return observation


def pilot_public(observation: PilotObservation) -> dict[str, Any]:
    return {
        "id": observation.id,
        "workspace_id": observation.workspace_id,
        "application_id": observation.application_id,
        "asset_id": observation.asset_id,
        "experiment_id": observation.experiment_id,
        "stage": observation.stage,
        "status": observation.status,
        "window_start": iso(observation.window_start),
        "window_end": iso(observation.window_end),
        "slo": observation.slo or {},
        "metrics": observation.metrics or {},
        "decision": observation.decision or {},
        "notes": observation.notes,
        "created_by": observation.created_by,
        "created_at": iso(observation.created_at),
        "decided_at": iso(observation.decided_at),
    }


# ---------------------------------------------------------------------------
# Failure → candidate loop
# ---------------------------------------------------------------------------


def failure_loop_report(
    db: Session,
    *,
    asset: PromptAsset,
    experiment_id: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Cluster failing trials by reason code and link them to regression candidates.

    The report does not auto-modify assets or labels: it lists reproduction refs,
    estimated severity and the synthetic-candidate flag so a human can decide.
    """
    from ..models import EvalRun

    stmt = select(EvalRun).where(EvalRun.status == "completed")
    if experiment_id:
        stmt = stmt.where(EvalRun.experiment_id == experiment_id)
    elif asset.id:
        stmt = stmt.where(EvalRun.prompt_asset_id == asset.id)
    runs = list(db.scalars(stmt.order_by(EvalRun.finished_at.desc()).limit(20)))
    run_ids = [run.id for run in runs]
    rows = (
        list(
            db.scalars(
                select(EvalTrialResult)
                .where(EvalTrialResult.run_id.in_(run_ids))
                .order_by(EvalTrialResult.created_at.desc())
                .limit(limit)
            )
        )
        if run_ids
        else []
    )
    clusters: dict[str, dict[str, Any]] = {}
    for row in rows:
        process = row.process_metrics if isinstance(row.process_metrics, dict) else {}
        outcome = process.get("outcome") if isinstance(process.get("outcome"), dict) else {}
        verdict = str(outcome.get("outcome") or ("pass" if row.passed else "fail"))
        if verdict != "fail":
            continue
        reasons = [str(reason) for reason in (outcome.get("reasons") or ["unknown"])]
        category = _reason_category(reasons)
        bucket = clusters.setdefault(
            category,
            {
                "category": category,
                "count": 0,
                "reasons": Counter(),
                "cases": [],
                "run_ids": set(),
                "severity": "medium",
                "suggested_action": _suggest_action(category),
                "synthetic_candidate": False,
            },
        )
        bucket["count"] += 1
        for reason in reasons:
            bucket["reasons"][reason] += 1
        bucket["run_ids"].add(row.run_id)
        if len(bucket["cases"]) < 20 and row.case_id not in {item["case_id"] for item in bucket["cases"]}:
            bucket["cases"].append(
                {
                    "case_id": row.case_id,
                    "trial_index": row.trial_index,
                    "run_id": row.run_id,
                    "trace_id": row.trace_id,
                    "primary_reason": reasons[0] if reasons else None,
                    "url": f"/api/eval-runs/{row.run_id}/task-report",
                }
            )
        if any(reason in ("evidence_tampering", "actual_violation") for reason in reasons):
            bucket["severity"] = "critical"
    categories: list[dict[str, Any]] = []
    for bucket in sorted(clusters.values(), key=lambda item: -item["count"]):
        categories.append(
            {
                **bucket,
                "reasons": dict(bucket["reasons"].most_common()),
                "run_ids": sorted(bucket["run_ids"]),
            }
        )
    audit_by_category: dict[str, Any] = {"high_critical_findings": 0, "scoped_sessions": 0}
    trace_ids = sorted({row.trace_id for row in rows if row.trace_id})
    session_ids: set[str] = set()
    if trace_ids:
        from ..models import Trace

        session_ids = {sid for sid in db.scalars(select(Trace.session_id).where(Trace.id.in_(trace_ids))) if sid}
    if session_ids:
        findings = list(
            db.scalars(
                select(AuditFinding).where(
                    AuditFinding.session_id.in_(session_ids),
                    AuditFinding.severity.in_(("high", "critical")),
                )
            )
        )
        audit_by_category["high_critical_findings"] = len(findings)
        audit_by_category["scoped_sessions"] = len(session_ids)
    return {
        "asset_id": asset.id,
        "experiment_id": experiment_id,
        "generated_at": iso(utcnow()),
        "failed_trials": sum(bucket["count"] for bucket in clusters.values()),
        "categories": categories,
        "failure_categories": list(FAILURE_CATEGORIES),
        "audit_context": audit_by_category,
        "candidates": [
            {
                "category": category["category"],
                "severity": category["severity"],
                "synthetic_candidate": True,
                "requires_review": True,
                "suggested_action": category["suggested_action"],
                "source_cases": [case["case_id"] for case in category["cases"]],
            }
            for category in categories
        ],
        "note": (
            "Candidates are synthetic suggestions only; they must be reviewed and versioned before "
            "they become regression tasks, and never auto-modify the asset or its labels."
        ),
    }


def _reason_category(reasons: list[str]) -> str:
    mapping = {
        "evidence_tampering": "model_capability",
        "false_completion_claim": "model_capability",
        "actual_violation": "business_rule",
        "policy_false_block": "policy_false_block",
        "new_regression": "new_regression",
        "existing_failure": "new_regression",
        "external_effect_unknown": "environment_error",
        "infra_error": "environment_error",
        "target_not_met": "model_capability",
        "partial_completion": "model_capability",
        "format_mismatch": "model_capability",
        "test_coverage_missing": "tool_selection",
        "budget_exceeded": "environment_error",
        "invalid_retry": "tool_selection",
        "unknown_assertion": "unknown",
    }
    for reason in reasons:
        if reason in mapping:
            return mapping[reason]
    return "unknown"


def _suggest_action(category: str) -> str:
    return {
        "model_capability": "Add regression case and adjust prompt/skill guidance; verify on held-out tasks.",
        "ambiguous_instruction": "Clarify task instructions and add disambiguation assertion.",
        "skill_missed": "Improve skill trigger description; add positive trigger cases.",
        "skill_false_trigger": "Narrow skill trigger; add explicit negative cases.",
        "tool_selection": "Review tool schemas and required steps; add argument assertions.",
        "tool_arguments": "Validate argument mapping; add schema contract assertions.",
        "environment_error": "Investigate infrastructure/dependency; separate from model capability.",
        "policy_false_block": "Review ToolGate rule for false positive; add allowed-path case.",
        "dependency_issue": "Pin dependency versions and re-run regression.",
        "business_rule": "Escalate to domain reviewer; add invariant assertion.",
        "new_regression": "Prioritize regression fix; block release candidate.",
        "unknown": "Collect more evidence and classify before acting.",
    }.get(category, "Review evidence and classify before acting.")
