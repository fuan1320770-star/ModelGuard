from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.config import Settings
from app.main import create_app
from app.models import AuditEvent, IntegrationRecord, Trace
from fastapi.testclient import TestClient
from sqlalchemy import func, select


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        allow_anonymous=False,
        notification_worker_enabled=False,
        otlp_worker_enabled=False,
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


def _json_payload() -> dict[str, object]:
    trace_id = "a" * 32
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _attr("service.name", "dify"),
                        _attr("deployment.environment.name", "production"),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "openinference.instrumentation.openai"},
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": "1" * 16,
                                "name": "chat gpt-4o",
                                "kind": 3,
                                "startTimeUnixNano": "1700000000000000000",
                                "endTimeUnixNano": "1700000001250000000",
                                "attributes": [
                                    _attr("gen_ai.operation.name", "chat"),
                                    _attr("gen_ai.provider.name", "openai"),
                                    _attr("gen_ai.request.model", "gpt-4o"),
                                    _attr("gen_ai.response.model", "gpt-4o-2024-08-06"),
                                    _attr("gen_ai.input.messages", '[{"role":"user","content":"hello"}]'),
                                    _attr("gen_ai.output.messages", "hi there"),
                                    _attr("gen_ai.usage.input_tokens", 12),
                                    _attr("gen_ai.usage.output_tokens", 5),
                                    _attr("session.id", "ses_otlp_01"),
                                    _attr("user.id", "user-42"),
                                    _attr("langfuse.observation.cost", 0.0012),
                                ],
                                "status": {"code": 1},
                            },
                            {
                                "traceId": trace_id,
                                "spanId": "2" * 16,
                                "parentSpanId": "1" * 16,
                                "name": "execute_tool run_shell",
                                "kind": 3,
                                "startTimeUnixNano": "1700000000100000000",
                                "endTimeUnixNano": "1700000000200000000",
                                "attributes": [
                                    _attr("gen_ai.operation.name", "execute_tool"),
                                    _attr("gen_ai.tool.name", "run_shell"),
                                    _attr("gen_ai.tool.call.arguments", '{"command":"ls -la"}'),
                                    _attr("gen_ai.tool.call.result", "README.md"),
                                ],
                                "status": {"code": 1},
                            },
                        ],
                    }
                ],
            }
        ]
    }


def test_otlp_json_ingest_tool_audit_and_dedupe(client: TestClient):
    missing_auth = client.post("/v1/traces", json=_json_payload())
    assert missing_auth.status_code == 401

    response = client.post(
        "/v1/traces",
        headers={**_headers(client), "Content-Type": "application/json"},
        content=json.dumps(_json_payload()),
    )
    assert response.status_code == 200
    assert response.json() == {"partialSuccess": {}}
    assert response.headers["X-ModelGuard-Traces-Created"] == "1"
    assert response.headers["X-ModelGuard-Events-Created"] == "1"

    factory = client.app.state.session_factory
    with factory() as db:
        trace = db.scalar(select(Trace).where(Trace.session_id == "ses_otlp_01"))
        assert trace is not None
        assert trace.source == "otlp"
        assert trace.provider_name == "openai"
        assert trace.model == "gpt-4o-2024-08-06"
        assert trace.requested_model == "gpt-4o"
        assert trace.user_id == "user-42"
        assert trace.prompt_tokens == 12
        assert trace.completion_tokens == 5
        assert trace.total_tokens == 17
        assert trace.tool_call_count == 1
        assert trace.latency_ms == 1250
        assert trace.response_text == "hi there"
        assert trace.cost_usd == pytest.approx(0.0012)
        assert trace.metadata_json["otlp_trace_id"] == "a" * 32
        assert trace.metadata_json["otlp_service"] == "dify"

        event = db.scalar(select(AuditEvent).where(AuditEvent.source == "otlp"))
        assert event is not None
        assert event.session_id == "ses_otlp_01"
        assert event.type == "tool.executed"
        assert event.target == "run_shell"
        assert event.detail["arguments"] == {"command": "ls -la"}

        record = db.scalar(select(IntegrationRecord).where(IntegrationRecord.source == "otlp"))
        assert record is not None
        assert record.trace_id == trace.id

    duplicate = client.post(
        "/v1/traces",
        headers={**_headers(client), "Content-Type": "application/json"},
        content=json.dumps(_json_payload()),
    )
    assert duplicate.status_code == 200
    assert duplicate.headers["X-ModelGuard-Traces-Created"] == "0"
    assert duplicate.headers["X-ModelGuard-Events-Created"] == "0"
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Trace)) == 1
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.source == "otlp")) == 1


def test_otlp_json_generic_span_fallback(client: TestClient):
    payload = {
        "resourceSpans": [
            {
                "resource": {"attributes": [_attr("service.name", "custom-agent")]},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": "b" * 32,
                                "spanId": "3" * 16,
                                "name": "agent.run",
                                "startTimeUnixNano": "1700000000000000000",
                                "endTimeUnixNano": "1700000000500000000",
                                "attributes": [_attr("agent.name", "researcher")],
                                "status": {"code": 0},
                            }
                        ]
                    }
                ],
            }
        ]
    }
    response = client.post(
        "/v1/traces",
        headers={**_headers(client), "Content-Type": "application/json"},
        content=json.dumps(payload),
    )
    assert response.status_code == 200
    assert response.headers["X-ModelGuard-Traces-Created"] == "1"
    factory = client.app.state.session_factory
    with factory() as db:
        trace = db.scalar(select(Trace).where(Trace.source == "otlp"))
        assert trace is not None
        assert trace.model == "agent.run"
        assert trace.provider_name == "custom-agent"
        assert trace.session_id == f"otlp-{'b' * 16}"


def test_otlp_protobuf_ingest(client: TestClient):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    request = ExportTraceServiceRequest()
    resource_spans = request.resource_spans.add()
    resource_spans.resource.attributes.add(key="service.name").value.string_value = "generic-agent"
    scope_spans = resource_spans.scope_spans.add()
    scope_spans.scope.name = "my-agent"
    span = scope_spans.spans.add()
    span.trace_id = bytes.fromhex("c" * 32)
    span.span_id = bytes.fromhex("4" * 16)
    span.name = "chat claude"
    span.kind = 3
    span.start_time_unix_nano = 1_700_000_000_000_000_000
    span.end_time_unix_nano = 1_700_000_000_400_000_000
    span.status.code = 1
    for key, value in (
        ("gen_ai.operation.name", "chat"),
        ("gen_ai.request.model", "claude-3-7-sonnet"),
        ("gen_ai.usage.input_tokens", "100"),
        ("gen_ai.usage.output_tokens", "25"),
    ):
        attribute = span.attributes.add(key=key)
        if key.startswith("gen_ai.usage."):
            attribute.value.int_value = int(value)
        else:
            attribute.value.string_value = value

    response = client.post(
        "/v1/traces",
        headers={**_headers(client), "Content-Type": "application/x-protobuf"},
        content=request.SerializeToString(),
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-protobuf")
    parsed = ExportTraceServiceResponse()
    parsed.ParseFromString(response.content)
    assert response.headers["X-ModelGuard-Traces-Created"] == "1"

    factory = client.app.state.session_factory
    with factory() as db:
        trace = db.scalar(select(Trace).where(Trace.source == "otlp"))
        assert trace is not None
        assert trace.model == "claude-3-7-sonnet"
        assert trace.prompt_tokens == 100
        assert trace.completion_tokens == 25
        assert trace.latency_ms == 400
        assert trace.metadata_json["otlp_trace_id"] == "c" * 32
