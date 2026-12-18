from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..models import TraceExport
from ..services.litellm_ingest import ingest_litellm_batch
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
    return integration_status(db, settings)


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
