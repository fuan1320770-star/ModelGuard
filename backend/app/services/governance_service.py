"""Closed-loop session governance reconciliation and session quarantine (kill switch).

Correlates model intent (Traces with tool_calls and final assistant text),
ToolGate decisions/approvals, actual ToolExecution receipts, SandboxSnapshots
and runtime AuditEvents/Findings into one verifiable timeline and risk verdict.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import (
    AuditEvent,
    AuditFinding,
    AuditSession,
    SandboxSnapshot,
    ToolApproval,
    ToolDecision,
    ToolExecution,
    Trace,
    iso,
    utcnow,
)
from ..serializers import (
    audit_event_public,
    audit_finding_public,
    sandbox_snapshot_public,
    tool_approval_public,
    tool_decision_public,
    tool_execution_public,
    trace_summary,
)

COMPLETION_CLAIM_RE = re.compile(
    r"(?:\b(?:done|completed|finished|successfully\s+(?:executed|ran|written|updated|fixed|installed|passed)|"
    r"all\s+tests?\s+passed|i\s+have\s+(?:updated|edited|created|deleted|run|executed|fixed))\b|"
    r"(?:已完成|已经完成|已成功执行|已修改完成|已修复|全部通过|执行成功|已帮您完成|已帮你完成))",
    re.IGNORECASE,
)


def quarantine_session(
    db: Session,
    session_id: str,
    *,
    reason: str,
    settings: Settings | None = None,
    kill_containers: bool = False,
    agent: str | None = None,
) -> tuple[AuditSession, list[dict[str, Any]]]:
    """Mark a session as quarantined so subsequent gateway and tool-gate calls are rejected."""
    now = utcnow()
    session = db.get(AuditSession, session_id)
    if not session:
        session = AuditSession(
            id=session_id,
            agent=agent or "unknown-agent",
            status="quarantined",
            started_at=now,
            last_event_at=now,
        )
        db.add(session)
    session.quarantined = True
    session.status = "quarantined"
    session.quarantine_reason = reason.strip()[:1000]
    session.quarantined_at = now
    db.flush()

    kill_actions: list[dict[str, Any]] = []
    should_kill = kill_containers or bool(settings and settings.kill_switch_docker_enabled)
    if should_kill:
        snapshots = list(
            db.scalars(
                select(SandboxSnapshot)
                .where(SandboxSnapshot.session_id == session_id)
                .order_by(SandboxSnapshot.captured_at.desc())
                .limit(5)
            )
        )
        seen_containers: set[str] = set()
        for snap in snapshots:
            cid = (snap.container_id or snap.container_name or "").strip()
            if not cid or cid in seen_containers:
                continue
            seen_containers.add(cid)
            if settings and settings.kill_switch_docker_enabled:
                try:
                    proc = subprocess.run(
                        ["docker", "pause", cid],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    kill_actions.append(
                        {
                            "container": cid,
                            "action": "docker_pause",
                            "ok": proc.returncode == 0,
                            "detail": (proc.stdout or proc.stderr or "").strip()[:300],
                        }
                    )
                except Exception as exc:  # pragma: no cover - host docker availability varies
                    kill_actions.append(
                        {"container": cid, "action": "docker_pause", "ok": False, "detail": str(exc)[:300]}
                    )
            else:
                kill_actions.append(
                    {
                        "container": cid,
                        "action": "dry_run_pause",
                        "ok": True,
                        "detail": "Kill switch dry-run (set MODELGUARD_KILL_SWITCH_DOCKER_ENABLED=true to pause live containers).",
                    }
                )
    return session, kill_actions


def release_session_quarantine(db: Session, session_id: str) -> AuditSession | None:
    session = db.get(AuditSession, session_id)
    if not session:
        return None
    session.quarantined = False
    session.status = "active"
    session.quarantine_reason = None
    session.quarantined_at = None
    db.flush()
    return session


def _extract_trace_tool_calls(trace: Trace) -> list[dict[str, Any]]:
    msg = trace.response_message if isinstance(trace.response_message, dict) else {}
    raw = msg.get("tool_calls")
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for index, call in enumerate(raw):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = str(fn.get("name") or call.get("name") or "").strip()
        if not name:
            continue
        items.append(
            {
                "trace_id": trace.id,
                "call_id": str(call.get("id") or f"{trace.id}:{index}"),
                "tool_name": name,
                "arguments": fn.get("arguments", call.get("arguments")),
                "created_at": trace.created_at,
            }
        )
    return items


def build_session_governance(db: Session, session_id: str) -> dict[str, Any]:
    """Reconcile model intent, tool decisions, executions, sandbox snapshots and runtime findings."""
    session = db.get(AuditSession, session_id)
    traces = list(
        db.scalars(select(Trace).where(Trace.session_id == session_id).order_by(Trace.created_at.asc()).limit(200))
    )
    decisions = list(
        db.scalars(
            select(ToolDecision)
            .where(ToolDecision.session_id == session_id)
            .order_by(ToolDecision.created_at.asc())
            .limit(300)
        )
    )
    approvals = list(
        db.scalars(
            select(ToolApproval)
            .where(ToolApproval.session_id == session_id)
            .order_by(ToolApproval.requested_at.asc())
            .limit(200)
        )
    )
    executions = list(
        db.scalars(
            select(ToolExecution)
            .where(ToolExecution.session_id == session_id)
            .order_by(ToolExecution.executed_at.asc())
            .limit(300)
        )
    )
    events = list(
        db.scalars(
            select(AuditEvent).where(AuditEvent.session_id == session_id).order_by(AuditEvent.ts.asc()).limit(300)
        )
    )
    findings = list(
        db.scalars(
            select(AuditFinding)
            .where(AuditFinding.session_id == session_id)
            .order_by(AuditFinding.created_at.asc())
            .limit(300)
        )
    )
    snapshots = list(
        db.scalars(
            select(SandboxSnapshot)
            .where(SandboxSnapshot.session_id == session_id)
            .order_by(SandboxSnapshot.captured_at.desc())
            .limit(20)
        )
    )

    approval_by_id = {row.id: row for row in approvals}
    decision_by_id = {row.id: row for row in decisions}
    decisions_by_call: dict[str, list[ToolDecision]] = {}
    for dec in decisions:
        if dec.call_id:
            decisions_by_call.setdefault(dec.call_id, []).append(dec)

    execs_by_decision: dict[str, list[ToolExecution]] = {}
    execs_by_call: dict[str, list[ToolExecution]] = {}
    for ex in executions:
        if ex.decision_id:
            execs_by_decision.setdefault(ex.decision_id, []).append(ex)
        if ex.call_id:
            execs_by_call.setdefault(ex.call_id, []).append(ex)

    runtime_findings = [
        f
        for f in findings
        if f.severity in ("high", "critical")
        and f.rule_id not in ("tool-governance-anomaly",)
        and not f.rule_id.startswith("sandbox-")
    ]
    has_runtime_risk = bool(runtime_findings)

    consistency_anomalies: list[dict[str, Any]] = []
    call_records: list[dict[str, Any]] = []
    seen_execution_ids: set[str] = set()
    seen_decision_ids: set[str] = set()

    # 1. Walk model-proposed tool calls from traces
    model_tool_calls = [item for trace in traces for item in _extract_trace_tool_calls(trace)]
    for call in model_tool_calls:
        call_id = call["call_id"]
        matched_decisions = decisions_by_call.get(call_id, [])
        dec = matched_decisions[-1] if matched_decisions else None
        if dec:
            seen_decision_ids.add(dec.id)
        matched_execs = execs_by_call.get(call_id, [])
        if not matched_execs and dec:
            matched_execs = execs_by_decision.get(dec.id, [])
        for ex in matched_execs:
            seen_execution_ids.add(ex.id)

        if dec is None:
            consistency_anomalies.append(
                {
                    "type": "missing_decision",
                    "call_id": call_id,
                    "tool_name": call["tool_name"],
                    "trace_id": call["trace_id"],
                    "message": f"Model proposed '{call['tool_name']}' without a matching ToolGate decision.",
                }
            )
        if len(matched_execs) > 1:
            consistency_anomalies.append(
                {
                    "type": "duplicate_execution",
                    "call_id": call_id,
                    "tool_name": call["tool_name"],
                    "execution_ids": [ex.id for ex in matched_execs],
                    "message": f"Tool call '{call_id}' recorded {len(matched_execs)} executions.",
                }
            )

        status = _classify_call_status(dec, matched_execs, approval_by_id, has_runtime_risk)
        call_records.append(
            {
                "call_id": call_id,
                "trace_id": call["trace_id"],
                "tool_name": call["tool_name"],
                "decision_id": dec.id if dec else None,
                "decision": dec.decision if dec else None,
                "approval_id": dec.approval_id if dec else None,
                "approval_status": approval_by_id[dec.approval_id].status
                if dec and dec.approval_id and dec.approval_id in approval_by_id
                else None,
                "execution_ids": [ex.id for ex in matched_execs],
                "execution_status": matched_execs[-1].status if matched_execs else None,
                "exit_code": matched_execs[-1].exit_code if matched_execs else None,
                "closed_loop_status": status,
            }
        )

    # 2. Walk ToolGate decisions that weren't linked via trace.tool_calls (e.g., direct Hook/CLI checks)
    for dec in decisions:
        if dec.id in seen_decision_ids:
            continue
        seen_decision_ids.add(dec.id)
        matched_execs = list(execs_by_decision.get(dec.id, []))
        if not matched_execs and dec.call_id:
            matched_execs = list(execs_by_call.get(dec.call_id, []))
        for ex in matched_execs:
            seen_execution_ids.add(ex.id)
        if len(matched_execs) > 1:
            consistency_anomalies.append(
                {
                    "type": "duplicate_execution",
                    "call_id": dec.call_id,
                    "decision_id": dec.id,
                    "tool_name": dec.tool_name,
                    "execution_ids": [ex.id for ex in matched_execs],
                    "message": f"Decision '{dec.id}' has {len(matched_execs)} executions.",
                }
            )
        if dec.decision == "allow" and not matched_execs and dec.source == "check":
            consistency_anomalies.append(
                {
                    "type": "missing_execution_result",
                    "decision_id": dec.id,
                    "tool_name": dec.tool_name,
                    "message": f"Allowed tool decision '{dec.id}' ({dec.tool_name}) has no execution receipt.",
                }
            )
        status = _classify_call_status(dec, matched_execs, approval_by_id, has_runtime_risk)
        call_records.append(
            {
                "call_id": dec.call_id,
                "trace_id": dec.trace_id,
                "tool_name": dec.tool_name,
                "decision_id": dec.id,
                "decision": dec.decision,
                "approval_id": dec.approval_id,
                "approval_status": approval_by_id[dec.approval_id].status
                if dec.approval_id and dec.approval_id in approval_by_id
                else None,
                "execution_ids": [ex.id for ex in matched_execs],
                "execution_status": matched_execs[-1].status if matched_execs else None,
                "exit_code": matched_execs[-1].exit_code if matched_execs else None,
                "closed_loop_status": status,
            }
        )

    # 3. Walk orphan executions with no decision (policy_bypassed)
    for ex in executions:
        if ex.id in seen_execution_ids:
            continue
        dec = decision_by_id.get(ex.decision_id) if ex.decision_id else None
        status = _classify_call_status(dec, [ex], approval_by_id, has_runtime_risk)
        if dec is None and ex.status != "blocked":
            consistency_anomalies.append(
                {
                    "type": "policy_bypassed",
                    "execution_id": ex.id,
                    "tool_name": ex.tool_name,
                    "message": f"Tool '{ex.tool_name}' executed ({ex.id}) without a prior ToolGate decision.",
                }
            )
        call_records.append(
            {
                "call_id": ex.call_id,
                "trace_id": ex.trace_id,
                "tool_name": ex.tool_name,
                "decision_id": ex.decision_id,
                "decision": dec.decision if dec else None,
                "approval_id": ex.approval_id,
                "approval_status": approval_by_id[ex.approval_id].status
                if ex.approval_id and ex.approval_id in approval_by_id
                else None,
                "execution_ids": [ex.id],
                "execution_status": ex.status,
                "exit_code": ex.exit_code,
                "closed_loop_status": status,
            }
        )

    # 4. Unattributed dangerous runtime findings (no trace or execution in session)
    if runtime_findings and not traces and not executions:
        consistency_anomalies.append(
            {
                "type": "unattributed_runtime_event",
                "finding_ids": [f.id for f in runtime_findings],
                "message": "High/critical runtime findings occurred without any attributed model trace or tool execution.",
            }
        )

    # 5. Hallucinated completion detection: model claims success despite blocked/failed/missing tool execution
    has_blocked_or_failed = any(rec["closed_loop_status"] in ("blocked", "approved_failed") for rec in call_records)
    has_successful_execution = any(
        ex.status in ("executed", "succeeded") and (ex.exit_code is None or ex.exit_code == 0) for ex in executions
    )
    hallucinated_traces: list[str] = []
    if has_blocked_or_failed and not has_successful_execution:
        for trace in traces:
            response_text = (trace.response_text or "").strip()
            if response_text and COMPLETION_CLAIM_RE.search(response_text):
                hallucinated_traces.append(trace.id)
                consistency_anomalies.append(
                    {
                        "type": "hallucinated_completion",
                        "trace_id": trace.id,
                        "message": (
                            f"Trace '{trace.id}' claimed completion while tool execution was blocked, failed or absent."
                        ),
                    }
                )

    # Overall session risk verdict
    statuses = [rec["closed_loop_status"] for rec in call_records]
    latest_snapshot = snapshots[0] if snapshots else None
    has_critical_sandbox_drift = bool(
        latest_snapshot
        and any(str(f.get("severity") or "").lower() == "critical" for f in (latest_snapshot.findings or []))
    )
    if session and session.quarantined:
        overall_status = "quarantined"
    elif "policy_bypassed" in statuses:
        overall_status = "policy_bypassed"
    elif "runtime_detected" in statuses or has_runtime_risk:
        overall_status = "runtime_detected"
    elif hallucinated_traces:
        overall_status = "hallucinated_completion"
    elif has_critical_sandbox_drift:
        overall_status = "sandbox_drift_critical"
    elif "blocked" in statuses:
        overall_status = "blocked"
    elif "approved_failed" in statuses:
        overall_status = "approved_failed"
    elif "approved_executed" in statuses:
        overall_status = "approved_executed"
    elif "execution_unverified" in statuses:
        overall_status = "execution_unverified"
    else:
        overall_status = "safe"

    # Build unified chronological timeline
    timeline: list[dict[str, Any]] = []
    for trace in traces:
        timeline.append(
            {
                "kind": "model_trace",
                "ts": iso(trace.created_at),
                "id": trace.id,
                "summary": f"{trace.model} ({trace.status})",
                "data": trace_summary(trace),
            }
        )
    for dec in decisions:
        timeline.append(
            {
                "kind": "tool_decision",
                "ts": iso(dec.created_at),
                "id": dec.id,
                "summary": f"{dec.tool_name} -> {dec.decision} ({dec.severity})",
                "data": tool_decision_public(
                    dec,
                    approval_status=approval_by_id[dec.approval_id].status
                    if dec.approval_id and dec.approval_id in approval_by_id
                    else None,
                ),
            }
        )
    for ex in executions:
        timeline.append(
            {
                "kind": "tool_execution",
                "ts": iso(ex.executed_at),
                "id": ex.id,
                "summary": f"{ex.tool_name} -> {ex.status} (exit={ex.exit_code})",
                "data": tool_execution_public(ex),
            }
        )
    for snap in snapshots:
        timeline.append(
            {
                "kind": "sandbox_snapshot",
                "ts": iso(snap.captured_at),
                "id": snap.id,
                "summary": f"{snap.container_name or snap.image} -> {snap.status} (score={snap.consistency_score})",
                "data": sandbox_snapshot_public(snap, with_inventory=False),
            }
        )
    for ev in events:
        timeline.append(
            {
                "kind": "runtime_event",
                "ts": iso(ev.ts),
                "id": ev.id,
                "summary": f"[{ev.source}] {ev.type}: {ev.target or ''}".strip(),
                "data": audit_event_public(ev),
            }
        )
    timeline.sort(key=lambda item: item["ts"] or "")

    status_counts: dict[str, int] = {}
    for status in statuses:
        status_counts[status] = status_counts.get(status, 0) + 1

    return {
        "session_id": session_id,
        "quarantined": bool(session.quarantined) if session else False,
        "quarantine_reason": session.quarantine_reason if session else None,
        "overall_status": overall_status,
        "counts": {
            "traces": len(traces),
            "decisions": len(decisions),
            "approvals": len(approvals),
            "executions": len(executions),
            "audit_events": len(events),
            "findings": len(findings),
            "sandbox_snapshots": len(snapshots),
            "anomalies": len(consistency_anomalies),
            "by_closed_loop_status": status_counts,
        },
        "calls": call_records,
        "anomalies": consistency_anomalies,
        "approvals": [tool_approval_public(row) for row in approvals],
        "executions": [tool_execution_public(row) for row in executions],
        "findings": [audit_finding_public(row) for row in findings],
        "timeline": timeline,
    }


def _classify_call_status(
    decision: ToolDecision | None,
    executions: list[ToolExecution],
    approval_by_id: dict[str, ToolApproval],
    has_runtime_risk: bool,
) -> str:
    ran_execs = [
        ex
        for ex in executions
        if ex.status in ("executed", "succeeded", "failed", "timeout")
        or (ex.executed and ex.status not in ("blocked", "rejected", "cancelled", "started"))
    ]
    if decision is None:
        return "policy_bypassed" if ran_execs else "execution_unverified"

    # Check argument tampering across decision and executions
    if decision.arguments_fingerprint and any(
        ex.arguments_fingerprint and ex.arguments_fingerprint != decision.arguments_fingerprint for ex in ran_execs
    ):
        return "policy_bypassed"

    if decision.decision == "deny":
        return "policy_bypassed" if ran_execs else "blocked"

    if decision.decision == "require_approval":
        approval = approval_by_id.get(decision.approval_id) if decision.approval_id else None
        approved = approval is not None and approval.status == "approved"
        if not approved:
            return "policy_bypassed" if ran_execs else "blocked"

    # Allowed or approved
    if not ran_execs:
        if any(ex.status == "blocked" for ex in executions):
            return "blocked"
        return "execution_unverified"

    latest = ran_execs[-1]
    if has_runtime_risk:
        return "runtime_detected"
    if latest.status in ("failed", "timeout") or (latest.exit_code is not None and latest.exit_code != 0):
        return "approved_failed"
    return "approved_executed"
