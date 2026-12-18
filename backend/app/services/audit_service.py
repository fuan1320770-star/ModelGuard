from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import AuditEvent, AuditFinding, AuditSession
from .audit_rules import classify_event, max_severity


def ingest_event(
    db: Session,
    *,
    session_id: str,
    event_type: str,
    ts: datetime,
    source: str = "agent",
    actor: str | None = None,
    target: str | None = None,
    detail: dict | None = None,
    severity: str = "info",
    agent: str | None = None,
    status: str | None = None,
) -> tuple[AuditEvent, list[AuditFinding]]:
    detail = detail or {}
    session = db.get(AuditSession, session_id)
    if not session:
        session = AuditSession(
            id=session_id,
            agent=agent or "unknown-agent",
            status="active",
            started_at=ts,
            last_event_at=ts,
        )
        db.add(session)
    else:
        if agent:
            session.agent = agent
        if status:
            session.status = status
        session.last_event_at = max(session.last_event_at, ts)

    findings_spec = classify_event(event_type, target, detail)
    final_severity = severity
    for finding in findings_spec:
        final_severity = max_severity(final_severity, finding["severity"])

    event = AuditEvent(
        id=new_id("evt"),
        session_id=session_id,
        ts=ts,
        source=source,
        type=event_type,
        actor=actor,
        target=target,
        detail=detail,
        severity=final_severity,
    )
    db.add(event)
    db.flush()

    findings: list[AuditFinding] = []
    for finding in findings_spec:
        record = AuditFinding(
            id=new_id("fnd"),
            session_id=session_id,
            event_id=event.id,
            rule_id=finding["rule_id"],
            title=finding["title"],
            severity=finding["severity"],
            description=finding["description"],
            created_at=ts,
        )
        db.add(record)
        findings.append(record)

    session.event_count += 1
    session.finding_count += len(findings)
    return event, findings
