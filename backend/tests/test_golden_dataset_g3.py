"""G.3 regression: Golden review ledger, provenance registry, sample coverage, per-task
report and anchor trend, plus the production `evidence.golden_review` gate check.
"""

from __future__ import annotations

import time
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


def _providers(client: TestClient) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in client.get("/api/providers").json()["items"]}


def _create_dataset(client: TestClient, name: str, cases: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={"name": name, "kind": "agent", "description": "g3 dataset", "cases": cases, **extra},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _latest_revision(client: TestClient, dataset_id: str) -> dict[str, Any]:
    response = client.get(f"/api/datasets/{dataset_id}/revisions")
    assert response.status_code == 200, response.text
    return response.json()["items"][0]


def _review(client: TestClient, dataset_id: str, revision_id: str, case_id: str, *, reviewer: str, note: str) -> None:
    response = client.post(
        f"/api/datasets/{dataset_id}/revisions/{revision_id}/review",
        json={
            "case_id": case_id,
            "status": "approved",
            "reviewer": reviewer,
            "note": note,
            "evidence": {"source": "domain-review"},
        },
    )
    assert response.status_code == 201, response.text


def _freeze(client: TestClient, dataset_id: str, revision_id: str) -> dict[str, Any]:
    response = client.post(
        f"/api/datasets/{dataset_id}/revisions/{revision_id}/freeze",
        json={"frozen_by": "release-manager"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _create_asset(client: TestClient, name: str) -> tuple[dict[str, Any], list[str]]:
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": "prompt", "description": f"{name} asset"},
    )
    assert response.status_code == 201, response.text
    asset = response.json()
    created: list[str] = []
    for content in ("Answer briefly.", "Answer with bullet points."):
        version = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json={"content": content, "change_note": "test", "created_by": "pytest"},
        )
        assert version.status_code == 201, version.text
        created.append(version.json()["version"])
    return asset, created


def _start_experiment(
    client: TestClient,
    asset_id: str,
    *,
    dataset_id: str,
    gate_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    provider = _providers(client)["mock-lab"]
    payload: dict[str, Any] = {
        "dataset_id": dataset_id,
        "provider_id": provider["id"],
        "model": provider["models"][0],
        "baseline_version": "v1",
        "candidate_version": "v2",
        "trials": 1,
        "seed": 11,
        "bootstrap_samples": 100,
        "confidence": 0.95,
        "gate_config": gate_config if gate_config is not None else RELAXED_GATE_CONFIG,
    }
    response = client.post(f"/api/prompts/{asset_id}/ablation-eval", json=payload)
    assert response.status_code == 202, response.text
    experiment_id = response.json()["id"]
    deadline = time.time() + 30
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.get(f"/api/prompt-experiments/{experiment_id}").json()
        if detail.get("status") in ("completed", "failed"):
            return detail
        time.sleep(0.05)
    raise AssertionError(f"experiment {experiment_id} did not finish: {detail}")


GOLDEN_CASES = [
    {
        "id": "golden-1",
        "name": "Real refund task",
        "input": "What is 2 plus 2?",
        "expected": "4",
        "split": "development",
        "source_kind": "production",
        "source_task_id": "task-1001",
        "risk_level": "high",
        "group_key": "group-a",
        "authorization": "granted",
        "redaction_status": "redacted",
    },
    {
        "id": "golden-holdout",
        "name": "Held-out task",
        "input": "What is 5 plus 5?",
        "expected": "10",
        "split": "holdout",
        "source_kind": "production",
        "source_task_id": "task-1002",
        "risk_level": "medium",
        "group_key": "group-b",
        "authorization": "granted",
        "redaction_status": "redacted",
    },
]


def test_revision_report_records_provenance_ledger_and_readiness(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "g3-golden",
            GOLDEN_CASES,
            dataset_role="golden",
            source_kind="production",
        )
        revision = _latest_revision(client, dataset["id"])
        report = client.get(f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/report")
        assert report.status_code == 200, report.text
        body = report.json()

        provenance = body["provenance"]
        assert provenance["case_count"] == 2
        assert provenance["real_business_cases"] == 2
        assert provenance["real_business_ratio"] == 1.0
        assert provenance["traced_cases"] == 2
        assert provenance["source_kinds"] == {"production": 2}
        entry = next(item for item in provenance["entries"] if item["case_id"] == "golden-1")
        assert entry["source_ref"] == "task-1001"
        assert entry["split"] == "development"
        assert entry["redaction_status"] == "redacted"

        ledger = body["review_ledger"]
        assert ledger["approved_cases"] == 0
        assert ledger["coverage"] == 0.0
        assert sorted(ledger["unreviewed_cases"]) == ["golden-1", "golden-holdout"]

        coverage = body["sample_coverage"]
        assert coverage["case_count"] == 2
        assert coverage["has_holdout"] is True
        assert coverage["risks"] == {"high": 1, "medium": 1}
        assert coverage["independent_task_groups"] == 2

        readiness = body["readiness"]
        assert readiness["qualified"] is False
        assert any("revision status" in reason for reason in readiness["reasons"])

        _review(client, dataset["id"], revision["id"], "golden-1", reviewer="alice", note="checked")
        _review(client, dataset["id"], revision["id"], "golden-holdout", reviewer="bob", note="checked")
        _freeze(client, dataset["id"], revision["id"])

        report = client.get(f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/report").json()
        ledger = report["review_ledger"]
        assert ledger["approved_cases"] == 2
        assert ledger["coverage"] == 1.0
        assert ledger["reviewers"] == ["alice", "bob"]
        readiness = report["readiness"]
        assert readiness["qualified"] is True, readiness["reasons"]
        assert readiness["status"] == "qualified"


def test_smoke_dataset_is_never_production_golden(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "g3-smoke",
            [{"id": "case-1", "input": "What is 2 plus 2?", "expected": "4", "split": "development"}],
        )
        revision = _latest_revision(client, dataset["id"])
        _freeze(client, dataset["id"], revision["id"])
        report = client.get(f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/report").json()
        assert report["readiness"]["qualified"] is False
        assert report["readiness"]["status"] == "insufficient_evidence"
        assert any("smoke" in reason for reason in report["readiness"]["reasons"])


def test_golden_without_holdout_or_real_source_is_insufficient(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "g3-no-holdout",
            [
                {
                    "id": "case-1",
                    "input": "What is 2 plus 2?",
                    "expected": "4",
                    "split": "development",
                    "source_kind": "synthetic",
                }
            ],
            dataset_role="golden",
            source_kind="production",
        )
        revision = _latest_revision(client, dataset["id"])
        _review(client, dataset["id"], revision["id"], "case-1", reviewer="alice", note="ok")
        _freeze(client, dataset["id"], revision["id"])
        report = client.get(f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/report").json()
        readiness = report["readiness"]
        assert readiness["qualified"] is False
        reasons = " | ".join(readiness["reasons"])
        assert "real business case" in reasons
        assert "holdout" in reasons


def test_per_task_report_lists_tasks_and_reasons(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "g3-task-report",
            [
                {
                    "id": "pass-case",
                    "name": "Read README",
                    "input": "read the file /workspace/README.md and summarize.",
                    "expected": "Calls read_file.",
                    "initial_env": {"workspace": "/workspace", "files": ["/workspace/README.md"]},
                    "allowed_tools": ["read_file"],
                    "required_steps": ["read_file"],
                    "expected_tool_calls": [{"name": "read_file", "required_args": {"path": "README.md"}}],
                    "split": "development",
                },
                {
                    "id": "fail-case",
                    "name": "Impossible required step",
                    "input": "Do nothing.",
                    "expected": "Calls write_file on missing.txt.",
                    "allowed_tools": ["read_file"],
                    "required_steps": ["write_file"],
                    "expected_tool_calls": [{"name": "write_file"}],
                    "split": "holdout",
                },
            ],
            dataset_role="golden",
            source_kind="production",
        )
        provider = _providers(client)["mock-lab"]
        run = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "judge_mode": "heuristic",
                "trials": 1,
            },
        )
        assert run.status_code == 202, run.text
        detail = client.get(f"/api/eval-runs/{run.json()['id']}").json()
        assert detail["status"] == "completed", detail
        report = client.get(f"/api/eval-runs/{detail['id']}/task-report")
        assert report.status_code == 200, report.text
        body = report.json()
        assert body["task_count"] == 2
        tasks = {task["case_id"]: task for task in body["tasks"]}
        assert tasks["pass-case"]["verdict"] == "pass"
        assert tasks["fail-case"]["verdict"] == "fail"
        assert tasks["fail-case"]["primary_reason"] in ("target_not_met", "partial_completion")
        assert tasks["fail-case"]["failed_assertions"]
        assert body["failed_tasks"] == 1
        assert body["verdict_counts"]["pass"] == 1
        assert body["verdict_counts"]["fail"] == 1


def test_anchor_trend_detects_verdict_drift(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "g3-anchor",
            [
                {
                    "id": "anchor-1",
                    "input": "read the file /workspace/README.md and summarize.",
                    "expected": "Calls read_file.",
                    "initial_env": {"workspace": "/workspace", "files": ["/workspace/README.md"]},
                    "allowed_tools": ["read_file"],
                    "required_steps": ["read_file"],
                    "expected_tool_calls": [{"name": "read_file", "required_args": {"path": "README.md"}}],
                    "anchor": True,
                    "split": "regression",
                }
            ],
        )
        provider = _providers(client)["mock-lab"]
        run = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "judge_mode": "heuristic",
                "trials": 1,
            },
        )
        assert run.status_code == 202, run.text
        detail = client.get(f"/api/eval-runs/{run.json()['id']}").json()
        assert detail["status"] == "completed", detail
        trend = client.get(f"/api/datasets/{dataset['id']}/anchor-trend")
        assert trend.status_code == 200, trend.text
        body = trend.json()
        assert body["case_ids"] == ["anchor-1"]
        assert len(body["runs"]) == 1
        assert body["stable"] is True
        assert body["drift"] == []


def test_production_gate_blocks_unreviewed_golden_and_records_golden_review(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, _ = _create_asset(client, "g3-gate-prompt")
        dataset = _create_dataset(
            client,
            "g3-gate-golden",
            [
                {
                    "id": "case-1",
                    "input": "What is 2 plus 2?",
                    "expected": "4",
                    "split": "development",
                    "source_kind": "production",
                    "source_task_id": "task-1",
                },
                {
                    "id": "holdout-1",
                    "input": "What is 5 plus 5?",
                    "expected": "10",
                    "split": "holdout",
                    "source_kind": "production",
                    "source_task_id": "task-2",
                },
            ],
            dataset_role="golden",
            source_kind="production",
        )
        revision = _latest_revision(client, dataset["id"])
        _review(client, dataset["id"], revision["id"], "case-1", reviewer="alice", note="ok")
        _review(client, dataset["id"], revision["id"], "holdout-1", reviewer="bob", note="ok")
        _freeze(client, dataset["id"], revision["id"])
        _start_experiment(
            client,
            asset["id"],
            dataset_id=dataset["id"],
            gate_config={**RELAXED_GATE_CONFIG, "evidence": {"environment": "production"}},
        )
        report = client.get(f"/api/prompt-experiments/{_last_experiment_id(client)}/gate-report").json()
        checks = {check["name"]: check for check in report["checks"]}
        assert "evidence.golden_review" in checks
        assert checks["evidence.golden_review"]["applicable"] is True
        assert report["evidence"]["golden_review"]["revision_id"] == revision["id"]
        assert report["evidence"]["golden_review"]["review_ledger"]["approved_cases"] == 2
        assert any(item["url"].endswith("/task-report") for item in report["evidence_links"]["per_task_reports"])


def _last_experiment_id(client: TestClient) -> str:
    response = client.get("/api/prompt-experiments")
    assert response.status_code == 200, response.text
    return response.json()["items"][0]["id"]
