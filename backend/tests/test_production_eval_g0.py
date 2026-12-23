from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import EvalDataset, EvalRun
from app.services.eval_metrics import _selection_metrics_for_summaries
from app.services.gate_service import _evidence_checks, normalize_gate_config
from app.services.prompt_experiments import _snapshot_dataset
from app.services.scoring_contract import (
    SCORING_CONTRACT_VERSION,
    evidence_qualification,
    skill_label_status,
)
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


def _create_asset(
    client: TestClient,
    name: str,
    *,
    asset_type: str = "prompt",
    versions: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": asset_type, "description": f"{name} test asset"},
    )
    assert response.status_code == 201, response.text
    asset = response.json()
    created: list[dict[str, Any]] = []
    for spec in versions or [{"content": "Answer briefly."}, {"content": "Answer with bullet points."}]:
        payload: dict[str, Any] = {
            "content": spec.get("content", ""),
            "change_note": spec.get("change_note", "test"),
            "created_by": "pytest",
        }
        if asset_type == "skill":
            payload["trigger_description"] = spec.get("trigger_description", "Use for weather questions")
            payload["declared_tools"] = spec.get("declared_tools", ["load_skill"])
        version_resp = client.post(f"/api/prompts/{asset['id']}/versions", json=payload)
        assert version_resp.status_code == 201, version_resp.text
        created.append(version_resp.json()["version"])
    return asset, created


def _create_dataset(client: TestClient, name: str, cases: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={"name": name, "kind": "agent", "description": "g0 test dataset", "cases": cases, **extra},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _start_experiment(
    client: TestClient,
    asset_id: str,
    *,
    dataset_id: str,
    provider: dict[str, Any],
    gate_config: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        "dataset_id": dataset_id,
        "provider_id": provider["id"],
        "model": provider["models"][0],
        "baseline_version": "v1",
        "candidate_version": "v2",
        "trials": 1,
        "seed": 11,
        "bootstrap_samples": 100,
        "confidence": 0.95,
        "gate_config": gate_config,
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


def test_dataset_role_and_source_are_recorded(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        default_dataset = _create_dataset(
            client,
            "default-role",
            [{"id": "case-1", "input": "What is 2 plus 2?", "expected": "4"}],
        )
        assert default_dataset["dataset_role"] == "smoke"
        assert default_dataset["source_kind"] == "unknown"

        golden = _create_dataset(
            client,
            "golden-role",
            [{"id": "case-1", "input": "What is 2 plus 2?", "expected": "4"}],
            dataset_role="golden",
            source_kind="manual_constructed",
        )
        assert golden["dataset_role"] == "golden"
        assert golden["source_kind"] == "manual_constructed"

        imported = client.post(
            "/api/datasets/import-benchmark",
            json={
                "name": "public-benchmark",
                "benchmark": "custom",
                "payload": [{"id": "b-1", "input": "hello", "expected": "hi"}],
            },
        )
        assert imported.status_code == 201, imported.text
        body = imported.json()
        assert body["dataset_role"] == "public_benchmark"
        assert body["source_kind"] == "public_simulated"


def test_skill_labels_are_tri_state_and_unlabeled_never_tn(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, _ = _create_asset(client, "weather-skill", asset_type="skill")
        dataset = _create_dataset(
            client,
            "tri-state-labels",
            [
                {
                    "id": "positive-1",
                    "input": "weather in Beijing",
                    "expected_skills": ["weather-skill"],
                    "skill_candidates": ["weather-skill"],
                },
                {
                    "id": "negative-1",
                    "input": "billing invoice",
                    "expected_skills": [],
                    "skill_candidates": ["weather-skill"],
                },
                {
                    "id": "unlabeled-1",
                    "input": "general question",
                    "skill_candidates": ["weather-skill"],
                },
            ],
        )
        factory = client.app.state.session_factory
        with factory() as db:
            row = db.get(EvalDataset, dataset["id"])
            snapshot, counts = _snapshot_dataset(db, row, "ws_default")
            statuses = {case["id"]: case["expected_skills_status"] for case in snapshot["cases"]}
            assert statuses == {
                "positive-1": "labeled_set",
                "negative-1": "explicit_none",
                "unlabeled-1": "unlabeled",
            }
            assert counts["positive_skill_cases"] == 1
            assert counts["negative_skill_cases"] == 1
            assert counts["unlabeled_skill_cases"] == 1
        assert skill_label_status({"input": "x"}) == "unlabeled"
        assert skill_label_status({"expected_skills": None}) == "unlabeled"
        assert skill_label_status({"expected_skills": []}) == "explicit_none"
        assert skill_label_status({"expected_skills": ["weather-skill"]}) == "labeled_set"

    target_id = asset["id"]
    summaries = [
        {
            "case_id": "positive-1",
            "expected_trials": 1,
            "expected_skill_ids": [target_id],
            "expected_skill_status": "labeled_set",
            "expected_target": True,
            "selection_trials": [
                {
                    "evidence_present": True,
                    "selected_target": True,
                    "loaded_target": True,
                    "catalog_ids": [target_id],
                    "selected_ids": [target_id],
                    "loaded_ids": [target_id],
                    "selection_present": True,
                }
            ],
        },
        {
            "case_id": "negative-1",
            "expected_trials": 1,
            "expected_skill_ids": [],
            "expected_skill_status": "explicit_none",
            "expected_target": False,
            "selection_trials": [
                {
                    "evidence_present": True,
                    "selected_target": False,
                    "loaded_target": False,
                    "catalog_ids": [target_id],
                    "selected_ids": [],
                    "loaded_ids": [],
                    "selection_present": True,
                }
            ],
        },
        {
            "case_id": "unlabeled-1",
            "expected_trials": 1,
            "expected_skill_ids": [],
            "expected_skill_status": "unlabeled",
            "expected_target": False,
            "selection_trials": [
                {
                    "evidence_present": True,
                    "selected_target": True,
                    "loaded_target": True,
                    "catalog_ids": [target_id],
                    "selected_ids": [target_id],
                    "loaded_ids": [target_id],
                    "selection_present": True,
                }
            ],
        },
    ]
    selection = _selection_metrics_for_summaries(summaries, target_id, 0.95)
    assert selection["tasks"]["positive"] == 1
    assert selection["tasks"]["negative"] == 1
    assert selection["tasks"]["unlabeled"] == 1
    assert selection["tasks"]["fp"] == 0
    assert selection["tasks"]["tn"] == 1
    assert selection["unlabeled_tasks"] == 1
    assert selection["false_trigger_rate"]["value"] == 0.0


def test_evidence_qualification_and_gate_checks(tmp_path: Path):
    development = evidence_qualification(
        environment="development",
        dataset_role="smoke",
        source_kind="unknown",
        provider_kind="mock",
        executor_mode="simulated",
    )
    assert development["qualified"] is True
    assert development["production"] is False

    production = evidence_qualification(
        environment="production",
        dataset_role="golden",
        source_kind="manual_constructed",
        provider_kind="openai",
        executor_mode="local_workspace",
    )
    assert production["qualified"] is True

    rejected = evidence_qualification(
        environment="production",
        dataset_role="smoke",
        source_kind="unknown",
        provider_kind="mock",
        executor_mode="simulated",
    )
    assert rejected["qualified"] is False
    assert len(rejected["reasons"]) == 4

    gate = normalize_gate_config({"evidence": {"environment": "production"}}, make_settings(tmp_path))
    assert gate["evidence"]["environment"] == "production"
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "evidence-dataset",
            [{"id": "case-1", "input": "What is 2 plus 2?", "expected": "4"}],
        )
        revision = client.get(f"/api/datasets/{dataset['id']}/revisions").json()["items"][0]
        snapshot = {
            "dataset": {
                "dataset_role": "smoke",
                "source_kind": "unknown",
                "content_hash": "abc",
                "revision_id": revision["id"],
                "revision_content_hash": revision["content_hash"],
                "split_config": revision["split_config"],
            },
            "provider": {"kind": "mock"},
            "execution": {"executor_mode": "simulated"},
        }
        fake_experiment = SimpleNamespace(asset_id="asset-x", dataset_id=dataset["id"])
        with client.app.state.session_factory() as db:
            checks = {item["name"]: item for item in _evidence_checks(db, fake_experiment, gate, snapshot)}
    assert checks["evidence.environment"]["status"] == "pass"
    assert checks["evidence.dataset_role"]["status"] == "insufficient_evidence"
    assert checks["evidence.dataset_revision"]["status"] == "insufficient_evidence"
    assert checks["evidence.provider_kind"]["status"] == "insufficient_evidence"
    assert checks["evidence.executor_mode"]["status"] == "insufficient_evidence"


def test_production_gate_rejects_mock_simulated_smoke_and_records_scoring_contract(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, _ = _create_asset(client, "g0-production-prompt")
        dataset = _create_dataset(
            client,
            "g0-production-dataset",
            [{"id": "case-1", "input": "What is 2 plus 2?", "expected": "4"}],
        )
        assert dataset["dataset_role"] == "smoke"
        provider = _providers(client)["mock-lab"]
        gate_config = {
            **RELAXED_GATE_CONFIG,
            "evidence": {"environment": "production"},
        }
        experiment = _start_experiment(
            client,
            asset["id"],
            dataset_id=dataset["id"],
            provider=provider,
            gate_config=gate_config,
        )
        assert experiment["status"] == "completed", experiment
        assert experiment["scoring_version"] == SCORING_CONTRACT_VERSION
        snapshot = experiment["snapshot"]
        assert snapshot["dataset"]["dataset_role"] == "smoke"
        assert snapshot["dataset"]["source_kind"] == "unknown"
        assert snapshot["scoring"]["version"] == SCORING_CONTRACT_VERSION
        assert snapshot["execution"]["evaluation_environment"] == "production"
        for arm in experiment["arms"]:
            run = arm.get("run") or {}
            assert run.get("scoring_version") == SCORING_CONTRACT_VERSION

        report = client.get(f"/api/prompt-experiments/{experiment['id']}/gate-report")
        assert report.status_code == 200, report.text
        body = report.json()
        assert body["evaluation_environment"] == "production"
        assert body["evidence"]["qualified"] is False
        assert body["evidence"]["reasons"]
        assert body["layer_status"]["statistics"] == "insufficient_evidence"
        names = {check["name"] for check in body["checks"]}
        assert {
            "evidence.dataset_role",
            "evidence.provider_kind",
            "evidence.executor_mode",
        } <= names
        assert body["scoring_contract"]["version"] == SCORING_CONTRACT_VERSION
        assert body["scoring_contract"]["legacy_version"] == "legacy-5dim-v1"


def test_eval_run_records_scoring_version(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        providers = _providers(client)
        dataset = client.get("/api/datasets").json()["items"][0]
        response = client.post(
            "/api/eval-runs",
            json={
                "dataset_id": dataset["id"],
                "provider_id": providers["mock-lab"]["id"],
                "model": providers["mock-lab"]["models"][0],
                "judge_mode": "heuristic",
            },
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        run = client.get(f"/api/eval-runs/{run_id}").json()
        assert run["scoring_version"] == SCORING_CONTRACT_VERSION
        assert run["metrics"]["scoring_version"] == SCORING_CONTRACT_VERSION
        with client.app.state.session_factory() as db:
            row = db.get(EvalRun, run_id)
            assert row is not None and row.scoring_version == SCORING_CONTRACT_VERSION
