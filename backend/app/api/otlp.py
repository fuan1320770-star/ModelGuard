from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..services.otlp_ingest import ingest_otlp_spans, parse_otlp_json, parse_otlp_protobuf
from .deps import get_db, get_runtime_settings

router = APIRouter(tags=["otlp"])


def _content_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


@router.post("/v1/traces")
async def ingest_traces(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    if not settings.otlp_ingest_enabled:
        raise HTTPException(status_code=503, detail="OTLP ingestion is disabled")
    if settings.otlp_ingest_require_auth:
        authorize_request(request, db, settings)
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="OTLP request body is empty")
    if len(body) > settings.otlp_ingest_max_body_bytes:
        raise HTTPException(status_code=413, detail="OTLP request body is too large")

    content_type = _content_type(request)
    is_protobuf = content_type in {
        "application/x-protobuf",
        "application/protobuf",
        "application/octet-stream",
    }
    try:
        if is_protobuf:
            spans = parse_otlp_protobuf(body)
        elif content_type in {"application/json", ""}:
            payload = json.loads(body)
            spans = parse_otlp_json(payload)
        else:
            raise HTTPException(status_code=415, detail=f"Unsupported OTLP content type: {content_type}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if len(spans) > settings.otlp_ingest_max_spans:
        raise HTTPException(
            status_code=413,
            detail=f"OTLP request contains more than {settings.otlp_ingest_max_spans} spans",
        )

    workspace_id = request.headers.get("x-modelguard-workspace", "").strip() or settings.otlp_ingest_workspace_id
    result = ingest_otlp_spans(
        request.app.state.session_factory,
        settings,
        spans,
        workspace_id=workspace_id,
    )

    if is_protobuf:
        try:
            from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
                ExportTraceServiceResponse,
            )
        except ImportError as exc:  # pragma: no cover - dependency is pinned in requirements
            raise HTTPException(status_code=500, detail="OTLP protobuf support is not installed") from exc
        response = ExportTraceServiceResponse()
        if result.rejected_spans:
            response.partial_success.rejected_spans = result.rejected_spans
            response.partial_success.error_message = result.error_message[:1024]
        return Response(
            response.SerializeToString(),
            media_type="application/x-protobuf",
            headers={
                "X-ModelGuard-Traces-Created": str(result.traces_created),
                "X-ModelGuard-Events-Created": str(result.events_created),
            },
        )
    return JSONResponse(
        {"partialSuccess": {}},
        headers={
            "X-ModelGuard-Traces-Created": str(result.traces_created),
            "X-ModelGuard-Events-Created": str(result.events_created),
        },
    )
