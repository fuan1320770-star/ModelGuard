"""Inbound OTLP/HTTP trace ingestion.

Accepts OTLP JSON and protobuf `ExportTraceServiceRequest` payloads on
``POST /v1/traces``. Model spans become ModelGuard traces; tool spans become audit
events, so any platform with an OpenTelemetry exporter can connect by pointing
its OTLP endpoint at ModelGuard without a platform-specific adapter.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import AuditEvent, IntegrationRecord, Trace, utcnow
from .audit_service import ingest_event
from .notifications import kick_dispatchers
from .telemetry_export import enqueue_trace_export, kick_exporters

_REQUEST_MODEL_KEYS = ("gen_ai.request.model", "llm.request.model", "model")
_RESPONSE_MODEL_KEYS = (
    "gen_ai.response.model",
    "langfuse.observation.model.name",
    "llm.model_name",
    "ai.model.id",
    "ai.model.name",
)
_MODEL_KEYS = _RESPONSE_MODEL_KEYS + _REQUEST_MODEL_KEYS
_PROVIDER_KEYS = ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "provider", "ai.provider")
_INPUT_KEYS = (
    "gen_ai.input.messages",
    "gen_ai.prompt",
    "langfuse.observation.input",
    "llm.prompts",
    "input.value",
    "input",
)
_OUTPUT_KEYS = (
    "gen_ai.output.messages",
    "gen_ai.completion",
    "langfuse.observation.output",
    "llm.completion",
    "output.value",
    "output",
)
_PROMPT_TOKEN_KEYS = (
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.prompt_tokens",
    "llm.token_count.prompt",
    "llm.usage.prompt_tokens",
    "usage.prompt_tokens",
)
_COMPLETION_TOKEN_KEYS = (
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.completion_tokens",
    "llm.token_count.completion",
    "llm.usage.completion_tokens",
    "usage.completion_tokens",
)
_TOTAL_TOKEN_KEYS = ("gen_ai.usage.total_tokens", "llm.token_count.total", "usage.total_tokens")
_SESSION_KEYS = ("session.id", "gen_ai.conversation.id", "langfuse.session.id", "conversation.id", "session_id")
_USER_KEYS = ("user.id", "enduser.id", "langfuse.user.id", "user_id")
_TOOL_NAME_KEYS = ("gen_ai.tool.name", "tool.name", "mcp.tool.name", "tool_name")
_TOOL_ARGUMENT_KEYS = (
    "gen_ai.tool.call.arguments",
    "tool.arguments",
    "tool.args",
    "input.value",
    "input",
)
_TOOL_RESULT_KEYS = ("gen_ai.tool.call.result", "tool.result", "output.value", "output")


@dataclass
class NormalizedSpan:
    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    kind: int
    start_ns: int
    end_ns: int
    attributes: dict[str, Any]
    resource: dict[str, Any]
    scope: str
    status_code: int
    status_message: str
    events: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class OtlpIngestResult:
    accepted_spans: int = 0
    rejected_spans: int = 0
    traces_created: int = 0
    traces_deduped: int = 0
    events_created: int = 0
    events_deduped: int = 0
    trace_ids: list[str] = field(default_factory=list)
    error_message: str = ""


def _first(mapping: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return value
    return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _jsonish(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped or stripped[0] not in "[{":
        return value
    try:
        return json.loads(stripped)
    except ValueError:
        return value


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _json_any_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_json_any_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "stringValue" in value:
        return str(value["stringValue"])
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "intValue" in value:
        return _as_int(value["intValue"])
    if "doubleValue" in value:
        return _as_float(value["doubleValue"])
    if "bytesValue" in value:
        return str(value["bytesValue"])
    if "arrayValue" in value:
        values = value["arrayValue"].get("values") if isinstance(value["arrayValue"], dict) else []
        return [_json_any_value(item) for item in values or []]
    if "kvlistValue" in value:
        values = value["kvlistValue"].get("values") if isinstance(value["kvlistValue"], dict) else []
        return {
            str(item.get("key")): _json_any_value(item.get("value")) for item in values or [] if isinstance(item, dict)
        }
    return value


def _json_attributes(items: Any) -> dict[str, Any]:
    if isinstance(items, dict):
        return {str(key): _json_any_value(value) for key, value in items.items()}
    result: dict[str, Any] = {}
    for item in items or []:
        if not isinstance(item, dict) or "key" not in item:
            continue
        result[str(item["key"])] = _json_any_value(item.get("value"))
    return result


def _json_get(mapping: dict[str, Any], camel: str, snake: str) -> Any:
    return mapping.get(camel, mapping.get(snake))


def parse_otlp_json(payload: Any) -> list[NormalizedSpan]:
    if not isinstance(payload, dict):
        raise ValueError("OTLP JSON body must be an object")
    resource_spans = _json_get(payload, "resourceSpans", "resource_spans")
    if resource_spans is None:
        raise ValueError("OTLP JSON body is missing resourceSpans")
    if not isinstance(resource_spans, list):
        raise ValueError("resourceSpans must be an array")
    spans: list[NormalizedSpan] = []
    for resource_span in resource_spans:
        if not isinstance(resource_span, dict):
            continue
        resource = _json_attributes(
            (resource_span.get("resource") or {}).get("attributes")
            if isinstance(resource_span.get("resource"), dict)
            else []
        )
        for scope_span in _json_get(resource_span, "scopeSpans", "scope_spans") or []:
            if not isinstance(scope_span, dict):
                continue
            scope_value = scope_span.get("scope")
            scope = str(scope_value.get("name") or "") if isinstance(scope_value, dict) else ""
            for raw_span in scope_span.get("spans") or []:
                if not isinstance(raw_span, dict):
                    continue
                trace_id = str(raw_span.get("traceId") or raw_span.get("trace_id") or "").lower()
                span_id = str(raw_span.get("spanId") or raw_span.get("span_id") or "").lower()
                if len(trace_id) != 32 or len(span_id) != 16:
                    continue
                status = raw_span.get("status") if isinstance(raw_span.get("status"), dict) else {}
                events = []
                for event in raw_span.get("events") or []:
                    if not isinstance(event, dict):
                        continue
                    events.append(
                        {
                            "name": str(event.get("name") or ""),
                            "time_ns": _as_int(event.get("timeUnixNano") or event.get("time_unix_nano")),
                            "attributes": _json_attributes(event.get("attributes")),
                        }
                    )
                spans.append(
                    NormalizedSpan(
                        trace_id=trace_id,
                        span_id=span_id,
                        parent_span_id=str(
                            raw_span.get("parentSpanId") or raw_span.get("parent_span_id") or ""
                        ).lower(),
                        name=str(raw_span.get("name") or "span"),
                        kind=_as_int(raw_span.get("kind")),
                        start_ns=_as_int(raw_span.get("startTimeUnixNano") or raw_span.get("start_time_unix_nano")),
                        end_ns=_as_int(raw_span.get("endTimeUnixNano") or raw_span.get("end_time_unix_nano")),
                        attributes=_json_attributes(raw_span.get("attributes")),
                        resource=resource,
                        scope=scope,
                        status_code=_as_int(status.get("code")),
                        status_message=str(status.get("message") or ""),
                        events=events,
                    )
                )
    return spans


def _proto_any_value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    if kind == "string_value":
        return value.string_value
    if kind == "bool_value":
        return bool(value.bool_value)
    if kind == "int_value":
        return int(value.int_value)
    if kind == "double_value":
        return float(value.double_value)
    if kind == "bytes_value":
        return bytes(value.bytes_value).decode("utf-8", errors="replace")
    if kind == "array_value":
        return [_proto_any_value(item) for item in value.array_value.values]
    if kind == "kvlist_value":
        return {item.key: _proto_any_value(item.value) for item in value.kvlist_value.values}
    return None


def _proto_attributes(items: Any) -> dict[str, Any]:
    return {str(item.key): _proto_any_value(item.value) for item in items}


def parse_otlp_protobuf(body: bytes) -> list[NormalizedSpan]:
    try:
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    except ImportError as exc:  # pragma: no cover - dependency is pinned in requirements
        raise ValueError("OTLP protobuf support is not installed") from exc
    message = ExportTraceServiceRequest()
    try:
        message.ParseFromString(body)
    except Exception as exc:
        raise ValueError(f"invalid OTLP protobuf payload: {exc}") from exc
    spans: list[NormalizedSpan] = []
    for resource_span in message.resource_spans:
        resource = _proto_attributes(resource_span.resource.attributes)
        for scope_span in resource_span.scope_spans:
            scope = scope_span.scope.name
            for span in scope_span.spans:
                if len(span.trace_id) != 16 or len(span.span_id) != 8:
                    continue
                spans.append(
                    NormalizedSpan(
                        trace_id=span.trace_id.hex(),
                        span_id=span.span_id.hex(),
                        parent_span_id=span.parent_span_id.hex(),
                        name=span.name or "span",
                        kind=int(span.kind),
                        start_ns=int(span.start_time_unix_nano),
                        end_ns=int(span.end_time_unix_nano),
                        attributes=_proto_attributes(span.attributes),
                        resource=resource,
                        scope=scope,
                        status_code=int(span.status.code),
                        status_message=span.status.message or "",
                        events=[
                            {
                                "name": event.name,
                                "time_ns": int(event.time_unix_nano),
                                "attributes": _proto_attributes(event.attributes),
                            }
                            for event in span.events
                        ],
                    )
                )
    return spans


def _is_tool_span(span: NormalizedSpan) -> bool:
    attrs = span.attributes
    operation = str(_first(attrs, ("gen_ai.operation.name", "openinference.span.kind", "span.kind")) or "").lower()
    if operation in {"tool", "execute_tool", "tool_call", "tool_execution"} or "tool" in operation:
        return True
    if _first(attrs, _TOOL_NAME_KEYS):
        return True
    lowered_name = span.name.lower()
    return lowered_name.startswith(("tool ", "tool.", "execute_tool", "mcp.tool"))


def _is_llm_span(span: NormalizedSpan) -> bool:
    attrs = span.attributes
    if _first(attrs, _MODEL_KEYS):
        return True
    operation = str(attrs.get("gen_ai.operation.name") or "").lower()
    if operation in {"chat", "text_completion", "generate_content", "embeddings", "embedding"}:
        return True
    return str(attrs.get("openinference.span.kind") or "").upper() in {"LLM", "EMBEDDING"}


def _span_datetime(ns: int) -> datetime:
    if ns <= 0:
        return utcnow()
    return datetime.fromtimestamp(ns / 1_000_000_000, UTC).replace(tzinfo=None)


def _trace_session(spans: list[NormalizedSpan]) -> str:
    for span in spans:
        value = _first(span.attributes, _SESSION_KEYS) or _first(span.resource, _SESSION_KEYS)
        if value:
            return str(value)[:120]
    return f"otlp-{spans[0].trace_id[:16]}"


def _trace_input(span: NormalizedSpan) -> Any:
    return _first(span.attributes, _INPUT_KEYS)


def _trace_output(span: NormalizedSpan) -> Any:
    return _first(span.attributes, _OUTPUT_KEYS)


def _trace_status(span: NormalizedSpan) -> tuple[str, str]:
    if span.status_code == 2:
        return "error", span.status_message or str(span.attributes.get("error.message") or "")
    error = span.attributes.get("error.message") or span.attributes.get("exception.message")
    if error:
        return "error", str(error)
    return "success", ""


def _request_payload(input_value: Any) -> dict[str, Any]:
    parsed = _jsonish(input_value)
    if isinstance(parsed, list):
        return {"messages": parsed}
    if isinstance(parsed, dict):
        return {"messages": parsed.get("messages", parsed)}
    if isinstance(input_value, str) and input_value:
        return {"messages": [{"role": "user", "content": input_value}]}
    return {}


def _response_payload(output_value: Any) -> dict[str, Any] | None:
    parsed = _jsonish(output_value)
    if isinstance(parsed, dict):
        return parsed
    text = _text(output_value)
    return {"role": "assistant", "content": text} if text else None


def _trace_values(span: NormalizedSpan, spans: list[NormalizedSpan], workspace_id: str) -> dict[str, Any]:
    attrs = span.attributes
    requested_model = _text(_first(attrs, _REQUEST_MODEL_KEYS)) or _text(_first(attrs, _RESPONSE_MODEL_KEYS))
    model = _text(_first(attrs, _RESPONSE_MODEL_KEYS)) or requested_model or span.name or "otlp"
    provider = _text(_first(attrs, _PROVIDER_KEYS)) or str(span.resource.get("service.name") or "otlp")
    prompt_tokens = _as_int(_first(attrs, _PROMPT_TOKEN_KEYS))
    completion_tokens = _as_int(_first(attrs, _COMPLETION_TOKEN_KEYS))
    total_tokens = _as_int(_first(attrs, _TOTAL_TOKEN_KEYS)) or prompt_tokens + completion_tokens
    status, error = _trace_status(span)
    latency_ms = max(0, (span.end_ns - span.start_ns) // 1_000_000) if span.end_ns > span.start_ns else None
    tool_spans = [item for item in spans if _is_tool_span(item)]
    input_value = _trace_input(span)
    output_value = _trace_output(span)
    metadata = {
        "otlp_trace_id": span.trace_id,
        "otlp_span_id": span.span_id,
        "otlp_parent_span_id": span.parent_span_id,
        "otlp_span_name": span.name,
        "otlp_span_kind": span.kind,
        "otlp_service": span.resource.get("service.name"),
        "otlp_scope": span.scope,
        "otlp_resource": span.resource,
        "otlp_attributes": span.attributes,
        "otlp_events": span.events,
    }
    return {
        "workspace_id": workspace_id,
        "session_id": _trace_session(spans),
        "user_id": (str(_first(attrs, _USER_KEYS))[:120] if _first(attrs, _USER_KEYS) else None),
        "provider_name": provider[:80],
        "requested_model": (requested_model or model)[:160],
        "model": model[:160],
        "endpoint": "/v1/traces",
        "source": "otlp",
        "status": status,
        "http_status": _as_int(attrs.get("http.response.status_code")) or None,
        "streamed": _as_bool(attrs.get("gen_ai.request.stream") or attrs.get("modelguard.streamed")),
        "latency_ms": latency_ms,
        "first_token_ms": _as_int(
            attrs.get("gen_ai.server.time_to_first_token") or attrs.get("modelguard.first_token.ms")
        )
        or None,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "tokens_estimated": False,
        "cost_usd": _as_float(
            attrs.get("gen_ai.usage.cost") or attrs.get("langfuse.observation.cost") or attrs.get("llm.cost.total")
        ),
        "tool_call_count": len(tool_spans),
        "request_json": _request_payload(input_value),
        "response_message": _response_payload(output_value),
        "response_text": _text(output_value) or None,
        "error": error or None,
        "client": str(span.resource.get("service.name") or span.scope or "otlp")[:200],
        "metadata_json": metadata,
        "created_at": _span_datetime(span.start_ns),
    }


def _record_tool_event(
    db: Session,
    span: NormalizedSpan,
    session_id: str,
    result: OtlpIngestResult,
) -> None:
    tool_name = _text(_first(span.attributes, _TOOL_NAME_KEYS)) or span.name
    if not tool_name:
        return
    idempotency_key = f"otlp:{span.trace_id}:{span.span_id}"
    existing = db.scalar(
        select(AuditEvent)
        .where(AuditEvent.session_id == session_id, AuditEvent.idempotency_key == idempotency_key)
        .limit(1)
    )
    if existing:
        result.events_deduped += 1
        return
    arguments = _first(span.attributes, _TOOL_ARGUMENT_KEYS)
    output = _first(span.attributes, _TOOL_RESULT_KEYS)
    status, error = _trace_status(span)
    event_type = "tool.failed" if status == "error" else "tool.executed"
    detail = {
        "tool": tool_name,
        "arguments": _jsonish(arguments),
        "result": _jsonish(output),
        "error": error or None,
        "otel_trace_id": span.trace_id,
        "otel_span_id": span.span_id,
        "otel_service": span.resource.get("service.name"),
    }
    ingest_event(
        db,
        session_id=session_id,
        event_type=event_type,
        ts=_span_datetime(span.start_ns),
        source="otlp",
        actor=str(span.resource.get("service.name") or "otlp")[:120],
        target=str(tool_name)[:500],
        detail=detail,
        idempotency_key=idempotency_key,
        notify=False,
        apply_kill_switch=False,
    )
    result.events_created += 1


def ingest_otlp_spans(
    factory: sessionmaker[Session],
    settings: Settings,
    spans: list[NormalizedSpan],
    *,
    workspace_id: str = "ws_default",
) -> OtlpIngestResult:
    result = OtlpIngestResult(accepted_spans=len(spans))
    if not spans:
        return result
    grouped: dict[str, list[NormalizedSpan]] = {}
    for span in spans:
        grouped.setdefault(span.trace_id, []).append(span)

    export_enqueued = False
    with factory() as db:
        for trace_spans in grouped.values():
            session_id = _trace_session(trace_spans)
            for span in trace_spans:
                if _is_tool_span(span):
                    _record_tool_event(db, span, session_id, result)

            llm_spans = [span for span in trace_spans if _is_llm_span(span)]
            if not llm_spans:
                roots = [span for span in trace_spans if not span.parent_span_id]
                llm_spans = [roots[0] if roots else trace_spans[0]]
            for span in llm_spans:
                external_id = f"{span.trace_id}:{span.span_id}"
                exists = db.scalar(
                    select(IntegrationRecord).where(
                        IntegrationRecord.source == "otlp",
                        IntegrationRecord.external_id == external_id,
                    )
                )
                if exists:
                    result.traces_deduped += 1
                    continue
                values = _trace_values(span, trace_spans, workspace_id)
                trace = Trace(id=new_id("trc"), **values)
                db.add(trace)
                db.add(
                    IntegrationRecord(
                        id=new_id("int"),
                        source="otlp",
                        external_id=external_id,
                        trace_id=trace.id,
                    )
                )
                export_enqueued = enqueue_trace_export(db, settings, trace) is not None or export_enqueued
                result.traces_created += 1
                result.trace_ids.append(trace.id)
        db.commit()

    if export_enqueued:
        kick_exporters()
    if result.events_created:
        kick_dispatchers()
    return result
