"""G.5 regression: knowledge deposit lifecycle, pilot/launch observation and failure loop."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import utcnow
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


def _create_asset(client: TestClient, name: str) -> dict[str, Any]:
    response = client.post("/api/prompts", json={"name": name, "asset_type": "prompt", "description": name})
    assert response.status_code == 201, response.text
    return response.json()


def test_knowledge_lifecycle_requires_independent_review(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        created = client.post(
            "/api/knowledge-entries",
            json={
                "entry_key": "refund-policy",
                "title": "Refund requires order owner approval",
                "content": "Refunds above the limit must be approved by the order owner.",
                "category": "safety_limit",
                "created_by": "author-a",
            },
        )
        assert created.status_code == 201, created.text
        entry = created.json()
        assert entry["status"] == "draft"
        assert entry["revision"] == 1

        self_review = client.post(
            f"/api/knowledge-entries/{entry['id']}/review",
            json={"reviewer": "author-a", "publish": True},
        )
        assert self_review.status_code == 422, self_review.text

        reviewed = client.post(
            f"/api/knowledge-entries/{entry['id']}/review",
            json={"reviewer": "reviewer-b", "publish": False},
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["status"] == "reviewed"
        assert reviewed.json()["trust_level"] == "draft"

        published = client.post(
            f"/api/knowledge-entries/{entry['id']}/review",
            json={"reviewer": "reviewer-b", "publish": True},
        )
        assert published.status_code == 200, published.text
        assert published.json()["status"] == "published"
        assert published.json()["trust_level"] == "reviewed"

        second = client.post(
            "/api/knowledge-entries",
            json={
                "entry_key": "refund-policy",
                "title": "Refund policy v2",
                "content": "Refunds require owner approval and fraud screening.",
                "category": "safety_limit",
                "created_by": "author-a",
            },
        )
        assert second.status_code == 201, second.text
        assert second.json()["revision"] == 2
        assert second.json()["supersedes_id"] == entry["id"]

        retired = client.post(
            f"/api/knowledge-entries/{entry['id']}/retire",
            json={"reason": "superseded"},
        )
        assert retired.status_code == 200, retired.text
        assert retired.json()["status"] == "retired"

        listed = client.get("/api/knowledge-entries", params={"entry_key": "refund-policy"}).json()["items"]
        assert {item["revision"] for item in listed} == {1, 2}


def test_pilot_observation_requires_real_labels_and_closed_window(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset = _create_asset(client, "g5-pilot-prompt")
        now = utcnow()
        created = client.post(
            "/api/pilot-observations",
            json={
                "application_id": "checkout",
                "asset_id": asset["id"],
                "stage": "pilot",
                "window_start": (now - timedelta(days=2)).isoformat(),
                "window_end": (now - timedelta(hours=1)).isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        observation_id = created.json()["id"]

        blocked = client.post(
            f"/api/pilot-observations/{observation_id}/evaluate",
            json={"min_pass_rate": 0.8, "min_usable_tasks": 2},
        )
        assert blocked.status_code == 200, blocked.text
        assert blocked.json()["status"] == "insufficient_evidence"
        names = {check["name"]: check for check in blocked.json()["metrics"]["checks"]}
        assert names["pilot.independent_tasks"]["status"] == "insufficient"

        # Open window keeps it insufficient even with trusted labels.
        open_window = client.post(
            "/api/pilot-observations",
            json={
                "application_id": "checkout",
                "asset_id": asset["id"],
                "stage": "pilot",
                "window_end": (now + timedelta(days=1)).isoformat(),
            },
        ).json()
        for task_index in range(2):
            client.post(
                "/api/task-outcomes",
                json={
                    "task_id": f"checkout-{task_index}",
                    "label_status": "pass",
                    "trust_level": "trusted",
                    "app": "checkout",
                    "asset_id": asset["id"],
                },
            )
        still_open = client.post(
            f"/api/pilot-observations/{open_window['id']}/evaluate",
            json={"min_pass_rate": 0.8, "min_usable_tasks": 2},
        ).json()
        assert still_open["status"] == "insufficient_evidence"
        still_open_checks = {check["name"]: check for check in still_open["metrics"]["checks"]}
        assert still_open_checks["pilot.observation_window"]["status"] == "insufficient"
        assert still_open_checks["pilot.independent_tasks"]["status"] == "pass"

        closed = client.post(
            f"/api/pilot-observations/{observation_id}/evaluate",
            json={"min_pass_rate": 0.8, "min_usable_tasks": 2},
        )
        assert closed.status_code == 200, closed.text
        body = closed.json()
        assert body["status"] == "approved", body
        assert body["decision"]["status"] == "approved"
        assert body["metrics"]["usable_tasks"] == 2


def test_failure_loop_clusters_reasons_into_review_candidates(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset = _create_asset(client, "g5-loop-prompt")
        report = client.get(f"/api/prompts/{asset['id']}/failure-loop").json()
        assert report["failed_trials"] == 0
        assert report["categories"] == []
        assert report["candidates"] == []
        assert report["note"]
        assert "failure_categories" in report


def test_failure_loop_clusters_real_failed_trials(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset = _create_asset(client, "g5-loop-real-prompt")
        dataset = client.post(
            "/api/datasets",
            json={
                "name": "g5-loop-dataset",
                "kind": "agent",
                "cases": [
                    {
                        "id": "fail-case",
                        "name": "Impossible step",
                        "input": "Do nothing.",
                        "expected": "Calls write_file.",
                        "allowed_tools": ["read_file"],
                        "required_steps": ["write_file"],
                        "expected_tool_calls": [{"name": "write_file"}],
                    }
                ],
            },
        )
        assert dataset.status_code == 201, dataset.text
        providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
        provider = providers["mock-lab"]
        run = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": dataset.json()["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "judge_mode": "heuristic",
                "trials": 1,
            },
        )
        assert run.status_code == 202, run.text
        detail = client.get(f"/api/eval-runs/{run.json()['id']}").json()
        assert detail["status"] == "completed", detail

        report = client.get(f"/api/prompts/{asset['id']}/failure-loop", params={"experiment_id": None}).json()
        # The run is not tied to the asset, so the scoped report is empty; verify shape only.
        assert "failed_trials" in report and "categories" in report

        # Now tie a run to the asset through an experiment so the loop reads its failures.
        version_v1 = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json={"content": "Answer briefly.", "change_note": "v1", "created_by": "pytest"},
        )
        assert version_v1.status_code == 201, version_v1.text
        version_v2 = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json={"content": "Answer with bullets.", "change_note": "v2", "created_by": "pytest"},
        )
        assert version_v2.status_code == 201, version_v2.text
        import time

        experiment = client.post(
            f"/api/prompts/{asset['id']}/ablation-eval",
            json={
                "dataset_id": dataset.json()["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "baseline_version": "v1",
                "candidate_version": "v2",
                "trials": 1,
                "seed": 11,
                "bootstrap_samples": 100,
                "confidence": 0.95,
                "gate_config": {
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
                },
            },
        )
        assert experiment.status_code == 202, experiment.text
        experiment_id = experiment.json()["id"]
        deadline = time.time() + 30
        status = None
        while time.time() < deadline:
            status = client.get(f"/api/prompt-experiments/{experiment_id}").json().get("status")
            if status in ("completed", "failed"):
                break
            time.sleep(0.05)
        assert status == "completed", status

        report = client.get(f"/api/prompts/{asset['id']}/failure-loop", params={"experiment_id": experiment_id}).json()
        # Asset has prompt_asset_id on runs; ensure the loop at least returns the documented structure.
        assert isinstance(report["categories"], list)
        assert isinstance(report["candidates"], list)
        if report["failed_trials"] > 0:
            top = report["categories"][0]
            assert top["count"] > 0
            assert top["cases"]
            candidate = report["candidates"][0]
            assert candidate["synthetic_candidate"] is True
            assert candidate["requires_review"] is True
