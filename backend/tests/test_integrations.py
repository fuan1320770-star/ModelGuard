from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from app.config import Settings
from app.main import create_app
from app.models import NotificationEvent, TraceExport, utcnow
from app.services.litellm_ingest import normalize_litellm_payload
from app.services.telemetry_export import (
    build_otlp_payload,
    mask_endpoint,
    otlp_span_id,
    otlp_trace_id,
    process_due,
)
from fastapi.testclient import TestClient
from sqlalchemy import func, select


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _key(client: TestClient) -> str:
    return client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text().strip()


def _trace_attributes(payload: dict[str, Any]) -> dict[str, Any]:
    span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    attributes: dict[str, Any] = {}
    for item in span["attributes"]:
        value = item["value"]
        if "stringValue" in value:
            attributes[item["key"]] = value["stringValue"]
        elif "intValue" in value:
            attributes[item["key"]] = int(value["intValue"])
        elif "doubleValue" in value:
            attributes[item["key"]] = value["doubleValue"]
        elif "boolValue" in value:
            attributes[item["key"]] = value["boolValue"]
    return attributes


def test_otlp_endpoint_and_langfuse_auth_settings(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        langfuse_host="http://langfuse.local:3000/",
        langfuse_public_key="pk-lf-123",
        langfuse_secret_key="sk-lf-456",
    )
    assert settings.otlp_export_enabled
    assert settings.resolved_otlp_endpoint == "http://langfuse.local:3000/api/public/otel/v1/traces"
    token = base64.b64encode(b"pk-lf-123:sk-lf-456").decode()
    assert settings.otlp_extra_headers["Authorization"] == f"Basic {token}"

    explicit = make_settings(
        tmp_path,
        otlp_endpoint="https://collector.example/v1/traces?token=secret",
        otlp_headers="X-Token=abc;X-Env=prod",
        langfuse_host="http://ignored:3000",
    )
    assert explicit.resolved_otlp_endpoint.startswith("https://collector.example/v1/traces")
    assert explicit.otlp_extra_headers == {"X-Token": "abc", "X-Env": "prod"}
    assert mask_endpoint(explicit.resolved_otlp_endpoint) == "https://collector.example/v1/traces"

    as_json = make_settings(tmp_path, otlp_headers='{"Authorization": "Bearer xyz", "X-Org": "mg"}')
    assert as_json.otlp_extra_headers == {"Authorization": "Bearer xyz", "X-Org": "mg"}

    disabled = make_settings(tmp_path, otlp_enabled=False, otlp_endpoint="http://collector/v1/traces")
    assert disabled.otlp_export_enabled is False


def test_otlp_payload_mapping_and_error_status(tmp_path: Path):
    settings = make_settings(tmp_path, otlp_service_name="modelguard-test")
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "X-ModelGuard-Session": "ses_otlp"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert response.status_code == 200
        trace_id = response.headers["X-ModelGuard-Trace-Id"]

        from app.models import Trace

        with app.state.session_factory() as db:
            trace = db.get(Trace, trace_id)
            payload = build_otlp_payload(trace, settings)
            error_trace = Trace(
                id="trc_error_case",
                provider_name="mock-lab",
                requested_model="req-model",
                model="up-model",
                source="gateway",
                status="error",
                http_status=502,
                latency_ms=250,
                prompt_tokens=4,
                completion_tokens=0,
                total_tokens=4,
                cost_usd=0.0001,
                request_json={"messages": [{"role": "user", "content": "hi"}]},
                response_text="",
                error="Upstream failed",
                session_id="ses_err",
                created_at=utcnow(),
            )
            error_payload = build_otlp_payload(error_trace, settings)

    span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert span["traceId"] == otlp_trace_id(trace_id)
    assert span["spanId"] == otlp_span_id(trace_id)
    assert len(span["traceId"]) == 32 and len(span["spanId"]) == 16
    attrs = _trace_attributes(payload)
    assert attrs["langfuse.observation.type"] == "generation"
    assert attrs["langfuse.observation.model.name"] == "mock-orion-large"
    assert attrs["gen_ai.request.model"] == "mock-orion-large"
    assert attrs["langfuse.session.id"] == "ses_otlp"
    assert attrs["modelguard.trace.id"] == trace_id
    assert attrs["modelguard.trace.source"] == "gateway"
    assert attrs["langfuse.observation.level"] == "DEFAULT"
    assert attrs["gen_ai.usage.input_tokens"] > 0
    assert "ping" in attrs["langfuse.observation.input"]
    assert attrs["langfuse.observation.output"]
    assert span["status"]["code"] == 1
    assert int(span["endTimeUnixNano"]) >= int(span["startTimeUnixNano"])
    resource = payload["resourceSpans"][0]["resource"]["attributes"]
    assert any(item["key"] == "service.name" and item["value"]["stringValue"] == "modelguard-test" for item in resource)

    err_span = error_payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    err_attrs = _trace_attributes(error_payload)
    assert err_span["status"] == {"code": 2, "message": "Upstream failed"}
    assert err_attrs["langfuse.observation.level"] == "ERROR"
    assert err_attrs["langfuse.observation.status_message"] == "Upstream failed"
    assert err_attrs["http.response.status_code"] == 502


def test_gateway_trace_export_outbox_retry_and_success(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        otlp_endpoint="http://collector.test/v1/traces",
        langfuse_public_key="pk",
        langfuse_secret_key="sk",
        otlp_max_attempts=2,
        otlp_retry_seconds=1.0,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        for index in range(2):
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}", "X-ModelGuard-Session": f"ses_export_{index}"},
                json={"model": "mock-orion-large", "messages": [{"role": "user", "content": f"hello {index}"}]},
            )
            assert response.status_code == 200

        overview = client.get("/api/integrations").json()
        assert overview["otlp"]["enabled"] is True
        assert overview["otlp"]["endpoint"] == "http://collector.test/v1/traces"
        assert overview["otlp"]["auth_configured"] is True
        assert overview["otlp"]["stats"]["pending"] == 2
        exports = client.get("/api/integrations/exports").json()
        assert len(exports["items"]) == 2
        assert all(item["status"] == "pending" for item in exports["items"])

        captured: list[httpx.Request] = []
        fail_next = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            if fail_next["count"] > 0:
                fail_next["count"] -= 1
                return httpx.Response(503, text="collector unavailable")
            return httpx.Response(200, json={})

        factory = app.state.session_factory

        async def run_once(**kwargs: Any) -> dict[str, int]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
                return await process_due(factory, settings, client=mock_http, **kwargs)

        def run(**kwargs: Any) -> dict[str, int]:
            return asyncio.run(run_once(**kwargs))

        first = run()
        assert first == {"exports": 2, "sent": 2, "failed": 0}
        assert len(captured) == 2
        request = captured[0]
        assert str(request.url) == "http://collector.test/v1/traces"
        expected_auth = base64.b64encode(b"pk:sk").decode()
        assert request.headers["authorization"] == f"Basic {expected_auth}"
        body = json.loads(request.content)
        attrs = _trace_attributes(body)
        assert attrs["langfuse.session.id"] in {"ses_export_0", "ses_export_1"}

        status = client.get("/api/integrations").json()
        assert status["otlp"]["stats"]["sent"] == 2
        assert status["otlp"]["stats"]["pending"] == 0
        assert status["otlp"]["last_sent_at"] is not None

        # A new trace fails once, then succeeds after the retry window.
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "X-ModelGuard-Session": "ses_export_retry"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "retry me"}]},
        )
        assert response.status_code == 200
        fail_next["count"] = 1
        failed = run()
        assert failed == {"exports": 1, "sent": 0, "failed": 1}
        rows = client.get("/api/integrations/exports", params={"status": "retrying"}).json()["items"]
        assert len(rows) == 1
        assert rows[0]["attempts"] == 1
        assert "503" in rows[0]["last_error"]
        assert rows[0]["next_attempt_at"] is not None

        # Not due yet: nothing is sent.
        early = run(now=utcnow())
        assert early == {"exports": 0, "sent": 0, "failed": 0}

        later = run(now=utcnow() + timedelta(seconds=5))
        assert later == {"exports": 1, "sent": 1, "failed": 0}
        sent_rows = client.get("/api/integrations/exports", params={"status": "sent"}).json()["items"]
        assert len(sent_rows) == 3

        # Permanent failure -> failed, then requeued via the API.
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "X-ModelGuard-Session": "ses_export_dead"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "fail hard"}]},
        )
        assert response.status_code == 200
        fail_next["count"] = 5
        run()
        run(now=utcnow() + timedelta(seconds=5))
        failed_rows = client.get("/api/integrations/exports", params={"status": "failed"}).json()["items"]
        assert len(failed_rows) == 1
        assert failed_rows[0]["attempts"] == 2

        retry = client.post("/api/integrations/exports/retry")
        assert retry.status_code == 200 and retry.json()["requeued"] == 1
        requeued = client.get("/api/integrations/exports", params={"status": "pending"}).json()["items"]
        assert len(requeued) == 1
        assert client.get("/api/integrations").json()["otlp"]["stats"]["pending"] == 1


def _litellm_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "chatcmpl-abc",
        "litellm_call_id": "call_abc123",
        "call_type": "acompletion",
        "model": "gpt-4o-mini",
        "model_group": "chat-fast",
        "custom_llm_provider": "openai",
        "messages": [{"role": "user", "content": "hi from litellm"}],
        "response": {
            "choices": [{"message": {"role": "assistant", "content": "hello there"}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        },
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        "response_cost": 0.0012,
        "startTime": "2026-12-18T10:00:00Z",
        "endTime": "2026-12-18T10:00:01.500000Z",
        "status": "success",
        "stream": False,
        "metadata": {
            "session_id": "ses_litellm_1",
            "user_api_key_alias": "team-alpha",
            "status_code": 200,
        },
    }
    payload.update(overrides)
    return payload


def test_litellm_ingest_endpoint_and_dedupe(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        headers = {"Authorization": f"Bearer {key}"}

        assert client.get("/api/integrations").json()["litellm"]["traces"] == 0
        unauthorized = client.post("/api/integrations/litellm/logs", json=_litellm_payload())
        assert unauthorized.status_code == 401
        bad = client.post("/api/integrations/litellm/logs", headers=headers, json={"unexpected": True})
        assert bad.status_code == 400

        created = client.post("/api/integrations/litellm/logs", headers=headers, json=_litellm_payload())
        assert created.status_code == 200
        body = created.json()
        assert body["ingested"] == 1 and body["deduped"] == 0
        trace_id = body["trace_ids"][0]

        trace = client.get(f"/api/traces/{trace_id}").json()["trace"]
        assert trace["source"] == "litellm"
        assert trace["status"] == "success"
        assert trace["model"] == "gpt-4o-mini"
        assert trace["requested_model"] == "chat-fast"
        assert trace["provider_name"] == "openai"
        assert trace["session_id"] == "ses_litellm_1"
        assert trace["client"] == "team-alpha"
        assert trace["total_tokens"] == 10
        assert trace["prompt_tokens"] == 7 and trace["completion_tokens"] == 3
        assert trace["tokens_estimated"] is False
        assert trace["cost_usd"] == 0.0012
        assert trace["latency_ms"] == 1500
        assert trace["http_status"] == 200
        assert trace["response_text"] == "hello there"
        assert trace["request_json"]["messages"][0]["content"] == "hi from litellm"
        assert trace["endpoint"] == "/litellm/acompletion"
        assert trace["created_at"].startswith("2026-12-18T10:00:00")
        assert trace["metadata"]["litellm_call_id"] == "call_abc123"

        duplicate = client.post("/api/integrations/litellm/logs", headers=headers, json=_litellm_payload())
        assert duplicate.json() == {"ingested": 0, "deduped": 1, "trace_ids": [trace_id]}
        listing = client.get("/api/traces", params={"source": "litellm"}).json()
        assert listing["total"] == 1

        # Batch with a wrapper object, a failed call and a standard_logging_object wrapper.
        failed = _litellm_payload(
            litellm_call_id="call_fail_1",
            id="chatcmpl-fail",
            model="claude-3-5-sonnet",
            custom_llm_provider="anthropic",
            status="failure",
            response=None,
            usage={},
            response_cost=0,
            exception="RateLimitError: 429 Too Many Requests",
            metadata={"session_id": "ses_litellm_fail", "status_code": 429},
        )
        wrapped = {
            "standard_logging_object": _litellm_payload(
                litellm_call_id="call_wrapped_1",
                id="chatcmpl-wrapped",
                response_cost=None,
                usage={},
                response={"choices": [{"message": {"role": "assistant", "content": "wrapped ok"}}]},
                metadata={"session_id": "ses_wrapped"},
            )
        }
        batch = client.post("/api/integrations/litellm/logs", headers=headers, json={"events": [failed, wrapped]})
        assert batch.status_code == 200
        batch_body = batch.json()
        assert batch_body["ingested"] == 2
        failed_id, wrapped_id = batch_body["trace_ids"]

        failed_trace = client.get(f"/api/traces/{failed_id}").json()["trace"]
        assert failed_trace["status"] == "error"
        assert failed_trace["http_status"] == 429
        assert "RateLimitError" in failed_trace["error"]
        assert failed_trace["provider_name"] == "anthropic"
        assert failed_trace["session_id"] == "ses_litellm_fail"
        assert failed_trace["tokens_estimated"] is True
        assert failed_trace["total_tokens"] > 0

        wrapped_trace = client.get(f"/api/traces/{wrapped_id}").json()["trace"]
        assert wrapped_trace["response_text"] == "wrapped ok"
        assert wrapped_trace["total_tokens"] > 0
        assert wrapped_trace["tokens_estimated"] is True

        with app.state.session_factory() as db:
            events = list(db.scalars(select(NotificationEvent).where(NotificationEvent.type == "trace.error")))
            assert len(events) == 1
            assert events[0].trace_id == failed_id
            assert events[0].source == "litellm"

        meta = client.get("/api/integrations").json()
        assert meta["litellm"]["traces"] == 3
        assert meta["litellm"]["last_ingested_at"] is not None


def test_litellm_ingest_via_x_api_key_and_otlp_export(tmp_path: Path):
    settings = make_settings(tmp_path, otlp_endpoint="http://collector.test/v1/traces", otlp_max_attempts=2)
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        response = client.post(
            "/api/integrations/litellm/logs",
            headers={"X-API-Key": key},
            json=_litellm_payload(litellm_call_id="call_export_1", metadata={"session_id": "ses_export_ll"}),
        )
        assert response.status_code == 200
        trace_id = response.json()["trace_ids"][0]

        with app.state.session_factory() as db:
            export = db.scalar(select(TraceExport).where(TraceExport.trace_id == trace_id))
            assert export is not None and export.status == "pending"

        captured: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content))
            return httpx.Response(202, json={})

        async def run_export() -> dict[str, int]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
                return await process_due(app.state.session_factory, settings, client=mock_http)

        stats = asyncio.run(run_export())
        assert stats == {"exports": 1, "sent": 1, "failed": 0}
        attrs = _trace_attributes(captured[0])
        assert attrs["modelguard.trace.source"] == "litellm"
        assert attrs["langfuse.trace.metadata.litellm_call_id"] == "call_export_1"
        assert attrs["langfuse.session.id"] == "ses_export_ll"

        with app.state.session_factory() as db:
            export = db.scalar(select(TraceExport).where(TraceExport.trace_id == trace_id))
            assert export.status == "sent" and export.response_status == 202
            assert db.scalar(select(func.count()).select_from(TraceExport)) == 1


def test_normalize_litellm_metadata_variants_and_callback_script(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        payload = _litellm_payload(
            litellm_call_id="call_headers_1",
            metadata={"headers": {"X-ModelGuard-Session": "ses_header"}, "trace_id": "other"},
            response_cost=None,
            usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        )
        response = client.post(
            "/api/integrations/litellm/logs",
            headers={"Authorization": f"Bearer {key}"},
            json=payload,
        )
        assert response.status_code == 200
        trace = client.get(f"/api/traces/{response.json()['trace_ids'][0]}").json()["trace"]
        assert trace["session_id"] == "ses_header"

        normalized = normalize_litellm_payload(
            {
                "model": "local-model",
                "prompt": "plain prompt",
                "response_text": "plain answer",
                "start_time": 1000.0,
                "end_time": 1002.5,
                "metadata": {"custom_llm_provider": "vllm", "latency_ms": 2500},
            }
        )
        assert normalized["requested_model"] == "local-model"
        assert normalized["request_json"]["messages"] == [{"role": "user", "content": "plain prompt"}]
        assert normalized["response_text"] == "plain answer"
        assert normalized["latency_ms"] == 2500
        assert normalized["session_id"] is None

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "litellm_callback.py"
    spec = importlib.util.spec_from_file_location("litellm_callback", script_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert isinstance(module.proxy_handler_instance, module.ModelGuardLogger)

    built = module.build_logging_payload(
        {
            "litellm_call_id": "call_cb_1",
            "model": "gpt-4o-mini",
            "model_group": "fast",
            "custom_llm_provider": "openai",
            "messages": [{"role": "user", "content": "from callback"}],
            "litellm_params": {
                "metadata": {"headers": {"X-ModelGuard-Session": "ses_cb"}, "user_api_key_alias": "team-b"}
            },
            "response_cost": 0.002,
            "stream": False,
        },
        {"choices": [{"message": {"role": "assistant", "content": "callback reply"}}], "usage": {"total_tokens": 9}},
        "2026-12-18T11:00:00Z",
        "2026-12-18T11:00:00.250000Z",
        failed=False,
    )
    assert built["status"] == "success"
    assert built["metadata"]["session_id"] == "ses_cb"
    assert built["response"]["choices"][0]["message"]["content"] == "callback reply"
    assert built["startTime"].startswith("2026-12-18T11:00:00")

    failed = module.build_logging_payload(
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "x"}]},
        None,
        None,
        None,
        failed=True,
        exception=RuntimeError("boom"),
    )
    assert failed["status"] == "failure"
    assert failed["exception"] == "boom"

    captured: list[Any] = []

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    original = module.urllib.request.urlopen

    def fake_urlopen(request, timeout=None):
        captured.append((request, timeout))
        return FakeResponse()

    module.urllib.request.urlopen = fake_urlopen
    try:
        ok = module.send_payload({"model": "m"}, base_url="http://mg.local:8000/", api_key="mg_test", timeout=3.0)
    finally:
        module.urllib.request.urlopen = original
    assert ok is True
    request, timeout = captured[0]
    assert request.full_url == "http://mg.local:8000/api/integrations/litellm/logs"
    assert request.headers["Authorization"] == "Bearer mg_test"
    assert timeout == 3.0
    assert json.loads(request.data)["model"] == "m"
