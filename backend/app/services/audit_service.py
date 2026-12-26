from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import AuditEvent, AuditFinding, AuditSession
from .audit_rules import classify_event, max_severity
from .notifications import AUDIT_RECOMMENDATIONS, DEFAULT_RECOMMENDATION, publish_event
from .session_control import maybe_trigger_kill_switch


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
    idempotency_key: str | None = None,
    settings: Settings | None = None,
    factory: sessionmaker[Session] | None = None,
    notify: bool = True,
    execution_id: str | None = None,
    tool_call_id: str | None = None,
    apply_kill_switch: bool = True,
) -> tuple[AuditEvent, list[AuditFinding]]:
    detail = detail or {}
    resolved_execution_id = execution_id or _detail_ref(detail, "execution_id")
    resolved_call_id = tool_call_id or _detail_ref(detail, "tool_call_id") or _detail_ref(detail, "call_id")
    clean_idem = (idempotency_key or "").strip()[:160] or None
    if clean_idem:
        existing_event = db.scalar(
            select(AuditEvent)
            .where(AuditEvent.session_id == session_id, AuditEvent.idempotency_key == clean_idem)
            .limit(1)
        )
        if existing_event:
            return existing_event, []
    session = db.get(AuditSession, session_id)
    if not session:
        try:
            with db.begin_nested():
                session = AuditSession(
                    id=session_id,
                    agent=agent or "unknown-agent",
                    status="active",
                    started_at=ts,
                    last_event_at=ts,
                )
                db.add(session)
                db.flush()
        except IntegrityError:
            session = db.get(AuditSession, session_id)
            if session is None:
                raise
            if agent:
                session.agent = agent
            if status:
                session.status = status
            session.last_event_at = max(session.last_event_at, ts)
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
        execution_id=resolved_execution_id,
        tool_call_id=resolved_call_id,
        idempotency_key=clean_idem,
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

    if (
        settings is not None
        and factory is not None
        and apply_kill_switch
        and final_severity == "critical"
        and source not in {"sandbox", "tool_gate"}
        and event_type not in {"sandbox.inventory", "tool.governance_anomaly"}
    ):
        db.flush()
        maybe_trigger_kill_switch(
            db,
            factory,
            settings,
            session_id=session_id,
            event=event,
            findings=findings,
            detail=detail,
            source=source,
            notify=notify,
        )

    if settings is not None and factory is not None and findings:
        agent_name = agent or session.agent
        for record in findings:
            recommendation = AUDIT_RECOMMENDATIONS.get(record.rule_id, DEFAULT_RECOMMENDATION)
            publish_event(
                factory,
                settings,
                event_type="security.audit.finding",
                severity=record.severity,
                title=f"运行时安全发现：{record.title}（{agent_name}）",
                summary=f"{record.description}（会话 {session_id}，规则 {record.rule_id}）",
                source="audit",
                session_id=session_id,
                dedupe_key=f"audit:{record.id}",
                notify=notify,
                payload={
                    "finding_id": record.id,
                    "session_id": session_id,
                    "agent": agent_name,
                    "rule_id": record.rule_id,
                    "severity": record.severity,
                    "description": record.description,
                    "event_type": event_type,
                    "actor": actor,
                    "target": target,
                    "detail": detail,
                    "recommendation": recommendation,
                },
                db=db,
            )

    session.event_count += 1
    session.finding_count += len(findings)

    if (
        settings is not None
        and settings.session_auto_quarantine_on_critical
        and not session.quarantined
        and any(record.severity == "critical" for record in findings)
    ):
        from .governance_service import quarantine_session

        crit = next(record for record in findings if record.severity == "critical")
        quarantine_session(
            db,
            session_id,
            reason=f"Auto-quarantined on critical finding '{crit.rule_id}': {crit.title}",
            settings=settings,
            agent=agent or session.agent,
        )

    return event, findings


def _detail_ref(detail: dict, key: str) -> str | None:
    value = detail.get(key)
    if value is None and isinstance(detail.get("falco"), dict):
        fields = detail["falco"].get("output_fields")
        if isinstance(fields, dict):
            value = fields.get(key) or fields.get(f"mg.{key}")
    if value is None:
        return None
    text = str(value).strip()
    return text[:120] if text else None
