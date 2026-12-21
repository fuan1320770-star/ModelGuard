"""On-demand integration self-checks.

Each check exercises the real adapter path instead of only reporting config:
Langfuse/OTLP posts a synthetic OTLP span, LiteLLM runs a StandardLoggingPayload
through the ingest service, Falco imports a sample alert, ToolGate evaluates a
sample MCP-style tool call and OpenHands-style clients call the OpenAI-compatible
gateway through the ASGI app.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import Trace, utcnow
from .falco_ingest import import_falco_alerts
from .litellm_ingest import ingest_litellm_batch
from .telemetry_export import build_otlp_payload
from .tool_policy import evaluate_tool_call


def _litellm_sample() -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "id": f"chatcmpl-{new_id('probe')}",
        "litellm_call_id": new_id("call"),
        "call_type": "completion",
        "model": "modelguard-integration-probe",
        "model_group": "modelguard-integration-probe",
        "custom_llm_provider": "modelguard",
        "messages": [{"role": "user", "content": "integration self-check"}],
        "response": {
            "choices": [{"message": {"role": "assistant", "content": "integration self-check ok"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6},
        },
        "usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6},
        "response_cost": 0.0,
        "startTime": now.isoformat().replace("+00:00", "Z"),
        "endTime": now.isoformat().replace("+00:00", "Z"),
        "status": "success",
        "stream": False,
        "metadata": {"session_id": "ses_integration_check", "status_code": 200},
    }


async def check_langfuse(settings: Settings, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    endpoint = settings.resolved_otlp_endpoint
    if not endpoint:
        return {
            "configured": False,
            "ok": False,
            "skipped": True,
            "detail": "Set MODELGUARD_LANGFUSE_HOST or MODELGUARD_OTLP_ENDPOINT to test export",
        }
    now = utcnow()
    trace = Trace(
        id=new_id("trc"),
        workspace_id=settings.otlp_ingest_workspace_id,
        session_id="ses_integration_check",
        user_id="integration-check",
        provider_name="modelguard",
        requested_model="integration-probe",
        model="integration-probe",
        endpoint="/v1/chat/completions",
        source="probe",
        status="success",
        latency_ms=12,
        prompt_tokens=3,
        completion_tokens=3,
        total_tokens=6,
        request_json={"messages": [{"role": "user", "content": "integration self-check"}]},
        response_message={"role": "assistant", "content": "integration self-check ok"},
        response_text="integration self-check ok",
        client="modelguard-integration-check",
        metadata_json={"integration_check": True},
        created_at=now,
    )
    payload = build_otlp_payload(trace, settings)
    headers = settings.otlp_extra_headers
    started = time.perf_counter()
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=settings.otlp_timeout_seconds)
    try:
        response = await http.post(endpoint, json=payload, headers=headers)
    except Exception as exc:  # noqa: BLE001 - report connection failures as check output
        return {
            "configured": True,
            "ok": False,
            "endpoint": endpoint,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "detail": str(exc)[:500],
        }
    finally:
        if owns_client:
            await http.aclose()
    return {
        "configured": True,
        "ok": response.is_success,
        "endpoint": endpoint,
        "status_code": response.status_code,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "detail": response.text[:300] if not response.is_success else "OTLP span accepted",
    }


def check_litellm(factory: sessionmaker[Session], settings: Settings) -> dict[str, Any]:
    if not settings.litellm_ingest_enabled:
        return {
            "configured": False,
            "ok": False,
            "skipped": True,
            "detail": "LiteLLM ingestion is disabled (MODELGUARD_LITELLM_INGEST_ENABLED=false)",
        }
    result = ingest_litellm_batch(factory, settings, [_litellm_sample()])
    return {
        "configured": True,
        "ok": bool(result["trace_ids"]),
        "ingested": result["ingested"],
        "deduped": result["deduped"],
        "trace_ids": result["trace_ids"],
    }


def check_falco(factory: sessionmaker[Session], settings: Settings) -> dict[str, Any]:
    if not settings.falco_ingest_enabled:
        return {
            "configured": False,
            "ok": False,
            "skipped": True,
            "detail": "Falco ingestion is disabled (MODELGUARD_FALCO_INGEST_ENABLED=false)",
        }
    sample = {
        "time": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "rule": "ModelGuard integration self-check",
        "priority": "Warning",
        "source": "syscall",
        "hostname": "integration-check",
        "output": "Synthetic Falco alert from ModelGuard integration check",
        "tags": ["integration-check"],
        "output_fields": {
            "mg.session": "ses_integration_check",
            "mg.agent": "integration-check",
            "proc.name": "sh",
            "proc.cmdline": "echo integration-check",
        },
    }
    result = import_falco_alerts(factory, settings, [sample], notify=False)
    return {
        "configured": True,
        "ok": bool(result.get("ingested")),
        **{key: value for key, value in result.items() if key in {"ingested", "findings_created", "sessions"}},
    }


def check_toolgate(factory: sessionmaker[Session], settings: Settings) -> dict[str, Any]:
    with factory() as db:
        result = evaluate_tool_call(
            factory,
            db,
            settings,
            tool_name="run_shell",
            arguments={"command": "ls -la"},
            session_id="ses_integration_check",
            agent="mcp-integration-check",
            source="check",
            call_id=new_id("call"),
            notify=False,
        )
        db.commit()
    return {
        "configured": True,
        "ok": bool(result.decision_id),
        "decision": result.decision,
        "decision_id": result.decision_id,
        "reason": result.reason,
        "severity": result.severity,
    }


async def check_openhands(app: Any, headers: dict[str, str]) -> dict[str, Any]:
    transport = httpx.ASGITransport(app=app)
    started = time.perf_counter()
    async with httpx.AsyncClient(transport=transport, base_url="http://modelguard") as client:
        models = await client.get("/v1/models", headers=headers)
        if not models.is_success:
            return {
                "configured": True,
                "ok": False,
                "status_code": models.status_code,
                "detail": models.text[:300],
            }
        model_ids = [item.get("id") for item in models.json().get("data", [])]
        model = "mock-orion-large" if "mock-orion-large" in model_ids else (model_ids[0] if model_ids else None)
        if not model:
            return {"configured": True, "ok": False, "detail": "No models configured on the gateway"}
        chat = await client.post(
            "/v1/chat/completions",
            headers={**headers, "X-ModelGuard-Session": "ses_integration_check"},
            json={"model": model, "messages": [{"role": "user", "content": "OpenHands integration self-check"}]},
        )
    return {
        "configured": True,
        "ok": chat.is_success,
        "status_code": chat.status_code,
        "model": model,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "detail": "OpenAI-compatible gateway responded" if chat.is_success else chat.text[:300],
    }


async def run_integration_check(
    kind: str,
    *,
    factory: sessionmaker[Session],
    settings: Settings,
    app: Any,
    headers: dict[str, str],
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    kinds = ["langfuse", "litellm", "falco", "mcp", "openhands"] if kind == "all" else [kind]
    results: dict[str, Any] = {}
    for item in kinds:
        if item == "langfuse":
            results[item] = await check_langfuse(settings, client=client)
        elif item == "litellm":
            results[item] = check_litellm(factory, settings)
        elif item == "falco":
            results[item] = check_falco(factory, settings)
        elif item in {"mcp", "toolgate"}:
            results[item] = check_toolgate(factory, settings)
        elif item == "openhands":
            results[item] = await check_openhands(app, headers)
        else:
            results[item] = {"configured": False, "ok": False, "detail": f"Unknown check: {item}"}
    failed = [name for name, result in results.items() if not result.get("ok") and not result.get("skipped")]
    return {"checks": results, "ok": not failed, "failed": failed}
