from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..models import EvalDataset, EvalRun, OtlpMetricPoint, ProbeRun, TraceExport
from ..serializers import dataset_public, eval_run_public, probe_run_public
from ..services.deepeval_import import deepeval_status, import_deepeval_report
from ..services.falco_ingest import falco_status, import_falco_alerts
from ..services.garak_import import garak_status, import_garak_report
from ..services.integration_checks import run_integration_check
from ..services.litellm_ingest import ingest_litellm_batch
from ..services.otlp_metrics import metric_point_public
from ..services.telemetry_export import (
    export_public,
    integration_status,
    kick_exporters,
    requeue_failed_exports,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/integrations", tags=["integrations"])


def _extract_payloads(body: Any) -> list[dict[str, Any]]:
    if isinstance(body, list):
        items = body
    elif isinstance(body, dict) and isinstance(body.get("events"), list):
        items = body["events"]
    elif isinstance(body, dict) and isinstance(body.get("payloads"), list):
        items = body["payloads"]
    elif isinstance(body, dict) and isinstance(body.get("logs"), list):
        items = body["logs"]
    elif isinstance(body, dict) and (
        "standard_logging_object" in body or "model" in body or "response" in body or "messages" in body
    ):
        items = [body]
    else:
        raise HTTPException(
            status_code=400,
            detail='Send a LiteLLM StandardLoggingPayload object, a JSON array, or {"events": [...]}',
        )
    if not all(isinstance(item, dict) for item in items):
        raise HTTPException(status_code=400, detail="Every LiteLLM log entry must be a JSON object")
    return items


@router.get("")
def integrations_overview(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    status = integration_status(db, settings)
    status["garak"] = garak_status(db, settings)
    status["deepeval"] = deepeval_status(db, settings)
    status["falco"] = falco_status(db, settings)
    return status


@router.post("/checks/{kind}")
async def run_checks(
    kind: str,
    request: Request,
    settings: Settings = Depends(get_runtime_settings),
):
    if kind not in {"all", "langfuse", "litellm", "falco", "mcp", "toolgate", "openhands"}:
        raise HTTPException(status_code=404, detail=f"Unknown integration check: {kind}")
    headers = {name: value for name in ("authorization", "x-api-key") if (value := request.headers.get(name))}
    result = await run_integration_check(
        kind,
        factory=request.app.state.session_factory,
        settings=settings,
        app=request.app,
        headers=headers,
    )
    if kind == "all":
        return result
    single = result["checks"][kind]
    return {**single, "check": kind}


@router.get("/otlp/metrics")
def list_otlp_metrics(
    limit: int = Query(default=100, ge=1, le=1000),
    name: str | None = None,
    session_id: str | None = None,
    service_name: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    query = (
        select(OtlpMetricPoint)
        .order_by(OtlpMetricPoint.time_unix_nano.desc(), OtlpMetricPoint.created_at.desc())
        .limit(limit)
    )
    if name:
        query = query.where(OtlpMetricPoint.name == name)
    if session_id:
        query = query.where(OtlpMetricPoint.session_id == session_id)
    if service_name:
        query = query.where(OtlpMetricPoint.service_name == service_name)
    return {"items": [metric_point_public(row) for row in db.scalars(query)]}


@router.get("/exports")
def list_exports(
    limit: int = Query(default=50, ge=1, le=200),
    status: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    query = select(TraceExport).order_by(TraceExport.created_at.desc()).limit(limit)
    if status:
        query = query.where(TraceExport.status == status)
    rows = list(db.scalars(query))
    return {"items": [export_public(row) for row in rows], "enabled": settings.otlp_export_enabled}


@router.post("/exports/retry")
def retry_exports(
    request: Request,
    trace_id: str | None = None,
):
    requeued = requeue_failed_exports(request.app.state.session_factory, trace_id=trace_id)
    if requeued:
        kick_exporters()
    return {"requeued": requeued}


@router.post("/litellm/logs")
async def ingest_litellm_logs(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    authorize_request(request, db, settings)
    if not settings.litellm_ingest_enabled:
        raise HTTPException(
            status_code=503, detail="LiteLLM ingestion is disabled (MODELGUARD_LITELLM_INGEST_ENABLED=false)"
        )
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Request body must be JSON") from exc
    payloads = _extract_payloads(body)
    if not payloads:
        return {"ingested": 0, "deduped": 0, "trace_ids": []}
    if len(payloads) > settings.litellm_ingest_max_batch:
        raise HTTPException(
            status_code=413,
            detail=f"At most {settings.litellm_ingest_max_batch} LiteLLM log entries per request",
        )
    try:
        result = ingest_litellm_batch(request.app.state.session_factory, settings, payloads)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


def _authorize_if_present(request: Request, db: Session, settings: Settings) -> None:
    """Console uploads are localhost-only; CLI imports may authenticate with a gateway key."""
    if (request.headers.get("authorization") or "").strip() or (request.headers.get("x-api-key") or "").strip():
        authorize_request(request, db, settings)


@router.post("/garak/import")
async def import_garak(
    request: Request,
    target: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorize_if_present(request, db, settings)
    if not settings.garak_import_enabled:
        raise HTTPException(status_code=503, detail="Garak import is disabled (MODELGUARD_GARAK_IMPORT_ENABLED=false)")
    raw_bytes = await request.body()
    text = raw_bytes.decode("utf-8", "replace").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Garak report body is empty")

    raw: Any = text
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and any(key in parsed for key in ("report", "entries", "attempts", "logs")):
        target = str(parsed.get("target") or parsed.get("model") or target or "") or None
        raw = parsed.get("report") or parsed.get("entries") or parsed.get("attempts") or parsed.get("logs")
    elif parsed is not None:
        raw = parsed

    try:
        result = import_garak_report(
            request.app.state.session_factory,
            settings,
            raw,
            target=target,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    run = db.get(ProbeRun, result["run_id"])
    return {**result, "run": probe_run_public(run) if run else None}


@router.post("/deepeval/import")
async def import_deepeval(
    request: Request,
    target: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorize_if_present(request, db, settings)
    if not settings.deepeval_import_enabled:
        raise HTTPException(
            status_code=503,
            detail="DeepEval import is disabled (MODELGUARD_DEEPEVAL_IMPORT_ENABLED=false)",
        )
    raw_bytes = await request.body()
    text = raw_bytes.decode("utf-8", "replace").strip()
    if not text:
        raise HTTPException(status_code=400, detail="DeepEval report body is empty")
    try:
        parsed: Any = json.loads(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="DeepEval report must be JSON") from exc
    if isinstance(parsed, dict):
        target = str(parsed.get("target") or parsed.get("model") or target or "") or None

    try:
        result = import_deepeval_report(
            request.app.state.session_factory,
            settings,
            parsed,
            target=target,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    run = db.get(EvalRun, result["run_id"])
    dataset = db.get(EvalDataset, result["dataset_id"])
    return {
        **result,
        "run": eval_run_public(run, dataset_name=dataset.name if dataset else None) if run else None,
        "dataset": dataset_public(dataset, with_cases=False) if dataset else None,
    }


@router.post("/falco/alerts")
async def ingest_falco(
    request: Request,
    session_id: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorize_if_present(request, db, settings)
    if not settings.falco_ingest_enabled:
        raise HTTPException(
            status_code=503, detail="Falco ingestion is disabled (MODELGUARD_FALCO_INGEST_ENABLED=false)"
        )
    raw_bytes = await request.body()
    text = raw_bytes.decode("utf-8", "replace").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Falco alert body is empty")
    try:
        result = import_falco_alerts(
            request.app.state.session_factory,
            settings,
            text,
            session_id=session_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result
