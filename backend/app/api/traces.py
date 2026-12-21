from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import AuditEvent, AuditFinding, EvalResult, EvalRun, ProbeResult, ProbeRun, Trace, iso, utcnow
from ..schemas import TraceQualityLabelIn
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


@router.get("/users")
def user_usage_summary(
    source: str | None = None,
    db: Session = Depends(get_db),
):
    """Per-user isolated gateway usage: models used, tokens, cost, errors and sessions under each user."""
    query = select(Trace).order_by(Trace.created_at.desc())
    if source:
        query = query.where(Trace.source == source)
    rows = list(db.scalars(query))

    users: dict[str, dict] = {}
    for tr in rows:
        uid = (tr.user_id or tr.api_key_name or (tr.metadata_json or {}).get("user_id") or "").strip()
        if not uid:
            uid = "system-eval" if tr.source in ("eval", "probe", "judge") else "anonymous"
        bucket = users.setdefault(
            uid,
            {
                "user_id": uid,
                "api_key_names": set(),
                "requests": 0,
                "error_count": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "latency_sum": 0,
                "latency_count": 0,
                "last_seen": None,
                "models": {},
                "sessions": {},
            },
        )
        bucket["requests"] += 1
        if tr.status == "error":
            bucket["error_count"] += 1
        bucket["prompt_tokens"] += int(tr.prompt_tokens or 0)
        bucket["completion_tokens"] += int(tr.completion_tokens or 0)
        bucket["total_tokens"] += int(tr.total_tokens or 0)
        bucket["cost_usd"] += float(tr.cost_usd or 0.0)
        if tr.latency_ms is not None:
            bucket["latency_sum"] += int(tr.latency_ms)
            bucket["latency_count"] += 1
        if tr.api_key_name:
            bucket["api_key_names"].add(tr.api_key_name)
        ts_str = iso(tr.created_at)
        if bucket["last_seen"] is None or (ts_str and ts_str > bucket["last_seen"]):
            bucket["last_seen"] = ts_str

        m_key = tr.model or tr.requested_model or "unknown"
        m_item = bucket["models"].setdefault(
            m_key,
            {
                "model": m_key,
                "provider_name": tr.provider_name,
                "requests": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        m_item["requests"] += 1
        m_item["total_tokens"] += int(tr.total_tokens or 0)
        m_item["cost_usd"] += float(tr.cost_usd or 0.0)

        if tr.session_id:
            s_item = bucket["sessions"].setdefault(
                tr.session_id,
                {
                    "session_id": tr.session_id,
                    "requests": 0,
                    "total_tokens": 0,
                    "cost_usd": 0.0,
                    "error_count": 0,
                    "models": set(),
                    "last_seen": None,
                },
            )
            s_item["requests"] += 1
            s_item["total_tokens"] += int(tr.total_tokens or 0)
            s_item["cost_usd"] += float(tr.cost_usd or 0.0)
            if tr.status == "error":
                s_item["error_count"] += 1
            s_item["models"].add(m_key)
            if s_item["last_seen"] is None or (ts_str and ts_str > s_item["last_seen"]):
                s_item["last_seen"] = ts_str

    items = []
    for bucket in users.values():
        models_list = sorted(
            [{**m, "cost_usd": round(m["cost_usd"], 6)} for m in bucket["models"].values()],
            key=lambda item: (-item["total_tokens"], -item["requests"]),
        )
        sessions_list = sorted(
            [
                {
                    "session_id": s["session_id"],
                    "requests": s["requests"],
                    "total_tokens": s["total_tokens"],
                    "cost_usd": round(s["cost_usd"], 6),
                    "error_count": s["error_count"],
                    "models": sorted(s["models"]),
                    "last_seen": s["last_seen"],
                }
                for s in bucket["sessions"].values()
            ],
            key=lambda item: item["last_seen"] or "",
            reverse=True,
        )
        req_count = bucket["requests"]
        items.append(
            {
                "user_id": bucket["user_id"],
                "api_key_names": sorted(bucket["api_key_names"]),
                "requests": req_count,
                "error_count": bucket["error_count"],
                "error_rate": round(bucket["error_count"] / max(1, req_count), 4),
                "prompt_tokens": bucket["prompt_tokens"],
                "completion_tokens": bucket["completion_tokens"],
                "total_tokens": bucket["total_tokens"],
                "cost_usd": round(bucket["cost_usd"], 6),
                "avg_latency_ms": round(bucket["latency_sum"] / bucket["latency_count"], 1)
                if bucket["latency_count"]
                else None,
                "last_seen": bucket["last_seen"],
                "models": models_list,
                "sessions": sessions_list,
            }
        )
    items.sort(key=lambda item: (-item["total_tokens"], -item["requests"]))
    return {"items": items, "total_users": len(items)}


@router.get("/provider-usage")
def provider_usage_summary(db: Session = Depends(get_db)):
    """Per-provider gateway usage: requests, tokens, cost, unique users and model breakdown."""
    rows = list(db.scalars(select(Trace).order_by(Trace.created_at.desc())))
    providers: dict[str, dict] = {}
    for tr in rows:
        key = tr.provider_name or tr.provider_id or "unknown"
        bucket = providers.setdefault(
            key,
            {
                "provider_id": tr.provider_id,
                "provider_name": key,
                "requests": 0,
                "error_count": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "users": set(),
                "models": {},
                "last_seen": None,
            },
        )
        bucket["requests"] += 1
        if tr.status == "error":
            bucket["error_count"] += 1
        bucket["prompt_tokens"] += int(tr.prompt_tokens or 0)
        bucket["completion_tokens"] += int(tr.completion_tokens or 0)
        bucket["total_tokens"] += int(tr.total_tokens or 0)
        bucket["cost_usd"] += float(tr.cost_usd or 0.0)
        uid = (tr.user_id or tr.api_key_name or "").strip()
        if uid:
            bucket["users"].add(uid)
        m_key = tr.model or tr.requested_model or "unknown"
        m_item = bucket["models"].setdefault(m_key, {"model": m_key, "requests": 0, "total_tokens": 0, "cost_usd": 0.0})
        m_item["requests"] += 1
        m_item["total_tokens"] += int(tr.total_tokens or 0)
        m_item["cost_usd"] += float(tr.cost_usd or 0.0)
        ts_str = iso(tr.created_at)
        if bucket["last_seen"] is None or (ts_str and ts_str > bucket["last_seen"]):
            bucket["last_seen"] = ts_str

    items = []
    for bucket in providers.values():
        items.append(
            {
                "provider_id": bucket["provider_id"],
                "provider_name": bucket["provider_name"],
                "requests": bucket["requests"],
                "error_count": bucket["error_count"],
                "error_rate": round(bucket["error_count"] / max(1, bucket["requests"]), 4),
                "prompt_tokens": bucket["prompt_tokens"],
                "completion_tokens": bucket["completion_tokens"],
                "total_tokens": bucket["total_tokens"],
                "cost_usd": round(bucket["cost_usd"], 6),
                "unique_users": len(bucket["users"]),
                "users": sorted(bucket["users"]),
                "models": sorted(
                    [{**m, "cost_usd": round(m["cost_usd"], 6)} for m in bucket["models"].values()],
                    key=lambda item: (-item["total_tokens"], -item["requests"]),
                ),
                "last_seen": bucket["last_seen"],
            }
        )
    items.sort(key=lambda item: (-item["total_tokens"], -item["requests"]))
    return {"items": items}


@router.get("")
def list_traces(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    model: str | None = None,
    provider: str | None = None,
    status: str | None = None,
    source: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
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
    if user_id:
        filters.append(or_(Trace.user_id == user_id, Trace.api_key_name == user_id))
    if q:
        pattern = f"%{q}%"
        filters.append(
            or_(
                Trace.response_text.ilike(pattern),
                Trace.requested_model.ilike(pattern),
                Trace.session_id.ilike(pattern),
                Trace.user_id.ilike(pattern),
                Trace.id.ilike(pattern),
            )
        )

    base = select(Trace)
    count_query = select(Trace.id)
    for clause in filters:
        base = base.where(clause)
        count_query = count_query.where(clause)

    total = len(db.execute(count_query).scalars().all())
    traces = list(db.scalars(base.order_by(Trace.created_at.desc()).offset(offset).limit(limit)))
    return {
        "items": [trace_summary(trace) for trace in traces],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/{trace_id}/quality-label")
def label_trace_quality(trace_id: str, payload: TraceQualityLabelIn, db: Session = Depends(get_db)):
    """Attach an explicit verified task-quality label used by online A/B task metrics and promotion gates."""
    trace = db.get(Trace, trace_id)
    if not trace:
        raise HTTPException(status_code=404, detail="Trace not found")
    label = {
        "passed": bool(payload.passed),
        "labeler": payload.labeler.strip() or "operator",
        "source": payload.source.strip() or "manual",
        "note": payload.note.strip(),
        "labeled_at": iso(utcnow()),
    }
    metadata = dict(trace.metadata_json or {})
    metadata["quality"] = label
    metadata["task_passed"] = bool(payload.passed)
    trace.metadata_json = metadata
    db.commit()
    return {"trace_id": trace.id, "task_passed": label["passed"], "quality": label}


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
                select(AuditEvent).where(AuditEvent.session_id == trace.session_id).order_by(AuditEvent.ts).limit(100)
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
