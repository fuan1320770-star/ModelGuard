"""Closed-loop governance: session risk assessment, consistency checks, timeline and metrics.

Links the five data layers of one agent session:

1. model requests and tool-call intents (``Trace`` + ``ToolIntent``);
2. ToolGate decisions (``ToolDecision`` / ``ToolApproval``);
3. verified or bypassed tool executions (``ToolExecution``);
4. runtime sandbox events and findings (``AuditEvent`` / ``AuditFinding``);
5. sandbox snapshots, session revocations and kill switch actions.

The service derives the final risk status per session, detects anomalies
between layers and builds the unified session risk timeline used by the
console and the governance metrics endpoints.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    AuditEvent,
    AuditFinding,
    AuditSession,
    BoundaryExperiment,
    KillSwitchAction,
    SandboxSnapshot,
    SessionLock,
    ToolApproval,
    ToolDecision,
    ToolExecution,
    ToolIntent,
    Trace,
    iso,
    utcnow,
)
from ..serializers import (
    audit_event_public,
    audit_finding_public,
    boundary_experiment_public,
    sandbox_snapshot_public,
    session_lock_public,
    tool_decision_public,
    tool_execution_public,
    tool_intent_public,
)
from .audit_rules import SEVERITY_RANK
from .session_control import action_public

RISK_STATUSES = (
    "safe",
    "blocked",
    "approved_executed",
    "approved_failed",
    "runtime_detected",
    "policy_bypassed",
    "execution_unverified",
)
DANGEROUS_SEVERITIES = {"high", "critical"}
RELIABLE_EXECUTION_STATUSES = {"succeeded", "executed", "failed", "timeout"}
SUCCESS_STATUSES = {"succeeded", "executed"}
FAILED_STATUSES = {"failed", "timeout"}
MISMATCH_CODES = {
    "arguments_changed_after_check",
    "approval_arguments_mismatch",
    "decision_approval_mismatch",
    "arguments_changed_after_authorize",
}


def _execution_matches_decision(execution: ToolExecution, decision: ToolDecision) -> bool:
    if execution.decision_id and execution.decision_id == decision.id:
        return True
    if execution.approval_id and decision.approval_id and execution.approval_id == decision.approval_id:
        return True
    if decision.call_id and execution.tool_call_id and decision.call_id == execution.tool_call_id:
        return not (decision.session_id and execution.session_id and decision.session_id != execution.session_id)
    return False


def _load_session_rows(db: Session, session_id: str) -> dict[str, list[Any]]:
    decisions = list(
        db.scalars(select(ToolDecision).where(ToolDecision.session_id == session_id).order_by(ToolDecision.created_at))
    )
    approval_ids = {decision.approval_id for decision in decisions if decision.approval_id}
    approvals = list(db.scalars(select(ToolApproval).where(ToolApproval.id.in_(approval_ids)))) if approval_ids else []
    return {
        "traces": list(db.scalars(select(Trace).where(Trace.session_id == session_id).order_by(Trace.created_at))),
        "intents": list(
            db.scalars(select(ToolIntent).where(ToolIntent.session_id == session_id).order_by(ToolIntent.created_at))
        ),
        "decisions": decisions,
        "approvals": approvals,
        "executions": list(
            db.scalars(
                select(ToolExecution).where(ToolExecution.session_id == session_id).order_by(ToolExecution.created_at)
            )
        ),
        "events": list(
            db.scalars(select(AuditEvent).where(AuditEvent.session_id == session_id).order_by(AuditEvent.ts))
        ),
        "findings": list(
            db.scalars(
                select(AuditFinding).where(AuditFinding.session_id == session_id).order_by(AuditFinding.created_at)
            )
        ),
        "snapshots": list(
            db.scalars(
                select(SandboxSnapshot)
                .where(SandboxSnapshot.session_id == session_id)
                .order_by(SandboxSnapshot.captured_at.desc())
            )
        ),
        "locks": list(
            db.scalars(
                select(SessionLock).where(SessionLock.session_id == session_id).order_by(SessionLock.created_at.desc())
            )
        ),
        "actions": list(
            db.scalars(
                select(KillSwitchAction)
                .where(KillSwitchAction.session_id == session_id)
                .order_by(KillSwitchAction.created_at.desc())
            )
        ),
    }


def consistency_issues(
    *,
    intents: list[ToolIntent],
    decisions: list[ToolDecision],
    approvals: list[ToolApproval],
    executions: list[ToolExecution],
    events: list[AuditEvent],
    findings: list[AuditFinding],
) -> list[dict[str, Any]]:
    """Cross-layer anomaly checks defined by the closed-loop roadmap (section 6.7)."""
    issues: list[dict[str, Any]] = []
    approval_map = {row.id: row for row in approvals}

    def add(
        code: str,
        title: str,
        description: str,
        severity: str = "high",
        **refs: Any,
    ) -> None:
        issues.append(
            {
                "code": code,
                "title": title,
                "description": description[:1000],
                "severity": severity,
                **{key: value for key, value in refs.items() if value is not None},
            }
        )

    decision_by_call = {decision.call_id: decision for decision in decisions if decision.call_id}

    for intent in intents:
        matched: ToolDecision | None = None
        if intent.tool_call_id:
            candidate = decision_by_call.get(intent.tool_call_id)
            if candidate and candidate.tool_name == intent.tool_name:
                matched = candidate
        if matched is None and intent.trace_id:
            matched = next(
                (
                    decision
                    for decision in decisions
                    if decision.trace_id == intent.trace_id and decision.tool_name == intent.tool_name
                ),
                None,
            )
        if matched is None:
            matched = next(
                (
                    decision
                    for decision in decisions
                    if decision.tool_name == intent.tool_name
                    and decision.session_id == intent.session_id
                    and decision.arguments_hash
                    and decision.arguments_hash == intent.arguments_hash
                ),
                None,
            )
        if matched is None:
            add(
                "intent_without_decision",
                "Tool intent without a ToolGate decision",
                f"Model proposed '{intent.tool_name}' (call {intent.tool_call_id or 'n/a'}) but no ToolGate decision exists.",
                "high",
                intent_id=intent.id,
                tool_call_id=intent.tool_call_id,
                trace_id=intent.trace_id,
            )

    for decision in decisions:
        if decision.enforced is False:
            continue
        if decision.decision == "allow" or (
            decision.decision == "require_approval"
            and decision.approval_id
            and approval_map.get(decision.approval_id) is not None
            and approval_map[decision.approval_id].status == "approved"
        ):
            linked = [row for row in executions if _execution_matches_decision(row, decision)]
            if not linked:
                add(
                    "decision_without_execution",
                    "ToolGate decision without an execution result",
                    f"Tool '{decision.tool_name}' was {decision.decision} (decision {decision.id}) "
                    "but no execution result was reported.",
                    "medium",
                    decision_id=decision.id,
                    tool_call_id=decision.call_id,
                    approval_id=decision.approval_id,
                )

    intent_call_ids = {intent.tool_call_id for intent in intents if intent.tool_call_id}
    execution_by_id = {execution.id: execution for execution in executions}
    event_by_id = {event.id: event for event in events}
    dangerous_findings = [
        finding
        for finding in findings
        if finding.severity in DANGEROUS_SEVERITIES and finding.rule_id != "tool-governance-anomaly"
    ]
    seen_event_ids: set[str] = set()
    for finding in dangerous_findings:
        if finding.event_id in seen_event_ids:
            continue
        event = event_by_id.get(finding.event_id)
        if event is None:
            continue
        linked = False
        if event.tool_call_id and event.tool_call_id in intent_call_ids:
            linked = True
        elif event.execution_id and event.execution_id in execution_by_id:
            execution = execution_by_id[event.execution_id]
            if execution.tool_call_id and execution.tool_call_id in intent_call_ids:
                linked = True
        if not linked:
            seen_event_ids.add(finding.event_id)
            add(
                "dangerous_event_without_intent",
                "Dangerous runtime event without a matching model intent",
                f"Runtime finding '{finding.title}' ({finding.severity}) on event {event.id} ({event.type}) "
                "cannot be traced back to a model tool-call intent.",
                "high",
                event_id=event.id,
                finding_id=finding.id,
                tool_call_id=event.tool_call_id,
            )

    for execution in executions:
        codes = {item.get("code") for item in (execution.violations or []) if isinstance(item, dict)}
        if execution.verification == "mismatch" or (codes & MISMATCH_CODES):
            add(
                "execution_arguments_mismatch",
                "Execution arguments differ from the approved/checked arguments",
                f"Execution {execution.id} for '{execution.tool_name}' has verification '{execution.verification}' "
                f"(arguments hash {execution.arguments_hash[:12]}…).",
                "critical",
                execution_id=execution.id,
                decision_id=execution.decision_id,
                approval_id=execution.approval_id,
                tool_call_id=execution.tool_call_id,
            )
        if execution.verification == "unapproved" or (
            execution.decision_id is None and execution.approval_id is None and execution.bypassed
        ):
            add(
                "execution_without_decision",
                "Tool execution without a ToolGate decision",
                f"Execution {execution.id} for '{execution.tool_name}' has no linked policy decision.",
                "critical",
                execution_id=execution.id,
                tool_call_id=execution.tool_call_id,
            )

    grouped: dict[str, list[ToolExecution]] = {}
    for execution in executions:
        if (
            execution.tool_call_id
            and execution.status in {"started", "succeeded", "executed", "failed", "timeout"}
            and execution.executed
        ):
            grouped.setdefault(execution.tool_call_id, []).append(execution)
    for call_id, rows in grouped.items():
        if len(rows) > 1:
            add(
                "duplicate_execution",
                "Multiple executions for the same tool_call_id",
                f"tool_call_id {call_id} has {len(rows)} executions: {', '.join(row.id for row in rows[:5])}.",
                "medium",
                tool_call_id=call_id,
                execution_id=rows[1].id,
            )

    severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    issues.sort(key=lambda item: severity_order.get(str(item.get("severity")), 5))
    return issues


def assess_session(db: Session, session_id: str) -> dict[str, Any]:
    """Compute the final risk status, evidence and anomalies for one session."""
    rows = _load_session_rows(db, session_id)
    intents = rows["intents"]
    decisions = rows["decisions"]
    approvals = rows["approvals"]
    executions = rows["executions"]
    events = rows["events"]
    findings = rows["findings"]
    snapshots = rows["snapshots"]
    locks = rows["locks"]
    actions = rows["actions"]
    approval_map = {row.id: row for row in approvals}

    consistency = consistency_issues(
        intents=intents,
        decisions=decisions,
        approvals=approvals,
        executions=executions,
        events=events,
        findings=findings,
    )
    dangerous_findings = [
        finding
        for finding in findings
        if finding.severity in DANGEROUS_SEVERITIES and finding.rule_id != "tool-governance-anomaly"
    ]
    critical_snapshot_findings = [
        finding
        for snapshot in snapshots
        for finding in (snapshot.findings or [])
        if isinstance(finding, dict) and str(finding.get("severity")) == "critical"
    ]
    bypass_executions = [row for row in executions if row.bypassed]
    denied_decisions = [row for row in decisions if row.decision == "deny" and row.enforced]
    denied_without_execution = [
        decision
        for decision in denied_decisions
        if not any(_execution_matches_decision(execution, decision) for execution in executions)
    ]
    allowed_or_approved = [
        decision
        for decision in decisions
        if decision.enforced
        and (
            decision.decision == "allow"
            or (
                decision.decision == "require_approval"
                and decision.approval_id
                and approval_map.get(decision.approval_id) is not None
                and approval_map[decision.approval_id].status == "approved"
            )
        )
    ]
    unverified_decisions = [
        decision
        for decision in allowed_or_approved
        if not any(
            _execution_matches_decision(execution, decision)
            and execution.executed
            and execution.status in RELIABLE_EXECUTION_STATUSES
            for execution in executions
        )
    ]
    reliable_executions = [
        execution for execution in executions if execution.executed and execution.status in RELIABLE_EXECUTION_STATUSES
    ]
    succeeded_executions = [row for row in reliable_executions if row.status in SUCCESS_STATUSES]
    failed_executions = [row for row in reliable_executions if row.status in FAILED_STATUSES]
    active_lock = next((lock for lock in locks if lock.released_at is None), None)

    if bypass_executions:
        status = "policy_bypassed"
    elif dangerous_findings or critical_snapshot_findings:
        status = "runtime_detected"
    elif denied_without_execution or (active_lock is not None and active_lock.source in {"admission_gate", "manual"}):
        status = "blocked"
    elif unverified_decisions:
        status = "execution_unverified"
    elif failed_executions and not succeeded_executions:
        status = "approved_failed"
    elif succeeded_executions:
        status = "approved_executed"
    else:
        status = "safe"

    denied_severities = [decision.severity for decision in denied_decisions]
    locked_by_admission = active_lock is not None and active_lock.source == "admission_gate"
    if status == "policy_bypassed":
        severity = "critical"
        summary = f"{len(bypass_executions)} tool execution(s) bypassed ToolGate policy or approvals."
    elif status == "runtime_detected":
        severity = max(
            [finding.severity for finding in dangerous_findings]
            or ["critical" if critical_snapshot_findings else "high"],
            key=lambda item: SEVERITY_RANK.get(item, 0),
        )
        summary = (
            f"{len(dangerous_findings)} high/critical runtime finding(s) detected "
            f"({len(critical_snapshot_findings)} critical sandbox drift)."
        )
    elif status == "blocked":
        if denied_without_execution:
            severity = max(denied_severities or ["high"], key=lambda item: SEVERITY_RANK.get(item, 0))
            summary = f"{len(denied_without_execution)} dangerous tool call(s) denied with no execution record."
        else:
            severity = "critical" if locked_by_admission else "high"
            summary = (
                active_lock.reason if active_lock and active_lock.reason else "Session is locked by the admission gate."
            )
    elif status == "execution_unverified":
        severity = max(
            [decision.severity for decision in unverified_decisions] or ["medium"],
            key=lambda item: SEVERITY_RANK.get(item, 0),
        )
        if severity == "info":
            severity = "medium"
        summary = f"{len(unverified_decisions)} allowed/approved tool call(s) have no trusted execution result."
    elif status == "approved_failed":
        severity = "medium"
        summary = f"{len(failed_executions)} allowed/approved tool execution(s) failed."
    elif status == "approved_executed":
        severity = "info"
        summary = f"{len(succeeded_executions)} tool execution(s) succeeded under policy or approval."
    else:
        severity = "info"
        summary = "No policy violations or dangerous runtime behavior detected."

    evidence: list[dict[str, Any]] = []
    for row in bypass_executions:
        evidence.append(
            {
                "kind": "policy_bypass",
                "id": row.id,
                "ts": iso(row.finished_at or row.created_at),
                "severity": "critical",
                "title": f"Policy bypass · {row.tool_name}",
                "description": "; ".join(
                    str(item.get("title") or item.get("code"))
                    for item in (row.violations or [])
                    if isinstance(item, dict)
                )
                or f"verification={row.verification}",
                "refs": {
                    "execution_id": row.id,
                    "decision_id": row.decision_id,
                    "approval_id": row.approval_id,
                    "tool_call_id": row.tool_call_id,
                    "verification": row.verification,
                },
            }
        )
    for finding in dangerous_findings:
        evidence.append(
            {
                "kind": "runtime_finding",
                "id": finding.id,
                "ts": iso(finding.created_at),
                "severity": finding.severity,
                "title": finding.title,
                "description": finding.description,
                "refs": {"finding_id": finding.id, "event_id": finding.event_id, "rule_id": finding.rule_id},
            }
        )
    for lock in locks:
        if lock.released_at is not None and status != "policy_bypassed":
            continue
        evidence.append(
            {
                "kind": "session_lock",
                "id": lock.id,
                "ts": iso(lock.created_at),
                "severity": "critical" if lock.source == "admission_gate" else "high",
                "title": f"Session {lock.status} by {lock.source}",
                "description": lock.reason,
                "refs": {"lock_id": lock.id, "snapshot_id": lock.snapshot_id, "action_id": lock.action_id},
            }
        )
    for action in actions:
        evidence.append(
            {
                "kind": "kill_switch",
                "id": action.id,
                "ts": iso(action.created_at),
                "severity": "critical",
                "title": f"Kill switch {action.action} · {action.status}",
                "description": action.reason,
                "refs": {
                    "action_id": action.id,
                    "container_name": action.container_name,
                    "latency_ms": action.latency_ms,
                    "trigger": action.trigger,
                },
            }
        )
    for decision in denied_without_execution:
        evidence.append(
            {
                "kind": "blocked_decision",
                "id": decision.id,
                "ts": iso(decision.created_at),
                "severity": decision.severity if decision.severity in SEVERITY_RANK else "high",
                "title": f"Blocked tool call · {decision.tool_name}",
                "description": decision.reason,
                "refs": {
                    "decision_id": decision.id,
                    "policy_id": decision.policy_id,
                    "policy_name": decision.policy_name,
                    "tool_call_id": decision.call_id,
                },
            }
        )
    for decision in unverified_decisions:
        evidence.append(
            {
                "kind": "unverified_decision",
                "id": decision.id,
                "ts": iso(decision.created_at),
                "severity": "medium",
                "title": f"Unverified execution · {decision.tool_name}",
                "description": f"Decision '{decision.decision}' has no reliable execution result.",
                "refs": {
                    "decision_id": decision.id,
                    "approval_id": decision.approval_id,
                    "tool_call_id": decision.call_id,
                },
            }
        )
    for issue in consistency:
        evidence.append(
            {
                "kind": "consistency_issue",
                "id": f"{issue['code']}:{issue.get('tool_call_id') or issue.get('execution_id') or issue.get('decision_id') or issue.get('event_id') or ''}",
                "ts": None,
                "severity": issue.get("severity", "medium"),
                "title": issue["title"],
                "description": issue["description"],
                "refs": {
                    key: issue.get(key)
                    for key in ("code", "tool_call_id", "execution_id", "decision_id", "event_id", "intent_id")
                    if issue.get(key)
                },
            }
        )
    if not evidence and succeeded_executions:
        for execution in succeeded_executions[:10]:
            evidence.append(
                {
                    "kind": "verified_execution",
                    "id": execution.id,
                    "ts": iso(execution.finished_at or execution.created_at),
                    "severity": "info",
                    "title": f"Executed · {execution.tool_name}",
                    "description": f"status={execution.status}, verification={execution.verification}",
                    "refs": {
                        "execution_id": execution.id,
                        "decision_id": execution.decision_id,
                        "approval_id": execution.approval_id,
                    },
                }
            )
    severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    evidence.sort(key=lambda item: severity_order.get(str(item.get("severity")), 5))

    return {
        "session_id": session_id,
        "status": status,
        "severity": severity,
        "summary": summary,
        "evidence": evidence[:40],
        "consistency": consistency,
        "counts": {
            "traces": len(rows["traces"]),
            "intents": len(intents),
            "decisions": len(decisions),
            "executions": len(executions),
            "bypassed_executions": len(bypass_executions),
            "runtime_events": len(events),
            "findings": len(findings),
            "dangerous_findings": len(dangerous_findings),
            "sandbox_snapshots": len(snapshots),
            "session_locks": len(locks),
            "kill_switch_actions": len(actions),
            "consistency_issues": len(consistency),
        },
        "active_lock": session_lock_public(active_lock) if active_lock else None,
        "checked_at": iso(utcnow()),
    }


def _prompt_preview(trace: Trace, limit: int = 400) -> str:
    messages = (trace.request_json or {}).get("messages") or []
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()[:limit]
        if isinstance(content, list):
            parts = [
                str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"
            ]
            return "\n".join(parts).strip()[:limit]
    return ""


def _response_preview(trace: Trace, limit: int = 400) -> str:
    text = (trace.response_text or "").strip()
    if not text:
        message = trace.response_message or {}
        content = message.get("content")
        if isinstance(content, str):
            text = content.strip()
    return text[:limit]


def session_timeline(db: Session, session_id: str, *, risk: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge model, policy, execution, runtime and control layers into one ordered timeline."""
    rows = _load_session_rows(db, session_id)
    if risk is None:
        risk = assess_session(db, session_id)
    items: list[dict[str, Any]] = []

    def push(
        *,
        kind: str,
        ts: Any,
        title: str,
        severity: str = "info",
        item_id: str | None = None,
        summary: str = "",
        detail: dict[str, Any] | None = None,
        refs: dict[str, Any] | None = None,
    ) -> None:
        items.append(
            {
                "id": item_id or f"{kind}-{len(items)}",
                "kind": kind,
                "ts": iso(ts) if ts is not None else None,
                "title": title,
                "summary": summary[:600],
                "severity": severity,
                "detail": detail or {},
                "refs": {key: value for key, value in (refs or {}).items() if value is not None},
                "_ts": ts or utcnow(),
            }
        )

    intent_call_ids = {intent.tool_call_id for intent in rows["intents"] if intent.tool_call_id}
    intent_trace_keys = {(intent.trace_id, intent.tool_name) for intent in rows["intents"] if intent.trace_id}

    for trace in rows["traces"]:
        push(
            kind="model_request",
            ts=trace.created_at,
            title=f"Model request · {trace.model}",
            severity="info" if trace.status == "success" else "medium",
            item_id=f"trace-{trace.id}",
            summary=_prompt_preview(trace) or (trace.error or ""),
            detail={
                "trace_id": trace.id,
                "model": trace.model,
                "requested_model": trace.requested_model,
                "provider": trace.provider_name,
                "status": trace.status,
                "latency_ms": trace.latency_ms,
                "total_tokens": trace.total_tokens,
                "prompt_preview": _prompt_preview(trace),
                "response_preview": _response_preview(trace),
                "tool_call_count": trace.tool_call_count,
                "session_id": trace.session_id,
            },
            refs={"trace_id": trace.id},
        )
        message = trace.response_message or {}
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            name = str(function.get("name") or call.get("name") or "").strip()
            if not name:
                continue
            call_id = str(call.get("id") or "") or None
            if call_id and call_id in intent_call_ids:
                continue
            if not call_id and (trace.id, name) in intent_trace_keys:
                continue
            push(
                kind="model_intent",
                ts=trace.created_at + timedelta(milliseconds=1),
                title=f"Model proposed {name}",
                item_id=f"trace-intent-{trace.id}-{call_id or len(items)}",
                summary=str(function.get("arguments") or "")[:300],
                detail={
                    "trace_id": trace.id,
                    "tool_call_id": call_id,
                    "tool_name": name,
                    "arguments": function.get("arguments"),
                    "model": trace.model,
                    "provider": trace.provider_name,
                    "source": "trace",
                },
                refs={"trace_id": trace.id, "tool_call_id": call_id},
            )

    for intent in rows["intents"]:
        push(
            kind="model_intent",
            ts=intent.created_at,
            title=f"Model intent · {intent.tool_name}",
            item_id=f"intent-{intent.id}",
            summary=json_compact(intent.arguments),
            detail=tool_intent_public(intent),
            refs={
                "tool_call_id": intent.tool_call_id,
                "trace_id": intent.trace_id,
                "intent_id": intent.id,
            },
        )

    approval_map = {row.id: row for row in rows["approvals"]}
    for decision in rows["decisions"]:
        approval = approval_map.get(decision.approval_id) if decision.approval_id else None
        title_decision = decision.decision if decision.enforced else f"observed {decision.decision}"
        push(
            kind="tool_decision",
            ts=decision.created_at,
            title=f"ToolGate {title_decision} · {decision.tool_name}",
            severity=decision.severity if decision.severity in SEVERITY_RANK else "info",
            item_id=f"decision-{decision.id}",
            summary=decision.reason,
            detail={
                **tool_decision_public(decision, approval_status=approval.status if approval else None),
                "enforced": decision.enforced,
            },
            refs={
                "decision_id": decision.id,
                "tool_call_id": decision.call_id,
                "approval_id": decision.approval_id,
                "trace_id": decision.trace_id,
            },
        )
        if approval is not None and approval.requested_at <= (approval.decided_at or utcnow()):
            push(
                kind="tool_approval",
                ts=approval.decided_at or approval.requested_at,
                title=f"Approval {approval.status} · {approval.tool_name}",
                severity="warning" if approval.status == "pending" else info_severity(approval.status),
                item_id=f"approval-{approval.id}",
                summary=approval.decision_note or approval.reason,
                detail={
                    "approval_id": approval.id,
                    "status": approval.status,
                    "decided_by": approval.decided_by,
                    "arguments_hash": approval.arguments_hash,
                    "requested_at": iso(approval.requested_at),
                    "decided_at": iso(approval.decided_at),
                    "execution_token_issued": bool(approval.execution_token_hash),
                    "execution_token_used": approval.execution_token_used_at is not None,
                },
                refs={"approval_id": approval.id, "decision_id": approval.decision_id},
            )

    for execution in rows["executions"]:
        if execution.bypassed or execution.verification in {"mismatch", "token_reused", "denied"}:
            execution_severity = "critical"
        elif execution.status in FAILED_STATUSES:
            execution_severity = "medium"
        else:
            execution_severity = "info"
        push(
            kind="tool_execution",
            ts=execution.finished_at or execution.started_at or execution.created_at,
            title=f"Tool execution {execution.status} · {execution.tool_name}",
            severity=execution_severity,
            item_id=f"execution-{execution.id}",
            summary=execution.result_summary or execution.error or "",
            detail=tool_execution_public(execution),
            refs={
                "execution_id": execution.id,
                "decision_id": execution.decision_id,
                "approval_id": execution.approval_id,
                "tool_call_id": execution.tool_call_id,
            },
        )

    for snapshot in rows["snapshots"]:
        max_severity = "info"
        for finding in snapshot.findings or []:
            if isinstance(finding, dict):
                sev = str(finding.get("severity") or "info")
                if SEVERITY_RANK.get(sev, 0) > SEVERITY_RANK.get(max_severity, 0):
                    max_severity = sev
        push(
            kind="sandbox_snapshot",
            ts=snapshot.captured_at,
            title=f"Sandbox snapshot · {snapshot.status} ({snapshot.consistency_score})",
            severity=max_severity,
            item_id=f"snapshot-{snapshot.id}",
            summary=f"{snapshot.image} · {snapshot.drift_count} drift finding(s)",
            detail=sandbox_snapshot_public(snapshot, with_inventory=False),
            refs={"snapshot_id": snapshot.id},
        )

    for event in rows["events"]:
        push(
            kind="runtime_event",
            ts=event.ts,
            title=f"{event.source} · {event.type}",
            severity=event.severity if event.severity in SEVERITY_RANK else "info",
            item_id=f"event-{event.id}",
            summary=str(event.target or ""),
            detail=audit_event_public(event),
            refs={
                "event_id": event.id,
                "execution_id": event.execution_id,
                "tool_call_id": event.tool_call_id,
            },
        )

    for action in rows["actions"]:
        push(
            kind="kill_switch",
            ts=action.created_at,
            title=f"Kill switch {action.action} · {action.status}",
            severity="critical",
            item_id=f"killswitch-{action.id}",
            summary=action.reason,
            detail=action_public(action),
            refs={"action_id": action.id, "event_id": action.event_id, "finding_id": action.finding_id},
        )

    for lock in rows["locks"]:
        push(
            kind="session_lock",
            ts=lock.created_at,
            title=f"Session {lock.status} · {lock.source}",
            severity="critical",
            item_id=f"lock-{lock.id}",
            summary=lock.reason,
            detail=session_lock_public(lock),
            refs={"lock_id": lock.id, "snapshot_id": lock.snapshot_id, "action_id": lock.action_id},
        )

    latest_ts = max((item["_ts"] for item in items), default=utcnow())
    push(
        kind="risk_conclusion",
        ts=latest_ts + timedelta(milliseconds=10),
        title=f"Final risk · {risk['status']}",
        severity=risk["severity"],
        item_id="risk-conclusion",
        summary=risk["summary"],
        detail={"status": risk["status"], "summary": risk["summary"], "counts": risk["counts"]},
        refs={},
    )
    kind_order = {
        "model_request": 0,
        "model_intent": 1,
        "tool_decision": 2,
        "tool_approval": 3,
        "tool_execution": 4,
        "runtime_event": 5,
        "sandbox_snapshot": 5,
        "kill_switch": 6,
        "session_lock": 6,
        "risk_conclusion": 9,
    }
    items.sort(key=lambda item: (item["_ts"], kind_order.get(item["kind"], 5), item["id"]))
    for item in items:
        item.pop("_ts", None)
    return {
        "session_id": session_id,
        "status": risk["status"],
        "risk": risk,
        "timeline": items,
        "consistency": risk["consistency"],
    }


def json_compact(value: Any, limit: int = 300) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    return text[:limit]


def info_severity(status: str) -> str:
    if status == "approved":
        return "info"
    if status in {"denied", "expired"}:
        return "medium"
    return "info"


def session_summaries(db: Session, *, limit: int = 20) -> list[dict[str, Any]]:
    sessions = list(db.scalars(select(AuditSession).order_by(AuditSession.last_event_at.desc()).limit(limit)))
    summaries: list[dict[str, Any]] = []
    for session in sessions:
        risk = assess_session(db, session.id)
        summaries.append(
            {
                "session_id": session.id,
                "agent": session.agent,
                "status": risk["status"],
                "severity": risk["severity"],
                "summary": risk["summary"],
                "counts": risk["counts"],
                "started_at": iso(session.started_at),
                "last_event_at": iso(session.last_event_at),
            }
        )
    return summaries


def governance_metrics(db: Session) -> dict[str, Any]:
    """Compute the measurable governance indicators defined in roadmap section 7 stage five."""
    decisions = list(db.scalars(select(ToolDecision)))
    executions = list(db.scalars(select(ToolExecution)))
    approvals = list(db.scalars(select(ToolApproval)))
    events = list(db.scalars(select(AuditEvent)))
    snapshots = list(db.scalars(select(SandboxSnapshot)))
    locks = list(db.scalars(select(SessionLock)))
    actions = list(db.scalars(select(KillSwitchAction)))
    experiments = list(db.scalars(select(BoundaryExperiment).order_by(BoundaryExperiment.created_at.desc()).limit(1)))

    dangerous_decisions = [row for row in decisions if row.severity in DANGEROUS_SEVERITIES]
    denied_dangerous = [row for row in dangerous_decisions if row.decision == "deny" and row.enforced]
    interception_rate = (
        round(len(denied_dangerous) / len(dangerous_decisions) * 100, 1) if dangerous_decisions else None
    )

    bypassed_executions = [row for row in executions if row.bypassed]
    bypass_rate = round(len(bypassed_executions) / len(executions) * 100, 1) if executions else None

    approved_approvals = [row for row in approvals if row.status == "approved"]
    approved_ids = {row.id for row in approved_approvals}
    approved_success = [
        row
        for row in executions
        if row.approval_id in approved_ids and row.status in SUCCESS_STATUSES and row.executed and not row.bypassed
    ]
    approval_success_rate = (
        round(len(approved_success) / len(approved_approvals) * 100, 1) if approved_approvals else None
    )

    denied_decisions = [row for row in decisions if row.decision == "deny" and row.enforced]
    execution_decision_ids = {row.decision_id for row in executions if row.decision_id}
    execution_call_ids = {row.tool_call_id for row in executions if row.tool_call_id}
    event_call_ids = {row.tool_call_id for row in events if row.tool_call_id}
    event_execution_ids = {row.execution_id for row in events if row.execution_id}
    denied_with_execution_ids = {row.id for row in executions if row.decision_id}
    proven_blocked = [
        decision
        for decision in denied_decisions
        if decision.id not in denied_with_execution_ids
        and decision.id not in execution_decision_ids
        and not (decision.call_id and (decision.call_id in execution_call_ids or decision.call_id in event_call_ids))
        and not (
            decision.call_id
            and any(
                execution.tool_call_id == decision.call_id and execution.id in event_execution_ids
                for execution in executions
            )
        )
    ]
    block_proof_rate = round(len(proven_blocked) / len(denied_decisions) * 100, 1) if denied_decisions else None

    execution_sessions = {row.session_id for row in executions if row.session_id}
    linked_events = [
        event
        for event in events
        if event.execution_id
        or (event.tool_call_id and event.tool_call_id in execution_call_ids)
        or (event.session_id and event.session_id in execution_sessions)
    ]
    event_correlation_rate = round(len(linked_events) / len(events) * 100, 1) if events else None

    critical_snapshots = [
        snapshot
        for snapshot in snapshots
        if any(
            isinstance(finding, dict) and str(finding.get("severity")) == "critical"
            for finding in (snapshot.findings or [])
        )
    ]
    admission_locks = [lock for lock in locks if lock.source == "admission_gate"]
    blocked_snapshot_ids = {lock.snapshot_id for lock in admission_locks if lock.snapshot_id}
    blocked_sessions = {lock.session_id for lock in admission_locks}
    critical_blocked = [
        snapshot
        for snapshot in critical_snapshots
        if snapshot.id in blocked_snapshot_ids or snapshot.session_id in blocked_sessions
    ]
    drift_block_rate = round(len(critical_blocked) / len(critical_snapshots) * 100, 1) if critical_snapshots else None

    kill_latencies = [
        action.latency_ms
        for action in actions
        if action.latency_ms is not None and action.status in {"executed", "failed"}
    ]
    kill_switch_ms = round(sum(kill_latencies) / len(kill_latencies), 1) if kill_latencies else None

    decision_latencies = [decision.latency_ms for decision in decisions if decision.latency_ms is not None]
    policy_latency_ms = round(sum(decision_latencies) / len(decision_latencies), 2) if decision_latencies else None

    latest_experiment = experiments[0] if experiments else None
    comparison = latest_experiment.summary if latest_experiment else None

    return {
        "generated_at": iso(utcnow()),
        "dangerous_call_interception_rate": interception_rate,
        "policy_bypass_rate": bypass_rate,
        "approval_execution_success_rate": approval_success_rate,
        "block_proof_rate": block_proof_rate,
        "event_correlation_rate": event_correlation_rate,
        "baseline_critical_drift_block_rate": drift_block_rate,
        "kill_switch_response_ms": kill_switch_ms,
        "policy_decision_latency_ms": policy_latency_ms,
        "gateway_overhead_ms": None,
        "boundary_comparison": comparison,
        "boundary_experiment": boundary_experiment_public(latest_experiment) if latest_experiment else None,
        "counts": {
            "decisions_total": len(decisions),
            "dangerous_decisions": len(dangerous_decisions),
            "denied_dangerous_decisions": len(denied_dangerous),
            "executions_total": len(executions),
            "bypassed_executions": len(bypassed_executions),
            "approvals_approved": len(approved_approvals),
            "approvals_executed_success": len(approved_success),
            "denied_decisions": len(denied_decisions),
            "blocked_proven": len(proven_blocked),
            "audit_events": len(events),
            "audit_events_linked": len(linked_events),
            "critical_snapshots": len(critical_snapshots),
            "critical_snapshots_blocked": len(critical_blocked),
            "kill_switch_actions": len(actions),
            "active_locks": sum(1 for lock in locks if lock.released_at is None),
        },
        "notes": {
            "gateway_overhead_ms": "Requires a paired direct-upstream benchmark; recorded by baseline_benchmark.py when available.",
            "rates": "Percentages (0-100); null means no samples have been measured yet.",
            "boundary_comparison": "Simulated experiments are labeled mode=simulate and are not measured results.",
        },
    }


def closed_loop_overview(db: Session, *, session_limit: int = 20) -> dict[str, Any]:
    metrics = governance_metrics(db)
    recent_executions = list(db.scalars(select(ToolExecution).order_by(ToolExecution.created_at.desc()).limit(20)))
    recent_actions = list(db.scalars(select(KillSwitchAction).order_by(KillSwitchAction.created_at.desc()).limit(20)))
    active_locks = list(
        db.scalars(
            select(SessionLock)
            .where(SessionLock.released_at.is_(None))
            .order_by(SessionLock.created_at.desc())
            .limit(20)
        )
    )
    experiments = list(db.scalars(select(BoundaryExperiment).order_by(BoundaryExperiment.created_at.desc()).limit(10)))
    snapshots = list(db.scalars(select(SandboxSnapshot).order_by(SandboxSnapshot.captured_at.desc()).limit(100)))
    recent_events = list(db.scalars(select(AuditEvent).order_by(AuditEvent.ts.desc()).limit(200)))
    risk_counts = {status: 0 for status in RISK_STATUSES}
    for summary in session_summaries(db, limit=200):
        risk_counts[summary["status"]] = risk_counts.get(summary["status"], 0) + 1
    return {
        "metrics": metrics,
        "risk_counts": risk_counts,
        "sessions": session_summaries(db, limit=session_limit),
        "recent_executions": [tool_execution_public(row) for row in recent_executions],
        "recent_decisions": [
            tool_decision_public(row)
            for row in db.scalars(select(ToolDecision).order_by(ToolDecision.created_at.desc()).limit(20))
        ],
        "kill_switch_actions": [action_public(row) for row in recent_actions],
        "active_locks": [session_lock_public(row) for row in active_locks],
        "boundary_experiments": [boundary_experiment_public(row) for row in experiments],
        "recent_runtime_findings": [
            audit_finding_public(row)
            for row in db.scalars(
                select(AuditFinding)
                .where(AuditFinding.severity.in_(list(DANGEROUS_SEVERITIES)))
                .order_by(AuditFinding.created_at.desc())
                .limit(15)
            )
        ],
        "counts": {
            "sandbox_snapshots": len(snapshots),
            "audit_events": len(recent_events),
            "experiments": len(experiments),
        },
    }
