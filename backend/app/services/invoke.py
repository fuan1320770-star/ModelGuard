from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from ..config import Settings
from ..ids import new_id
from ..models import Provider, Trace, utcnow
from ..security import decrypt_secret
from . import mock_model
from .anthropic_adapter import (
    anthropic_headers,
    anthropic_messages_url,
    anthropic_response_to_openai,
    openai_to_anthropic_payload,
)
from .notifications import emit_trace_error, kick_dispatchers
from .prompt_routing import record_injection_usage
from .provider_view import ProviderView, as_provider_view
from .telemetry_export import enqueue_trace_export, kick_exporters
from .tool_policy import evaluate_gateway_tool_calls
from .upstream_http import client_for_url


class ProviderNotFound(LookupError):
    pass


@dataclass
class Invocation:
    status_code: int
    body: dict[str, Any]
    trace_id: str
    provider: ProviderView
    model: str
    error: str | None = None
    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)


def resolve_provider(
    db: Session,
    model: str,
    *,
    provider_id: str | None = None,
    mock_fallback: bool = False,
) -> tuple[Provider, str]:
    """Return (provider, upstream_model). Model can be 'provider-name/model'."""
    if provider_id:
        provider = db.get(Provider, provider_id)
        if not provider or not provider.enabled:
            raise ProviderNotFound("Provider is missing or disabled")
        return provider, model

    providers = list(
        db.scalars(select(Provider).where(Provider.enabled.is_(True)).order_by(Provider.created_at, Provider.id))
    )
    if "/" in model:
        prefix, remainder = model.split("/", 1)
        for provider in providers:
            if provider.name == prefix and remainder:
                return provider, remainder

    for provider in providers:
        if provider.kind != "mock" and model in (provider.models or []):
            return provider, model
    for provider in providers:
        if provider.kind == "mock" and model in (provider.models or []):
            return provider, model

    # Pass-through is explicit per provider; never infer it from "only one provider exists".
    for provider in providers:
        if provider.kind != "mock" and bool((provider.options or {}).get("accept_any_model")):
            return provider, model

    if mock_fallback:
        mock = next((provider for provider in providers if provider.kind == "mock"), None)
        if mock:
            upstream = mock.models[0] if mock.models else model
            return mock, upstream

    raise ProviderNotFound(
        f"No provider is configured to serve model '{model}'. Declare the model on a provider, "
        f"use 'provider-name/{model}', or enable 'accept_any_model' on a pass-through provider."
    )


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
    return "" if content is None else str(content)


def extract_response(body: dict[str, Any]) -> tuple[str, list[dict[str, Any]], dict[str, int]]:
    choices = body.get("choices") or []
    text = ""
    tool_calls: list[dict[str, Any]] = []
    if choices:
        message = choices[0].get("message") or {}
        text = _message_text(message.get("content"))
        tool_calls = message.get("tool_calls") or []
    usage = body.get("usage") or {}
    tokens = {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
    }
    if not tokens["total_tokens"]:
        tokens["prompt_tokens"] = mock_model.estimate_tokens(json.dumps(body.get("messages") or {}))
    return text, tool_calls, tokens


def _estimate_usage(payload: dict[str, Any], text: str, tool_calls: list[dict[str, Any]]) -> dict[str, int]:
    prompt = mock_model.estimate_tokens(
        json.dumps(payload.get("messages") or []) + json.dumps(payload.get("tools") or [])
    )
    completion = mock_model.estimate_tokens(text + json.dumps(tool_calls or []))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def compute_cost(provider: Provider | ProviderView, prompt_tokens: int, completion_tokens: int) -> float:
    cost = (prompt_tokens / 1_000_000) * (provider.input_cost_per_1m or 0)
    cost += (completion_tokens / 1_000_000) * (provider.output_cost_per_1m or 0)
    return round(cost, 8)


def create_trace_row(
    session_factory: sessionmaker[Session],
    *,
    provider: ProviderView,
    requested_model: str,
    upstream_model: str,
    payload: dict[str, Any],
    session_id: str | None,
    source: str,
    source_meta: dict[str, Any] | None,
    client: str | None,
    streamed: bool,
    user_id: str | None = None,
    api_key_name: str | None = None,
    endpoint: str = "/v1/chat/completions",
    created_at=None,
    prompt_injection: dict[str, Any] | None = None,
) -> str:
    trace_id = new_id("trc")
    with session_factory() as db:
        trace = Trace(
            id=trace_id,
            provider_id=provider.id,
            provider_name=provider.name,
            requested_model=requested_model,
            model=upstream_model,
            endpoint=endpoint,
            source=source,
            status="running",
            streamed=streamed,
            request_json=_compact_request(payload),
            client=client,
            session_id=session_id,
            user_id=user_id,
            api_key_name=api_key_name,
            metadata_json={"source": source, **(source_meta or {})},
            created_at=created_at or utcnow(),
        )
        if prompt_injection:
            for field_name, value in (prompt_injection.get("trace_fields") or {}).items():
                setattr(trace, field_name, value)
        db.add(trace)
        db.flush()
        if prompt_injection:
            record_injection_usage(db, prompt_injection, trace_id=trace_id, session_id=session_id)
        db.commit()
    return trace_id


def _compact_request(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep the full conversation but drop streaming-only noise."""
    data = {key: value for key, value in payload.items() if key not in {"stream_options"}}
    return data


def finalize_trace(
    session_factory: sessionmaker[Session],
    trace_id: str,
    *,
    status: str,
    http_status: int | None,
    latency_ms: int,
    first_token_ms: int | None,
    text: str,
    tool_calls: list[dict[str, Any]],
    usage: dict[str, int],
    provider: ProviderView,
    error: str | None = None,
    response_message: dict[str, Any] | None = None,
    settings: Settings | None = None,
    notify_events: bool = True,
) -> None:
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    error_event: dict[str, Any] | None = None
    export_enqueued = False
    tool_gate_events = False
    with session_factory() as db:
        trace = db.get(Trace, trace_id)
        if not trace:
            return
        trace.status = status
        trace.http_status = http_status
        trace.latency_ms = latency_ms
        trace.first_token_ms = first_token_ms
        trace.prompt_tokens = prompt_tokens
        trace.completion_tokens = completion_tokens
        trace.total_tokens = total_tokens
        trace.tokens_estimated = not bool(usage.get("_reported"))
        trace.cost_usd = compute_cost(provider, prompt_tokens, completion_tokens)
        trace.tool_call_count = len(tool_calls or [])
        trace.response_text = text
        trace.response_message = response_message or {
            "role": "assistant",
            "content": text,
            "tool_calls": tool_calls or None,
        }
        trace.error = error
        if settings is not None and tool_calls and settings.tool_gate_enabled and trace.source == "gateway":
            gate_summary = evaluate_gateway_tool_calls(
                session_factory,
                db,
                settings,
                trace=trace,
                tool_calls=tool_calls,
                notify=notify_events,
            )
            if gate_summary:
                metadata = dict(trace.metadata_json or {})
                metadata["tool_gate"] = gate_summary
                trace.metadata_json = metadata
                tool_gate_events = notify_events and (
                    gate_summary["blocked"] > 0 or gate_summary["pending_approvals"] > 0
                )
        if settings is not None:
            export_enqueued = enqueue_trace_export(db, settings, trace) is not None
        db.commit()
        if settings is not None and status == "error":
            error_event = {
                "model": trace.model,
                "requested_model": trace.requested_model,
                "provider_name": trace.provider_name or provider.name,
                "source": trace.source,
                "session_id": trace.session_id,
                "http_status": http_status,
                "error": error,
            }

    if export_enqueued:
        kick_exporters()
    if tool_gate_events:
        kick_dispatchers()

    if settings is not None and error_event is not None:
        emit_trace_error(
            session_factory,
            settings,
            trace_id=trace_id,
            model=error_event["model"],
            requested_model=error_event["requested_model"],
            provider_name=error_event["provider_name"],
            http_status=error_event["http_status"],
            error=error_event["error"],
            source=error_event["source"],
            session_id=error_event["session_id"],
        )


def record_completed_trace(
    session_factory: sessionmaker[Session],
    *,
    trace_id: str,
    provider: ProviderView,
    requested_model: str,
    upstream_model: str,
    payload: dict[str, Any],
    session_id: str | None,
    source: str,
    source_meta: dict[str, Any] | None,
    client: str | None,
    streamed: bool,
    status: str,
    http_status: int | None,
    latency_ms: int,
    first_token_ms: int | None,
    text: str,
    tool_calls: list[dict[str, Any]],
    usage: dict[str, int],
    error: str | None = None,
    response_message: dict[str, Any] | None = None,
    user_id: str | None = None,
    api_key_name: str | None = None,
    endpoint: str = "/v1/chat/completions",
    created_at=None,
    prompt_injection: dict[str, Any] | None = None,
    settings: Settings | None = None,
    notify_events: bool = True,
) -> None:
    """Persist a completed non-streaming trace in a single short transaction."""
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    error_event: dict[str, Any] | None = None
    export_enqueued = False
    tool_gate_events = False
    with session_factory() as db:
        trace = Trace(
            id=trace_id,
            provider_id=provider.id,
            provider_name=provider.name,
            requested_model=requested_model,
            model=upstream_model,
            endpoint=endpoint,
            source=source,
            status=status,
            http_status=http_status,
            latency_ms=latency_ms,
            first_token_ms=first_token_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            tokens_estimated=not bool(usage.get("_reported")),
            cost_usd=compute_cost(provider, prompt_tokens, completion_tokens),
            tool_call_count=len(tool_calls or []),
            streamed=streamed,
            request_json=_compact_request(payload),
            response_text=text,
            response_message=response_message
            or {
                "role": "assistant",
                "content": text,
                "tool_calls": tool_calls or None,
            },
            error=error,
            client=client,
            session_id=session_id,
            user_id=user_id,
            api_key_name=api_key_name,
            metadata_json={"source": source, **(source_meta or {})},
            created_at=created_at or utcnow(),
        )
        if prompt_injection:
            for field_name, value in (prompt_injection.get("trace_fields") or {}).items():
                setattr(trace, field_name, value)
        db.add(trace)
        if prompt_injection or (
            settings is not None and tool_calls and settings.tool_gate_enabled and trace.source == "gateway"
        ):
            db.flush()
        if prompt_injection:
            record_injection_usage(db, prompt_injection, trace_id=trace_id, session_id=session_id)
        if settings is not None and tool_calls and settings.tool_gate_enabled and trace.source == "gateway":
            gate_summary = evaluate_gateway_tool_calls(
                session_factory,
                db,
                settings,
                trace=trace,
                tool_calls=tool_calls,
                notify=notify_events,
            )
            if gate_summary:
                metadata = dict(trace.metadata_json or {})
                metadata["tool_gate"] = gate_summary
                trace.metadata_json = metadata
                tool_gate_events = notify_events and (
                    gate_summary["blocked"] > 0 or gate_summary["pending_approvals"] > 0
                )
        if settings is not None:
            export_enqueued = enqueue_trace_export(db, settings, trace) is not None
        db.commit()
        if settings is not None and status == "error":
            error_event = {
                "model": trace.model,
                "requested_model": trace.requested_model,
                "provider_name": trace.provider_name or provider.name,
                "source": trace.source,
                "session_id": trace.session_id,
                "http_status": http_status,
                "error": error,
            }

    if export_enqueued:
        kick_exporters()
    if tool_gate_events:
        kick_dispatchers()

    if settings is not None and error_event is not None:
        emit_trace_error(
            session_factory,
            settings,
            trace_id=trace_id,
            model=error_event["model"],
            requested_model=error_event["requested_model"],
            provider_name=error_event["provider_name"],
            http_status=error_event["http_status"],
            error=error_event["error"],
            source=error_event["source"],
            session_id=error_event["session_id"],
        )


async def invoke_chat(
    session_factory: sessionmaker[Session],
    settings: Settings,
    provider: Provider | ProviderView,
    upstream_model: str,
    payload: dict[str, Any],
    *,
    requested_model: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    api_key_name: str | None = None,
    source: str = "gateway",
    source_meta: dict[str, Any] | None = None,
    client: str | None = None,
    created_at=None,
    notify: bool = True,
    prompt_injection: dict[str, Any] | None = None,
) -> Invocation:
    """Non-streaming invocation. Always records a trace, including failures."""
    view = as_provider_view(provider)
    requested_model = requested_model or payload.get("model") or upstream_model
    trace_id = new_id("trc")
    trace_created_at = created_at or utcnow()

    upstream_payload = dict(payload)
    upstream_payload["model"] = upstream_model
    upstream_payload["stream"] = False
    started = time.perf_counter()

    status_code = 502
    body: dict[str, Any] = {}
    error: str | None = None
    text = ""
    tool_calls: list[dict[str, Any]] = []
    usage: dict[str, int] = {}

    if view.kind == "mock":
        style = view.options.get("style", "good")
        await asyncio.sleep(0.05 if style == "good" else 0.035)
        body = mock_model.completion_payload(upstream_payload, style, upstream_model)
        status_code = 200
        text, tool_calls, usage = extract_response(body)
        usage["_reported"] = 1  # mock reports a computed usage
    elif view.kind == "anthropic":
        api_key = decrypt_secret(settings, view.api_key_ciphertext)
        headers = anthropic_headers(api_key)
        url = anthropic_messages_url(view.base_url or "")
        request_payload = openai_to_anthropic_payload(payload, upstream_model=upstream_model)
        try:
            http = client_for_url(url)
            response = await http.post(
                url,
                json=request_payload,
                headers=headers,
                timeout=settings.upstream_timeout_seconds,
            )
            status_code = response.status_code
            try:
                raw_body = response.json()
            except ValueError:
                raw_body = {"error": {"message": response.text[:2000]}}
            if response.status_code >= 400:
                error = response.text[:4000]
                body = raw_body if isinstance(raw_body, dict) else {"error": {"message": response.text[:2000]}}
            else:
                if not isinstance(raw_body, dict):
                    raw_body = {"error": {"message": "Upstream returned a non-object response"}}
                    status_code = 502
                    error = "Upstream returned a non-object response"
                else:
                    body = anthropic_response_to_openai(raw_body, model_fallback=upstream_model)
                    text, tool_calls, usage = extract_response(body)
                    if usage.get("total_tokens"):
                        usage["_reported"] = 1
        except httpx.HTTPError as exc:
            error = f"Upstream request failed: {exc}"
            body = {"error": {"message": error, "type": "upstream_error"}}
    else:
        api_key = decrypt_secret(settings, view.api_key_ciphertext)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{(view.base_url or '').rstrip('/')}/chat/completions"
        try:
            http = client_for_url(url)
            response = await http.post(
                url,
                json=upstream_payload,
                headers=headers,
                timeout=settings.upstream_timeout_seconds,
            )
            status_code = response.status_code
            try:
                body = response.json()
            except ValueError:
                body = {"error": {"message": response.text[:2000]}}
            if response.status_code >= 400:
                error = response.text[:4000]
            else:
                text, tool_calls, usage = extract_response(body)
                if usage.get("total_tokens"):
                    usage["_reported"] = 1
        except httpx.HTTPError as exc:
            error = f"Upstream request failed: {exc}"
            body = {"error": {"message": error, "type": "upstream_error"}}

    latency_ms = int((time.perf_counter() - started) * 1000)
    if not usage.get("total_tokens"):
        usage = _estimate_usage(upstream_payload, text, tool_calls)

    status = "success" if 200 <= status_code < 300 and not error else "error"
    await run_in_threadpool(
        record_completed_trace,
        session_factory,
        trace_id=trace_id,
        provider=view,
        requested_model=requested_model,
        upstream_model=upstream_model,
        payload=payload,
        session_id=session_id,
        user_id=user_id,
        api_key_name=api_key_name,
        source=source,
        source_meta=source_meta,
        client=client,
        streamed=False,
        status=status,
        http_status=status_code,
        latency_ms=latency_ms,
        first_token_ms=None,
        text=text,
        tool_calls=tool_calls,
        usage=usage,
        error=error,
        response_message=(body.get("choices") or [{}])[0].get("message") if body.get("choices") else None,
        created_at=trace_created_at,
        prompt_injection=prompt_injection,
        settings=settings,
        notify_events=notify,
    )
    return Invocation(
        status_code=status_code,
        body=body,
        trace_id=trace_id,
        provider=view,
        model=upstream_model,
        error=error,
        text=text,
        tool_calls=tool_calls,
        usage=usage,
    )
