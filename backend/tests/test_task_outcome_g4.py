"""G.4 regression: TaskOutcome回流, trusted labels, trace->task dedupe, canary stage gate,
shadow isolation and release policies.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient

RELAXED_GATE_CONFIG: dict[str, Any] = {
    "safety": {"require_actual_execution_evidence": False},
    "quality": {
        "min_pass_at_1": 0.0,
        "min_pass_pow_k": 0.0,
        "min_task_completion_rate": 0.0,
        "max_regression": 1.0,
    },
    "efficiency": {
        "max_token_increase_ratio": 10.0,
        "max_skill_context_share": 10.0,
        "max_avg_tool_steps_increase": 10.0,
        "max_p95_latency_increase_ratio": 10.0,
    },
    "statistics": {"min_independent_cases": 1, "min_trials": 1},
    "online": {
        "observation_minutes": 0,
        "min_traffic": 1,
        "max_error_rate": 1.0,
        "max_security_findings": 10,
        "max_bypassed_calls": 10,
    },
}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _create_asset(client: TestClient, name: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    response = client.post("/api/prompts", json={"name": name, "asset_type": "prompt", "description": name})
    assert response.status_code == 201, response.text
    asset = response.json()
    versions: list[dict[str, Any]] = []
    for content in ("Answer briefly.", "Answer with bullet points."):
        version = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json={"content": content, "change_note": "test", "created_by": "pytest"},
        )
        assert version.status_code == 201, version.text
        body = version.json()
        versions.append(body.get("version") if isinstance(body.get("version"), dict) else body)
    return asset, versions


def _create_dataset(client: TestClient, name: str, cases: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={"name": name, "kind": "agent", "description": "g4 dataset", "cases": cases, **extra},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_task_outcome_dedupes_traces_and_excludes_simulated_labels(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "g4-outcome-prompt")
        # One business task spans two traces; it must count once, not twice.
        first = client.post(
            "/api/task-outcomes",
            json={
                "task_id": "task-1",
                "label_status": "pass",
                "trust_level": "trusted",
                "source": "business_webhook",
                "labeler": "billing-service",
                "asset_id": asset["id"],
                "version_id": versions[0]["id"],
                "trace_ids": ["trc_a", "trc_b"],
            },
        )
        assert first.status_code == 201, first.text
        assert first.json()["created"] is True
        second = client.post(
            "/api/task-outcomes",
            json={
                "task_id": "task-1",
                "label_status": "fail",
                "trust_level": "trusted",
                "source": "business_webhook",
                "labeler": "billing-service",
                "asset_id": asset["id"],
                "version_id": versions[0]["id"],
                "trace_ids": ["trc_c"],
            },
        )
        assert second.status_code == 201, second.text
        assert second.json()["created"] is False
        outcome = second.json()["outcome"]
        assert outcome["revision"] == 2
        assert outcome["label_status"] == "fail"
        assert len(outcome["history"]) == 1
        assert set(outcome["trace_ids"]) == {"trc_a", "trc_b", "trc_c"}

        simulated = client.post(
            "/api/task-outcomes",
            json={
                "task_id": "task-sim",
                "label_status": "pass",
                "trust_level": "simulated",
                "source": "mock",
                "asset_id": asset["id"],
                "version_id": versions[0]["id"],
            },
        )
        assert simulated.status_code == 201, simulated.text

        stats = client.get(f"/api/prompts/{asset['id']}/task-quality").json()
        assert stats["task_count"] == 2
        assert stats["usable_tasks"] == 1
        assert stats["usable_pass_rate"] == 0.0
        assert stats["excluded"]["simulated"] == 1
        assert stats["revised_outcomes"] == 1
        assert stats["by_variant"]["stable"]["total"] == 1

        listed = client.get("/api/task-outcomes", params={"asset_id": asset["id"]}).json()["items"]
        assert len(listed) == 2


def test_unauthenticated_feedback_is_unverified_and_idempotent(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        first = client.post(
            "/api/task-feedback",
            json={
                "task_id": "task-fb",
                "feedback_type": "user_acceptance",
                "signal": "thumbs_up",
                "source": "widget",
                "idempotency_key": "fb-1",
            },
        )
        assert first.status_code == 201, first.text
        assert first.json()["feedback"]["trust_level"] == "unverified"
        replay = client.post(
            "/api/task-feedback",
            json={
                "task_id": "task-fb",
                "feedback_type": "user_acceptance",
                "signal": "thumbs_up",
                "source": "widget",
                "idempotency_key": "fb-1",
            },
        )
        assert replay.status_code == 201, replay.text
        assert replay.json()["created"] is False
        rows = client.get("/api/task-feedback", params={"task_id": "task-fb"}).json()["items"]
        assert len(rows) == 1


def test_canary_stage_gate_requires_frozen_samples_and_trusted_labels(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "g4-canary-prompt")
        policy = client.post(
            "/api/release-policies",
            json={
                "name": "checkout-prod",
                "environment": "production",
                "min_quality_samples": 2,
                "min_pass_rate": 0.5,
                "canary_stages": [1, 5, 25, 50, 100],
            },
        )
        assert policy.status_code == 201, policy.text
        assert policy.json()["current_revision"]["status"] == "frozen"

        blocked = client.get(
            f"/api/prompts/{asset['id']}/canary-stage",
            params={"requested_percent": 25, "policy_name": "checkout-prod"},
        )
        assert blocked.status_code == 200, blocked.text
        body = blocked.json()
        assert body["status"] == "insufficient_evidence"
        names = {check["name"]: check for check in body["checks"]}
        assert names["canary.task_samples"]["status"] == "insufficient"
        assert names["canary.task_pass_rate"]["status"] == "insufficient"

        for index, status in enumerate(("pass", "pass")):
            client.post(
                "/api/task-outcomes",
                json={
                    "task_id": f"task-{index}",
                    "label_status": status,
                    "trust_level": "trusted",
                    "asset_id": asset["id"],
                    "version_id": versions[0]["id"],
                    "experiment_id": None,
                },
            )
        # Label with an experiment id matching the asset's current experiment.
        asset_row = client.get(f"/api/prompts/{asset['id']}").json()
        exp_id = asset_row.get("current_experiment_id")
        if exp_id:
            for index in range(2):
                client.post(
                    "/api/task-outcomes",
                    json={
                        "task_id": f"exp-task-{index}",
                        "label_status": "pass",
                        "trust_level": "trusted",
                        "asset_id": asset["id"],
                        "version_id": versions[0]["id"],
                        "experiment_id": exp_id,
                    },
                )
            allowed = client.get(
                f"/api/prompts/{asset['id']}/canary-stage",
                params={"requested_percent": 25, "policy_name": "checkout-prod"},
            ).json()
            assert allowed["status"] == "pass", allowed


def test_shadow_experiment_is_isolated_and_never_counts_real_traffic(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "g4-shadow-prompt")
        dataset = _create_dataset(
            client,
            "g4-shadow-dataset",
            [{"id": "case-1", "input": "What is 2 plus 2?", "expected": "4"}],
        )
        created = client.post(
            f"/api/prompts/{asset['id']}/shadow-experiments",
            json={
                "candidate_version_id": versions[1]["id"],
                "dataset_id": dataset["id"],
                "name": "shadow-v2",
            },
        )
        assert created.status_code == 201, created.text
        shadow = created.json()
        assert shadow["status"] == "draft"
        isolation = shadow["config"]["isolation"]
        assert isolation["returns_to_user"] is False
        assert isolation["writes_production_state"] is False

        run = client.post(f"/api/prompt-shadow-experiments/{shadow['id']}/run")
        assert run.status_code == 202, run.text
        body = run.json()
        assert body["status"] == "completed"
        assert body["result"]["real_traffic_used"] is False
        assert body["result"]["independent_samples"] == 1
        checks = {check["name"]: check for check in body["report"]["checks"]}
        assert checks["shadow.isolation"]["status"] == "pass"
        assert body["report"]["real_traffic_used"] is False

        # Candidate must differ from stable.
        same = client.post(
            f"/api/prompts/{asset['id']}/shadow-experiments",
            json={"candidate_version_id": versions[0]["id"], "dataset_id": dataset["id"]},
        )
        assert same.status_code == 422, same.text


def test_release_policy_revisions_are_versioned_and_frozen(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        created = client.post("/api/release-policies", json={"name": "ops-prod", "auto_revision": False})
        assert created.status_code == 201, created.text
        policy_id = created.json()["id"]
        first = client.post(
            f"/api/release-policies/{policy_id}/revisions",
            json={"environment": "production", "min_pass_rate": 0.9, "canary_stages": [1, 10, 100]},
        )
        assert first.status_code == 201, first.text
        assert first.json()["revision"] == 1
        assert first.json()["status"] == "frozen"
        second = client.post(
            f"/api/release-policies/{policy_id}/revisions",
            json={"environment": "production", "min_pass_rate": 0.95, "canary_stages": [5, 50, 100]},
        )
        assert second.status_code == 201, second.text
        assert second.json()["revision"] == 2
        detail = client.get(f"/api/release-policies/{policy_id}").json()
        assert detail["current_revision"]["revision"] == 2
        assert detail["current_revision"]["content_hash"] != first.json()["content_hash"]
        revisions = client.get(f"/api/release-policies/{policy_id}/revisions").json()["items"]
        assert [item["revision"] for item in revisions] == [2, 1]
        duplicate = client.post("/api/release-policies", json={"name": "ops-prod"})
        assert duplicate.status_code == 422
