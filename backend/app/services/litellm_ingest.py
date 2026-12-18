"""Ingest LiteLLM ``StandardLoggingPayload`` records as ModelGuard traces.

LiteLLM callbacks can POST each request/response payload (single object or a list)
to ``POST /api/integrations/litellm/logs``. The adapter normalizes both the
standard logging payload shape and simpler callback dicts, records a trace with
``source="litellm"`` so it appears in traces, sessions and overview stats, then
routes it through the same OTLP exporter and error-notification pipeline as
gateway traffic.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import IntegrationRecord, Provider, Trace, utcnow
from . import mock_model
from .notifications import emit_trace_error
from .telemetry_export import enqueue_trace_export, kick_exporters

FAILURE_STATUSES = {"failure", "failed", "error"}


@dataclass
class IngestResult:
    trace_id: str
    created: bool
    status: str


def _parse_ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC).replace(tzinfo=None)
        return value
    if isinstance(value, int | float):
        seconds = float(value) / 1000.0 if abs(float(value)) > 1e11 else float(value)
        return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None)
    if isinstance(value, str):
        raw = value.strip()
        try:
            return _parse_ts(float(raw))
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed
    return None


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _extract_output(response: Any) -> tuple[str, list[dict[str, Any]], dict[str, int]]:
    """Pull assistant text, tool calls and usage from LiteLLM's response field."""
    text = ""
    tool_calls: list[dict[str, Any]] = []
    usage: dict[str, int] = {}
    body: dict[str, Any] = response if isinstance(response, dict) else {}
    if isinstance(response, str):
        text = response
    elif isinstance(response, list):
        text = "\n".join(str(item) for item in response)
    elif body:
        choices = body.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            if isinstance(message, dict):
                text = _message_text(message.get("content"))
                raw_calls = message.get("tool_calls") or []
                if isinstance(raw_calls, list):
                    tool_calls = [call for call in raw_calls if isinstance(call, dict)]
            elif "text" in choices[0]:
                text = str(choices[0].get("text") or "")
        elif "message" in body and isinstance(body["message"], dict):
            text = _message_text(body["message"].get("content"))
            tool_calls = [call for call in body["message"].get("tool_calls") or [] if isinstance(call, dict)]
        elif "content" in body:
            text = _message_text(body.get("content"))
        elif body.get("error"):
            text = ""
        else:
            text = json.dumps(body, ensure_ascii=False)
        raw_usage = body.get("usage")
        if isinstance(raw_usage, dict):
            usage = {
                "prompt_tokens": int(raw_usage.get("prompt_tokens") or 0),
                "completion_tokens": int(raw_usage.get("completion_tokens") or 0),
                "total_tokens": int(raw_usage.get("total_tokens") or 0),
            }
    return text, tool_calls, usage


def _first_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _normalize_messages(payload: dict[str, Any], metadata: dict[str, Any]) -> list[Any]:
    messages = payload.get("messages") or metadata.get("messages")
    if isinstance(messages, list):
        return messages
    prompt = payload.get("prompt")
    if isinstance(prompt, str) and prompt:
        return [{"role": "user", "content": prompt}]
    if isinstance(prompt, list):
        return prompt
    return []


def normalize_litellm_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Flatten LiteLLM StandardLoggingPayload / simple callback dicts into trace fields."""
    if not isinstance(payload, dict):
        raise ValueError("LiteLLM log payload must be a JSON object")
    if isinstance(payload.get("standard_logging_object"), dict):
        payload = payload["standard_logging_object"]

    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    raw_headers = metadata.get("headers") if isinstance(metadata.get("headers"), dict) else {}
    headers = {str(key).lower(): str(value) for key, value in raw_headers.items()}

    messages = _normalize_messages(payload, metadata)
    response = payload.get("response")
    if response is None:
        response = payload.get("response_text") or payload.get("output") or payload.get("completion")
    text, tool_calls, response_usage = _extract_output(response)

    error = _first_str(
        payload.get("exception"),
        payload.get("error_str"),
        payload.get("error"),
        payload.get("traceback"),
        metadata.get("error"),
    )
    if isinstance(payload.get("exception"), BaseException):
        error = _first_str(str(payload["exception"])) or error
    raw_status = str(payload.get("status") or "").lower()
    status = "error" if error or raw_status in FAILURE_STATUSES else "success"

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    usage = usage or (payload.get("usage_object") if isinstance(payload.get("usage_object"), dict) else {})
    prompt_tokens = _int_or_none(payload.get("prompt_tokens")) or _int_or_none(usage.get("prompt_tokens")) or 0
    completion_tokens = (
        _int_or_none(payload.get("completion_tokens")) or _int_or_none(usage.get("completion_tokens")) or 0
    )
    total_tokens = _int_or_none(payload.get("total_tokens")) or _int_or_none(usage.get("total_tokens")) or 0
    if not prompt_tokens and not completion_tokens and not total_tokens and response_usage:
        prompt_tokens = response_usage.get("prompt_tokens", 0)
        completion_tokens = response_usage.get("completion_tokens", 0)
        total_tokens = response_usage.get("total_tokens", 0)
    reported_usage = bool(total_tokens or prompt_tokens or completion_tokens)
    if not total_tokens:
        prompt_tokens = prompt_tokens or mock_model.estimate_tokens(json.dumps(messages, ensure_ascii=False))
        completion_tokens = completion_tokens or mock_model.estimate_tokens(
            text + json.dumps(tool_calls, ensure_ascii=False)
        )
        total_tokens = prompt_tokens + completion_tokens
    elif not prompt_tokens and not completion_tokens:
        prompt_tokens = mock_model.estimate_tokens(json.dumps(messages, ensure_ascii=False))
        completion_tokens = max(0, total_tokens - prompt_tokens)

    started = _parse_ts(
        payload.get("startTime") or payload.get("start_time") or metadata.get("startTime") or payload.get("created_at")
    )
    ended = _parse_ts(payload.get("endTime") or payload.get("end_time") or metadata.get("endTime"))
    latency_ms = _int_or_none(payload.get("latency_ms")) or _int_or_none(metadata.get("latency_ms"))
    if latency_ms is None and started and ended:
        latency_ms = max(0, int((ended - started).total_seconds() * 1000))
    if latency_ms is None:
        latency_ms = 0
    created_at = started or ended or utcnow()

    requested_model = _first_str(payload.get("model_group"), payload.get("model"), metadata.get("model_group"))
    model = _first_str(payload.get("model"), requested_model) or "unknown"
    requested_model = requested_model or model
    provider_name = (
        _first_str(payload.get("custom_llm_provider"), metadata.get("custom_llm_provider"), payload.get("provider"))
        or "litellm"
    )

    session_id = _first_str(
        metadata.get("session_id"),
        payload.get("litellm_session_id"),
        headers.get("x-modelguard-session"),
        payload.get("session_id"),
        payload.get("litellm_trace_id"),
        metadata.get("trace_id"),
    )
    client = _first_str(
        metadata.get("user_api_key_alias"),
        metadata.get("user_api_key_user_id"),
        payload.get("user"),
        metadata.get("end_user_id"),
        payload.get("end_user"),
    )
    external_id = _first_str(
        payload.get("litellm_call_id"),
        metadata.get("litellm_call_id"),
        payload.get("id"),
        payload.get("call_id"),
    )
    http_status = _int_or_none(metadata.get("status_code") or payload.get("status_code") or metadata.get("http_status"))
    streamed = bool(payload.get("stream") or metadata.get("stream"))
    call_type = _first_str(payload.get("call_type")) or "completion"
    try:
        cost = float(payload.get("response_cost") if payload.get("response_cost") is not None else 0.0)
    except (TypeError, ValueError):
        cost = 0.0

    request_json: dict[str, Any] = {"model": requested_model, "messages": messages}
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        request_json["tools"] = tools

    response_message: dict[str, Any] = {"role": "assistant", "content": text}
    if tool_calls:
        response_message["tool_calls"] = tool_calls

    return {
        "requested_model": requested_model,
        "model": model,
        "provider_name": provider_name,
        "status": status,
        "http_status": http_status,
        "streamed": streamed,
        "latency_ms": latency_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "tokens_estimated": not reported_usage,
        "cost_usd": cost,
        "tool_call_count": len(tool_calls),
        "request_json": request_json,
        "response_text": text,
        "response_message": response_message,
        "error": error,
        "session_id": session_id,
        "client": client,
        "created_at": created_at,
        "external_id": external_id,
        "endpoint": f"/litellm/{call_type}",
        "metadata": {
            "source": "litellm",
            "litellm_call_id": external_id,
            "model_group": payload.get("model_group"),
            "api_base": payload.get("api_base"),
            "cache_hit": payload.get("cache_hit"),
            "call_type": call_type,
        },
    }


def ingest_litellm_log(factory: sessionmaker[Session], settings: Settings, payload: dict[str, Any]) -> IngestResult:
    data = normalize_litellm_payload(payload)
    trace_id = new_id("trc")
    external_id = data["external_id"]
    provider_id: str | None = None
    cost = float(data["cost_usd"] or 0.0)
    export_enqueued = False

    with factory() as db:
        if external_id:
            existing = db.scalar(
                select(IntegrationRecord).where(
                    IntegrationRecord.source == "litellm",
                    IntegrationRecord.external_id == external_id,
                )
            )
            if existing and existing.trace_id:
                return IngestResult(existing.trace_id, False, "duplicate")

        provider = db.scalar(select(Provider).where(Provider.name == data["provider_name"]))
        if provider:
            provider_id = provider.id
            if not cost:
                cost = round(
                    (data["prompt_tokens"] / 1_000_000) * (provider.input_cost_per_1m or 0)
                    + (data["completion_tokens"] / 1_000_000) * (provider.output_cost_per_1m or 0),
                    8,
                )

        trace = Trace(
            id=trace_id,
            provider_id=provider_id,
            provider_name=data["provider_name"],
            requested_model=data["requested_model"],
            model=data["model"],
            endpoint=data["endpoint"],
            source="litellm",
            status=data["status"],
            http_status=data["http_status"],
            streamed=data["streamed"],
            latency_ms=data["latency_ms"],
            prompt_tokens=data["prompt_tokens"],
            completion_tokens=data["completion_tokens"],
            total_tokens=data["total_tokens"],
            tokens_estimated=data["tokens_estimated"],
            cost_usd=cost,
            tool_call_count=data["tool_call_count"],
            request_json=data["request_json"],
            response_message=data["response_message"],
            response_text=data["response_text"],
            error=data["error"],
            client=data["client"],
            session_id=data["session_id"],
            metadata_json=data["metadata"],
            created_at=data["created_at"],
        )
        db.add(trace)
        if external_id:
            db.add(
                IntegrationRecord(
                    id=new_id("int"),
                    source="litellm",
                    external_id=external_id,
                    trace_id=trace_id,
                )
            )
        export_enqueued = enqueue_trace_export(db, settings, trace) is not None
        db.commit()

    if export_enqueued:
        kick_exporters()
    if data["status"] == "error":
        emit_trace_error(
            factory,
            settings,
            trace_id=trace_id,
            model=data["model"],
            requested_model=data["requested_model"],
            provider_name=data["provider_name"],
            http_status=data["http_status"],
            error=data["error"],
            source="litellm",
            session_id=data["session_id"],
        )
    return IngestResult(trace_id, True, data["status"])


def ingest_litellm_batch(
    factory: sessionmaker[Session], settings: Settings, payloads: list[dict[str, Any]]
) -> dict[str, Any]:
    results = [ingest_litellm_log(factory, settings, payload) for payload in payloads]
    return {
        "ingested": sum(1 for item in results if item.created),
        "deduped": sum(1 for item in results if not item.created),
        "trace_ids": [item.trace_id for item in results],
    }
