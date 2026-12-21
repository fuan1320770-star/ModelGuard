from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

ANTHROPIC_VERSION = "2023-06-01"


def anthropic_headers(api_key: str | None, *, stream: bool = False) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "anthropic-version": ANTHROPIC_VERSION,
    }
    if api_key:
        headers["x-api-key"] = api_key
    return headers


def anthropic_messages_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/v1/messages"


def anthropic_models_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/v1/models"


def _text_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            if part:
                blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in {"text", "input_text"}:
            text = part.get("text")
            if text:
                blocks.append({"type": "text", "text": str(text)})
        elif part_type in {"image_url", "input_image"}:
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str) or not url:
                continue
            if url.startswith("data:"):
                header, separator, data = url.partition(",")
                if separator and ";base64" in header and data:
                    media_type = header[5:].split(";")[0] or "image/png"
                    blocks.append(
                        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
                    )
                    continue
            blocks.append({"type": "image", "source": {"type": "url", "url": url}})
    return blocks


def _tool_input(raw_arguments: Any) -> dict[str, Any]:
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if not isinstance(raw_arguments, str) or not raw_arguments.strip():
        return {}
    try:
        parsed = json.loads(raw_arguments)
    except ValueError:
        return {"raw": raw_arguments}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, dict) and part.get("type") in {"text", "input_text"}:
                texts.append(str(part.get("text") or ""))
        if texts:
            return "\n".join(texts)
    try:
        return json.dumps(content, ensure_ascii=False)
    except TypeError:
        return str(content)


def _tool_choice(value: Any) -> dict[str, Any] | None:
    if value == "auto":
        return {"type": "auto"}
    if value == "required":
        return {"type": "any"}
    if isinstance(value, dict):
        choice_type = value.get("type")
        if choice_type in {"auto", "any"}:
            return {"type": choice_type}
        if choice_type == "function":
            function = value.get("function")
            name = function.get("name") if isinstance(function, dict) else value.get("name")
            if name:
                return {"type": "tool", "name": str(name)}
    return None


def _anthropic_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = function.get("name")
        if not name:
            continue
        parameters = function.get("parameters")
        entry: dict[str, Any] = {
            "name": str(name),
            "input_schema": parameters if isinstance(parameters, dict) else {"type": "object", "properties": {}},
        }
        if function.get("description"):
            entry["description"] = str(function["description"])
        converted.append(entry)
    return converted


def openai_to_anthropic_payload(
    payload: dict[str, Any],
    *,
    upstream_model: str,
    default_max_tokens: int = 4096,
) -> dict[str, Any]:
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    raw_messages = payload.get("messages") or []
    for raw in raw_messages:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "user")
        content = raw.get("content")
        if role in {"system", "developer"}:
            for block in _text_blocks(content):
                system_parts.append(block["text"])
            continue

        blocks: list[dict[str, Any]] = []
        if role == "tool":
            blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": str(raw.get("tool_call_id") or ""),
                    "content": _tool_result_text(content),
                    **({"is_error": True} if raw.get("is_error") else {}),
                }
            )
            target_role = "user"
        elif role == "assistant":
            blocks.extend(_text_blocks(content))
            for call in raw.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = function.get("name") or call.get("name")
                if not name:
                    continue
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or f"toolu_{len(blocks)}"),
                        "name": str(name),
                        "input": _tool_input(function.get("arguments")),
                    }
                )
            target_role = "assistant"
        else:
            blocks.extend(_text_blocks(content))
            target_role = "user"

        if not blocks:
            continue
        if messages and messages[-1]["role"] == target_role:
            existing = messages[-1]["content"]
            if not isinstance(existing, list):
                existing = [{"type": "text", "text": str(existing)}] if existing else []
            existing.extend(blocks)
            messages[-1]["content"] = existing
        else:
            messages.append({"role": target_role, "content": blocks})

    max_tokens_raw = payload.get("max_tokens") or payload.get("max_completion_tokens") or default_max_tokens
    try:
        max_tokens = max(1, int(max_tokens_raw))
    except (TypeError, ValueError):
        max_tokens = default_max_tokens
    converted: dict[str, Any] = {
        "model": upstream_model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if system_parts:
        converted["system"] = "\n\n".join(part for part in system_parts if part)
    if payload.get("stream"):
        converted["stream"] = True

    temperature = payload.get("temperature")
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
        converted["temperature"] = max(0.0, min(1.0, float(temperature)))
    top_p = payload.get("top_p")
    if isinstance(top_p, (int, float)) and not isinstance(top_p, bool):
        converted["top_p"] = max(0.0, min(1.0, float(top_p)))
    stop = payload.get("stop")
    if isinstance(stop, str) and stop:
        converted["stop_sequences"] = [stop]
    elif isinstance(stop, list):
        sequences = [str(item) for item in stop if isinstance(item, str) and item]
        if sequences:
            converted["stop_sequences"] = sequences

    tools = _anthropic_tools(payload.get("tools"))
    if tools:
        converted["tools"] = tools
        choice = _tool_choice(payload.get("tool_choice"))
        if choice is not None:
            converted["tool_choice"] = choice
    return converted


def _finish_reason(stop_reason: Any) -> str:
    return {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
        "refusal": "content_filter",
    }.get(str(stop_reason or ""), "stop")


def _usage(input_tokens: Any, output_tokens: Any, *, cache_read: Any = None) -> dict[str, Any]:
    prompt = max(0, int(input_tokens or 0))
    completion = max(0, int(output_tokens or 0))
    usage: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    cached = int(cache_read or 0)
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return usage


def anthropic_response_to_openai(body: dict[str, Any], *, model_fallback: str) -> dict[str, Any]:
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    content = body.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text_parts.append(str(block.get("text") or ""))
            elif block_type == "tool_use":
                tool_calls.append(
                    {
                        "id": str(block.get("id") or f"call_{len(tool_calls)}"),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif block_type == "thinking":
                thinking_parts.append(str(block.get("thinking") or ""))
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text_parts) if text_parts else (None if tool_calls else ""),
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    if thinking_parts:
        message["reasoning_content"] = "".join(thinking_parts)
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    return {
        "id": str(body.get("id") or ""),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": str(body.get("model") or model_fallback),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _finish_reason(body.get("stop_reason")),
            }
        ],
        "usage": _usage(
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            cache_read=usage.get("cache_read_input_tokens"),
        ),
    }


def _chunk(
    *,
    message_id: str,
    model: str,
    created: int,
    delta: dict[str, Any] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": message_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


async def anthropic_stream_lines(lines: AsyncIterator[str], *, model_fallback: str) -> AsyncIterator[str]:
    """Translate Anthropic Messages SSE lines into OpenAI chat.completion.chunk SSE lines."""
    message_id = "msg_anthropic"
    model = model_fallback
    created = int(time.time())
    prompt_tokens = 0
    completion_tokens = 0
    cache_read_tokens = 0
    tool_indices: dict[int, int] = {}
    finish_emitted = False
    usage_emitted = False

    async for line in lines:
        if not line or not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "message_start":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            message_id = str(message.get("id") or message_id)
            model = str(message.get("model") or model)
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            prompt_tokens = int(usage.get("input_tokens") or prompt_tokens)
            cache_read_tokens = int(usage.get("cache_read_input_tokens") or cache_read_tokens)
            chunk = _chunk(
                message_id=message_id,
                model=model,
                created=created,
                delta={"role": "assistant", "content": ""},
            )
            yield "data: " + json.dumps(chunk, ensure_ascii=False)
        elif event_type == "content_block_start":
            index = int(event.get("index") or 0)
            block = event.get("content_block") if isinstance(event.get("content_block"), dict) else {}
            block_type = block.get("type")
            if block_type == "text" and block.get("text"):
                chunk = _chunk(
                    message_id=message_id,
                    model=model,
                    created=created,
                    delta={"content": str(block["text"])},
                )
                yield "data: " + json.dumps(chunk, ensure_ascii=False)
            elif block_type == "tool_use":
                tool_index = len(tool_indices)
                tool_indices[index] = tool_index
                chunk = _chunk(
                    message_id=message_id,
                    model=model,
                    created=created,
                    delta={
                        "tool_calls": [
                            {
                                "index": tool_index,
                                "id": str(block.get("id") or f"toolu_{tool_index}"),
                                "type": "function",
                                "function": {"name": str(block.get("name") or ""), "arguments": ""},
                            }
                        ]
                    },
                )
                yield "data: " + json.dumps(chunk, ensure_ascii=False)
        elif event_type == "content_block_delta":
            index = int(event.get("index") or 0)
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            delta_type = delta.get("type")
            if delta_type == "text_delta" and delta.get("text"):
                chunk = _chunk(
                    message_id=message_id,
                    model=model,
                    created=created,
                    delta={"content": str(delta["text"])},
                )
                yield "data: " + json.dumps(chunk, ensure_ascii=False)
            elif delta_type == "input_json_delta" and delta.get("partial_json") and index in tool_indices:
                chunk = _chunk(
                    message_id=message_id,
                    model=model,
                    created=created,
                    delta={
                        "tool_calls": [
                            {
                                "index": tool_indices[index],
                                "function": {"arguments": str(delta["partial_json"])},
                            }
                        ]
                    },
                )
                yield "data: " + json.dumps(chunk, ensure_ascii=False)
        elif event_type == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            if usage.get("input_tokens") is not None:
                prompt_tokens = int(usage.get("input_tokens") or prompt_tokens)
            if usage.get("output_tokens") is not None:
                completion_tokens = int(usage.get("output_tokens") or completion_tokens)
            stop_reason = delta.get("stop_reason")
            if stop_reason and not finish_emitted:
                finish_emitted = True
                chunk = _chunk(
                    message_id=message_id,
                    model=model,
                    created=created,
                    finish_reason=_finish_reason(stop_reason),
                )
                yield "data: " + json.dumps(chunk, ensure_ascii=False)
        elif event_type == "message_stop":
            if (prompt_tokens or completion_tokens) and not usage_emitted:
                usage_emitted = True
                usage_chunk = {
                    "id": message_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [],
                    "usage": _usage(prompt_tokens, completion_tokens, cache_read=cache_read_tokens),
                }
                yield "data: " + json.dumps(usage_chunk, ensure_ascii=False)
            break
        elif event_type == "error":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            message = str(error.get("message") or event.get("message") or "Anthropic stream error")
            raise httpx.RemoteProtocolError(message)

    if (prompt_tokens or completion_tokens) and not usage_emitted:
        usage_chunk = {
            "id": message_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": _usage(prompt_tokens, completion_tokens, cache_read=cache_read_tokens),
        }
        yield "data: " + json.dumps(usage_chunk, ensure_ascii=False)
    yield "data: [DONE]"
