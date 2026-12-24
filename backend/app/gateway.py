from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .api.deps import get_db, get_runtime_settings
from .config import Settings
from .models import ApiKey, Provider
from .security import decrypt_secret
from .services import mock_model
from .services.anthropic_adapter import (
    anthropic_headers,
    anthropic_messages_url,
    anthropic_stream_lines,
    openai_to_anthropic_payload,
)
from .services.dlp import redact_payload
from .services.gateway_request import authenticate_api_key, prepare_gateway_request
from .services.invoke import create_trace_row, finalize_trace, invoke_chat
from .services.prompt_routing import (
    PromptTemplateError,
    apply_injection_to_payload,
    parse_skill_headers,
    parse_skill_inline_versions,
    parse_skill_version_headers,
    plan_gateway_injection,
)
from .services.prompt_service import PromptConflictError, PromptNotFoundError, PromptValidationError
from .services.provider_view import ProviderView
from .services.upstream_http import client_for_url

router = APIRouter()


def authorize_request(request: Request, db: Session, settings: Settings) -> ApiKey | None:
    return authenticate_api_key(
        db,
        settings,
        authorization=request.headers.get("authorization"),
        x_api_key=request.headers.get("x-api-key"),
    )


def _model_list(db: Session) -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = []
    seen: set[str] = set()
    for provider in db.scalars(select(Provider).where(Provider.enabled.is_(True))):
        models = provider.models or (mock_model.MOCK_MODELS if provider.kind == "mock" else [])
        for model in models:
            public = f"{provider.name}/{model}" if provider.kind != "mock" else model
            if public in seen:
                public = f"{provider.name}/{model}"
            if public in seen:
                continue
            seen.add(public)
            data.append(
                {
                    "id": public,
                    "object": "model",
                    "created": 0,
                    "owned_by": provider.name,
                    "provider": provider.name,
                }
            )
    return data


@router.get("/v1/models")
def list_models(request: Request, db: Session = Depends(get_db), settings: Settings = Depends(get_runtime_settings)):
    authorize_request(request, db, settings)
    return {"object": "list", "data": _model_list(db)}


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    settings: Settings = Depends(get_runtime_settings),
):
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Request body must be JSON") from exc
    if not isinstance(payload, dict) or not payload.get("model"):
        raise HTTPException(status_code=400, detail="Field 'model' is required")
    if not isinstance(payload.get("messages"), list) or not payload["messages"]:
        raise HTTPException(status_code=400, detail="Field 'messages' must be a non-empty array")

    requested_model = str(payload["model"])
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    session_id_raw = request.headers.get("x-modelguard-session") or metadata.get("session_id") or payload.get("user")
    factory = request.app.state.session_factory
    context = await run_in_threadpool(
        prepare_gateway_request,
        factory,
        settings,
        authorization=request.headers.get("authorization"),
        x_api_key=request.headers.get("x-api-key"),
        provider_mode=request.headers.get("x-modelguard-provider"),
        requested_model=requested_model,
        session_id=str(session_id_raw) if session_id_raw else None,
        user_id_header=request.headers.get("x-modelguard-user"),
        user_id_meta=str(metadata.get("user_id") or ""),
        user_field=str(payload.get("user") or ""),
    )

    provider = context.provider
    upstream_model = context.upstream_model
    source_meta = {"app": request.headers.get("x-modelguard-app") or "gateway", "user_id": context.user_id}
    client = request.headers.get("user-agent")

    prompt_ref = (request.headers.get("x-modelguard-prompt") or "").strip() or None
    prompt_version = (request.headers.get("x-modelguard-prompt-version") or "").strip() or None
    raw_skill_headers = request.headers.getlist("x-modelguard-skill")
    skill_refs = parse_skill_headers(raw_skill_headers)
    injection_plan: dict[str, Any] | None = None
    if prompt_ref or skill_refs or prompt_version or request.headers.getlist("x-modelguard-skill-version"):
        variables: dict[str, Any] = {}
        raw_vars = request.headers.get("x-modelguard-prompt-vars")
        if raw_vars:
            try:
                parsed_vars = json.loads(raw_vars)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="X-ModelGuard-Prompt-Vars must be a JSON object") from exc
            if not isinstance(parsed_vars, dict):
                raise HTTPException(status_code=400, detail="X-ModelGuard-Prompt-Vars must be a JSON object")
            variables = parsed_vars
        routing_user_id = (
            (request.headers.get("x-modelguard-user") or "").strip()
            or str(metadata.get("user_id") or "").strip()
            or str(payload.get("user") or "").strip()
            or None
        )
        try:
            inline_versions = parse_skill_inline_versions(raw_skill_headers)
            header_versions = parse_skill_version_headers(request.headers.getlist("x-modelguard-skill-version"))
            skill_versions = {**inline_versions, **header_versions}
            for name, version in inline_versions.items():
                if name in header_versions and header_versions[name] != version:
                    raise PromptValidationError(
                        f"conflicting skill versions for '{name}': {version} vs {header_versions[name]}"
                    )
            with factory() as db:
                injection_plan = plan_gateway_injection(
                    db,
                    settings,
                    workspace_id=context.workspace_id,
                    prompt_ref=prompt_ref,
                    prompt_version=prompt_version,
                    skill_refs=skill_refs,
                    skill_versions=skill_versions,
                    session_id=context.session_id,
                    user_id=routing_user_id,
                    variables=variables,
                )
        except PromptNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PromptConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PromptTemplateError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PromptValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        payload = apply_injection_to_payload(payload, injection_plan, settings)

    stream = bool(payload.get("stream"))

    if not stream:
        invocation = await invoke_chat(
            factory,
            settings,
            provider,
            upstream_model,
            payload,
            requested_model=context.requested_model,
            session_id=context.session_id,
            user_id=context.user_id,
            api_key_name=context.api_key_name,
            source="gateway",
            source_meta=source_meta,
            client=client,
            prompt_injection=injection_plan,
        )
        headers = {
            "X-ModelGuard-Trace-Id": invocation.trace_id,
            "X-ModelGuard-Provider": provider.name,
            "X-ModelGuard-Model": invocation.model,
        }
        if injection_plan:
            headers.update(injection_plan.get("response_headers") or {})
        response_body: Any = invocation.body or {"error": {"message": invocation.error or "Upstream error"}}
        if settings.dlp_enabled:
            redacted_body, kinds = redact_payload(response_body)
            if kinds:
                response_body = redacted_body
                headers["X-ModelGuard-DLP-Redactions"] = str(len(kinds))
        return JSONResponse(
            content=response_body,
            status_code=invocation.status_code,
            headers=headers,
        )

    trace_id = await run_in_threadpool(
        create_trace_row,
        factory,
        provider=provider,
        requested_model=context.requested_model,
        upstream_model=upstream_model,
        payload=payload,
        session_id=context.session_id,
        user_id=context.user_id,
        api_key_name=context.api_key_name,
        source="gateway",
        source_meta=source_meta,
        client=client,
        streamed=True,
        prompt_injection=injection_plan,
    )
    headers = {
        "X-ModelGuard-Trace-Id": trace_id,
        "X-ModelGuard-Provider": provider.name,
        "X-ModelGuard-Model": upstream_model,
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    if injection_plan:
        headers.update(injection_plan.get("response_headers") or {})

    if provider.kind == "mock":
        stream_body = _mock_stream_response(
            factory,
            settings,
            provider,
            upstream_model,
            payload,
            trace_id,
        )
        return StreamingResponse(stream_body, media_type="text/event-stream", headers=headers)

    api_key = decrypt_secret(settings, provider.api_key_ciphertext)
    if provider.kind == "anthropic":
        upstream_payload = openai_to_anthropic_payload(payload, upstream_model=upstream_model)
        upstream_headers = anthropic_headers(api_key, stream=True)
        url = anthropic_messages_url(provider.base_url or "")
    else:
        upstream_payload = dict(payload)
        upstream_payload["model"] = upstream_model
        upstream_payload["stream"] = True
        upstream_headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if api_key:
            upstream_headers["Authorization"] = f"Bearer {api_key}"
        url = f"{(provider.base_url or '').rstrip('/')}/chat/completions"

    client_http = client_for_url(url)
    timeout = httpx.Timeout(connect=15.0, read=settings.upstream_timeout_seconds, write=30.0, pool=15.0)
    started = time.perf_counter()
    try:
        upstream = await client_http.send(
            client_http.build_request(
                "POST",
                url,
                json=upstream_payload,
                headers=upstream_headers,
                timeout=timeout,
            ),
            stream=True,
        )
    except httpx.HTTPError as exc:
        await run_in_threadpool(
            finalize_trace,
            factory,
            trace_id,
            status="error",
            http_status=None,
            latency_ms=int((time.perf_counter() - started) * 1000),
            first_token_ms=None,
            text="",
            tool_calls=[],
            usage={},
            provider=provider,
            error=f"Upstream request failed: {exc}",
            settings=settings,
        )
        return JSONResponse(
            status_code=502,
            content={"error": {"message": f"Upstream request failed: {exc}", "type": "upstream_error"}},
            headers=headers,
        )

    if upstream.status_code >= 400:
        raw = await upstream.aread()
        await upstream.aclose()
        try:
            body = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            body = {"error": {"message": raw.decode("utf-8", "replace")[:2000]}}
        await run_in_threadpool(
            finalize_trace,
            factory,
            trace_id,
            status="error",
            http_status=upstream.status_code,
            latency_ms=int((time.perf_counter() - started) * 1000),
            first_token_ms=None,
            text="",
            tool_calls=[],
            usage={},
            provider=provider,
            error=raw.decode("utf-8", "replace")[:4000],
            settings=settings,
        )
        return JSONResponse(content=body, status_code=upstream.status_code, headers=headers)

    if provider.kind == "anthropic":
        stream_body = _anthropic_stream_response(
            factory,
            settings,
            provider,
            upstream,
            trace_id,
            started,
            payload,
            upstream_model,
        )
    else:
        stream_body = _upstream_stream_response(
            factory,
            settings,
            provider,
            upstream,
            trace_id,
            started,
            upstream_payload,
        )
    return StreamingResponse(stream_body, media_type="text/event-stream", headers=headers)


def _accumulate_tool_calls(store: list[dict[str, Any]], deltas: list[dict[str, Any]]) -> None:
    for delta in deltas:
        index = int(delta.get("index", 0))
        while len(store) <= index:
            store.append({"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
        entry = store[index]
        if delta.get("id"):
            entry["id"] = delta["id"]
        if delta.get("type"):
            entry["type"] = delta["type"]
        function = delta.get("function") or {}
        if function.get("name"):
            entry["function"]["name"] += function["name"]
        if function.get("arguments"):
            entry["function"]["arguments"] += function["arguments"]


def _mock_stream_response(
    factory,
    settings: Settings,
    provider: ProviderView,
    model: str,
    payload: dict[str, Any],
    trace_id: str,
) -> AsyncIterator[bytes]:
    async def generator() -> AsyncIterator[bytes]:
        started = time.perf_counter()
        first_token_ms: int | None = None
        text = ""
        tool_calls: list[dict[str, Any]] = []
        usage: dict[str, int] = {}
        status = "success"
        error: str | None = None
        try:
            style = provider.options.get("style", "good")
            async for chunk in mock_model.mock_stream(payload, style, model):
                delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                if first_token_ms is None and (delta.get("content") or delta.get("tool_calls")):
                    first_token_ms = int((time.perf_counter() - started) * 1000)
                text += delta.get("content") or ""
                _accumulate_tool_calls(tool_calls, delta.get("tool_calls") or [])
                if chunk.get("usage"):
                    usage = dict(chunk["usage"])
                    usage["_reported"] = 1
                outgoing = chunk
                if settings.dlp_enabled:
                    redacted_chunk, kinds = redact_payload(chunk)
                    if kinds:
                        outgoing = redacted_chunk
                yield f"data: {json.dumps(outgoing, ensure_ascii=False)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as exc:  # pragma: no cover - defensive
            status = "error"
            error = str(exc)
        finally:
            if not usage.get("total_tokens"):
                usage = mock_model_usage(payload, text, tool_calls)
            await run_in_threadpool(
                finalize_trace,
                factory,
                trace_id,
                status=status,
                http_status=200 if status != "error" else 502,
                latency_ms=int((time.perf_counter() - started) * 1000),
                first_token_ms=first_token_ms,
                text=text,
                tool_calls=tool_calls,
                usage=usage,
                provider=provider,
                error=error,
                settings=settings,
            )

    return generator()


def mock_model_usage(payload: dict[str, Any], text: str, tool_calls: list[dict[str, Any]]) -> dict[str, int]:
    prompt = mock_model.estimate_tokens(json.dumps(payload.get("messages") or []))
    completion = mock_model.estimate_tokens(text + json.dumps(tool_calls or []))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _upstream_stream_response(
    factory,
    settings: Settings,
    provider: ProviderView,
    upstream: httpx.Response,
    trace_id: str,
    started: float,
    payload: dict[str, Any],
) -> AsyncIterator[bytes]:
    return _relay_stream_lines(
        factory,
        settings,
        provider,
        upstream.aiter_lines(),
        status_code=upstream.status_code,
        close_callback=upstream.aclose,
        trace_id=trace_id,
        started=started,
        payload=payload,
    )


def _anthropic_stream_response(
    factory,
    settings: Settings,
    provider: ProviderView,
    upstream: httpx.Response,
    trace_id: str,
    started: float,
    payload: dict[str, Any],
    model: str,
) -> AsyncIterator[bytes]:
    return _relay_stream_lines(
        factory,
        settings,
        provider,
        anthropic_stream_lines(upstream.aiter_lines(), model_fallback=model),
        status_code=upstream.status_code,
        close_callback=upstream.aclose,
        trace_id=trace_id,
        started=started,
        payload=payload,
    )


def _relay_stream_lines(
    factory,
    settings: Settings,
    provider: ProviderView,
    lines: AsyncIterator[str],
    *,
    status_code: int,
    close_callback: Callable[[], Awaitable[Any]] | None,
    trace_id: str,
    started: float,
    payload: dict[str, Any],
) -> AsyncIterator[bytes]:
    async def generator() -> AsyncIterator[bytes]:
        first_token_ms: int | None = None
        text = ""
        tool_calls: list[dict[str, Any]] = []
        usage: dict[str, int] = {}
        status = "success"
        error: str | None = None
        try:
            async for line in lines:
                if not line:
                    continue
                outgoing_line = line
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data and data != "[DONE]":
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            chunk = None
                        if isinstance(chunk, dict):
                            delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                            if first_token_ms is None and (delta.get("content") or delta.get("tool_calls")):
                                first_token_ms = int((time.perf_counter() - started) * 1000)
                            text += delta.get("content") or ""
                            _accumulate_tool_calls(tool_calls, delta.get("tool_calls") or [])
                            if chunk.get("usage"):
                                usage = {
                                    "prompt_tokens": int(chunk["usage"].get("prompt_tokens") or 0),
                                    "completion_tokens": int(chunk["usage"].get("completion_tokens") or 0),
                                    "total_tokens": int(chunk["usage"].get("total_tokens") or 0),
                                    "_reported": 1,
                                }
                            if settings.dlp_enabled:
                                redacted_chunk, kinds = redact_payload(chunk)
                                if kinds:
                                    outgoing_line = "data: " + json.dumps(redacted_chunk, ensure_ascii=False)
                yield (outgoing_line + "\n\n").encode()
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as exc:
            status = "error"
            error = f"Upstream stream failed: {exc}"
        finally:
            if close_callback is not None:
                await close_callback()
            if not usage.get("total_tokens"):
                prompt = mock_model.estimate_tokens(json.dumps(payload.get("messages") or []))
                completion = mock_model.estimate_tokens(text + json.dumps(tool_calls))
                usage = {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "total_tokens": prompt + completion,
                }
            await run_in_threadpool(
                finalize_trace,
                factory,
                trace_id,
                status=status,
                http_status=status_code,
                latency_ms=int((time.perf_counter() - started) * 1000),
                first_token_ms=first_token_ms,
                text=text,
                tool_calls=[call for call in tool_calls if call.get("function", {}).get("name")],
                usage=usage,
                provider=provider,
                error=error,
                settings=settings,
            )

    return generator()
