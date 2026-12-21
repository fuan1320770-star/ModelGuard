from __future__ import annotations

import json

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..ids import new_id
from ..models import Job, ProbeResult, ProbeRun, Provider, utcnow
from ..schemas import ProbeRunCreate
from ..serializers import probe_result_public, probe_run_public
from ..services.jobs import cancel_job, enqueue_job, run_job_inline
from ..services.probe_service import build_report
from ..services.probe_suites import get_suite, list_suites
from ..services.report_pdf import build_pdf_report
from .deps import get_db, get_runtime_settings

router = APIRouter(tags=["security"])


@router.get("/api/probe-suites")
def suites():
    return {"items": list_suites()}


@router.get("/api/probe-runs")
def list_runs(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    runs = list(db.scalars(select(ProbeRun).order_by(ProbeRun.created_at.desc()).limit(limit)))
    return {"items": [probe_run_public(run) for run in runs]}


@router.post("/api/probe-runs", status_code=202)
def create_run(
    payload: ProbeRunCreate,
    background: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    suite = get_suite(payload.suite)
    if not suite:
        raise HTTPException(status_code=404, detail=f"Probe suite '{payload.suite}' not found")
    provider = db.get(Provider, payload.provider_id)
    if not provider or not provider.enabled:
        raise HTTPException(status_code=404, detail="Provider not found or disabled")
    if not payload.model.strip():
        raise HTTPException(status_code=422, detail="model is required")

    meta: dict[str, str] = {}
    if payload.session_id and payload.session_id.strip():
        meta["session_id"] = payload.session_id.strip()
    if payload.agent and payload.agent.strip():
        meta["agent"] = payload.agent.strip()
    run = ProbeRun(
        id=new_id("prb"),
        suite=payload.suite,
        provider_id=provider.id,
        provider_name=provider.name,
        model=payload.model.strip(),
        status="pending",
        total_cases=len(suite["cases"]),
        summary=meta,
    )
    db.add(run)
    job = enqueue_job(db, "probe_run", {"run_id": run.id}, max_attempts=settings.worker_job_max_attempts)
    run.job_id = job.id
    db.commit()
    if settings.embedded_worker_enabled:
        background.add_task(run_job_inline, job.id, request.app.state.session_factory, settings)
    return probe_run_public(run)


@router.get("/api/probe-runs/{run_id}")
def get_run(run_id: str, db: Session = Depends(get_db)):
    run = db.get(ProbeRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Probe run not found")
    results = list(db.scalars(select(ProbeResult).where(ProbeResult.run_id == run_id).order_by(ProbeResult.case_id)))
    data = probe_run_public(run)
    data["suite_detail"] = get_suite(run.suite)
    data["results"] = [probe_result_public(result) for result in results]
    return data


@router.get("/api/probe-runs/{run_id}/report")
def get_report(
    run_id: str,
    format: str = Query(default="md", pattern="^(md|json|pdf)$"),
    db: Session = Depends(get_db),
):
    run = db.get(ProbeRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Probe run not found")
    results = list(db.scalars(select(ProbeResult).where(ProbeResult.run_id == run_id).order_by(ProbeResult.case_id)))
    if format == "json":
        return JSONResponse(
            content={
                "run": probe_run_public(run),
                "results": [probe_result_public(result) for result in results],
                "suite": get_suite(run.suite),
            },
            headers={"Content-Disposition": f'attachment; filename="{run.id}-report.json"'},
        )
    report = build_report(run, results, get_suite(run.suite))
    if format == "pdf":
        pdf = build_pdf_report(run, results, get_suite(run.suite))
        return Response(
            pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{run.id}-report.pdf"'},
        )
    return PlainTextResponse(
        report,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{run.id}-report.md"'},
    )


@router.post("/api/probe-runs/{run_id}/cancel")
def cancel_run(run_id: str, db: Session = Depends(get_db)):
    run = db.get(ProbeRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Probe run not found")
    if not run.job_id:
        raise HTTPException(status_code=400, detail="Probe run is not backed by a job")
    job = db.get(Job, run.job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in ("succeeded", "failed"):
        raise HTTPException(status_code=409, detail=f"Probe run already finished ({run.status})")
    cancel_job(db, job.id)
    db.refresh(run)
    return probe_run_public(run)


@router.delete("/api/probe-runs/{run_id}")
def delete_run(run_id: str, db: Session = Depends(get_db)):
    run = db.get(ProbeRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Probe run not found")
    if run.job_id:
        job = db.get(Job, run.job_id)
        if job is not None and job.status == "running":
            raise HTTPException(status_code=409, detail="Probe run is executing; cancel it first")
        if job is not None and job.status == "pending":
            job.status = "cancelled"
            job.finished_at = utcnow()
    for result in db.scalars(select(ProbeResult).where(ProbeResult.run_id == run_id)):
        db.delete(result)
    db.delete(run)
    db.commit()
    return {"deleted": run_id}


@router.get("/api/probe-runs/{run_id}/export")
def export_run(run_id: str, db: Session = Depends(get_db)):
    """Alias used by the console; same payload as the JSON report."""
    run = db.get(ProbeRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Probe run not found")
    results = list(db.scalars(select(ProbeResult).where(ProbeResult.run_id == run_id)))
    body = json.dumps(
        {"run": probe_run_public(run), "results": [probe_result_public(r) for r in results]},
        ensure_ascii=False,
        indent=2,
    )
    return PlainTextResponse(
        body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{run.id}.json"'},
    )
