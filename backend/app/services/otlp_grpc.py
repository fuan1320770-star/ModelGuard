"""OTLP/gRPC receiver for traces, logs and metrics.

Starts an optional gRPC server alongside the HTTP API so OpenTelemetry SDKs and
Collectors can export over the standard 4317 port without any adapter code.
Authentication reuses gateway API keys from gRPC metadata (``authorization`` or
``x-api-key``).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from .gateway_request import authenticate_api_key
from .otlp_ingest import ingest_otlp_spans, parse_otlp_protobuf
from .otlp_logs import ingest_otlp_logs, parse_otlp_logs_protobuf
from .otlp_metrics import ingest_otlp_metrics, parse_otlp_metrics_protobuf

logger = logging.getLogger("modelguard.otlp_grpc")


class OtlpGrpcLimitError(ValueError):
    """Raised when one gRPC export exceeds the configured item limit."""


@dataclass(frozen=True)
class _GrpcOutcome:
    response: bytes
    trailers: tuple[tuple[str, str], ...]


def _import_proto(signal: str) -> tuple[Any, Any]:
    if signal == "traces":
        from opentelemetry.proto.collector.trace.v1 import trace_service_pb2

        return trace_service_pb2.ExportTraceServiceRequest, trace_service_pb2.ExportTraceServiceResponse
    if signal == "logs":
        from opentelemetry.proto.collector.logs.v1 import logs_service_pb2

        return logs_service_pb2.ExportLogsServiceRequest, logs_service_pb2.ExportLogsServiceResponse
    from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2

    return metrics_service_pb2.ExportMetricsServiceRequest, metrics_service_pb2.ExportMetricsServiceResponse


_SERVICES = {
    "traces": "opentelemetry.proto.collector.trace.v1.TraceService",
    "logs": "opentelemetry.proto.collector.logs.v1.LogsService",
    "metrics": "opentelemetry.proto.collector.metrics.v1.MetricsService",
}


class OtlpGrpcServer:
    """Optional gRPC receiver started with the FastAPI lifespan."""

    def __init__(self, factory: sessionmaker[Session], settings: Settings):
        self.factory = factory
        self.settings = settings
        self._server: Any = None
        self._grpc: Any = None
        self.port: int | None = None
        self.error: str | None = None

    @property
    def running(self) -> bool:
        return self._server is not None

    def _authorize(self, metadata: dict[str, str]) -> None:
        if not self.settings.otlp_ingest_require_auth:
            return
        with self.factory() as db:
            authenticate_api_key(
                db,
                self.settings,
                authorization=metadata.get("authorization"),
                x_api_key=metadata.get("x-api-key"),
            )

    def _workspace(self, metadata: dict[str, str]) -> str:
        return metadata.get("x-modelguard-workspace", "").strip() or self.settings.otlp_ingest_workspace_id

    def _process(self, signal: str, body: bytes, workspace_id: str) -> _GrpcOutcome:
        if signal == "traces":
            spans = parse_otlp_protobuf(body)
            if len(spans) > self.settings.otlp_ingest_max_spans:
                raise OtlpGrpcLimitError(f"OTLP request contains more than {self.settings.otlp_ingest_max_spans} spans")
            result = ingest_otlp_spans(self.factory, self.settings, spans, workspace_id=workspace_id)
            response_cls = _import_proto(signal)[1]
            return _GrpcOutcome(
                response_cls().SerializeToString(),
                (
                    ("x-modelguard-traces-created", str(result.traces_created)),
                    ("x-modelguard-events-created", str(result.events_created)),
                ),
            )
        if signal == "logs":
            records = parse_otlp_logs_protobuf(body)
            if len(records) > self.settings.otlp_ingest_max_logs:
                raise OtlpGrpcLimitError(
                    f"OTLP request contains more than {self.settings.otlp_ingest_max_logs} log records"
                )
            result = ingest_otlp_logs(self.factory, self.settings, records, workspace_id=workspace_id)
            response_cls = _import_proto(signal)[1]
            return _GrpcOutcome(
                response_cls().SerializeToString(),
                (
                    ("x-modelguard-logs-created", str(result.events_created)),
                    ("x-modelguard-logs-deduped", str(result.events_deduped)),
                ),
            )
        points = parse_otlp_metrics_protobuf(body)
        if len(points) > self.settings.otlp_ingest_max_metric_points:
            raise OtlpGrpcLimitError(
                f"OTLP request contains more than {self.settings.otlp_ingest_max_metric_points} metric points"
            )
        result = ingest_otlp_metrics(self.factory, self.settings, points, workspace_id=workspace_id)
        response_cls = _import_proto(signal)[1]
        return _GrpcOutcome(
            response_cls().SerializeToString(),
            (
                ("x-modelguard-metrics-created", str(result.points_created)),
                ("x-modelguard-metrics-deduped", str(result.points_deduped)),
            ),
        )

    def _handler(self, signal: str):
        grpc = self._grpc

        async def unary(request: bytes, context: Any) -> bytes:
            if not self.settings.otlp_ingest_enabled:
                await context.abort(grpc.StatusCode.UNAVAILABLE, "OTLP ingestion is disabled")
            metadata = {str(key).lower(): value for key, value in (context.invocation_metadata() or [])}
            try:
                await asyncio.to_thread(self._authorize, metadata)
            except HTTPException as exc:
                await context.abort(grpc.StatusCode.UNAUTHENTICATED, str(exc.detail))
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("OTLP gRPC authentication failed")
                await context.abort(grpc.StatusCode.INTERNAL, f"authentication failed: {exc}")
            if len(request) > self.settings.otlp_ingest_max_body_bytes:
                await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "OTLP request body is too large")
            try:
                outcome = await asyncio.to_thread(self._process, signal, request, self._workspace(metadata))
            except OtlpGrpcLimitError as exc:
                await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, str(exc))
            except ValueError as exc:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("OTLP gRPC %s ingestion failed", signal)
                await context.abort(grpc.StatusCode.INTERNAL, f"ingestion failed: {exc}")
            if outcome.trailers:
                context.set_trailing_metadata(outcome.trailers)
            return outcome.response

        return grpc.method_handlers_generic_handler(
            _SERVICES[signal],
            {"Export": grpc.unary_unary_rpc_method_handler(unary)},
        )

    async def start(self) -> int | None:
        if not self.settings.otlp_grpc_enabled:
            return None
        try:
            import grpc
        except ImportError:
            self.error = "grpcio is not installed"
            logger.warning("OTLP/gRPC ingestion disabled: %s", self.error)
            return None
        try:
            for signal in _SERVICES:
                _import_proto(signal)
        except ImportError as exc:  # pragma: no cover - dependency is pinned in requirements
            self.error = f"OpenTelemetry protobuf support is not installed: {exc}"
            logger.warning("OTLP/gRPC ingestion disabled: %s", self.error)
            return None
        self._grpc = grpc
        server = grpc.aio.server()
        server.add_generic_rpc_handlers(tuple(self._handler(signal) for signal in _SERVICES))
        address = f"{self.settings.otlp_grpc_host}:{self.settings.otlp_grpc_port}"
        try:
            bound_port = server.add_insecure_port(address)
        except RuntimeError as exc:
            self.error = f"could not bind {address}: {exc}"
            logger.warning("OTLP/gRPC ingestion disabled: %s", self.error)
            return None
        if not bound_port:
            self.error = f"could not bind {address}"
            logger.warning("OTLP/gRPC ingestion disabled: %s", self.error)
            return None
        await server.start()
        self._server = server
        self.port = bound_port
        self.error = None
        logger.info("OTLP/gRPC receiver listening on %s:%s", self.settings.otlp_grpc_host, bound_port)
        return bound_port

    async def stop(self) -> None:
        if self._server is None:
            return
        server, self._server = self._server, None
        await server.stop(grace=2)
