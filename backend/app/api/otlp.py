from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..services.otlp_ingest import ingest_otlp_spans, parse_otlp_json, parse_otlp_protobuf
from ..services.otlp_logs import ingest_otlp_logs, parse_otlp_logs_json, parse_otlp_logs_protobuf
from ..services.otlp_metrics import ingest_otlp_metrics, parse_otlp_metrics_json, parse_otlp_metrics_protobuf
from .deps import get_db, get_runtime_settings

router = APIRouter(tags=["otlp"])

_PROTOBUF_CONTENT_TYPES = {
    "application/x-protobuf",
    "application/protobuf",
    "application/octet-stream",
}


def _content_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


async def _read_body(request: Request, settings: Settings) -> bytes:
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="OTLP request body is empty")
    if len(body) > settings.otlp_ingest_max_body_bytes:
        raise HTTPException(status_code=413, detail="OTLP request body is too large")
    return body


def _parse_body(request: Request, body: bytes, parser_json, parser_protobuf):
    content_type = _content_type(request)
    try:
        if content_type in _PROTOBUF_CONTENT_TYPES:
            return True, parser_protobuf(body)
        if content_type in {"application/json", ""}:
            return False, parser_json(json.loads(body))
        raise HTTPException(status_code=415, detail=f"Unsupported OTLP content type: {content_type}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _workspace(request: Request, settings: Settings) -> str:
    return request.headers.get("x-modelguard-workspace", "").strip() or settings.otlp_ingest_workspace_id


def _authorized(request: Request, db: Session, settings: Settings) -> None:
    if not settings.otlp_ingest_enabled:
        raise HTTPException(status_code=503, detail="OTLP ingestion is disabled")
    if settings.otlp_ingest_require_auth:
        authorize_request(request, db, settings)


@router.post("/v1/traces")
async def ingest_traces(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorized(request, db, settings)
    body = await _read_body(request, settings)
    is_protobuf, spans = _parse_body(request, body, parse_otlp_json, parse_otlp_protobuf)
    if len(spans) > settings.otlp_ingest_max_spans:
        raise HTTPException(
            status_code=413,
            detail=f"OTLP request contains more than {settings.otlp_ingest_max_spans} spans",
        )

    result = ingest_otlp_spans(
        request.app.state.session_factory,
        settings,
        spans,
        workspace_id=_workspace(request, settings),
    )
    headers = {
        "X-ModelGuard-Traces-Created": str(result.traces_created),
        "X-ModelGuard-Events-Created": str(result.events_created),
    }
    if is_protobuf:
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceResponse,
        )

        response = ExportTraceServiceResponse()
        if result.rejected_spans:
            response.partial_success.rejected_spans = result.rejected_spans
            response.partial_success.error_message = result.error_message[:1024]
        return Response(response.SerializeToString(), media_type="application/x-protobuf", headers=headers)
    return JSONResponse({"partialSuccess": {}}, headers=headers)


@router.post("/v1/logs")
async def ingest_logs(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorized(request, db, settings)
    body = await _read_body(request, settings)
    is_protobuf, records = _parse_body(request, body, parse_otlp_logs_json, parse_otlp_logs_protobuf)
    if len(records) > settings.otlp_ingest_max_logs:
        raise HTTPException(
            status_code=413,
            detail=f"OTLP request contains more than {settings.otlp_ingest_max_logs} log records",
        )

    result = ingest_otlp_logs(
        request.app.state.session_factory,
        settings,
        records,
        workspace_id=_workspace(request, settings),
    )
    headers = {
        "X-ModelGuard-Logs-Created": str(result.events_created),
        "X-ModelGuard-Logs-Deduped": str(result.events_deduped),
    }
    if is_protobuf:
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

        response = ExportLogsServiceResponse()
        return Response(response.SerializeToString(), media_type="application/x-protobuf", headers=headers)
    return JSONResponse({"partialSuccess": {}}, headers=headers)


@router.post("/v1/metrics")
async def ingest_metrics(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorized(request, db, settings)
    body = await _read_body(request, settings)
    is_protobuf, points = _parse_body(request, body, parse_otlp_metrics_json, parse_otlp_metrics_protobuf)
    if len(points) > settings.otlp_ingest_max_metric_points:
        raise HTTPException(
            status_code=413,
            detail=f"OTLP request contains more than {settings.otlp_ingest_max_metric_points} metric points",
        )

    result = ingest_otlp_metrics(
        request.app.state.session_factory,
        settings,
        points,
        workspace_id=_workspace(request, settings),
    )
    headers = {
        "X-ModelGuard-Metrics-Created": str(result.points_created),
        "X-ModelGuard-Metrics-Deduped": str(result.points_deduped),
    }
    if is_protobuf:
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse

        response = ExportMetricsServiceResponse()
        return Response(response.SerializeToString(), media_type="application/x-protobuf", headers=headers)
    return JSONResponse({"partialSuccess": {}}, headers=headers)
