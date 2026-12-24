"""Phase 1: tool schema assets are pinned into eval runs and experiment snapshots."""

from __future__ import annotations

import time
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


def _auth(client: TestClient) -> dict[str, str]:
    return {"Authorization": f"Bearer {_key(client)}"}


def _create_tool_asset(client: TestClient, name: str, versions: list[dict[str, Any]]) -> tuple[dict[str, Any], list]:
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": "tool", "description": f"{name} tool schema"},
        headers=_auth(client),
    )
    assert response.status_code == 201, response.text
    asset = response.json()
    created: list[dict[str, Any]] = []
    for spec in versions:
        version_resp = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json={
                "tool_schema": {
                    "name": name,
                    "description": spec["description"],
                    "parameters": spec["parameters"],
                },
                "change_note": spec.get("change_note", "test version"),
                "created_by": "pytest",
            },
            headers=_auth(client),
        )
        assert version_resp.status_code == 201, version_resp.text
        created.append(version_resp.json()["version"])
    return asset, created


def _create_dataset(client: TestClient, name: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={"name": name, "kind": "agent", "description": "tool schema test", "cases": cases},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _mock_provider(client: TestClient, name: str = "mock-lab") -> dict[str, Any]:
    providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
    return providers[name]


def test_eval_run_pins_tool_schema_version_into_trace_and_trial_metrics(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        _, versions = _create_tool_asset(
            client,
            "read_file",
            [
                {
                    "description": "Asset v1 read description",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string", "description": "workspace path"}},
                        "required": ["path"],
                    },
                },
                {
                    "description": "Asset v2 read description",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "workspace path"},
                            "encoding": {"type": "string", "enum": ["utf-8", "ascii"]},
                        },
                        "required": ["path"],
                    },
                },
            ],
        )
        dataset = _create_dataset(
            client,
            "tool-schema-pin-suite",
            [
                {
                    "id": "case-pinned-v1",
                    "input": "read the file /workspace/README.md and summarize it",
                    "allowed_tools": ["read_file"],
                    "required_steps": ["read_file"],
                    "tool_schema_refs": {"read_file": "v1"},
                    "initial_env": {"files": {"/workspace/README.md": "hello tool schema"}},
                    "max_steps": 2,
                }
            ],
        )
        provider = _mock_provider(client)
        response = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "judge_mode": "heuristic",
                "trials": 1,
            },
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        detail = client.get(f"/api/eval-runs/{run_id}").json()
        assert detail["status"] == "completed", detail

        trial = detail["trial_details"][0]
        assert trial["trace_id"], trial
        tool_schema_metrics = trial["process_metrics"]["tool_schema"]
        assert tool_schema_metrics["builtin_fallback"] == []
        assert tool_schema_metrics["bindings"][0]["name"] == "read_file"
        assert tool_schema_metrics["bindings"][0]["version"] == "v1"
        assert tool_schema_metrics["bindings"][0]["version_id"] == versions[0]["id"]

        trace = client.get(f"/api/traces/{trial['trace_id']}").json()["trace"]
        tools = trace["request_json"]["tools"]
        assert tools[0]["function"]["description"] == "Asset v1 read description"
        assert "encoding" not in tools[0]["function"]["parameters"]["properties"]
        assert trace["tools_count"] == 1
        assert trace["tool_names"] == ["read_file"]

        # Switching the pinned version changes the tools payload observed by the model.
        dataset_v2 = _create_dataset(
            client,
            "tool-schema-pin-suite-v2",
            [
                {
                    "id": "case-pinned-v2",
                    "input": "read the file /workspace/README.md and summarize it",
                    "allowed_tools": ["read_file"],
                    "required_steps": ["read_file"],
                    "tool_schema_refs": {"read_file": "v2"},
                    "initial_env": {"files": {"/workspace/README.md": "hello tool schema"}},
                    "max_steps": 2,
                }
            ],
        )
        response_v2 = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": dataset_v2["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "judge_mode": "heuristic",
                "trials": 1,
            },
        )
        assert response_v2.status_code == 202
        detail_v2 = client.get(f"/api/eval-runs/{response_v2.json()['id']}").json()
        assert detail_v2["status"] == "completed", detail_v2
        trial_v2 = detail_v2["trial_details"][0]
        bound = trial_v2["process_metrics"]["tool_schema"]["bindings"][0]
        assert bound["version"] == "v2"
        assert bound["version_id"] == versions[1]["id"]
        trace_v2 = client.get(f"/api/traces/{trial_v2['trace_id']}").json()["trace"]
        tools_v2 = trace_v2["request_json"]["tools"]
        assert tools_v2[0]["function"]["description"] == "Asset v2 read description"
        assert "encoding" in tools_v2[0]["function"]["parameters"]["properties"]
        assert trace_v2["tools_hash"] != trace["tools_hash"]


def _wait_experiment(client: TestClient, experiment_id: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        response = client.get(f"/api/prompt-experiments/{experiment_id}")
        assert response.status_code == 200, response.text
        detail = response.json()
        if detail["status"] in ("completed", "failed"):
            return detail
        time.sleep(0.05)
    raise AssertionError(f"Experiment {experiment_id} did not finish in time: {detail}")


def test_prompt_experiment_snapshot_pins_tool_schema_bindings(tmp_path: Path):
    from app.services.prompt_experiments import verify_frozen_snapshot

    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        prompt = client.post(
            "/api/prompts",
            json={"name": "ab-tool-prompt", "asset_type": "prompt"},
            headers=_auth(client),
        ).json()
        for content in (
            "Baseline prompt: answer using only prior knowledge without tools.",
            "Candidate prompt: read the file before answering.",
        ):
            resp = client.post(
                f"/api/prompts/{prompt['id']}/versions",
                json={"content": content, "created_by": "pytest"},
                headers=_auth(client),
            )
            assert resp.status_code == 201, resp.text

        _, versions = _create_tool_asset(
            client,
            "read_file",
            [
                {
                    "description": "Pinned v1 read description",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
                {
                    "description": "Pinned v2 read description",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            ],
        )
        dataset = _create_dataset(
            client,
            "tool-schema-experiment-suite",
            [
                {
                    "id": "case-1",
                    "input": "read the file /workspace/README.md and summarize it",
                    "allowed_tools": ["read_file"],
                    "required_steps": ["read_file"],
                    "tool_schema_refs": {"read_file": "v1"},
                    "initial_env": {"files": {"/workspace/README.md": "hello tool schema"}},
                }
            ],
        )
        provider = _mock_provider(client)
        response = client.post(
            f"/api/prompts/{prompt['id']}/ablation-eval",
            json={
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "baseline_version": "v1",
                "candidate_version": "v2",
                "trials": 1,
                "seed": 11,
                "bootstrap_samples": 100,
                "confidence": 0.95,
            },
        )
        assert response.status_code == 202, response.text
        detail = _wait_experiment(client, response.json()["id"])
        assert detail["status"] == "completed", detail
        snapshot = detail["snapshot"]
        verify_frozen_snapshot(snapshot, detail["snapshot_hash"])
        bindings = snapshot["tool_schemas"]["bindings"]
        assert len(bindings) == 1
        assert bindings[0]["name"] == "read_file"
        assert bindings[0]["version"] == "v1"
        assert bindings[0]["version_id"] == versions[0]["id"]
        assert snapshot["tooling"]["tool_schema_asset_count"] == 1
        policy_revision = snapshot["tool_policy_revision"]
        assert policy_revision["id"]
        assert policy_revision["revision"] >= 1
        assert len(policy_revision["content_hash"]) == 64
        case_binding = snapshot["dataset"]["cases"][0]["tool_schema_bindings"][0]
        assert case_binding["definition"]["function"]["description"] == "Pinned v1 read description"
