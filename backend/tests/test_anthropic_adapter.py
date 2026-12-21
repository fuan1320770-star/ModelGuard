from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from app import gateway as gateway_module
from app.config import Settings
from app.main import create_app
from app.services import invoke as invoke_module
from app.services import provider_probe
from app.services.anthropic_adapter import (
    anthropic_headers,
    anthropic_response_to_openai,
    anthropic_stream_lines,
    openai_to_anthropic_payload,
)
from fastapi.testclient import TestClient

SAMPLE_SSE = (
    "event: message_start\n"
    'data: {"type":"message_start","message":{"id":"msg_1","model":"deepseek-chat","usage":{"input_tokens":11,"output_tokens":0}}}\n\n'
    "event: content_block_start\n"
    'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    "event: content_block_delta\n"
    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"O"}}\n\n'
    "event: content_block_delta\n"
    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"K"}}\n\n'
    "event: content_block_stop\n"
    'data: {"type":"content_block_stop","index":0}\n\n'
    "event: message_delta\n"
    'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
    "event: message_stop\n"
    'data: {"type":"message_stop"}\n\n'
)


def test_openai_to_anthropic_payload_converts_messages_tools_and_history():
    payload = {
        "model": "ignored",
        "messages": [
            {"role": "system", "content": "You are careful."},
            {"role": "user", "content": "read the file"},
            {
                "role": "assistant",
                "content": "calling tool",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "file data"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "now summarize"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            },
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
        "tool_choice": {"type": "function", "function": {"name": "read_file"}},
        "max_tokens": 128,
        "temperature": 0.3,
        "top_p": 0.9,
        "stop": ["END"],
    }
    converted = openai_to_anthropic_payload(payload, upstream_model="deepseek-chat")
    assert converted["model"] == "deepseek-chat"
    assert converted["system"] == "You are careful."
    assert converted["max_tokens"] == 128
    assert converted["temperature"] == 0.3
    assert converted["top_p"] == 0.9
    assert converted["stop_sequences"] == ["END"]
    assert converted["tools"][0]["name"] == "read_file"
    assert converted["tools"][0]["input_schema"]["properties"]["path"]["type"] == "string"
    assert converted["tool_choice"] == {"type": "tool", "name": "read_file"}

    messages = converted["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert messages[0]["content"] == [{"type": "text", "text": "read the file"}]
    assistant_blocks = messages[1]["content"]
    assert assistant_blocks[0] == {"type": "text", "text": "calling tool"}
    assert assistant_blocks[1] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "read_file",
        "input": {"path": "a.txt"},
    }
    user_blocks = messages[2]["content"]
    assert user_blocks[0] == {"type": "tool_result", "tool_use_id": "call_1", "content": "file data"}
    assert user_blocks[1] == {"type": "text", "text": "now summarize"}
    assert user_blocks[2] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
    }


def test_openai_to_anthropic_payload_defaults_and_clamps_parameters():
    converted = openai_to_anthropic_payload(
        {
            "model": "x",
            "messages": [{"role": "user", "content": "hello"}],
            "temperature": 2.5,
            "tool_choice": "required",
            "tools": [{"type": "function", "function": {"name": "ping", "parameters": {}}}],
        },
        upstream_model="m",
    )
    assert converted["max_tokens"] == 4096
    assert converted["temperature"] == 1.0
    assert converted["tool_choice"] == {"type": "any"}
    assert converted["tools"] == [{"name": "ping", "input_schema": {}}]
    assert "stream" not in converted


def test_anthropic_response_to_openai_handles_text_tools_and_usage():
    body = {
        "id": "msg_abc",
        "type": "message",
        "role": "assistant",
        "model": "deepseek-chat",
        "content": [
            {"type": "thinking", "thinking": "plan"},
            {"type": "text", "text": "Hi"},
            {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.txt"}},
        ],
        "stop_reason": "tool_use",
        "usage": {
            "input_tokens": 12,
            "output_tokens": 4,
            "cache_read_input_tokens": 3,
        },
    }
    converted = anthropic_response_to_openai(body, model_fallback="fallback")
    assert converted["id"] == "msg_abc"
    assert converted["object"] == "chat.completion"
    assert converted["model"] == "deepseek-chat"
    choice = converted["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Hi"
    assert choice["message"]["reasoning_content"] == "plan"
    assert choice["message"]["tool_calls"] == [
        {
            "id": "toolu_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'},
        }
    ]
    assert converted["usage"]["prompt_tokens"] == 12
    assert converted["usage"]["completion_tokens"] == 4
    assert converted["usage"]["total_tokens"] == 16
    assert converted["usage"]["prompt_tokens_details"]["cached_tokens"] == 3
    text_only = anthropic_response_to_openai(
        {"id": "m", "content": [{"type": "text", "text": "OK"}], "stop_reason": "max_tokens", "usage": {}},
        model_fallback="fallback-model",
    )
    assert text_only["model"] == "fallback-model"
    assert text_only["choices"][0]["finish_reason"] == "length"
    assert text_only["choices"][0]["message"]["content"] == "OK"


async def _lines(text: str):
    for line in text.splitlines():
        yield line


def test_anthropic_stream_lines_translates_text_usage_and_done():
    async def scenario() -> list[str]:
        return [line async for line in anthropic_stream_lines(_lines(SAMPLE_SSE), model_fallback="m")]

    lines = asyncio.run(scenario())
    assert lines[-1] == "data: [DONE]"
    chunks: list[dict[str, Any]] = []
    for line in lines:
        if line == "data: [DONE]":
            continue
        assert line.startswith("data: ")
        chunks.append(json.loads(line[6:]))
    content = ""
    finish_reasons = []
    usage_chunk = None
    for chunk in chunks:
        if chunk.get("usage"):
            usage_chunk = chunk
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                finish_reasons.append(choice["finish_reason"])
            content += (choice.get("delta") or {}).get("content") or ""
    assert content == "OK"
    assert finish_reasons == ["stop"]
    assert usage_chunk is not None
    assert usage_chunk["choices"] == []
    assert usage_chunk["usage"]["prompt_tokens"] == 11
    assert usage_chunk["usage"]["completion_tokens"] == 2
    assert usage_chunk["usage"]["total_tokens"] == 13


def test_anthropic_stream_lines_translates_tool_calls_and_errors():
    tool_sse = (
        'data: {"type":"message_start","message":{"id":"msg_t","model":"deepseek-chat","usage":{"input_tokens":5}}}\n\n'
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_9","name":"read_file"}}\n\n'
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":"}}\n\n'
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"\\"a\\"}"}}\n\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":3}}\n\n'
        'data: {"type":"message_stop"}\n\n'
    )

    async def scenario() -> list[str]:
        return [line async for line in anthropic_stream_lines(_lines(tool_sse), model_fallback="m")]

    chunks = [json.loads(line[6:]) for line in asyncio.run(scenario()) if line != "data: [DONE]"]
    tool_deltas: list[dict[str, Any]] = []
    for chunk in chunks:
        for choice in chunk.get("choices") or []:
            tool_deltas.extend((choice.get("delta") or {}).get("tool_calls") or [])
    assert tool_deltas[0] == {
        "index": 0,
        "id": "toolu_9",
        "type": "function",
        "function": {"name": "read_file", "arguments": ""},
    }
    assert "".join((delta.get("function") or {}).get("arguments") or "" for delta in tool_deltas) == '{"path":"a"}'
    assert any(choice.get("finish_reason") == "tool_calls" for chunk in chunks for choice in chunk.get("choices") or [])

    async def error_scenario() -> list[str]:
        error_sse = 'data: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'
        return [line async for line in anthropic_stream_lines(_lines(error_sse), model_fallback="m")]

    with pytest.raises(httpx.RemoteProtocolError, match="Overloaded"):
        asyncio.run(error_scenario())


def test_probe_anthropic_tolerates_missing_models_endpoint(tmp_path: Path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path,
        provider_probe_timeout_seconds=2.0,
        notification_worker_enabled=False,
        otlp_worker_enabled=False,
    )
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "url": str(request.url),
                "api_key": request.headers.get("x-api-key"),
                "version": request.headers.get("anthropic-version"),
                "accept": request.headers.get("accept"),
            }
        )
        if request.url.path.endswith("/v1/models"):
            return httpx.Response(404, json={"type": "error", "error": {"message": "Not Found"}})
        if request.url.path.endswith("/v1/messages"):
            payload = json.loads(request.content.decode())
            if payload.get("stream"):
                return httpx.Response(200, text=SAMPLE_SSE, headers={"content-type": "text/event-stream"})
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "deepseek-chat",
                    "content": [{"type": "text", "text": "OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 11, "output_tokens": 1},
                },
            )
        return httpx.Response(404)

    async def scenario() -> dict[str, Any]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(provider_probe, "client_for_url", lambda _url: client)
        try:
            return await provider_probe.probe_provider_endpoint(
                base_url="https://api.deepseek.com/anthropic",
                api_key="sk-ant",
                models=["deepseek-chat"],
                model=None,
                stream=True,
                settings=settings,
                kind="anthropic",
            )
        finally:
            await client.aclose()

    result = asyncio.run(scenario())
    assert result["ok"] is True
    assert result["model_tested"] == "deepseek-chat"
    assert result["models"] == []
    assert [step["name"] for step in result["steps"]] == ["models", "chat", "stream"]
    assert result["steps"][0]["ok"] is False
    assert "not available" in result["steps"][0]["detail"]
    assert result["steps"][1]["ok"] is True
    assert result["steps"][1]["reply_preview"] == "OK"
    assert result["steps"][2]["ok"] is True
    assert result["steps"][2]["first_token_ms"] is not None
    assert seen
    assert all(item["api_key"] == "sk-ant" for item in seen)
    assert all(item["version"] == "2023-06-01" for item in seen)
    assert any(item["url"].endswith("/anthropic/v1/messages") for item in seen)
    assert all(
        item["url"].endswith("/anthropic/v1/models") or item["url"].endswith("/anthropic/v1/messages") for item in seen
    )


def test_anthropic_provider_create_and_probe_kind_is_forwarded(tmp_path: Path, monkeypatch):
    captured: list[dict[str, Any]] = []

    async def fake_probe(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {
            "ok": True,
            "status_code": 200,
            "latency_ms": 5,
            "models": [],
            "model_tested": "deepseek-chat",
            "detail": "",
            "steps": [{"name": "chat", "ok": True, "status_code": 200, "latency_ms": 5, "detail": ""}],
        }

    monkeypatch.setattr("app.api.providers.probe_provider_endpoint", fake_probe)
    settings = Settings(
        data_dir=tmp_path,
        allow_anonymous=False,
        notification_worker_enabled=False,
        otlp_worker_enabled=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post(
            "/api/providers",
            json={
                "name": "deepseek-anthropic",
                "kind": "anthropic",
                "base_url": "https://api.deepseek.com/anthropic/",
                "api_key": "sk-ant",
                "models": ["deepseek-chat"],
            },
        )
        assert created.status_code == 201, created.text
        provider = created.json()
        assert provider["kind"] == "anthropic"
        assert provider["base_url"] == "https://api.deepseek.com/anthropic"

        draft = client.post(
            "/api/providers/test-connection",
            json={
                "kind": "anthropic",
                "base_url": "https://api.deepseek.com/anthropic",
                "api_key": "sk-ant",
                "models": ["deepseek-chat"],
            },
        )
        assert draft.status_code == 200
        saved = client.post(f"/api/providers/{provider['id']}/test")
        assert saved.status_code == 200

    assert captured[0]["kind"] == "anthropic"
    assert captured[1]["kind"] == "anthropic"
    assert captured[1]["api_key"] == "sk-ant"


def test_anthropic_provider_live_gateway_nonstream_and_stream(tmp_path: Path):
    monkeypatch_holder: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/messages") and request.url.path.startswith("/anthropic/"):
            payload = json.loads(request.content.decode())
            monkeypatch_holder.setdefault("requests", []).append(
                {
                    "headers": dict(request.headers),
                    "payload": payload,
                }
            )
            if payload.get("stream"):
                return httpx.Response(200, text=SAMPLE_SSE, headers={"content-type": "text/event-stream"})
            return httpx.Response(
                200,
                json={
                    "id": "msg_live",
                    "type": "message",
                    "role": "assistant",
                    "model": "deepseek-chat",
                    "content": [{"type": "text", "text": "Anthropic OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 9, "output_tokens": 3},
                },
            )
        return httpx.Response(404, json={"error": {"message": "not mocked"}})

    settings = Settings(
        data_dir=tmp_path,
        allow_anonymous=False,
        notification_worker_enabled=False,
        otlp_worker_enabled=False,
        provider_probe_timeout_seconds=2.0,
        upstream_timeout_seconds=5.0,
    )
    app = create_app(settings)
    gateway_key = (tmp_path / "gateway_key.txt").read_text(encoding="utf-8").strip()

    async def scenario() -> None:
        upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        original_invoke_client = invoke_module.client_for_url
        original_gateway_client = gateway_module.client_for_url
        invoke_module.client_for_url = lambda _url: upstream_client  # type: ignore[assignment]
        gateway_module.client_for_url = lambda _url: upstream_client  # type: ignore[assignment]
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10.0) as client:
                created = await client.post(
                    "/api/providers",
                    json={
                        "name": "deepseek-anthropic",
                        "kind": "anthropic",
                        "base_url": "https://api.deepseek.com/anthropic",
                        "api_key": "sk-live",
                        "models": ["deepseek-chat"],
                    },
                )
                assert created.status_code == 201, created.text
                auth = {"Authorization": f"Bearer {gateway_key}"}

                chat = await client.post(
                    "/v1/chat/completions",
                    headers=auth,
                    json={
                        "model": "deepseek-anthropic/deepseek-chat",
                        "messages": [
                            {"role": "system", "content": "Be concise."},
                            {"role": "user", "content": "Hello"},
                        ],
                    },
                )
                assert chat.status_code == 200, chat.text
                body = chat.json()
                assert body["object"] == "chat.completion"
                assert body["choices"][0]["message"]["content"] == "Anthropic OK"
                assert body["choices"][0]["finish_reason"] == "stop"
                assert body["usage"]["prompt_tokens"] == 9
                assert chat.headers["X-ModelGuard-Provider"] == "deepseek-anthropic"
                trace_id = chat.headers["X-ModelGuard-Trace-Id"]
                trace = (await client.get(f"/api/traces/{trace_id}")).json()["trace"]
                assert trace["status"] == "success"
                assert trace["response_text"] == "Anthropic OK"
                assert trace["total_tokens"] == 12
                assert trace["tokens_estimated"] is False

                stream = await client.post(
                    "/v1/chat/completions",
                    headers=auth,
                    json={
                        "model": "deepseek-anthropic/deepseek-chat",
                        "messages": [{"role": "user", "content": "Stream"}],
                        "stream": True,
                    },
                )
                assert stream.status_code == 200, stream.text
                raw_lines = [line for line in stream.text.splitlines() if line.startswith("data:")]
                content = ""
                for raw in raw_lines:
                    data = raw[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    chunk = json.loads(data)
                    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                    content += delta.get("content") or ""
                assert content == "OK"
                stream_trace_id = stream.headers["X-ModelGuard-Trace-Id"]
                stream_trace = (await client.get(f"/api/traces/{stream_trace_id}")).json()["trace"]
                assert stream_trace["status"] == "success"
                assert stream_trace["streamed"] is True
                assert stream_trace["response_text"] == "OK"
                assert stream_trace["total_tokens"] == 13
                assert stream_trace["tokens_estimated"] is False
                assert stream_trace["first_token_ms"] is not None
        finally:
            invoke_module.client_for_url = original_invoke_client  # type: ignore[assignment]
            gateway_module.client_for_url = original_gateway_client  # type: ignore[assignment]
            await upstream_client.aclose()

    asyncio.run(scenario())
    requests_seen = monkeypatch_holder["requests"]
    assert len(requests_seen) == 2
    first = requests_seen[0]
    assert first["headers"]["x-api-key"] == "sk-live"
    assert first["headers"]["anthropic-version"] == "2023-06-01"
    assert first["payload"]["model"] == "deepseek-chat"
    assert first["payload"]["system"] == "Be concise."
    assert first["payload"]["messages"] == [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]
    assert first["payload"]["max_tokens"] == 4096
    second_payload = requests_seen[1]["payload"]
    assert second_payload["stream"] is True
    assert second_payload["messages"][0]["role"] == "user"


def test_anthropic_headers_use_x_api_key():
    headers = anthropic_headers("k", stream=True)
    assert headers["x-api-key"] == "k"
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["Accept"] == "text/event-stream"
