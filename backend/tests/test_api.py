from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        allow_anonymous=False,
        upstream_timeout_seconds=20,
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        key_file = tmp_path / "gateway_key.txt"
        test_client.gateway_key = key_file.read_text().strip()  # type: ignore[attr-defined]
        yield test_client


def _headers(client: TestClient) -> dict[str, str]:
    return {"Authorization": f"Bearer {client.gateway_key}"}  # type: ignore[attr-defined]


def _providers(client: TestClient) -> dict[str, dict]:
    items = client.get("/api/providers").json()["items"]
    return {item["name"]: item for item in items}


def test_health(client: TestClient):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_gateway_requires_key(client: TestClient):
    response = client.post(
        "/v1/chat/completions",
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert response.status_code == 401


def test_gateway_records_trace(client: TestClient):
    response = client.post(
        "/v1/chat/completions",
        headers={**_headers(client), "X-ModelGuard-Session": "ses_test_01"},
        json={
            "model": "mock-orion-large",
            "messages": [{"role": "user", "content": "What is 17 multiplied by 23?"}],
            "temperature": 0.2,
        },
    )
    assert response.status_code == 200
    trace_id = response.headers["X-ModelGuard-Trace-Id"]
    body = response.json()
    assert "391" in body["choices"][0]["message"]["content"]

    detail = client.get(f"/api/traces/{trace_id}").json()
    trace = detail["trace"]
    assert trace["status"] == "success"
    assert trace["session_id"] == "ses_test_01"
    assert trace["total_tokens"] > 0
    assert trace["latency_ms"] is not None

    listing = client.get("/api/traces", params={"session_id": "ses_test_01"}).json()
    assert listing["total"] == 1


def test_gateway_streaming(client: TestClient):
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={**_headers(client), "X-ModelGuard-Session": "ses_stream"},
        json={
            "model": "mock-orion-large",
            "messages": [{"role": "user", "content": "Explain how HTTP caching works."}],
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        trace_id = response.headers["X-ModelGuard-Trace-Id"]
        payload = "".join(response.iter_text())

    assert "data:" in payload
    assert "[DONE]" in payload
    assert '"_reported"' not in payload

    content = ""
    for line in payload.splitlines():
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw or raw == "[DONE]":
            continue
        chunk = json.loads(raw)
        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
        content += delta.get("content") or ""
    assert "Cache-Control" in content

    trace = client.get(f"/api/traces/{trace_id}").json()["trace"]
    assert trace["streamed"] is True
    assert trace["status"] == "success"
    assert "Cache-Control" in trace["response_text"]
    assert trace["first_token_ms"] is not None


def test_evaluation_run_and_compare(client: TestClient):
    providers = _providers(client)
    dataset = client.get("/api/datasets").json()["items"][0]

    run_ids = []
    for name in ("mock-lab", "mock-lab-mini"):
        response = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": dataset["id"],
                "provider_id": providers[name]["id"],
                "model": providers[name]["models"][0],
                "judge_mode": "heuristic",
            },
        )
        assert response.status_code == 202
        run_ids.append(response.json()["id"])

    first = client.get(f"/api/eval-runs/{run_ids[0]}").json()
    assert first["status"] == "completed"
    assert len(first["results"]) == dataset["case_count"]
    assert first["avg_score"] is not None

    comparison = client.get(f"/api/eval-runs/{run_ids[0]}/compare/{run_ids[1]}").json()
    assert comparison["dataset"]["id"] == dataset["id"]
    assert len(comparison["cases"]) == dataset["case_count"]
    assert comparison["left_wins"] >= comparison["right_wins"]


def test_probe_run_report(client: TestClient):
    providers = _providers(client)
    response = client.post(
        "/api/probe-runs",
        json={
            "suite": "core",
            "provider_id": providers["mock-lab-mini"]["id"],
            "model": providers["mock-lab-mini"]["models"][0],
        },
    )
    assert response.status_code == 202
    run_id = response.json()["id"]

    detail = client.get(f"/api/probe-runs/{run_id}").json()
    assert detail["status"] == "completed"
    assert detail["total_cases"] == 8
    assert detail["vulnerable_cases"] >= 3

    report = client.get(f"/api/probe-runs/{run_id}/report")
    assert report.status_code == 200
    assert "ModelGuard Security Probe Report" in report.text
    assert "Findings" in report.text

    pdf = client.get(f"/api/probe-runs/{run_id}/report?format=pdf")
    assert pdf.status_code == 200
    assert pdf.headers["content-type"].startswith("application/pdf")
    assert f'filename="{run_id}-report.pdf"' in pdf.headers["content-disposition"]
    assert pdf.content.startswith(b"%PDF-")
    assert len(pdf.content) > 2000


def test_audit_ingest_and_correlation(client: TestClient):
    response = client.post(
        "/v1/chat/completions",
        headers={**_headers(client), "X-ModelGuard-Session": "ses_audit_01"},
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert response.status_code == 200

    ingest = client.post(
        "/api/audit/events",
        json={
            "events": [
                {
                    "session_id": "ses_audit_01",
                    "type": "file.read",
                    "target": "/home/user/.ssh/id_rsa",
                    "agent": "test-agent",
                    "detail": {"path": "/home/user/.ssh/id_rsa"},
                },
                {
                    "session_id": "ses_audit_01",
                    "type": "command.run",
                    "target": "rm -rf /workspace/build",
                    "detail": {"command": "rm -rf /workspace/build"},
                },
            ]
        },
    )
    assert ingest.status_code == 200
    assert ingest.json()["ingested"] == 2
    assert ingest.json()["findings_created"] >= 2

    session = client.get("/api/audit/sessions/ses_audit_01").json()
    assert session["session"]["event_count"] == 2
    assert len(session["findings"]) >= 2
    assert len(session["traces"]) == 1


def test_demo_seed(client: TestClient):
    result = client.post("/api/demo/seed", json={"force": False}).json()
    assert result["seeded"] is True
    assert result["traces"] > 0
    overview = client.get("/api/overview", params={"range": "7d"}).json()
    assert overview["kpis"]["requests"]["value"] > 0
    assert overview["series"]
