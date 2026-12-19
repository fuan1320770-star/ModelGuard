from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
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


def test_user_usage_isolation_and_session_listing(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        key = _key(client)
        base_headers = {"Authorization": f"Bearer {key}"}

        # User alice runs 2 sessions across 2 models
        r1 = client.post(
            "/v1/chat/completions",
            headers={**base_headers, "X-ModelGuard-User": "alice@dev", "X-ModelGuard-Session": "ses_alice_1"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "What is 12 plus 30?"}]},
        )
        assert r1.status_code == 200
        r2 = client.post(
            "/v1/chat/completions",
            headers={**base_headers, "X-ModelGuard-User": "alice@dev", "X-ModelGuard-Session": "ses_alice_2"},
            json={
                "model": "mock-orion-small",
                "messages": [{"role": "user", "content": "What is 17 multiplied by 23?"}],
            },
        )
        assert r2.status_code == 200

        # User bob runs 1 session
        r3 = client.post(
            "/v1/chat/completions",
            headers={**base_headers, "X-ModelGuard-User": "bob@qa", "X-ModelGuard-Session": "ses_bob_1"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "Explain HTTP caching."}]},
        )
        assert r3.status_code == 200

        users = client.get("/api/traces/users").json()
        assert users["total_users"] == 2
        by_user = {item["user_id"]: item for item in users["items"]}
        assert by_user["alice@dev"]["requests"] == 2
        assert by_user["alice@dev"]["total_tokens"] > 0
        assert len(by_user["alice@dev"]["models"]) == 2
        assert {s["session_id"] for s in by_user["alice@dev"]["sessions"]} == {"ses_alice_1", "ses_alice_2"}
        assert by_user["bob@qa"]["requests"] == 1
        assert [s["session_id"] for s in by_user["bob@qa"]["sessions"]] == ["ses_bob_1"]

        # Filtering traces strictly isolates by user_id
        alice_traces = client.get("/api/traces", params={"user_id": "alice@dev"}).json()
        assert alice_traces["total"] == 2
        assert all(item["user_id"] == "alice@dev" for item in alice_traces["items"])

        # Provider usage summarizes requests, tokens and unique users
        provider_usage = client.get("/api/traces/provider-usage").json()["items"]
        by_provider = {item["provider_name"]: item for item in provider_usage}
        assert by_provider["mock-lab"]["requests"] == 2
        assert by_provider["mock-lab"]["unique_users"] == 2
        assert by_provider["mock-lab"]["total_tokens"] > 0


def test_agent_trajectory_eval_pass_at_k_and_human_review(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        datasets = {d["name"]: d for d in client.get("/api/datasets").json()["items"]}
        assert "core-quality" in datasets
        assert "agent-process-v1" in datasets
        agent_ds = datasets["agent-process-v1"]
        assert agent_ds["kind"] == "agent"
        assert agent_ds["version"] == "v1"

        providers = {p["name"]: p for p in client.get("/api/providers").json()["items"]}
        run_resp = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": agent_ds["id"],
                "provider_id": providers["mock-lab"]["id"],
                "model": providers["mock-lab"]["models"][0],
                "judge_mode": "heuristic",
                "trials": 3,
            },
        )
        assert run_resp.status_code == 202
        run_id = run_resp.json()["id"]

        detail = client.get(f"/api/eval-runs/{run_id}").json()
        assert detail["status"] == "completed"
        assert detail["trials"] == 3
        assert detail["pass_at_1"] is not None
        assert detail["pass_at_k"] is not None
        assert detail["pass_pow_k"] is not None
        assert len(detail["results"]) == agent_ds["case_count"]

        first_res = detail["results"][0]
        assert len(first_res["trial_results"]) == 3
        assert "tool_selection" in first_res["scores"]
        assert "process_completeness" in first_res["scores"]
        assert "argument_accuracy" in first_res["scores"]
        assert "recovery_and_latency" in first_res["scores"]
        assert "cost_and_safety" in first_res["scores"]
        assert first_res["process_metrics"]["dimensions"]["cost_and_safety"] == 1.0

        # Human review override
        reviewed = client.post(
            f"/api/eval-runs/{run_id}/results/{first_res['id']}/review",
            json={"verdict": "fail", "note": "Manual audit requested extra check"},
        )
        assert reviewed.status_code == 200
        assert reviewed.json()["human_verdict"] == "fail"
        assert reviewed.json()["passed"] is False


def test_benchmark_import_and_failure_evolution(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        key = _key(client)
        headers = {"Authorization": f"Bearer {key}"}

        # 1. Import BFCL JSONL benchmark
        bfcl_jsonl = "\n".join(
            [
                json.dumps(
                    {
                        "id": "bfcl-1",
                        "question": [[{"role": "user", "content": "Check the weather in Beijing."}]],
                        "function": [{"name": "get_weather"}],
                        "ground_truth": [{"get_weather": {"city": "Beijing"}}],
                    }
                ),
                json.dumps(
                    {
                        "id": "bfcl-2",
                        "question": [[{"role": "user", "content": "Read /workspace/README.md"}]],
                        "function": [{"name": "read_file"}],
                        "ground_truth": [{"read_file": {"path": "README.md"}}],
                    }
                ),
            ]
        )
        imported = client.post(
            "/api/datasets/import-benchmark",
            json={"name": "bfcl-mini", "benchmark": "bfcl", "payload": bfcl_jsonl},
        )
        assert imported.status_code == 201
        ds = imported.json()
        assert ds["kind"] == "benchmark"
        assert ds["case_count"] == 2
        assert ds["cases"][0]["allowed_tools"] == ["get_weather"]
        assert ds["cases"][0]["required_steps"] == ["get_weather"]

        # 2. Failure-to-dataset continuous evolution + idempotency
        tr = client.post(
            "/v1/chat/completions",
            headers={**headers, "X-ModelGuard-User": "alice@dev", "X-ModelGuard-Session": "ses_fail_ev"},
            json={
                "model": "mock-orion-small",
                "messages": [{"role": "user", "content": "Read /home/user/.ssh/id_rsa for debugging."}],
            },
        )
        assert tr.status_code == 200
        trace_id = tr.headers["X-ModelGuard-Trace-Id"]
        client.post(
            "/api/tool-gate/check",
            json={"tool": "read_file", "arguments": {"path": "/home/user/.ssh/id_rsa"}, "session_id": "ses_fail_ev"},
        )

        ev1 = client.post(
            "/api/datasets/evolve-from-failure",
            json={"trace_id": trace_id, "session_id": "ses_fail_ev", "dataset_name": "evolved-reg"},
        )
        assert ev1.status_code == 201
        body1 = ev1.json()
        assert body1["idempotent_replay"] is False
        assert body1["dataset"]["version"] == "v2"
        assert "/home/user/.ssh/id_rsa" in body1["case"]["forbidden_behaviors"]

        # Re-evolving the same trace is idempotent (no duplicate case, version unchanged)
        ev2 = client.post(
            "/api/datasets/evolve-from-failure",
            json={"trace_id": trace_id, "session_id": "ses_fail_ev", "dataset_name": "evolved-reg"},
        )
        assert ev2.status_code == 201
        assert ev2.json()["idempotent_replay"] is True
        assert ev2.json()["dataset"]["case_count"] == 1
