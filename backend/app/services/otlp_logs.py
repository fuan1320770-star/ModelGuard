"""Inbound OTLP log ingestion.

Accepts OTLP JSON and protobuf ``ExportLogsServiceRequest`` payloads. Tool log
records become ``tool.executed`` / ``tool.failed`` audit events, everything else is
kept as a ``log.record`` audit event with the original severity and resource so any
OpenTelemetry log pipeline can feed ModelGuard's audit stream.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import AuditEvent, IntegrationRecord, utcnow
from .audit_service import ingest_event
from .notifications import kick_dispatchers
from .otlp_ingest import (
    _SESSION_KEYS,
    _TOOL_ARGUMENT_KEYS,
    _TOOL_NAME_KEYS,
    _TOOL_RESULT_KEYS,
    _as_int,
    _first,
    _json_any_value,
    _json_attributes,
    _json_get,
    _jsonish,
    _proto_any_value,
    _proto_attributes,
    _span_datetime,
    _text,
)

_SOURCE = "otlp_logs"
_EVENT_SOURCE = "otlp"
_EVENT_NAME_KEYS = ("event.name", "gen_ai.event.name", "otel.event.name")
_TOOL_EVENT_NAMES = {
    "gen_ai.tool.message",
    "gen_ai.tool.call",
    "gen_ai.execute_tool",
    "tool.message",
    "tool.call",
    "tool.executed",
    "tool.failed",
}
_ERROR_MESSAGE_KEYS = ("error.message", "exception.message", "error.type", "exception.type")


@dataclass
class NormalizedLogRecord:
    trace_id: str
    span_id: str
    time_ns: int
    severity_number: int
    severity_text: str
    body: Any
    attributes: dict[str, Any]
    resource: dict[str, Any]
    scope: str


@dataclass
class OtlpLogsIngestResult:
    accepted_records: int = 0
    events_created: int = 0
    events_deduped: int = 0
    session_ids: list[str] = field(default_factory=list)
    error_message: str = ""


def _resolve_body(value: Any) -> Any:
    if isinstance(value, dict) and any(
        key in value for key in ("stringValue", "kvlistValue", "arrayValue", "intValue", "doubleValue", "boolValue")
    ):
        return _json_any_value(value)
    return value


def parse_otlp_logs_json(payload: Any) -> list[NormalizedLogRecord]:
    if not isinstance(payload, dict):
        raise ValueError("OTLP JSON body must be an object")
    resource_logs = _json_get(payload, "resourceLogs", "resource_logs")
    if resource_logs is None:
        raise ValueError("OTLP JSON body is missing resourceLogs")
    if not isinstance(resource_logs, list):
        raise ValueError("resourceLogs must be an array")
    records: list[NormalizedLogRecord] = []
    for resource_log in resource_logs:
        if not isinstance(resource_log, dict):
            continue
        resource = _json_attributes(
            (resource_log.get("resource") or {}).get("attributes")
            if isinstance(resource_log.get("resource"), dict)
            else []
        )
        for scope_log in _json_get(resource_log, "scopeLogs", "scope_logs") or []:
            if not isinstance(scope_log, dict):
                continue
            scope_value = scope_log.get("scope")
            scope = str(scope_value.get("name") or "") if isinstance(scope_value, dict) else ""
            for raw in _json_get(scope_log, "logRecords", "log_records") or []:
                if not isinstance(raw, dict):
                    continue
                records.append(
                    NormalizedLogRecord(
                        trace_id=str(raw.get("traceId") or raw.get("trace_id") or "").lower(),
                        span_id=str(raw.get("spanId") or raw.get("span_id") or "").lower(),
                        time_ns=_as_int(
                            raw.get("timeUnixNano")
                            or raw.get("time_unix_nano")
                            or raw.get("observedTimeUnixNano")
                            or raw.get("observed_time_unix_nano")
                        ),
                        severity_number=_as_int(raw.get("severityNumber") or raw.get("severity_number")),
                        severity_text=str(raw.get("severityText") or raw.get("severity_text") or ""),
                        body=_resolve_body(raw.get("body")),
                        attributes=_json_attributes(raw.get("attributes")),
                        resource=resource,
                        scope=scope,
                    )
                )
    return records


def parse_otlp_logs_protobuf(body: bytes) -> list[NormalizedLogRecord]:
    try:
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    except ImportError as exc:  # pragma: no cover - dependency is pinned in requirements
        raise ValueError("OTLP protobuf support is not installed") from exc
    message = ExportLogsServiceRequest()
    try:
        message.ParseFromString(body)
    except Exception as exc:
        raise ValueError(f"invalid OTLP protobuf payload: {exc}") from exc
    records: list[NormalizedLogRecord] = []
    for resource_log in message.resource_logs:
        resource = _proto_attributes(resource_log.resource.attributes)
        for scope_log in resource_log.scope_logs:
            scope = scope_log.scope.name
            for record in scope_log.log_records:
                body_value = None
                if record.HasField("body"):
                    body_value = _proto_any_value(record.body)
                records.append(
                    NormalizedLogRecord(
                        trace_id=record.trace_id.hex(),
                        span_id=record.span_id.hex(),
                        time_ns=int(record.time_unix_nano or record.observed_time_unix_nano),
                        severity_number=int(record.severity_number),
                        severity_text=record.severity_text or "",
                        body=body_value,
                        attributes=_proto_attributes(record.attributes),
                        resource=resource,
                        scope=scope,
                    )
                )
    return records


def _severity(record: NormalizedLogRecord) -> tuple[str, bool]:
    text = record.severity_text.strip().lower()
    number = record.severity_number
    is_error = number >= 17 or "error" in text or "fatal" in text or "critical" in text
    if number >= 21 or text.startswith(("fatal", "critical")):
        return "critical", True
    if number >= 17 or "error" in text:
        return "high", True
    if number >= 13 or "warn" in text:
        return "medium", False
    return "info", is_error


def _event_name(record: NormalizedLogRecord) -> str:
    value = _first(record.attributes, _EVENT_NAME_KEYS)
    if value:
        return str(value)
    if isinstance(record.body, dict):
        for key in ("event", "event_name", "name", "type"):
            if record.body.get(key):
                return str(record.body[key])
    return ""


def _is_tool_record(record: NormalizedLogRecord) -> bool:
    if _first(record.attributes, _TOOL_NAME_KEYS):
        return True
    name = _event_name(record).lower()
    if name in _TOOL_EVENT_NAMES or "tool" in name:
        return True
    operation = str(record.attributes.get("gen_ai.operation.name") or "").lower()
    return "tool" in operation


def _session_id(record: NormalizedLogRecord) -> str:
    value = _first(record.attributes, _SESSION_KEYS) or _first(record.resource, _SESSION_KEYS)
    if value:
        return str(value)[:120]
    if record.trace_id:
        return f"otlp-{record.trace_id[:16]}"
    service = str(record.resource.get("service.name") or "").strip()
    return f"otlp-logs-{service[:48]}" if service else "otlp-logs"


def _digest(record: NormalizedLogRecord) -> str:
    material = json.dumps(
        {
            "trace_id": record.trace_id,
            "span_id": record.span_id,
            "time_ns": record.time_ns,
            "severity": [record.severity_number, record.severity_text],
            "body": record.body,
            "attributes": record.attributes,
            "resource": record.resource,
            "scope": record.scope,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha1(material.encode("utf-8")).hexdigest()


def _record_event(
    db: Session,
    record: NormalizedLogRecord,
    result: OtlpLogsIngestResult,
) -> None:
    digest = _digest(record)
    external_id = f"log:{digest}"
    if db.scalar(
        select(IntegrationRecord).where(
            IntegrationRecord.source == _SOURCE,
            IntegrationRecord.external_id == external_id,
        )
    ):
        result.events_deduped += 1
        return

    session_id = _session_id(record)
    severity, errorish = _severity(record)
    event_name = _event_name(record)
    is_tool = _is_tool_record(record)
    if is_tool:
        tool_name = _text(_first(record.attributes, _TOOL_NAME_KEYS)) or event_name or "tool"
        event_type = "tool.failed" if errorish else "tool.executed"
        target = tool_name[:500]
        detail = {
            "tool": tool_name,
            "arguments": _jsonish(_first(record.attributes, _TOOL_ARGUMENT_KEYS)),
            "result": _jsonish(_first(record.attributes, _TOOL_RESULT_KEYS)),
            "error": (_text(_first(record.attributes, _ERROR_MESSAGE_KEYS)) or None),
        }
    else:
        event_type = "log.record"
        target = (event_name or record.scope or _text(record.body))[:500]
        detail = {
            "body": _jsonish(record.body) if isinstance(record.body, str) else record.body,
            "event_name": event_name or None,
        }

    detail.update(
        {
            "signal": "logs",
            "severity_number": record.severity_number,
            "severity_text": record.severity_text,
            "otel_trace_id": record.trace_id or None,
            "otel_span_id": record.span_id or None,
            "otel_service": record.resource.get("service.name"),
            "otel_scope": record.scope or None,
            "resource": record.resource,
            "attributes": record.attributes,
        }
    )
    idempotency_key = f"otlp-log:{digest}"[:160]
    existing_event = db.scalar(
        select(AuditEvent)
        .where(AuditEvent.session_id == session_id, AuditEvent.idempotency_key == idempotency_key)
        .limit(1)
    )
    if existing_event:
        result.events_deduped += 1
        return

    ingest_event(
        db,
        session_id=session_id,
        event_type=event_type,
        ts=_span_datetime(record.time_ns) if record.time_ns else utcnow(),
        source=_EVENT_SOURCE,
        actor=str(record.resource.get("service.name") or record.scope or "otlp")[:120],
        target=target or None,
        detail=detail,
        severity=severity,
        idempotency_key=idempotency_key,
        notify=False,
        apply_kill_switch=False,
    )
    db.add(
        IntegrationRecord(
            id=new_id("int"),
            source=_SOURCE,
            external_id=external_id,
        )
    )
    result.events_created += 1
    if session_id not in result.session_ids:
        result.session_ids.append(session_id)


def ingest_otlp_logs(
    factory: sessionmaker[Session],
    settings: Settings,
    records: list[NormalizedLogRecord],
    *,
    workspace_id: str = "ws_default",
) -> OtlpLogsIngestResult:
    result = OtlpLogsIngestResult(accepted_records=len(records))
    if not records:
        return result
    with factory() as db:
        for record in records:
            _record_event(db, record, result)
        db.commit()
    if result.events_created:
        kick_dispatchers()
    return result
