from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.config import Settings
from app.main import create_app
from app.models import AuditEvent, AuditFinding, IntegrationRecord, OtlpMetricPoint, Trace
from fastapi.testclient import TestClient
from sqlalchemy import func, select


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        allow_anonymous=False,
        notification_worker_enabled=False,
        otlp_worker_enabled=False,
        otlp_grpc_enabled=False,
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        key_file = tmp_path / "gateway_key.txt"
        test_client.gateway_key = key_file.read_text().strip()  # type: ignore[attr-defined]
        yield test_client


def _headers(client: TestClient) -> dict[str, str]:
    return {"Authorization": f"Bearer {client.gateway_key}"}  # type: ignore[attr-defined]


def _attr(key: str, value: object) -> dict[str, object]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _logs_payload() -> dict[str, object]:
    return {
        "resourceLogs": [
            {
                "resource": {"attributes": [_attr("service.name", "agent-runner")]},
                "scopeLogs": [
                    {
                        "scope": {"name": "openinference.instrumentation"},
                        "logRecords": [
                            {
                                "timeUnixNano": "1700000000000000000",
                                "severityNumber": 9,
                                "severityText": "INFO",
                                "body": {"stringValue": "calling run_shell"},
                                "attributes": [
                                    _attr("session.id", "ses_log_01"),
                                    _attr("event.name", "gen_ai.tool.message"),
                                    _attr("gen_ai.tool.name", "run_shell"),
                                    _attr("gen_ai.tool.call.arguments", '{"command":"rm -rf /tmp/x"}'),
                                    _attr("gen_ai.tool.call.result", "done"),
                                ],
                            },
                            {
                                "timeUnixNano": "1700000000500000000",
                                "severityNumber": 17,
                                "severityText": "ERROR",
                                "body": {"stringValue": "upstream timeout"},
                                "attributes": [_attr("session.id", "ses_log_01")],
                            },
                        ],
                    }
                ],
            }
        ]
    }


def _metrics_payload() -> dict[str, object]:
    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": [_attr("service.name", "gateway")]},
                "scopeMetrics": [
                    {
                        "scope": {"name": "opentelemetry.instrumentation.openai"},
                        "metrics": [
                            {
                                "name": "gen_ai.client.token.usage",
                                "description": "Token usage",
                                "unit": "{token}",
                                "sum": {
                                    "aggregationTemporality": 2,
                                    "isMonotonic": True,
                                    "dataPoints": [
                                        {
                                            "attributes": [
                                                _attr("gen_ai.token.type", "input"),
                                                _attr("session.id", "ses_metric_01"),
                                            ],
                                            "startTimeUnixNano": "1699999999000000000",
                                            "timeUnixNano": "1700000000000000000",
                                            "asInt": "120",
                                        }
                                    ],
                                },
                            },
                            {
                                "name": "gen_ai.server.request.duration",
                                "unit": "s",
                                "histogram": {
                                    "aggregationTemporality": 1,
                                    "dataPoints": [
                                        {
                                            "timeUnixNano": "1700000000000000000",
                                            "count": "3",
                                            "sum": 1.5,
                                            "min": 0.2,
                                            "max": 0.8,
                                            "bucketCounts": ["1", "2"],
                                            "explicitBounds": [0.5],
                                        }
                                    ],
                                },
                            },
                        ],
                    }
                ],
            }
        ]
    }


def test_otlp_logs_ingest_tool_event_rule_and_dedupe(client: TestClient):
    missing_auth = client.post("/v1/logs", json=_logs_payload())
    assert missing_auth.status_code == 401

    response = client.post(
        "/v1/logs",
        headers={**_headers(client), "Content-Type": "application/json"},
        content=json.dumps(_logs_payload()),
    )
    assert response.status_code == 200
    assert response.json() == {"partialSuccess": {}}
    assert response.headers["X-ModelGuard-Logs-Created"] == "2"

    factory = client.app.state.session_factory
    with factory() as db:
        events = list(db.scalars(select(AuditEvent).where(AuditEvent.source == "otlp").order_by(AuditEvent.ts)))
        assert [event.type for event in events] == ["tool.executed", "log.record"]
        tool_event = events[0]
        assert tool_event.session_id == "ses_log_01"
        assert tool_event.target == "run_shell"
        assert tool_event.detail["signal"] == "logs"
        assert tool_event.detail["arguments"] == {"command": "rm -rf /tmp/x"}
        assert tool_event.detail["otel_service"] == "agent-runner"
        finding = db.scalar(select(AuditFinding).where(AuditFinding.event_id == tool_event.id))
        assert finding is not None
        assert finding.rule_id == "unsafe-tool-argument"
        assert events[1].severity == "high"
        assert events[1].detail["body"] == "upstream timeout"
        assert (
            db.scalar(
                select(func.count()).select_from(IntegrationRecord).where(IntegrationRecord.source == "otlp_logs")
            )
            == 2
        )

    duplicate = client.post(
        "/v1/logs",
        headers={**_headers(client), "Content-Type": "application/json"},
        content=json.dumps(_logs_payload()),
    )
    assert duplicate.headers["X-ModelGuard-Logs-Created"] == "0"
    assert duplicate.headers["X-ModelGuard-Logs-Deduped"] == "2"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.source == "otlp")) == 2


def test_otlp_logs_protobuf_ingest(client: TestClient):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
        ExportLogsServiceRequest,
        ExportLogsServiceResponse,
    )

    request = ExportLogsServiceRequest()
    resource_logs = request.resource_logs.add()
    resource_logs.resource.attributes.add(key="service.name").value.string_value = "otel-agent"
    scope_logs = resource_logs.scope_logs.add()
    scope_logs.scope.name = "agent"
    record = scope_logs.log_records.add()
    record.time_unix_nano = 1_700_000_000_000_000_000
    record.severity_number = 13
    record.severity_text = "WARN"
    record.body.string_value = "quota nearly exhausted"
    record.trace_id = bytes.fromhex("d" * 32)
    record.span_id = bytes.fromhex("5" * 16)
    record.attributes.add(key="event.name").value.string_value = "agent.quota"

    response = client.post(
        "/v1/logs",
        headers={**_headers(client), "Content-Type": "application/x-protobuf"},
        content=request.SerializeToString(),
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-protobuf")
    ExportLogsServiceResponse().ParseFromString(response.content)
    assert response.headers["X-ModelGuard-Logs-Created"] == "1"

    with client.app.state.session_factory() as db:
        event = db.scalar(select(AuditEvent).where(AuditEvent.source == "otlp"))
        assert event is not None
        assert event.type == "log.record"
        assert event.severity == "medium"
        assert event.session_id == f"otlp-{'d' * 16}"
        assert event.detail["body"] == "quota nearly exhausted"
        assert event.detail["otel_span_id"] == "5" * 16


def test_otlp_metrics_ingest_query_and_dedupe(client: TestClient):
    response = client.post(
        "/v1/metrics",
        headers={**_headers(client), "Content-Type": "application/json"},
        content=json.dumps(_metrics_payload()),
    )
    assert response.status_code == 200
    assert response.headers["X-ModelGuard-Metrics-Created"] == "2"

    factory = client.app.state.session_factory
    with factory() as db:
        points = list(db.scalars(select(OtlpMetricPoint).order_by(OtlpMetricPoint.name)))
        assert [point.metric_type for point in points] == ["sum", "histogram"]
        token_point = points[0]
        assert token_point.name == "gen_ai.client.token.usage"
        assert token_point.value == 120
        assert token_point.aggregation_temporality == 2
        assert token_point.is_monotonic is True
        assert token_point.session_id == "ses_metric_01"
        assert token_point.service_name == "gateway"
        histogram = points[1]
        assert histogram.count == 3
        assert histogram.sum_value == pytest.approx(1.5)
        assert histogram.bucket_counts == [1, 2]
        assert histogram.explicit_bounds == [0.5]

    listed = client.get("/api/integrations/otlp/metrics", params={"name": "gen_ai.client.token.usage"})
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["value"] == 120

    status = client.get("/api/integrations").json()["otlp_ingest"]
    assert status["metrics"] == 2
    assert status["metrics_path"] == "/v1/metrics"
    assert status["logs_path"] == "/v1/logs"
    assert status["grpc"]["enabled"] is False
    assert status["grpc"]["port"] == 4317

    duplicate = client.post(
        "/v1/metrics",
        headers={**_headers(client), "Content-Type": "application/json"},
        content=json.dumps(_metrics_payload()),
    )
    assert duplicate.headers["X-ModelGuard-Metrics-Created"] == "0"
    assert duplicate.headers["X-ModelGuard-Metrics-Deduped"] == "2"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(OtlpMetricPoint)) == 2


def test_otlp_metrics_protobuf_ingest(client: TestClient):
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
        ExportMetricsServiceRequest,
        ExportMetricsServiceResponse,
    )

    request = ExportMetricsServiceRequest()
    resource_metrics = request.resource_metrics.add()
    resource_metrics.resource.attributes.add(key="service.name").value.string_value = "collector"
    scope_metrics = resource_metrics.scope_metrics.add()
    scope_metrics.scope.name = "otelcol"
    metric = scope_metrics.metrics.add()
    metric.name = "gen_ai.client.operation.duration"
    metric.unit = "s"
    point = metric.gauge.data_points.add()
    point.time_unix_nano = 1_700_000_000_000_000_000
    point.as_double = 0.42
    point.attributes.add(key="gen_ai.operation.name").value.string_value = "chat"

    response = client.post(
        "/v1/metrics",
        headers={**_headers(client), "Content-Type": "application/x-protobuf"},
        content=request.SerializeToString(),
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-protobuf")
    ExportMetricsServiceResponse().ParseFromString(response.content)
    assert response.headers["X-ModelGuard-Metrics-Created"] == "1"

    with client.app.state.session_factory() as db:
        stored = db.scalar(select(OtlpMetricPoint))
        assert stored is not None
        assert stored.metric_type == "gauge"
        assert stored.value == pytest.approx(0.42)
        assert stored.attributes["gen_ai.operation.name"] == "chat"


def test_otlp_grpc_traces_logs_metrics(tmp_path: Path):
    grpc = pytest.importorskip("grpc")
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    settings = Settings(
        data_dir=tmp_path,
        allow_anonymous=False,
        notification_worker_enabled=False,
        otlp_worker_enabled=False,
        otlp_grpc_enabled=True,
        otlp_grpc_host="127.0.0.1",
        otlp_grpc_port=0,
    )
    app = create_app(settings)
    with TestClient(app):
        key = (tmp_path / "gateway_key.txt").read_text().strip()
        port = app.state.otlp_grpc_server.port
        assert port

        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        metadata = (("authorization", f"Bearer {key}"),)
        try:
            trace_request = ExportTraceServiceRequest()
            resource_spans = trace_request.resource_spans.add()
            resource_spans.resource.attributes.add(key="service.name").value.string_value = "grpc-agent"
            scope_spans = resource_spans.scope_spans.add()
            span = scope_spans.spans.add()
            span.trace_id = bytes.fromhex("e" * 32)
            span.span_id = bytes.fromhex("6" * 16)
            span.name = "chat gpt-4o"
            span.start_time_unix_nano = 1_700_000_000_000_000_000
            span.end_time_unix_nano = 1_700_000_000_300_000_000
            span.status.code = 1
            span.attributes.add(key="gen_ai.request.model").value.string_value = "gpt-4o"
            span.attributes.add(key="gen_ai.usage.input_tokens").value.int_value = 9
            trace_call = channel.unary_unary(
                "/opentelemetry.proto.collector.trace.v1.TraceService/Export",
                request_serializer=lambda message: message.SerializeToString(),
                response_deserializer=ExportTraceServiceResponse.FromString,
            )
            _, trace_details = trace_call.with_call(trace_request, metadata=metadata)

            logs_request = ExportLogsServiceRequest()
            resource_logs = logs_request.resource_logs.add()
            resource_logs.resource.attributes.add(key="service.name").value.string_value = "grpc-agent"
            scope_logs = resource_logs.scope_logs.add()
            record = scope_logs.log_records.add()
            record.time_unix_nano = 1_700_000_000_100_000_000
            record.severity_number = 9
            record.body.string_value = "grpc log line"
            logs_call = channel.unary_unary(
                "/opentelemetry.proto.collector.logs.v1.LogsService/Export",
                request_serializer=lambda message: message.SerializeToString(),
            )
            _, log_details = logs_call.with_call(logs_request, metadata=metadata)

            metrics_request = ExportMetricsServiceRequest()
            resource_metrics = metrics_request.resource_metrics.add()
            resource_metrics.resource.attributes.add(key="service.name").value.string_value = "grpc-agent"
            scope_metrics = resource_metrics.scope_metrics.add()
            metric = scope_metrics.metrics.add()
            metric.name = "gen_ai.client.token.usage"
            point = metric.sum.data_points.add()
            point.time_unix_nano = 1_700_000_000_200_000_000
            point.as_int = 44
            metrics_call = channel.unary_unary(
                "/opentelemetry.proto.collector.metrics.v1.MetricsService/Export",
                request_serializer=lambda message: message.SerializeToString(),
            )
            _, metric_details = metrics_call.with_call(metrics_request, metadata=metadata)

            assert ("x-modelguard-traces-created", "1") in trace_details.trailing_metadata()
            assert ("x-modelguard-logs-created", "1") in log_details.trailing_metadata()
            assert ("x-modelguard-metrics-created", "1") in metric_details.trailing_metadata()

            with app.state.session_factory() as db:
                assert db.scalar(select(Trace).where(Trace.source == "otlp")) is not None
                assert db.scalar(select(AuditEvent).where(AuditEvent.source == "otlp")) is not None
                assert db.scalar(select(OtlpMetricPoint)) is not None

            unauthorized_call = channel.unary_unary(
                "/opentelemetry.proto.collector.trace.v1.TraceService/Export",
                request_serializer=lambda message: message.SerializeToString(),
                response_deserializer=ExportTraceServiceResponse.FromString,
            )
            with pytest.raises(grpc.RpcError) as exc_info:
                unauthorized_call(ExportTraceServiceRequest())
            assert exc_info.value.code() == grpc.StatusCode.UNAUTHENTICATED

            settings.otlp_ingest_enabled = False
            with pytest.raises(grpc.RpcError) as exc_info:
                unauthorized_call(ExportTraceServiceRequest(), metadata=metadata)
            assert exc_info.value.code() == grpc.StatusCode.UNAVAILABLE
        finally:
            channel.close()
