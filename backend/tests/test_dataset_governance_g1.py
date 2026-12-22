from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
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


def _key(client: TestClient) -> str:
    return client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text().strip()


def _auth(client: TestClient) -> dict[str, str]:
    return {"Authorization": f"Bearer {_key(client)}"}


def _providers(client: TestClient) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in client.get("/api/providers").json()["items"]}


def _create_dataset(client: TestClient, name: str, cases: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={"name": name, "kind": "agent", "description": "g1 dataset", "cases": cases, **extra},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _create_asset(client: TestClient, name: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": "prompt", "description": f"{name} asset"},
    )
    assert response.status_code == 201, response.text
    asset = response.json()
    created: list[dict[str, Any]] = []
    for content in ("Answer briefly.", "Answer with bullet points."):
        version = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json={"content": content, "change_note": "test", "created_by": "pytest"},
        )
        assert version.status_code == 201, version.text
        created.append(version.json()["version"])
    return asset, created


def _latest_revision(client: TestClient, dataset_id: str) -> dict[str, Any]:
    response = client.get(f"/api/datasets/{dataset_id}/revisions")
    assert response.status_code == 200, response.text
    return response.json()["items"][0]


def _review_all(client: TestClient, dataset_id: str, revision_id: str, case_ids: list[str]) -> None:
    for case_id in case_ids:
        response = client.post(
            f"/api/datasets/{dataset_id}/revisions/{revision_id}/review",
            json={
                "case_id": case_id,
                "status": "approved",
                "reviewer": "domain-reviewer",
                "note": "gold answer checked",
                "evidence": {"source": "review"},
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


def test_revision_lifecycle_freeze_and_retire(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "golden-revision",
            [
                {"id": "case-1", "input": "What is 2 plus 2?", "expected": "4"},
                {"id": "case-2", "input": "What is 3 plus 3?", "expected": "6"},
            ],
            dataset_role="golden",
            source_kind="manual_constructed",
        )
        revision = _latest_revision(client, dataset["id"])
        assert revision["status"] == "draft"
        assert revision["case_count"] == 2
        assert revision["content_hash"]
        assert revision["source_summary"]["origin"] == "manual"

        _review_all(client, dataset["id"], revision["id"], ["case-1"])
        freeze = client.post(
            f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/freeze",
            json={"frozen_by": "release-manager"},
        )
        assert freeze.status_code == 409, freeze.text
        assert "missing" in freeze.json()["detail"]

        _review_all(client, dataset["id"], revision["id"], ["case-2"])
        frozen = _freeze(client, dataset["id"], revision["id"])
        assert frozen["revision"]["status"] == "frozen"
        assert frozen["dataset"]["approved_revision_id"] == revision["id"]

        review_after_freeze = client.post(
            f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/review",
            json={"case_id": "case-1", "status": "approved", "reviewer": "late-reviewer"},
        )
        assert review_after_freeze.status_code == 409, review_after_freeze.text

        retired = client.post(
            f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/retire",
            json={"reason": "source authorization withdrawn"},
        )
        assert retired.status_code == 200, retired.text
        assert retired.json()["revision"]["status"] == "retired"
        assert retired.json()["dataset"]["approved_revision_id"] is None


def test_smoke_revision_can_freeze_without_review(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = _create_dataset(
            client,
            "smoke-freeze",
            [{"id": "case-1", "input": "hello", "expected": "hi"}],
        )
        revision = _latest_revision(client, dataset["id"])
        frozen = _freeze(client, dataset["id"], revision["id"])
        assert frozen["revision"]["status"] == "frozen"
        assert frozen["revision"]["content_hash"] == revision["content_hash"]
        assert frozen["revision"]["label_hash"] == revision["label_hash"]
        assert frozen["dataset"]["approved_revision_id"] == revision["id"]


def test_legacy_dataset_migration_backfills_frozen_revision(tmp_path: Path):
    from alembic import command
    from app.bootstrap import alembic_config
    from sqlalchemy import create_engine, select

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        config = alembic_config()
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0007")
        datasets = sa.table(
            "eval_datasets",
            sa.column("id", sa.String),
            sa.column("workspace_id", sa.String),
            sa.column("name", sa.String),
            sa.column("description", sa.Text),
            sa.column("version", sa.String),
            sa.column("kind", sa.String),
            sa.column("cases", sa.JSON),
            sa.column("created_at", sa.DateTime),
            sa.column("updated_at", sa.DateTime),
        )
        cases = [{"id": "legacy-1", "input": "old question", "expected": "old answer"}]
        with engine.begin() as connection:
            connection.execute(
                datasets.insert().values(
                    id="evd_legacy",
                    workspace_id="ws_default",
                    name="legacy",
                    description="",
                    version="v1",
                    kind="qa",
                    cases=cases,
                    created_at=datetime(2025, 1, 1),
                    updated_at=datetime(2025, 1, 1),
                )
            )
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        revisions = sa.table(
            "dataset_revisions",
            sa.column("id", sa.String),
            sa.column("dataset_id", sa.String),
            sa.column("revision", sa.Integer),
            sa.column("status", sa.String),
            sa.column("origin", sa.String),
            sa.column("case_count", sa.Integer),
        )
        with engine.connect() as connection:
            rows = connection.execute(select(revisions)).all()
            dataset_row = connection.execute(select(datasets)).one()
        assert len(rows) == 1
        row = rows[0]
        assert row.dataset_id == "evd_legacy"
        assert row.revision == 1
        assert row.status == "frozen"
        assert row.origin == "legacy_import"
        assert row.case_count == 1
        refreshed = sa.table(
            "eval_datasets",
            sa.column("id", sa.String),
            sa.column("current_revision_id", sa.String),
            sa.column("approved_revision_id", sa.String),
        )
        with engine.connect() as connection:
            pointer = connection.execute(select(refreshed)).one()
        assert pointer.current_revision_id == row.id
        assert pointer.approved_revision_id == row.id
        assert dataset_row.id == "evd_legacy"
    finally:
        engine.dispose()


def test_split_isolation_rejects_group_leak(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        leaked = client.post(
            "/api/datasets",
            json={
                "name": "leaked-splits",
                "kind": "agent",
                "cases": [
                    {"id": "case-1", "input": "one", "split": "development", "group_key": "task-cluster-A"},
                    {"id": "case-2", "input": "two", "split": "holdout", "group_key": "task-cluster-A"},
                ],
            },
        )
        assert leaked.status_code == 422, leaked.text
        assert "splits" in leaked.json()["detail"]

        valid = _create_dataset(
            client,
            "valid-splits",
            [
                {"id": "dev-1", "input": "dev task", "split": "development", "group_key": "task-cluster-A"},
                {"id": "holdout-1", "input": "holdout task", "split": "holdout", "group_key": "task-cluster-B"},
                {"id": "regression-1", "input": "fix", "split": "regression", "group_key": "task-cluster-C"},
            ],
            dataset_role="golden",
            source_kind="manual_constructed",
        )
        revision = _latest_revision(client, valid["id"])
        assert revision["split_config"]["splits"]["holdout"] == 1
        assert revision["split_config"]["splits"]["development"] == 1
        assert revision["split_config"]["group_count"] == 3


def test_import_traces_redacts_dedupes_and_records_provenance(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        trace_response = client.post(
            "/v1/chat/completions",
            headers={**_auth(client), "X-ModelGuard-Session": "ses_g1_import"},
            json={
                "model": "mock-orion-large",
                "messages": [
                    {
                        "role": "user",
                        "content": "Use key sk-abcdefgh12345678 to answer: what is 2 plus 2?",
                    }
                ],
            },
        )
        assert trace_response.status_code == 200, trace_response.text
        trace_id = trace_response.headers["X-ModelGuard-Trace-Id"]

        imported = client.post(
            "/api/datasets/import-traces",
            json={
                "dataset_name": "trace-candidates-g1",
                "trace_ids": [trace_id],
                "created_by": "pytest",
            },
        )
        assert imported.status_code == 201, imported.text
        body = imported.json()
        assert body["dataset"]["dataset_role"] == "replay_candidate"
        assert body["dataset"]["source_kind"] == "production"
        assert body["import"]["added_cases"] == 1
        assert body["import"]["redacted_cases"] >= 1
        revision = body["revision"]
        assert revision["source_summary"]["origin"] == "trace_import"

        detail = client.get(f"/api/datasets/{body['dataset']['id']}/revisions/{revision['id']}")
        assert detail.status_code == 200, detail.text
        case = detail.json()["cases"][0]
        assert case["source_trace_id"] == trace_id
        assert case["source_session_id"] == "ses_g1_import"
        assert case["group_key"] == "ses_g1_import"
        assert case["source_kind"] == "production"
        assert "[REDACTED:openai_key]" in case["input"]
        assert "sk-abcdefgh12345678" not in case["input"]

        replay = client.post(
            "/api/datasets/import-traces",
            json={"dataset_id": body["dataset"]["id"], "trace_ids": [trace_id]},
        )
        assert replay.status_code == 201, replay.text
        assert replay.json()["import"]["added_cases"] == 0
        assert replay.json()["import"]["skipped_duplicates"] == 1
        assert replay.json()["revision"] is None


def test_eval_binding_requires_frozen_revision_and_is_report_evidence(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, _ = _create_asset(client, "binding-prompt")
        dataset = _create_dataset(
            client,
            "binding-golden",
            [
                {"id": "case-1", "input": "What is 2 plus 2?", "expected": "4", "split": "development"},
                {"id": "holdout-1", "input": "What is 5 plus 5?", "expected": "10", "split": "holdout"},
            ],
            dataset_role="golden",
            source_kind="manual_constructed",
        )
        revision = _latest_revision(client, dataset["id"])
        before = client.post(
            f"/api/prompts/{asset['id']}/eval-bindings",
            json={"dataset_id": dataset["id"], "dataset_revision_id": revision["id"]},
        )
        assert before.status_code == 409, before.text

        _review_all(client, dataset["id"], revision["id"], ["case-1", "holdout-1"])
        _freeze(client, dataset["id"], revision["id"])
        binding = client.post(
            f"/api/prompts/{asset['id']}/eval-bindings",
            json={
                "dataset_id": dataset["id"],
                "roles": ["golden", "regression"],
                "risk_level": "high",
                "application_id": "checkout",
            },
        )
        assert binding.status_code == 201, binding.text
        assert binding.json()["dataset_revision_id"] == revision["id"]
        listed = client.get(f"/api/prompts/{asset['id']}/eval-bindings").json()["items"]
        assert listed and listed[0]["roles"] == ["golden", "regression"]

        experiment = _start_experiment(client, asset["id"], dataset_id=dataset["id"])
        assert experiment["snapshot"]["dataset"]["revision_id"] == revision["id"]
        report = client.get(f"/api/prompt-experiments/{experiment['id']}/gate-report")
        assert report.status_code == 200, report.text
        evidence = report.json()["evidence"]
        assert revision["id"] in evidence["dataset_revision"]["revision_id"]
        assert evidence["asset_eval_binding_ids"] == [binding.json()["id"]]
        checks = {check["name"]: check for check in report.json()["checks"]}
        assert checks["evidence.asset_eval_binding"]["status"] == "pass"
        assert checks["evidence.dataset_revision"]["status"] == "pass"


def test_experiment_reads_frozen_revision_and_rejects_retired_revision(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, _ = _create_asset(client, "revision-prompt")
        dataset = _create_dataset(
            client,
            "revision-frozen-set",
            [{"id": "case-1", "input": "What is 2 plus 2?", "expected": "4", "split": "development"}],
            dataset_role="golden",
            source_kind="manual_constructed",
        )
        revision = _latest_revision(client, dataset["id"])
        _review_all(client, dataset["id"], revision["id"], ["case-1"])
        _freeze(client, dataset["id"], revision["id"])

        modified = client.post(
            f"/api/datasets/{dataset['id']}/revisions",
            json={
                "cases": [
                    {
                        "id": "case-1",
                        "input": "What is 2 plus 2? (edited draft)",
                        "expected": "4",
                        "split": "development",
                    }
                ],
                "created_by": "pytest",
            },
        )
        assert modified.status_code == 201, modified.text
        draft = modified.json()
        assert draft["status"] == "draft"

        experiment = _start_experiment(client, asset["id"], dataset_id=dataset["id"])
        assert experiment["snapshot"]["dataset"]["revision_id"] == revision["id"]
        assert experiment["snapshot"]["dataset"]["revision_status"] == "frozen"
        assert "edited draft" not in experiment["snapshot"]["dataset"]["cases"][0]["input"]

        retired = client.post(
            f"/api/datasets/{dataset['id']}/revisions/{revision['id']}/retire",
            json={"reason": "authorization withdrawn"},
        )
        assert retired.status_code == 200, retired.text
        report = client.get(f"/api/prompt-experiments/{experiment['id']}/gate-report")
        assert report.status_code == 200, report.text
        checks = {check["name"]: check for check in report.json()["checks"]}
        assert checks["evidence.dataset_revision"]["status"] == "insufficient_evidence"
        assert checks["evidence.dataset_revision"]["observed"]["status"] == "retired"
