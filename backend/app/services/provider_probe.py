from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from ..config import Settings
from .anthropic_adapter import anthropic_headers, anthropic_messages_url, anthropic_models_url
from .upstream_http import client_for_url


def normalize_base_url(value: str | None, *, required: bool) -> str | None:
    """Validate and canonically trim an upstream base URL."""
    raw = (value or "").strip()
    if not raw:
        if required:
            raise ValueError("base_url is required for OpenAI-compatible providers")
        return None
    if len(raw) > 500:
        raise ValueError("base_url must be at most 500 characters")
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("base_url must be an http(s) URL such as https://api.openai.com/v1")
    if parsed.username or parsed.password:
        raise ValueError("base_url must not embed credentials; use the API key field instead")
    if parsed.fragment:
        raise ValueError("base_url must not include a URL fragment")
    return raw.rstrip("/")


def provider_headers(api_key: str | None, *, accept: str = "application/json") -> dict[str, str]:
    headers = {"Accept": accept}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _json_body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def error_message(response: httpx.Response, body: Any) -> str:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("code") or error.get("type")
            if message:
                return str(message)[:500]
        elif isinstance(error, str) and error.strip():
            return error.strip()[:500]
        message = body.get("message") or body.get("detail")
        if message:
            return str(message)[:500]
    text = (response.text or "").strip()
    if text:
        return text[:500]
    return f"HTTP {response.status_code}"


def extract_model_ids(body: Any) -> list[str]:
    if not isinstance(body, dict):
        return []
    items = body.get("data")
    if not isinstance(items, list):
        return []
    models: list[str] = []
    seen: set[str] = set()
    for item in items:
        model_id: Any = item.get("id") if isinstance(item, dict) else item
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        models.append(model_id)
    return models


def pick_chat_model(models: list[str]) -> str | None:
    if not models:
        return None
    preferred = (
        "gpt-",
        "chat",
        "qwen",
        "deepseek",
        "claude",
        "gemini",
        "llama",
        "mistral",
        "glm",
        "kimi",
        "moonshot",
    )
    excluded = ("embed", "whisper", "tts", "dall", "moderation", "rerank", "audio", "image", "video")
    for model in models:
        lowered = model.lower()
        if any(marker in lowered for marker in excluded):
            continue
        if any(marker in lowered for marker in preferred):
            return model
    for model in models:
        if not any(marker in model.lower() for marker in excluded):
            return model
    return models[0]


def _latency_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _probe_timeout(settings: Settings) -> httpx.Timeout:
    read = max(1.0, min(float(settings.provider_probe_timeout_seconds), float(settings.upstream_timeout_seconds)))
    return httpx.Timeout(connect=10.0, read=read, write=10.0, pool=10.0)


async def discover_models(
    base_url: str,
    api_key: str | None,
    *,
    settings: Settings,
    kind: str = "openai",
) -> dict[str, Any]:
    url = anthropic_models_url(base_url) if kind == "anthropic" else f"{base_url.rstrip('/')}/models"
    headers = anthropic_headers(api_key) if kind == "anthropic" else provider_headers(api_key)
    started = time.perf_counter()
    try:
        response = await client_for_url(url).get(url, headers=headers, timeout=_probe_timeout(settings))
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": _latency_ms(started),
            "models": [],
            "detail": f"Request failed: {exc}",
        }
    latency = _latency_ms(started)
    body = _json_body(response)
    ok = 200 <= response.status_code < 300
    return {
        "ok": ok,
        "status_code": response.status_code,
        "latency_ms": latency,
        "models": extract_model_ids(body)[:200],
        "detail": "" if ok else error_message(response, body),
    }


def _usage_from(body: Any) -> dict[str, int]:
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {}
    result = {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
    }
    return result if result["total_tokens"] else {}


def _message_preview(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()[:160]
    if isinstance(content, list):
        parts = [str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"]
        text = "".join(parts).strip()
        if text:
            return text[:160]
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        return "[tool_call]"
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning.strip()[:160]
    return "[empty message]"


def _chat_payload(model: str, *, stream: bool, limited: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        "stream": stream,
    }
    if limited:
        payload["max_tokens"] = 16
        payload["temperature"] = 0
    return payload


async def _probe_chat_request(
    url: str,
    api_key: str | None,
    payload: dict[str, Any],
    *,
    settings: Settings,
) -> tuple[httpx.Response | None, Any, str | None, int, int | None]:
    started = time.perf_counter()
    try:
        response = await client_for_url(url).post(
            url,
            json=payload,
            headers={**provider_headers(api_key), "Content-Type": "application/json"},
            timeout=_probe_timeout(settings),
        )
    except httpx.HTTPError as exc:
        return None, None, f"Request failed: {exc}", _latency_ms(started), None
    latency = _latency_ms(started)
    body = _json_body(response)
    return response, body, None, latency, response.status_code


async def _probe_anthropic_chat(
    base_url: str,
    api_key: str | None,
    model: str,
    *,
    settings: Settings,
) -> dict[str, Any]:
    url = anthropic_messages_url(base_url)
    payload = {
        "model": model,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
    }
    started = time.perf_counter()
    try:
        response = await client_for_url(url).post(
            url,
            json=payload,
            headers=anthropic_headers(api_key),
            timeout=_probe_timeout(settings),
        )
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": _latency_ms(started),
            "model": model,
            "detail": f"Request failed: {exc}",
            "reply_preview": "",
            "usage": {},
        }
    latency = _latency_ms(started)
    body = _json_body(response)
    if not 200 <= response.status_code < 300:
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency,
            "model": model,
            "detail": error_message(response, body),
            "reply_preview": "",
            "usage": _anthropic_usage(body),
        }
    if not isinstance(body, dict) or not isinstance(body.get("content"), list):
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency,
            "model": model,
            "detail": "Upstream returned HTTP 200 but the Anthropic response has no content blocks",
            "reply_preview": "",
            "usage": _anthropic_usage(body),
        }
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    has_tool = False
    for block in body["content"]:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            has_tool = True
        elif block.get("type") == "thinking":
            thinking_parts.append(str(block.get("thinking") or ""))
    text = "".join(text_parts).strip()
    preview = (
        text[:160]
        if text
        else ("[tool_call]" if has_tool else "".join(thinking_parts).strip()[:160] or "[empty message]")
    )
    return {
        "ok": True,
        "status_code": response.status_code,
        "latency_ms": latency,
        "model": model,
        "detail": "",
        "reply_preview": preview,
        "usage": _anthropic_usage(body),
    }


def _anthropic_usage(body: Any) -> dict[str, int]:
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    if not prompt and not completion:
        return {}
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


async def probe_chat(
    base_url: str,
    api_key: str | None,
    model: str,
    *,
    settings: Settings,
    kind: str = "openai",
) -> dict[str, Any]:
    if kind == "anthropic":
        return await _probe_anthropic_chat(base_url, api_key, model, settings=settings)
    url = f"{base_url.rstrip('/')}/chat/completions"
    response, body, failure, latency, status_code = await _probe_chat_request(
        url,
        api_key,
        _chat_payload(model, stream=False, limited=True),
        settings=settings,
    )
    if response is None:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": latency,
            "model": model,
            "detail": failure or "Request failed",
            "reply_preview": "",
            "usage": {},
        }
    if response.status_code in {400, 422}:
        message = error_message(response, body).lower()
        if any(marker in message for marker in ("max_tokens", "max_completion_tokens", "temperature")):
            response, body, failure, retry_latency, status_code = await _probe_chat_request(
                url,
                api_key,
                _chat_payload(model, stream=False, limited=False),
                settings=settings,
            )
            latency += retry_latency
            if response is None:
                return {
                    "ok": False,
                    "status_code": None,
                    "latency_ms": latency,
                    "model": model,
                    "detail": failure or "Request failed",
                    "reply_preview": "",
                    "usage": {},
                }
    if not 200 <= response.status_code < 300:
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency,
            "model": model,
            "detail": error_message(response, body),
            "reply_preview": "",
            "usage": _usage_from(body),
        }
    if not isinstance(body, dict) or not isinstance(body.get("choices"), list) or not body["choices"]:
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency,
            "model": model,
            "detail": "Upstream returned HTTP 200 but the response has no choices",
            "reply_preview": "",
            "usage": _usage_from(body),
        }
    return {
        "ok": True,
        "status_code": response.status_code,
        "latency_ms": latency,
        "model": model,
        "detail": "",
        "reply_preview": _message_preview(body),
        "usage": _usage_from(body),
    }


async def _probe_anthropic_stream(
    base_url: str,
    api_key: str | None,
    model: str,
    *,
    settings: Settings,
) -> dict[str, Any]:
    url = anthropic_messages_url(base_url)
    payload = {
        "model": model,
        "max_tokens": 16,
        "stream": True,
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
    }
    started = time.perf_counter()
    first_token_ms: int | None = None
    chunks = 0
    text = ""
    try:
        async with client_for_url(url).stream(
            "POST",
            url,
            json=payload,
            headers=anthropic_headers(api_key, stream=True),
            timeout=_probe_timeout(settings),
        ) as response:
            status_code = response.status_code
            if status_code >= 400:
                raw = await response.aread()
                body: Any
                try:
                    body = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    body = {"error": {"message": raw.decode("utf-8", "replace")[:500]}}
                return {
                    "ok": False,
                    "status_code": status_code,
                    "latency_ms": _latency_ms(started),
                    "model": model,
                    "first_token_ms": None,
                    "detail": error_message(response, body),
                    "reply_preview": "",
                }
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    event = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "error":
                    error = event.get("error") if isinstance(event.get("error"), dict) else {}
                    return {
                        "ok": False,
                        "status_code": status_code,
                        "latency_ms": _latency_ms(started),
                        "model": model,
                        "first_token_ms": first_token_ms,
                        "detail": str(error.get("message") or "Anthropic stream error"),
                        "reply_preview": text[:160],
                    }
                chunks += 1
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        if first_token_ms is None:
                            first_token_ms = _latency_ms(started)
                        text += str(delta["text"])
                if text:
                    break
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": _latency_ms(started),
            "model": model,
            "first_token_ms": first_token_ms,
            "detail": f"Request failed: {exc}",
            "reply_preview": text[:160],
        }
    ok = chunks > 0
    return {
        "ok": ok,
        "status_code": status_code,
        "latency_ms": _latency_ms(started),
        "model": model,
        "first_token_ms": first_token_ms,
        "detail": "" if ok else "Stream ended without any SSE data events",
        "reply_preview": text.strip()[:160],
    }


async def probe_stream(
    base_url: str,
    api_key: str | None,
    model: str,
    *,
    settings: Settings,
    kind: str = "openai",
) -> dict[str, Any]:
    if kind == "anthropic":
        return await _probe_anthropic_stream(base_url, api_key, model, settings=settings)
    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = _chat_payload(model, stream=True, limited=False)
    headers = {**provider_headers(api_key, accept="text/event-stream"), "Content-Type": "application/json"}
    started = time.perf_counter()
    first_token_ms: int | None = None
    chunks = 0
    text = ""
    try:
        async with client_for_url(url).stream(
            "POST",
            url,
            json=payload,
            headers=headers,
            timeout=_probe_timeout(settings),
        ) as response:
            if response.status_code >= 400:
                raw = await response.aread()
                body: Any = None
                try:
                    body = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    body = {"error": {"message": raw.decode("utf-8", "replace")[:500]}}
                return {
                    "ok": False,
                    "status_code": response.status_code,
                    "latency_ms": _latency_ms(started),
                    "model": model,
                    "first_token_ms": None,
                    "detail": error_message(response, body),
                    "reply_preview": "",
                }
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                chunks += 1
                delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                piece = delta.get("content") or ""
                if piece and first_token_ms is None:
                    first_token_ms = _latency_ms(started)
                text += piece
                if text or chunks >= 2:
                    break
            status_code = response.status_code
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": _latency_ms(started),
            "model": model,
            "first_token_ms": first_token_ms,
            "detail": f"Request failed: {exc}",
            "reply_preview": text[:160],
        }
    ok = chunks > 0
    return {
        "ok": ok,
        "status_code": status_code,
        "latency_ms": _latency_ms(started),
        "model": model,
        "first_token_ms": first_token_ms,
        "detail": "" if ok else "Stream ended without any SSE data chunks",
        "reply_preview": text.strip()[:160],
    }


async def probe_provider_endpoint(
    *,
    base_url: str,
    api_key: str | None,
    models: list[str],
    model: str | None,
    stream: bool,
    settings: Settings,
    kind: str = "openai",
) -> dict[str, Any]:
    started = time.perf_counter()
    discovery = await discover_models(base_url, api_key, settings=settings, kind=kind)
    discovery_detail = discovery["detail"]
    if kind == "anthropic" and discovery["status_code"] == 404:
        discovery_detail = (
            "Model discovery is not available on this Anthropic-compatible endpoint; using declared models."
        )
    steps: list[dict[str, Any]] = [
        {
            "name": "models",
            "ok": discovery["ok"],
            "status_code": discovery["status_code"],
            "latency_ms": discovery["latency_ms"],
            "detail": discovery_detail,
            "models_count": len(discovery["models"]),
        }
    ]
    declared = [item.strip() for item in models if item and item.strip()]
    candidate = model or (declared[0] if declared else None) or pick_chat_model(discovery["models"])
    if not candidate:
        detail = discovery_detail or "No model available to test; fetch models or declare at least one model."
        steps[0]["detail"] = detail if not discovery["ok"] else steps[0]["detail"]
        return {
            "ok": False,
            "status_code": discovery["status_code"],
            "latency_ms": _latency_ms(started),
            "models": discovery["models"],
            "model_tested": None,
            "detail": detail,
            "steps": steps,
        }

    chat = await probe_chat(base_url, api_key, candidate, settings=settings, kind=kind)
    chat_step = {
        "name": "chat",
        "ok": chat["ok"],
        "status_code": chat["status_code"],
        "latency_ms": chat["latency_ms"],
        "detail": chat["detail"],
        "model": candidate,
        "reply_preview": chat["reply_preview"],
        "usage": chat["usage"],
    }
    steps.append(chat_step)
    ok = chat["ok"]
    detail = chat["detail"]
    status_code = chat["status_code"]
    model_tested = candidate

    if stream and chat["ok"]:
        stream_result = await probe_stream(base_url, api_key, candidate, settings=settings, kind=kind)
        steps.append(
            {
                "name": "stream",
                "ok": stream_result["ok"],
                "status_code": stream_result["status_code"],
                "latency_ms": stream_result["latency_ms"],
                "detail": stream_result["detail"],
                "model": candidate,
                "first_token_ms": stream_result["first_token_ms"],
                "reply_preview": stream_result["reply_preview"],
            }
        )
        if not stream_result["ok"]:
            ok = False
            detail = stream_result["detail"]
            status_code = stream_result["status_code"]

    return {
        "ok": ok,
        "status_code": status_code,
        "latency_ms": _latency_ms(started),
        "models": discovery["models"],
        "model_tested": model_tested,
        "detail": "" if ok else detail,
        "steps": steps,
    }
