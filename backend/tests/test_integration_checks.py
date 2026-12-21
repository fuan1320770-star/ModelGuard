from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from app.config import Settings
from app.main import create_app
from app.services.integration_checks import check_langfuse
from fastapi.testclient import TestClient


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


def test_integration_checks_exercise_real_adapters(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        key = _key(client)
        headers = {"Authorization": f"Bearer {key}"}

        litellm = client.post("/api/integrations/checks/litellm", headers=headers)
        assert litellm.status_code == 200
        body = litellm.json()
        assert body["ok"] is True
        assert body["ingested"] == 1
        trace_id = body["trace_ids"][0]

        traces = client.get("/api/traces", headers=headers).json()["items"]
        assert any(item["id"] == trace_id and item["source"] == "litellm" for item in traces)

        falco = client.post("/api/integrations/checks/falco", headers=headers).json()
        assert falco["ok"] is True
        assert falco["ingested"] == 1
        assert falco["findings_created"] >= 1
        assert "ses_integration_check" in falco["sessions"]

        mcp = client.post("/api/integrations/checks/mcp", headers=headers).json()
        assert mcp["ok"] is True
        assert mcp["decision"] in {"allow", "deny", "require_approval"}
        assert mcp["decision_id"]

        openhands = client.post("/api/integrations/checks/openhands", headers=headers).json()
        assert openhands["ok"] is True
        assert openhands["status_code"] == 200
        assert openhands["model"] in {"mock-orion-large", "mock-orion-small"}

        langfuse = client.post("/api/integrations/checks/langfuse", headers=headers).json()
        assert langfuse["configured"] is False
        assert langfuse["skipped"] is True

        combined = client.post("/api/integrations/checks/all", headers=headers)
        assert combined.status_code == 200
        payload = combined.json()
        assert set(payload["checks"]) == {"langfuse", "litellm", "falco", "mcp", "openhands"}
        assert "langfuse" not in payload["failed"]

        unknown = client.post("/api/integrations/checks/nope", headers=headers)
        assert unknown.status_code == 404


def test_integration_check_langfuse_posts_otlp_span(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        langfuse_host="http://langfuse.test:3000",
        langfuse_public_key="pk-lf-test",
        langfuse_secret_key="sk-lf-test",
        otlp_timeout_seconds=5.0,
    )
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers.get("authorization", "")
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(200, text="ok")

    import asyncio

    async def run() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await check_langfuse(settings, client=client)

    result = asyncio.run(run())

    assert result["ok"] is True
    assert result["configured"] is True
    assert captured["url"] == "http://langfuse.test:3000/api/public/otel/v1/traces"
    assert captured["authorization"].startswith("Basic ")
    assert "resourceSpans" in captured["body"]
    assert "ses_integration_check" in captured["body"]
