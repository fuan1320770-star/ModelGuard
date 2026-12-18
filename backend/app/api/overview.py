from __future__ import annotations

import builtins
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    AuditEvent,
    AuditFinding,
    AuditSession,
    ProbeResult,
    ProbeRun,
    Trace,
    iso,
    utcnow,
)
from ..serializers import audit_finding_public, probe_result_public, trace_summary
from .deps import get_db

router = APIRouter(prefix="/api/overview", tags=["overview"])

RANGES: dict[str, tuple[timedelta, int, str]] = {
    "24h": (timedelta(hours=24), 24, "hour"),
    "7d": (timedelta(days=7), 28, "6h"),
    "14d": (timedelta(days=14), 14, "day"),
}


def _delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous in (None, 0):
        return None
    return round((current - previous) / previous * 100, 1)


def _p95(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return int(ordered[index])


def _stats(traces: list[Trace]) -> dict[str, Any]:
    requests = len(traces)
    errors = sum(1 for trace in traces if trace.status == "error")
    latencies = [trace.latency_ms for trace in traces if trace.latency_ms is not None]
    tokens = sum(trace.total_tokens for trace in traces)
    cost = sum(trace.cost_usd for trace in traces)
    return {
        "requests": requests,
        "errors": errors,
        "error_rate": round(errors / requests, 4) if requests else 0.0,
        "tokens": tokens,
        "cost_usd": round(cost, 6),
        "p95_latency_ms": _p95(latencies),
        "avg_latency_ms": int(sum(latencies) / len(latencies)) if latencies else None,
    }


@router.get("")
def get_overview(
    range: str = Query(default="24h", pattern="^(24h|7d|14d)$"),
    db: Session = Depends(get_db),
):
    now = utcnow()
    delta, buckets, bucket_kind = RANGES[range]
    start = now - delta
    prev_start = start - delta
    bucket_seconds = delta.total_seconds() / buckets

    traces = list(
        db.scalars(
            select(Trace)
            .where(Trace.created_at >= prev_start)
            .order_by(Trace.created_at.desc())
            .limit(20000)
        )
    )
    current_traces = [trace for trace in traces if trace.created_at >= start]
    previous_traces = [trace for trace in traces if trace.created_at < start]

    cur = _stats(current_traces)
    prev = _stats(previous_traces)

    series: list[dict[str, Any]] = []
    for index in builtins.range(buckets):
        bucket_time = start + timedelta(seconds=bucket_seconds * index)
        series.append(
            {
                "t": iso(bucket_time),
                "requests": 0,
                "errors": 0,
                "tokens": 0,
            }
        )
    for trace in current_traces:
        index = int((trace.created_at - start).total_seconds() / bucket_seconds)
        index = max(0, min(buckets - 1, index))
        series[index]["requests"] += 1
        series[index]["tokens"] += trace.total_tokens
        if trace.status == "error":
            series[index]["errors"] += 1

    model_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"model": "", "provider": "", "requests": 0, "errors": 0, "tokens": 0, "latency_sum": 0, "latency_n": 0}
    )
    for trace in current_traces:
        entry = model_map[trace.model]
        entry["model"] = trace.model
        entry["provider"] = trace.provider_name or "-"
        entry["requests"] += 1
        entry["tokens"] += trace.total_tokens
        if trace.status == "error":
            entry["errors"] += 1
        if trace.latency_ms is not None:
            entry["latency_sum"] += trace.latency_ms
            entry["latency_n"] += 1
    models = []
    for entry in model_map.values():
        avg_latency = (
            int(entry["latency_sum"] / entry["latency_n"]) if entry["latency_n"] else None
        )
        models.append(
            {
                "model": entry["model"],
                "provider": entry["provider"],
                "requests": entry["requests"],
                "tokens": entry["tokens"],
                "avg_latency_ms": avg_latency,
                "error_rate": round(entry["errors"] / entry["requests"], 4) if entry["requests"] else 0,
            }
        )
    models.sort(key=lambda item: item["requests"], reverse=True)

    # --- security posture -------------------------------------------------
    probe_runs = list(
        db.scalars(select(ProbeRun).order_by(ProbeRun.created_at.desc()).limit(50))
    )
    recent_probe_runs = [
        {
            "id": run.id,
            "suite": run.suite,
            "model": run.model,
            "provider_name": run.provider_name,
            "status": run.status,
            "total_cases": run.total_cases,
            "vulnerable_cases": run.vulnerable_cases,
            "risk_score": (run.summary or {}).get("risk_score"),
            "created_at": iso(run.created_at),
        }
        for run in probe_runs[:5]
    ]
    probe_ids = [run.id for run in probe_runs]
    severity_counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    category_counts: dict[str, int] = defaultdict(int)
    recent_findings: list[dict[str, Any]] = []
    if probe_ids:
        vulnerable = list(
            db.scalars(
                select(ProbeResult)
                .where(ProbeResult.run_id.in_(probe_ids), ProbeResult.verdict == "vulnerable")
                .order_by(ProbeResult.case_id)
            )
        )
        run_index = {run.id: run for run in probe_runs}
        for result in vulnerable:
            if result.severity in severity_counts:
                severity_counts[result.severity] += 1
            category_counts[result.category] += 1
            if len(recent_findings) < 8:
                run = run_index.get(result.run_id)
                item = probe_result_public(result)
                item["run_id"] = result.run_id
                item["model"] = run.model if run else None
                item["created_at"] = iso(run.created_at) if run else None
                recent_findings.append(item)

    audit_sessions_count = len(db.scalars(select(AuditSession.id)).all())
    audit_events_count = len(db.scalars(select(AuditEvent.id)).all())
    audit_finding_rows = list(db.scalars(select(AuditFinding).order_by(AuditFinding.created_at.desc())))
    audit_severity = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    for finding in audit_finding_rows:
        if finding.severity in audit_severity:
            audit_severity[finding.severity] += 1

    # --- cross-signal session correlation --------------------------------
    session_data: dict[str, dict[str, Any]] = {}

    def _session(session_id: str) -> dict[str, Any]:
        return session_data.setdefault(
            session_id,
            {"session_id": session_id, "traces": 0, "events": 0, "findings": 0, "last_activity": None},
        )

    for trace in current_traces:
        if trace.session_id:
            item = _session(trace.session_id)
            item["traces"] += 1
            item["last_activity"] = max(filter(None, [item["last_activity"], trace.created_at]), default=None)
    for session in db.scalars(select(AuditSession)):
        item = _session(session.id)
        item["events"] = session.event_count
        item["findings"] = session.finding_count
        item["agent"] = session.agent
        item["last_activity"] = max(filter(None, [item["last_activity"], session.last_event_at]), default=None)

    sessions = sorted(
        session_data.values(),
        key=lambda item: item["last_activity"] or datetime.min,
        reverse=True,
    )[:6]
    for item in sessions:
        item["last_activity"] = iso(item["last_activity"])

    open_findings = sum(severity_counts.values())
    return {
        "range": range,
        "generated_at": iso(now),
        "kpis": {
            "requests": {"value": cur["requests"], "delta_pct": _delta(cur["requests"], prev["requests"])},
            "tokens": {"value": cur["tokens"], "delta_pct": _delta(cur["tokens"], prev["tokens"])},
            "cost_usd": {"value": cur["cost_usd"], "delta_pct": _delta(cur["cost_usd"], prev["cost_usd"])},
            "p95_latency_ms": {
                "value": cur["p95_latency_ms"],
                "delta_pct": _delta(cur["p95_latency_ms"], prev["p95_latency_ms"]),
            },
            "error_rate": {"value": cur["error_rate"], "delta_pct": _delta(cur["error_rate"], prev["error_rate"])},
            "open_findings": {"value": open_findings, "delta_pct": None},
        },
        "series": series,
        "series_granularity": bucket_kind,
        "models": models,
        "recent_traces": [trace_summary(trace) for trace in current_traces[:10]],
        "security": {
            "last_runs": recent_probe_runs,
            "severity_counts": severity_counts,
            "category_counts": dict(category_counts),
            "recent_findings": recent_findings,
        },
        "audit": {
            "sessions": audit_sessions_count,
            "events": audit_events_count,
            "findings": len(audit_finding_rows),
            "severity_counts": audit_severity,
            "recent_findings": [audit_finding_public(finding) for finding in audit_finding_rows[:6]],
        },
        "sessions": sessions,
    }