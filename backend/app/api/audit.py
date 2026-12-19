from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..models import (
    AuditEvent,
    AuditFinding,
    AuditSession,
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
from ..schemas import AuditEventIn, AuditEventsIn, SessionQuarantineIn
from ..serializers import (
    audit_event_public,
    audit_finding_public,
    audit_session_public,
    sandbox_snapshot_public,
    session_lock_public,
    tool_decision_public,
    tool_execution_public,
    tool_intent_public,
    trace_summary,
)
from ..services.audit_service import ingest_event
from ..services.closed_loop_service import assess_session, session_timeline
from ..services.governance_service import build_session_governance, quarantine_session, release_session_quarantine
from ..services.notifications import kick_dispatchers
from ..services.session_control import action_public
from ..services.session_control import release_session as release_session_locks
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/audit", tags=["audit"])


def _parse_ts(value: str | None) -> datetime:
    if not value:
        return utcnow()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid timestamp: {value}") from exc
    if parsed.tzinfo:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _ingest(
    db: Session,
    item: AuditEventIn,
    settings: Settings,
    factory: sessionmaker[Session],
) -> tuple[AuditEvent, list[AuditFinding]]:
    return ingest_event(
        db,
        session_id=item.session_id,
        event_type=item.type,
        ts=_parse_ts(item.ts),
        source=item.source,
        actor=item.actor,
        target=item.target,
        detail=item.detail,
        severity=item.severity,
        agent=item.agent,
        status=item.status,
        idempotency_key=item.idempotency_key,
        settings=settings,
        factory=factory,
        execution_id=item.execution_id,
        tool_call_id=item.tool_call_id,
    )


@router.post("/events")
def ingest_events(
    payload: AuditEventsIn,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    events: list[AuditEvent] = []
    findings: list[AuditFinding] = []
    for item in payload.events:
        event, created = _ingest(db, item, settings, request.app.state.session_factory)
        events.append(event)
        findings.extend(created)
    db.commit()
    kick_dispatchers()
    return {
        "ingested": len(events),
        "findings_created": len(findings),
        "event_ids": [event.id for event in events],
        "sessions": sorted({event.session_id for event in events}),
    }


@router.get("/events")
def list_events(
    session_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
):
    query = select(AuditEvent).order_by(AuditEvent.ts.desc()).limit(limit)
    if session_id:
        query = query.where(AuditEvent.session_id == session_id)
    events = list(db.scalars(query))
    return {"items": [audit_event_public(event) for event in events]}


@router.get("/sessions")
def list_sessions(db: Session = Depends(get_db)):
    sessions = list(db.scalars(select(AuditSession).order_by(AuditSession.last_event_at.desc())))
    return {"items": [audit_session_public(session) for session in sessions]}


@router.get("/sessions/{session_id}")
def get_session(session_id: str, db: Session = Depends(get_db)):
    session = db.get(AuditSession, session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Audit session not found")
    events = list(db.scalars(select(AuditEvent).where(AuditEvent.session_id == session_id).order_by(AuditEvent.ts)))
    findings = list(
        db.scalars(select(AuditFinding).where(AuditFinding.session_id == session_id).order_by(AuditFinding.created_at))
    )
    traces = list(
        db.scalars(select(Trace).where(Trace.session_id == session_id).order_by(Trace.created_at.desc()).limit(100))
    )
    sandboxes = list(
        db.scalars(
            select(SandboxSnapshot)
            .where(SandboxSnapshot.session_id == session_id)
            .order_by(SandboxSnapshot.captured_at.desc())
            .limit(20)
        )
    )
    intents = list(
        db.scalars(select(ToolIntent).where(ToolIntent.session_id == session_id).order_by(ToolIntent.created_at))
    )
    decisions = list(
        db.scalars(select(ToolDecision).where(ToolDecision.session_id == session_id).order_by(ToolDecision.created_at))
    )
    approval_ids = {decision.approval_id for decision in decisions if decision.approval_id}
    approval_map = (
        {row.id: row.status for row in db.scalars(select(ToolApproval).where(ToolApproval.id.in_(approval_ids)))}
        if approval_ids
        else {}
    )
    executions = list(
        db.scalars(
            select(ToolExecution).where(ToolExecution.session_id == session_id).order_by(ToolExecution.created_at)
        )
    )
    locks = list(
        db.scalars(
            select(SessionLock).where(SessionLock.session_id == session_id).order_by(SessionLock.created_at.desc())
        )
    )
    actions = list(
        db.scalars(
            select(KillSwitchAction)
            .where(KillSwitchAction.session_id == session_id)
            .order_by(KillSwitchAction.created_at.desc())
        )
    )
    risk = assess_session(db, session_id)
    timeline = session_timeline(db, session_id, risk=risk)["timeline"]
    total_tokens = sum(trace.total_tokens for trace in traces)
    governance = build_session_governance(db, session_id)
    return {
        "session": audit_session_public(session),
        "events": [audit_event_public(event) for event in events],
        "findings": [audit_finding_public(finding) for finding in findings],
        "traces": [trace_summary(trace) for trace in traces],
        "sandbox_snapshots": [sandbox_snapshot_public(snapshot) for snapshot in sandboxes],
        "governance": governance,
        "model_calls": len(traces),
        "total_tokens": total_tokens,
        "first_event_at": iso(events[0].ts) if events else None,
        "risk": risk,
        "consistency": risk["consistency"],
        "timeline": timeline,
        "tool_intents": [tool_intent_public(row) for row in intents],
        "tool_decisions": [
            tool_decision_public(row, approval_status=approval_map.get(row.approval_id)) for row in decisions
        ],
        "tool_executions": [tool_execution_public(row) for row in executions],
        "session_locks": [session_lock_public(row) for row in locks],
        "kill_switch_actions": [action_public(row) for row in actions],
    }


@router.get("/sessions/{session_id}/timeline")
def get_session_timeline(session_id: str, db: Session = Depends(get_db)):
    return session_timeline(db, session_id)


@router.get("/sessions/{session_id}/governance")
def get_session_governance(session_id: str, db: Session = Depends(get_db)):
    return build_session_governance(db, session_id)


@router.post("/sessions/{session_id}/quarantine")
def quarantine_audit_session(
    session_id: str,
    payload: SessionQuarantineIn,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    session, kill_actions = quarantine_session(
        db,
        session_id,
        reason=payload.reason,
        settings=settings,
        kill_containers=payload.kill_containers,
    )
    db.commit()
    return {
        "session": audit_session_public(session),
        "kill_actions": kill_actions,
    }


@router.post("/sessions/{session_id}/release")
def release_audit_session(session_id: str, db: Session = Depends(get_db)):
    session = release_session_quarantine(db, session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Audit session not found")
    release_session_locks(db, session_id)
    db.commit()
    return {"session": audit_session_public(session)}


@router.get("/findings")
def list_findings(
    limit: int = Query(default=200, ge=1, le=500),
    severity: str | None = None,
    db: Session = Depends(get_db),
):
    query = select(AuditFinding).order_by(AuditFinding.created_at.desc()).limit(limit)
    if severity:
        query = query.where(AuditFinding.severity == severity)
    findings = list(db.scalars(query))
    return {"items": [audit_finding_public(finding) for finding in findings]}


@router.get("/stats")
def audit_stats(db: Session = Depends(get_db)):
    sessions = db.scalar(select(func.count()).select_from(AuditSession)) or 0
    events = db.scalar(select(func.count()).select_from(AuditEvent)) or 0
    findings = db.scalar(select(func.count()).select_from(AuditFinding)) or 0
    by_severity = {
        severity: db.scalar(select(func.count()).select_from(AuditFinding).where(AuditFinding.severity == severity))
        or 0
        for severity in ("critical", "high", "medium", "low")
    }
    return {
        "sessions": sessions,
        "events": events,
        "findings": findings,
        "findings_by_severity": by_severity,
    }
