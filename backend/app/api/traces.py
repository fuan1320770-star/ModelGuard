from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import AuditEvent, AuditFinding, EvalResult, EvalRun, ProbeResult, ProbeRun, Trace
from ..serializers import (
    audit_event_public,
    audit_finding_public,
    probe_result_public,
    trace_detail,
    trace_summary,
)
from .deps import get_db

router = APIRouter(prefix="/api/traces", tags=["traces"])


@router.get("/models")
def distinct_models(db: Session = Depends(get_db)):
    rows = db.execute(select(Trace.model).distinct().order_by(Trace.model)).scalars().all()
    return {"items": list(rows)}


@router.get("")
def list_traces(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    model: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    source: str | None = None,
    session_id: str | None = None,
    q: str | None = None,
    db: Session = Depends(get_db),
):
    filters = []
    if model:
        filters.append(Trace.model == model)
    if provider:
        filters.append(Trace.provider_name == provider)
    if status:
        filters.append(Trace.status == status)
    if source:
        filters.append(Trace.source == source)
    if session_id:
        filters.append(Trace.session_id == session_id)
    if q:
        pattern = f"%{q}%"
        filters.append(
            or_(
                Trace.response_text.ilike(pattern),
                Trace.requested_model.ilike(pattern),
                Trace.session_id.ilike(pattern),
                Trace.id.ilike(pattern),
            )
        )

    base = select(Trace)
    count_query = select(Trace.id)
    for clause in filters:
        base = base.where(clause)
        count_query = count_query.where(clause)

    total = len(db.execute(count_query).scalars().all())
    traces = list(
        db.scalars(base.order_by(Trace.created_at.desc()).offset(offset).limit(limit))
    )
    return {
        "items": [trace_summary(trace) for trace in traces],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/{trace_id}")
def get_trace(trace_id: str, db: Session = Depends(get_db)):
    trace = db.get(Trace, trace_id)
    if not trace:
        raise HTTPException(status_code=404, detail="Trace not found")
    data = trace_detail(trace)
    audit_events = []
    audit_findings = []
    if trace.session_id:
        audit_events = list(
            db.scalars(
                select(AuditEvent)
                .where(AuditEvent.session_id == trace.session_id)
                .order_by(AuditEvent.ts)
                .limit(100)
            )
        )
        audit_findings = list(
            db.scalars(
                select(AuditFinding)
                .where(AuditFinding.session_id == trace.session_id)
                .order_by(AuditFinding.created_at)
                .limit(100)
            )
        )

    probe_rows = list(db.scalars(select(ProbeResult).where(ProbeResult.trace_id == trace_id)))
    probes = []
    for result in probe_rows:
        run = db.get(ProbeRun, result.run_id)
        item = probe_result_public(result)
        item["run_id"] = result.run_id
        item["suite"] = run.suite if run else None
        item["target_model"] = run.model if run else None
        probes.append(item)

    eval_rows = list(db.scalars(select(EvalResult).where(EvalResult.trace_id == trace_id)))
    evals = []
    for result in eval_rows:
        run = db.get(EvalRun, result.run_id)
        evals.append(
            {
                "run_id": result.run_id,
                "case_id": result.case_id,
                "case_name": result.case_name,
                "score": result.score,
                "passed": result.passed,
                "scores": result.scores or {},
                "expected": result.expected,
                "model": run.model if run else None,
            }
        )

    return {
        "trace": data,
        "audit_events": [audit_event_public(event) for event in audit_events],
        "audit_findings": [audit_finding_public(finding) for finding in audit_findings],
        "probe_results": probes,
        "eval_results": evals,
    }