"""OTLP/HTTP JSON export adapter for Langfuse and generic OpenTelemetry collectors.

Every finalized trace creates a durable outbox row (``trace_exports``) in the same
transaction as the trace itself. A single background worker posts OTLP JSON spans
to the configured endpoint with retries and exponential backoff. Trace payloads
carry both standard ``gen_ai.*`` semantic conventions and ``langfuse.*``
attributes so Langfuse maps them to generations with session correlation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import weakref
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import IntegrationRecord, OtlpMetricPoint, Trace, TraceExport, iso, utcnow
from .leader import LeaderLock, engine_from_factory

logger = logging.getLogger("modelguard.telemetry")

_EXPORTERS: weakref.WeakSet[OtlpExporter] = weakref.WeakSet()


def mask_endpoint(endpoint: str) -> str:
    """Hide userinfo and query string so status output can be shown safely."""
    if not endpoint:
        return ""
    parsed = urlparse(endpoint)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}{parsed.path}" if parsed.scheme else endpoint


def otlp_trace_id(trace_id: str) -> str:
    return hashlib.sha256(f"modelguard:trace:{trace_id}".encode()).hexdigest()[:32]


def otlp_span_id(trace_id: str) -> str:
    return hashlib.sha256(f"modelguard:span:{trace_id}".encode()).hexdigest()[:16]


def _attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _epoch_nanos(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1_000_000_000)


def _request_input(trace: Trace) -> str:
    request = trace.request_json or {}
    messages = request.get("messages")
    if messages is None:
        return json.dumps(request, ensure_ascii=False)
    return json.dumps(messages, ensure_ascii=False)


def _response_output(trace: Trace) -> str:
    if trace.response_text is not None and trace.response_text != "":
        return trace.response_text
    if trace.response_message:
        return json.dumps(trace.response_message, ensure_ascii=False)
    return ""


def build_otlp_payload(trace: Trace, settings: Settings) -> dict[str, Any]:
    """Render one trace as an OTLP/HTTP JSON ExportTraceServiceRequest."""
    start = trace.created_at or utcnow()
    latency_ms = int(trace.latency_ms or 0)
    end = start + timedelta(milliseconds=latency_ms)
    is_error = trace.status == "error"
    metadata = trace.metadata_json or {}

    attributes: list[dict[str, Any]] = [
        _attr("gen_ai.system", trace.provider_name or "modelguard"),
        _attr("gen_ai.operation.name", "chat"),
        _attr("gen_ai.request.model", trace.requested_model),
        _attr("gen_ai.response.model", trace.model),
        _attr("gen_ai.usage.input_tokens", int(trace.prompt_tokens or 0)),
        _attr("gen_ai.usage.output_tokens", int(trace.completion_tokens or 0)),
        _attr("langfuse.observation.type", "generation"),
        _attr("langfuse.observation.model.name", trace.model),
        _attr("langfuse.observation.input", _request_input(trace)),
        _attr("langfuse.observation.output", _response_output(trace)),
        _attr("langfuse.observation.level", "ERROR" if is_error else "DEFAULT"),
        _attr("modelguard.trace.id", trace.id),
        _attr("modelguard.trace.source", trace.source),
        _attr("modelguard.trace.status", trace.status),
        _attr("modelguard.streamed", bool(trace.streamed)),
        _attr("modelguard.tool_call.count", int(trace.tool_call_count or 0)),
        _attr("modelguard.tokens.estimated", bool(trace.tokens_estimated)),
        _attr("modelguard.latency.ms", latency_ms),
        _attr("modelguard.cost.usd", float(trace.cost_usd or 0.0)),
        _attr("langfuse.trace.name", f"modelguard.{trace.source}"),
    ]
    if trace.session_id:
        attributes.append(_attr("langfuse.session.id", trace.session_id))
        attributes.append(_attr("session.id", trace.session_id))
    if trace.client:
        attributes.append(_attr("user_agent.original", trace.client))
    if trace.http_status is not None:
        attributes.append(_attr("http.response.status_code", int(trace.http_status)))
    if trace.first_token_ms is not None:
        attributes.append(_attr("modelguard.first_token.ms", int(trace.first_token_ms)))
    if trace.error:
        attributes.append(_attr("langfuse.observation.status_message", trace.error[:2000]))
        attributes.append(_attr("error.message", trace.error[:2000]))
    for key in ("litellm_call_id", "model_group", "user_api_key_alias"):
        if metadata.get(key):
            attributes.append(_attr(f"langfuse.trace.metadata.{key}", str(metadata[key])))

    span: dict[str, Any] = {
        "traceId": otlp_trace_id(trace.id),
        "spanId": otlp_span_id(trace.id),
        "name": f"chat {trace.model}",
        "kind": 3,  # SPAN_KIND_CLIENT
        "startTimeUnixNano": str(_epoch_nanos(start)),
        "endTimeUnixNano": str(_epoch_nanos(end)),
        "attributes": attributes,
        "status": {"code": 2 if is_error else 1},
    }
    if is_error and trace.error:
        span["status"]["message"] = trace.error[:2000]

    resource_attributes = [
        _attr("service.name", settings.otlp_service_name or "modelguard"),
        _attr("telemetry.sdk.name", "modelguard"),
        _attr("telemetry.sdk.language", "python"),
        _attr("deployment.environment.name", "local"),
    ]
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": resource_attributes},
                "scopeSpans": [
                    {
                        "scope": {"name": "modelguard.gateway", "version": settings.version},
                        "spans": [span],
                    }
                ],
            }
        ]
    }


def enqueue_trace_export(db: Session, settings: Settings, trace: Trace) -> TraceExport | None:
    """Create the outbox row inside the caller's transaction. No-op when unconfigured."""
    if not settings.otlp_export_enabled or not trace.id:
        return None
    existing = db.scalar(select(TraceExport).where(TraceExport.trace_id == trace.id))
    if existing:
        return existing
    row = TraceExport(
        id=new_id("tex"),
        trace_id=trace.id,
        target="otlp",
        status="pending",
        attempts=0,
        max_attempts=settings.otlp_max_attempts,
        created_at=utcnow(),
    )
    db.add(row)
    return row


def export_public(row: TraceExport) -> dict[str, Any]:
    return {
        "id": row.id,
        "trace_id": row.trace_id,
        "target": row.target,
        "status": row.status,
        "attempts": row.attempts,
        "max_attempts": row.max_attempts,
        "response_status": row.response_status,
        "last_error": row.last_error,
        "next_attempt_at": iso(row.next_attempt_at),
        "created_at": iso(row.created_at),
        "sent_at": iso(row.sent_at),
    }


def _mark_success(factory: sessionmaker[Session], export_id: str, status_code: int, now: datetime) -> None:
    with factory() as db:
        row = db.get(TraceExport, export_id)
        if not row:
            return
        row.attempts = (row.attempts or 0) + 1
        row.status = "sent"
        row.response_status = status_code
        row.last_error = None
        row.sent_at = now
        row.next_attempt_at = None
        row.updated_at = utcnow()
        db.commit()


def _mark_failure(
    factory: sessionmaker[Session],
    settings: Settings,
    export_id: str,
    error: str,
    now: datetime,
    *,
    status_code: int | None = None,
    permanent: bool = False,
) -> None:
    with factory() as db:
        row = db.get(TraceExport, export_id)
        if not row:
            return
        row.attempts = (row.attempts or 0) + 1
        row.response_status = status_code
        row.last_error = error[:1000]
        row.updated_at = utcnow()
        max_attempts = row.max_attempts or settings.otlp_max_attempts
        if permanent or row.attempts >= max_attempts:
            row.status = "failed"
            row.next_attempt_at = None
        else:
            row.status = "retrying"
            delay = max(1.0, settings.otlp_retry_seconds) * (2 ** (row.attempts - 1))
            row.next_attempt_at = now + timedelta(seconds=delay)
        db.commit()


async def process_due(
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    batch_size: int | None = None,
) -> dict[str, int]:
    """Export due outbox rows once. Safe to call repeatedly; used by the worker and tests."""
    now = now or utcnow()
    stats = {"exports": 0, "sent": 0, "failed": 0}
    endpoint = settings.resolved_otlp_endpoint
    if not settings.otlp_export_enabled or not endpoint:
        return stats
    limit = batch_size or settings.otlp_export_batch_size

    snapshots: list[dict[str, Any]] = []
    with factory() as db:
        due = list(
            db.scalars(
                select(TraceExport)
                .where(
                    TraceExport.status.in_(("pending", "retrying")),
                    or_(
                        TraceExport.next_attempt_at.is_(None),
                        TraceExport.next_attempt_at <= now,
                    ),
                )
                .order_by(TraceExport.created_at)
                .limit(limit)
            )
        )
        for row in due:
            trace = db.get(Trace, row.trace_id)
            if not trace:
                snapshots.append({"id": row.id, "missing": True})
                continue
            snapshots.append({"id": row.id, "missing": False, "payload": build_otlp_payload(trace, settings)})
        db.commit()

    if not snapshots:
        return stats

    owns_client = client is None
    headers = {"Content-Type": "application/json", **settings.otlp_extra_headers}
    if client is None:
        client = httpx.AsyncClient(timeout=settings.otlp_timeout_seconds)
    try:
        for snapshot in snapshots:
            stats["exports"] += 1
            export_id = snapshot["id"]
            if snapshot["missing"]:
                _mark_failure(factory, settings, export_id, "Trace no longer exists", now, permanent=True)
                stats["failed"] += 1
                continue
            try:
                response = await client.post(endpoint, json=snapshot["payload"], headers=headers)
            except Exception as exc:  # noqa: BLE001 - network errors are recorded and retried
                _mark_failure(factory, settings, export_id, str(exc), now)
                stats["failed"] += 1
                continue
            if 200 <= response.status_code < 300:
                _mark_success(factory, export_id, response.status_code, now)
                stats["sent"] += 1
            else:
                body = response.text[:500] if hasattr(response, "text") else ""
                _mark_failure(
                    factory,
                    settings,
                    export_id,
                    f"OTLP endpoint returned HTTP {response.status_code}: {body}",
                    now,
                    status_code=response.status_code,
                )
                stats["failed"] += 1
    finally:
        if owns_client:
            await client.aclose()
    return stats


def requeue_failed_exports(factory: sessionmaker[Session], *, trace_id: str | None = None) -> int:
    with factory() as db:
        query = select(TraceExport).where(TraceExport.status == "failed")
        if trace_id:
            query = query.where(TraceExport.trace_id == trace_id)
        rows = list(db.scalars(query))
        for row in rows:
            row.status = "pending"
            row.attempts = 0
            row.next_attempt_at = None
            row.last_error = None
            row.updated_at = utcnow()
        db.commit()
    return len(rows)


def integration_status(db: Session, settings: Settings) -> dict[str, Any]:
    counts = {"pending": 0, "retrying": 0, "sent": 0, "failed": 0}
    for status, total in db.execute(select(TraceExport.status, func.count()).group_by(TraceExport.status)).all():
        if status in counts:
            counts[status] = int(total)
    last_sent = db.scalar(select(func.max(TraceExport.sent_at)))
    last_error_row = db.scalar(
        select(TraceExport).where(TraceExport.last_error.is_not(None)).order_by(TraceExport.updated_at.desc())
    )
    litellm_traces = db.scalar(select(func.count()).select_from(Trace).where(Trace.source == "litellm")) or 0
    last_litellm = db.scalar(select(func.max(Trace.created_at)).where(Trace.source == "litellm"))
    otlp_traces = db.scalar(select(func.count()).select_from(Trace).where(Trace.source == "otlp")) or 0
    last_otlp = db.scalar(select(func.max(IntegrationRecord.created_at)).where(IntegrationRecord.source == "otlp"))
    otlp_logs = (
        db.scalar(select(func.count()).select_from(IntegrationRecord).where(IntegrationRecord.source == "otlp_logs"))
        or 0
    )
    last_otlp_log = db.scalar(
        select(func.max(IntegrationRecord.created_at)).where(IntegrationRecord.source == "otlp_logs")
    )
    otlp_metrics = db.scalar(select(func.count()).select_from(OtlpMetricPoint)) or 0
    last_otlp_metric = db.scalar(select(func.max(OtlpMetricPoint.created_at)))
    endpoint = settings.resolved_otlp_endpoint
    return {
        "otlp": {
            "enabled": settings.otlp_export_enabled,
            "endpoint": mask_endpoint(endpoint),
            "service_name": settings.otlp_service_name,
            "auth_configured": bool(settings.otlp_extra_headers),
            "worker_enabled": settings.otlp_worker_enabled,
            "stats": counts,
            "last_sent_at": iso(last_sent),
            "last_error": last_error_row.last_error if last_error_row else None,
            "last_error_at": iso(last_error_row.updated_at) if last_error_row else None,
        },
        "litellm": {
            "enabled": settings.litellm_ingest_enabled,
            "ingest_path": "/api/integrations/litellm/logs",
            "traces": int(litellm_traces),
            "last_ingested_at": iso(last_litellm),
        },
        "otlp_ingest": {
            "enabled": settings.otlp_ingest_enabled,
            "ingest_path": "/v1/traces",
            "traces_path": "/v1/traces",
            "logs_path": "/v1/logs",
            "metrics_path": "/v1/metrics",
            "require_auth": settings.otlp_ingest_require_auth,
            "max_spans": settings.otlp_ingest_max_spans,
            "max_logs": settings.otlp_ingest_max_logs,
            "max_metric_points": settings.otlp_ingest_max_metric_points,
            "traces": int(otlp_traces),
            "last_ingested_at": iso(last_otlp),
            "logs": int(otlp_logs),
            "last_log_at": iso(last_otlp_log),
            "metrics": int(otlp_metrics),
            "last_metric_at": iso(last_otlp_metric),
            "grpc": {
                "enabled": settings.otlp_grpc_enabled,
                "host": settings.otlp_grpc_host,
                "port": settings.otlp_grpc_port,
                "endpoint": f"{settings.otlp_grpc_host}:{settings.otlp_grpc_port}",
            },
        },
    }


class OtlpExporter:
    """Single background worker polling the trace export outbox."""

    def __init__(self, factory: sessionmaker[Session], settings: Settings):
        self.factory = factory
        self.settings = settings
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        if not self.settings.otlp_worker_enabled or not self.settings.otlp_export_enabled:
            return
        _EXPORTERS.add(self)
        self._loop = asyncio.get_running_loop()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="modelguard-otlp-export")

    async def stop(self) -> None:
        _EXPORTERS.discard(self)
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def kick(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is loop:
                self._wake.set()
            else:
                loop.call_soon_threadsafe(self._wake.set)
            return
        self._wake.set()

    async def _run(self) -> None:
        interval = max(0.2, self.settings.otlp_export_interval_seconds)
        leader = LeaderLock(engine_from_factory(self.factory), "otlp_export")
        try:
            while True:
                self._wake.clear()
                if leader.held or await asyncio.to_thread(leader.try_acquire):
                    try:
                        await process_due(self.factory, self.settings)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # pragma: no cover - worker must survive transient failures
                        logger.exception("OTLP export iteration failed")
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=interval)
        finally:
            leader.release()


def kick_exporters() -> None:
    for exporter in list(_EXPORTERS):
        exporter.kick()
