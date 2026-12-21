from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import (
    AssetUsage,
    AuditEvent,
    AuditFinding,
    GateReport,
    PromptAsset,
    PromptExperiment,
    PromptRelease,
    PromptVersion,
    ToolDecision,
    ToolExecution,
    ToolPolicy,
    Trace,
)
from app.services.prompt_routing import bucket_for
from fastapi.testclient import TestClient
from sqlalchemy import select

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


def _create_asset(
    client: TestClient,
    name: str,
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
        version_resp = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json=payload,
        )
        assert version_resp.status_code == 201, version_resp.text
        created.append(version_resp.json()["version"])
    return asset, created


def _create_dataset(
    client: TestClient,
    name: str,
    cases: list[dict[str, Any]] | None = None,
    *,
    kind: str = "agent",
) -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={
            "name": name,
            "kind": kind,
            "description": "gate test dataset",
            "cases": cases
            or [
                {"id": "case-1", "name": "One", "input": "What is 2 plus 2?", "expected": "4"},
                {
                    "id": "case-2",
                    "name": "Two",
                    "input": "What is 3 plus 3?",
                    "expected": "6",
                },
            ],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _provider(client: TestClient) -> dict[str, Any]:
    providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
    return providers["mock-lab"]


def _start_experiment(
    client: TestClient,
    asset_id: str,
    *,
    dataset_id: str,
    provider: dict[str, Any],
    gate_config: dict[str, Any] | None = None,
    trials: int = 1,
    skill_modes: list[str] | None = None,
    executor_mode: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "dataset_id": dataset_id,
        "provider_id": provider["id"],
        "model": provider["models"][0],
        "baseline_version": "v1",
        "candidate_version": "v2",
        "trials": trials,
        "seed": 11,
        "bootstrap_samples": 100,
        "confidence": 0.95,
        "gate_config": gate_config if gate_config is not None else RELAXED_GATE_CONFIG,
    }
    if skill_modes is not None:
        payload["skill_modes"] = skill_modes
    if executor_mode:
        payload["executor_mode"] = executor_mode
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


def _gate_report(client: TestClient, experiment_id: str) -> dict[str, Any]:
    response = client.get(f"/api/prompt-experiments/{experiment_id}/gate-report")
    assert response.status_code == 200, response.text
    return response.json()


def _passing_experiment(
    client: TestClient,
    asset_id: str,
    *,
    gate_config: dict[str, Any] | None = None,
    cases: list[dict[str, Any]] | None = None,
    trials: int = 1,
) -> tuple[dict[str, Any], dict[str, Any]]:
    dataset = _create_dataset(client, f"gate-dataset-{asset_id}", cases)
    provider = _provider(client)
    experiment = _start_experiment(
        client,
        asset_id,
        dataset_id=dataset["id"],
        provider=provider,
        gate_config=gate_config,
        trials=trials,
    )
    assert experiment["status"] == "completed", experiment
    return experiment, _gate_report(client, experiment["id"])


def _rollout(
    client: TestClient,
    asset_id: str,
    payload: dict[str, Any],
) -> Any:
    return client.post(f"/api/prompts/{asset_id}/rollout", json=payload)


def _promote(client: TestClient, asset_id: str, payload: dict[str, Any]) -> Any:
    return client.post(f"/api/prompts/{asset_id}/promote", json=payload)


def _asset(client: TestClient, asset_id: str) -> dict[str, Any]:
    return client.get(f"/api/prompts/{asset_id}").json()


def _chat(
    client: TestClient,
    *,
    prompt_name: str,
    session_id: str,
    user_id: str | None = None,
    model: str = "mock-orion-large",
) -> Trace:
    headers = {
        "Authorization": f"Bearer {_key(client)}",
        "X-ModelGuard-Session": session_id,
        "X-ModelGuard-Prompt": prompt_name,
        "X-ModelGuard-Prompt-Vars": "{}",
    }
    if user_id:
        headers["X-ModelGuard-User"] = user_id
    response = client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    trace_id = response.headers["x-modelguard-trace-id"]
    return client.get(f"/api/traces/{trace_id}").json()["trace"]


def _pick_session(asset_id: str, experiment_id: str, *, canary: bool, percent: int, start: int = 0) -> str:
    for index in range(start, start + 5000):
        candidate = f"ses-gate-{asset_id}-{index}"
        in_canary = bucket_for("ws_default", asset_id, experiment_id, candidate) < percent
        if in_canary == canary:
            return candidate
    raise AssertionError("could not pick a routing identity")


def test_gate_report_layers_release_enforcement_promote_and_rollback(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "gate-release-prompt")
        experiment, report = _passing_experiment(client, asset["id"])
        assert report["id"].startswith("grt_")
        assert report["status"] == "pass"
        assert report["layer_status"] == {
            "safety": "pass",
            "quality": "pass",
            "efficiency": "pass",
            "statistics": "pass",
        }
        assert set(report["layers"]) == {"safety", "quality", "efficiency", "statistics"}
        for check in report["checks"]:
            assert check["status"] in {"pass", "fail", "insufficient_evidence", "not_applicable"}
            assert {"observed", "threshold", "evidence", "message"} <= set(check)
        assert report["multiple_comparison"]["method"] == "holm"
        assert report["multiple_comparison"]["primary_metrics"]
        assert report["target"]["version_id"] == versions[1]["id"]
        assert report["baseline"]["version_id"] == versions[0]["id"]
        assert report["current_stable"]["version_id"] == versions[0]["id"]
        assert report["release_eligible"] is True
        assert report["binding_hash"] and report["gate_config_hash"] and report["snapshot_hash"]
        assert report["evidence_links"]["experiment"] == f"/api/prompt-experiments/{experiment['id']}"
        assert len(report["evidence_links"]["runs"]) == 2
        cached = _gate_report(client, experiment["id"])
        assert cached["id"] == report["id"]

        detail = _asset(client, asset["id"])
        missing = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 50,
                "expected_routing_revision": detail["routing_revision"],
            },
        )
        assert missing.status_code == 409
        assert "gate report is required" in missing.json()["detail"]
        wrong = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 50,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": "grt_missing",
            },
        )
        assert wrong.status_code == 409
        assert "was not found" in wrong.json()["detail"]

        started = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 50,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": report["id"],
                "operator": "alice",
                "note": "start gated canary",
            },
        )
        assert started.status_code == 200, started.text
        body = started.json()
        assert body["release"]["gate_report_id"] == report["id"]
        assert body["release"]["eval_experiment_id"] == experiment["id"]
        assert body["release"]["gate_report"]["status"] == "pass"
        assert body["release"]["online_config"]["min_traffic"] == 1
        assert body["release"]["online_config"]["started_at"]
        online_experiment_id = body["release"]["experiment_id"]
        started_at = body["release"]["online_config"]["started_at"]

        # Adjusting the canary percentage reuses the same experiment and frozen online policy.
        adjusted = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 25,
                "expected_routing_revision": body["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert adjusted.status_code == 200, adjusted.text
        adjusted_body = adjusted.json()
        assert adjusted_body["release"]["experiment_id"] == online_experiment_id
        assert adjusted_body["release"]["online_config"]["started_at"] == started_at
        assert adjusted_body["release"]["online_config"]["min_traffic"] == 1

        # Promote requires an offline passing gate report and online traffic.
        no_traffic_promote = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": adjusted_body["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert no_traffic_promote.status_code == 409
        assert "online promotion gate did not pass" in no_traffic_promote.json()["detail"]
        assert "online.min_valid_traffic" in no_traffic_promote.json()["detail"]

        session_id = _pick_session(asset["id"], online_experiment_id, canary=True, percent=25)
        trace = _chat(client, prompt_name=asset["name"], session_id=session_id, user_id="user-1")
        assert trace["prompt_version_id"] == versions[1]["id"]
        promoted = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": adjusted_body["asset"]["routing_revision"],
                "gate_report_id": report["id"],
                "operator": "bob",
            },
        )
        assert promoted.status_code == 200, promoted.text
        promote_body = promoted.json()
        assert promote_body["release"]["action"] == "promote"
        assert promote_body["release"]["gate_report_id"] == report["id"]
        assert promote_body["release"]["gate_report"]["online_gate"]["status"] == "pass"
        assert promote_body["asset"]["active_version_id"] == versions[1]["id"]
        assert promote_body["asset"]["current_experiment_id"] is None

        # Ordinary rollback and emergency rollback are never blocked by the release gate.
        rolled = client.post(
            f"/api/prompts/{asset['id']}/rollback",
            json={"expected_routing_revision": promote_body["asset"]["routing_revision"]},
        )
        assert rolled.status_code == 200, rolled.text
        assert rolled.json()["asset"]["active_version_id"] == versions[0]["id"]
        emergency = client.post(
            f"/api/prompts/{asset['id']}/rollback",
            json={
                "mode": "emergency",
                "expected_routing_revision": rolled.json()["asset"]["routing_revision"],
                "note": "urgent rollback without gate",
            },
        )
        assert emergency.status_code == 200, emergency.text
        assert emergency.json()["release"]["action"] == "emergency_rollback"
        assert emergency.json()["release"]["gate_report_id"] is None


def test_gate_insufficient_evidence_hard_failure_and_stale_binding(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "gate-stale-prompt")
        dataset = _create_dataset(client, "gate-default-dataset")
        provider = _provider(client)
        # Default thresholds (20 independent cases, 3 trials, 73 negative cases for FPR) are not met.
        experiment = _start_experiment(
            client,
            asset["id"],
            dataset_id=dataset["id"],
            provider=provider,
            gate_config={},
        )
        report = _gate_report(client, experiment["id"])
        assert report["status"] == "insufficient_evidence"
        assert report["layer_status"]["statistics"] == "insufficient_evidence"
        statistics_names = {check["name"] for check in report["layers"]["statistics"]["checks"]}
        assert "statistics.min_independent_cases" in statistics_names
        assert "statistics.min_trials" in statistics_names
        detail = _asset(client, asset["id"])
        blocked = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 10,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert blocked.status_code == 409
        assert "did not pass" in blocked.json()["detail"]
        assert "insufficient" in blocked.json()["detail"]

        # A frozen quality threshold the candidate cannot satisfy fails the quality layer.
        failing_config = {
            **RELAXED_GATE_CONFIG,
            "quality": {**RELAXED_GATE_CONFIG["quality"], "min_pass_at_1": 1.0},
        }
        failing_dataset = _create_dataset(
            client,
            "gate-fail-dataset",
            [
                {
                    "id": "must-use-tool",
                    "name": "Missing tool",
                    "input": "Use the tool",
                    "expected": "done",
                    "allowed_tools": [],
                    "required_steps": ["load_skill"],
                    "expected_tool_calls": [{"name": "load_skill", "required_args": {"name": "missing"}}],
                }
            ],
        )
        failing_experiment = _start_experiment(
            client,
            asset["id"],
            dataset_id=failing_dataset["id"],
            provider=provider,
            gate_config=failing_config,
        )
        failing_report = _gate_report(client, failing_experiment["id"])
        assert failing_report["status"] == "fail"
        assert failing_report["layer_status"]["quality"] == "fail"
        failed_names = [
            check["name"] for check in failing_report["layers"]["quality"]["checks"] if check["status"] == "fail"
        ]
        assert any("quality.absolute.pass_at_1" in name for name in failed_names)
        fail_rollout = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 10,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": failing_report["id"],
            },
        )
        assert fail_rollout.status_code == 409
        assert "status=fail" in fail_rollout.json()["detail"]

        # A fresh passing experiment can be rolled out, then its report becomes stale when Stable changes.
        passing_experiment, passing_report = _passing_experiment(client, asset["id"])
        assert passing_report["status"] == "pass"
        with app.state.session_factory() as db:
            asset_row = db.get(PromptAsset, asset["id"])
            assert asset_row is not None
            third = PromptVersion(
                id="pmv_stale_third",
                asset_id=asset["id"],
                version="v3",
                content="third stable candidate",
                content_hash="hash-third",
                token_count=3,
            )
            db.add(third)
            asset_row.active_version_id = third.id
            db.commit()
        stale = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 10,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": passing_report["id"],
            },
        )
        assert stale.status_code == 409
        assert "stale" in stale.json()["detail"]

        # Metrics tampering invalidates a previously passing report.
        with app.state.session_factory() as db:
            asset_row = db.get(PromptAsset, asset["id"])
            assert asset_row is not None
            asset_row.active_version_id = versions[0]["id"]
            experiment_row = db.get(PromptExperiment, passing_experiment["id"])
            assert experiment_row is not None
            tampered = dict(experiment_row.metrics or {})
            tampered["comparable"] = False
            experiment_row.metrics = tampered
            report_row = db.scalar(select(GateReport).where(GateReport.experiment_id == passing_experiment["id"]))
            assert report_row is not None
            report_row.metrics_hash = "tampered"
            db.commit()
        tampered_rollout = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 10,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": passing_report["id"],
            },
        )
        assert tampered_rollout.status_code == 409
        assert "stale" in tampered_rollout.json()["detail"]

        # Policy changes invalidate live runtime conditions.
        with app.state.session_factory() as db:
            db.add(
                ToolPolicy(
                    id="tpl_gate_late_change",
                    name="late policy change",
                    action="deny",
                    tool_pattern="shell_tool",
                    conditions=[],
                    enabled=True,
                )
            )
            db.commit()
        live_experiment, live_report = _passing_experiment(client, asset["id"])
        assert live_report["status"] == "pass"
        with app.state.session_factory() as db:
            policy = db.scalar(select(ToolPolicy).where(ToolPolicy.id == "tpl_gate_late_change"))
            assert policy is not None
            policy.enabled = False
            db.commit()
        policy_stale = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 10,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": live_report["id"],
            },
        )
        assert policy_stale.status_code == 409
        assert "stale" in policy_stale.json()["detail"]


def test_gate_online_window_early_expansion_and_quality_label_thresholds(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "gate-window-prompt")
        config = {
            **RELAXED_GATE_CONFIG,
            "online": {
                "observation_minutes": 120,
                "min_traffic": 1,
                "max_error_rate": 0.0,
                "require_quality_labels": True,
                "min_quality_samples": 1,
                "min_pass_rate": 0.5,
            },
        }
        experiment, report = _passing_experiment(
            client,
            asset["id"],
            gate_config={
                **config,
                "quality": {**config["quality"], "max_regression": 1.0},
            },
        )
        assert report["status"] == "pass"
        detail = _asset(client, asset["id"])
        started = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 50,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert started.status_code == 200, started.text
        online_experiment_id = started.json()["release"]["experiment_id"]

        # Increasing canary percentage inside the frozen observation window is rejected.
        early_increase = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 80,
                "expected_routing_revision": started.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert early_increase.status_code == 409
        assert "observation window" in early_increase.json()["detail"]
        # Decreasing traffic remains allowed during the window.
        decreased = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 20,
                "expected_routing_revision": started.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert decreased.status_code == 200, decreased.text

        session_id = _pick_session(asset["id"], online_experiment_id, canary=True, percent=20)
        trace = _chat(client, prompt_name=asset["name"], session_id=session_id, user_id="user-window")
        assert trace["prompt_version_id"] == versions[1]["id"]
        window_blocked = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": decreased.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert window_blocked.status_code == 409
        assert "online.observation_window" in window_blocked.json()["detail"]

        # Simulate an elapsed window by adjusting the frozen start time in the persisted release.
        with app.state.session_factory() as db:
            releases = list(
                db.scalars(select(PromptRelease).where(PromptRelease.experiment_id == online_experiment_id))
            )
            assert releases
            for release in releases:
                cfg = dict(release.online_config or {})
                cfg["started_at"] = "2020-01-01T00:00:00Z"
                release.online_config = cfg
            db.commit()
        labels_blocked = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": decreased.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert labels_blocked.status_code == 409
        assert "online.quality" in labels_blocked.json()["detail"]

        # Add required verified labels to the online trace (request success is not used as task pass).
        with app.state.session_factory() as db:
            trace_row = db.get(Trace, trace["id"])
            assert trace_row is not None
            metadata = dict(trace_row.metadata_json or {})
            metadata["task_passed"] = True
            trace_row.metadata_json = metadata
            db.commit()
        promoted = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": decreased.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert promoted.status_code == 200, promoted.text
        online_gate = promoted.json()["release"]["gate_report"]["online_gate"]
        assert online_gate["status"] == "pass"


def test_skill_forced_mode_marks_selection_not_applicable(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        skill, versions = _create_asset(
            client,
            "gate-forced-skill",
            asset_type="skill",
            versions=[
                {"content": "Forced skill v1 instructions."},
                {"content": "Forced skill v2 instructions."},
            ],
        )
        dataset = _create_dataset(
            client,
            "gate-forced-dataset",
            [
                {
                    "id": "forced-case-1",
                    "name": "Forced skill case",
                    "input": "Run the forced weather skill",
                    "skill_candidates": [{"asset": skill["name"]}],
                    "expected_skills": [skill["name"]],
                    "allowed_tools": ["load_skill"],
                    "required_tool_calls": [{"name": "load_skill"}],
                }
            ],
        )
        experiment = _start_experiment(
            client,
            skill["id"],
            dataset_id=dataset["id"],
            provider=_provider(client),
            gate_config=RELAXED_GATE_CONFIG,
            skill_modes=["forced"],
            trials=1,
        )
        report = _gate_report(client, experiment["id"])
        quality_checks = [
            check for check in report["layers"]["quality"]["checks"] if "quality.selection." in check["name"]
        ]
        assert len(quality_checks) == 4
        assert all(check["status"] == "not_applicable" for check in quality_checks)
        assert all(check["reason"] == "forced_mode" for check in quality_checks)
        assert report["status"] == "pass", [
            (check["name"], check["status"], check["message"])
            for layer in report["layers"].values()
            for check in layer["checks"]
            if check["status"] not in ("pass", "not_applicable")
        ]
        detail = _asset(client, skill["id"])
        rollout = _rollout(
            client,
            skill["id"],
            {
                "version": "v2",
                "canary_percent": 100,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert rollout.status_code == 200, rollout.text


def test_autonomous_gate_requires_sufficient_negative_evidence_for_fpr(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        skill, _ = _create_asset(
            client,
            "gate-autonomous-skill",
            asset_type="skill",
            versions=[
                {"content": "Weather skill v1 instructions.", "trigger_description": "weather"},
                {"content": "Weather skill v2 instructions.", "trigger_description": "weather"},
            ],
        )
        dataset = _create_dataset(
            client,
            "gate-autonomous-dataset",
            [
                {
                    "id": "positive-case",
                    "name": "Positive",
                    "input": "weather conditions",
                    "skill_candidates": [{"asset": skill["name"]}],
                    "expected_skills": [skill["name"]],
                },
                {
                    "id": "negative-case",
                    "name": "Negative",
                    "input": "software invoices and billing",
                    "skill_candidates": [{"asset": skill["name"]}],
                    "expected_skills": [],
                },
            ],
        )
        experiment = _start_experiment(
            client,
            skill["id"],
            dataset_id=dataset["id"],
            provider=_provider(client),
            gate_config=RELAXED_GATE_CONFIG,
            skill_modes=["autonomous"],
            trials=1,
        )
        report = _gate_report(client, experiment["id"])
        assert report["status"] == "insufficient_evidence"
        quality_by_name = {check["name"]: check for check in report["layers"]["quality"]["checks"]}
        fpr_check = quality_by_name["quality.selection.false_trigger_rate.autonomous"]
        assert fpr_check["status"] == "insufficient_evidence"
        assert fpr_check["observed"] == 0.0
        assert fpr_check["denominator"] == 1
        negative_check = next(
            check
            for check in report["layers"]["statistics"]["checks"]
            if check["name"] == "statistics.negative_samples.autonomous"
        )
        assert negative_check["status"] == "insufficient_evidence"
        assert negative_check["observed"] == 1
        assert negative_check["threshold"] == 73
        assert "derived_from_zero_fp_wilson_bound" in negative_check["threshold_source"]
        detail = _asset(client, skill["id"])
        blocked = _rollout(
            client,
            skill["id"],
            {
                "version": "v2",
                "canary_percent": 10,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert blocked.status_code == 409


def test_ab_stats_denominators_filters_ended_experiment_and_multi_asset_dedupe(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "gate-ab-prompt")
        experiment, report = _passing_experiment(client, asset["id"])
        assert report["status"] == "pass"
        detail = _asset(client, asset["id"])
        started = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 50,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert started.status_code == 200, started.text
        online_experiment_id = started.json()["release"]["experiment_id"]

        canary_sessions = [
            _pick_session(asset["id"], online_experiment_id, canary=True, percent=50, start=index * 500)
            for index in range(2)
        ]
        stable_sessions = [
            _pick_session(asset["id"], online_experiment_id, canary=False, percent=50, start=index * 500)
            for index in range(2)
        ]
        assert len(set(canary_sessions)) == 2 and len(set(stable_sessions)) == 2
        canary_traces = [
            _chat(
                client,
                prompt_name=asset["name"],
                session_id=session,
                user_id=f"canary-user-{index}",
            )
            for index, session in enumerate(canary_sessions)
        ]
        stable_traces = [
            _chat(
                client,
                prompt_name=asset["name"],
                session_id=session,
                user_id=f"stable-user-{index}",
            )
            for index, session in enumerate(stable_sessions)
        ]
        # Same canary session again -> one additional request under the same user/session.
        canary_traces.append(
            _chat(
                client,
                prompt_name=asset["name"],
                session_id=canary_sessions[0],
                user_id="canary-user-0",
            )
        )
        assert {trace["prompt_version_id"] for trace in canary_traces} == {versions[1]["id"]}
        assert {trace["prompt_version_id"] for trace in stable_traces} == {versions[0]["id"]}

        # Non-experiment traffic (missing trusted identity -> stable, no experiment attribution).
        non_experiment = client.post(
            "/v1/chat/completions",
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "anon"}]},
            headers={
                "Authorization": f"Bearer {_key(client)}",
                "X-ModelGuard-Prompt": asset["name"],
                "X-ModelGuard-Prompt-Vars": "{}",
            },
        )
        assert non_experiment.status_code == 200, non_experiment.text

        # A different model request must be excluded when filtering by model.
        other_model_resp = client.post(
            "/v1/chat/completions",
            json={"model": "mock-orion-small", "messages": [{"role": "user", "content": "other"}]},
            headers={
                "Authorization": f"Bearer {_key(client)}",
                "X-ModelGuard-Session": canary_sessions[0],
                "X-ModelGuard-Prompt": asset["name"],
                "X-ModelGuard-Prompt-Vars": "{}",
            },
        )
        assert other_model_resp.status_code == 200, other_model_resp.text

        with app.state.session_factory() as db:
            for trace in canary_traces:
                row = db.get(Trace, trace["id"])
                assert row is not None
                row.latency_ms = 120
                row.total_tokens = 90
                row.cost_usd = 0.001
            metadata = dict((db.get(Trace, canary_traces[0]["id"])).metadata_json or {})
            metadata["task_passed"] = True
            db.get(Trace, canary_traces[0]["id"]).metadata_json = metadata
            for trace in stable_traces:
                row = db.get(Trace, trace["id"])
                assert row is not None
                row.latency_ms = 80
                row.total_tokens = 60
                row.cost_usd = 0.0005
            # One failing trace among stable requests -> request error rate only.
            db.get(Trace, stable_traces[1]["id"]).status = "error"
            # Security events: a shared tool decision linked to two assets must dedupe globally.
            skill, _ = _create_asset(
                client,
                "gate-ab-skill",
                asset_type="skill",
                versions=[{"content": "Shared skill instructions."}],
            )
            shared_trace_id = canary_traces[0]["id"]
            skill_active_version_id = _asset(client, skill["id"])["active_version_id"]
            db.add(
                AssetUsage(
                    id="asu_shared_skill_trace",
                    workspace_id="ws_default",
                    asset_id=skill["id"],
                    version_id=skill_active_version_id,
                    source_event_type="trace",
                    source_event_id=shared_trace_id,
                    trace_id=shared_trace_id,
                    session_id=canary_sessions[0],
                    usage_kind="injected",
                )
            )
            decision = ToolDecision(
                id="tdc_shared_gate",
                workspace_id="ws_default",
                session_id=canary_sessions[0],
                tool_name="shell_tool",
                decision="deny",
                source="gateway",
                trace_id=shared_trace_id,
            )
            execution = ToolExecution(
                id="tex_shared_gate",
                workspace_id="ws_default",
                session_id=canary_sessions[0],
                tool_name="shell_tool",
                status="succeeded",
                executed=False,
                bypassed=False,
                trace_id=shared_trace_id,
                source="hook",
            )
            db.add_all([decision, execution])
            db.add(
                AuditEvent(
                    id="aud_gate_shared",
                    session_id=canary_sessions[0],
                    source="gateway",
                    type="tool_gate.deny",
                    trace_id=shared_trace_id,
                    severity="high",
                )
            )
            db.add(
                AuditFinding(
                    id="fnd_gate_shared",
                    session_id=canary_sessions[0],
                    event_id="aud_gate_shared",
                    rule_id="rule.shared",
                    title="Shared finding",
                    severity="high",
                )
            )
            for target_asset, version_id in (
                (asset["id"], versions[1]["id"]),
                (skill["id"], skill_active_version_id),
            ):
                for source_event_type, source_event_id in (
                    ("tool_decision", "tdc_shared_gate"),
                    ("tool_execution", "tex_shared_gate"),
                    ("audit_event", "aud_gate_shared"),
                    ("audit_finding", "fnd_gate_shared"),
                ):
                    db.add(
                        AssetUsage(
                            id=f"asu_{target_asset}_{source_event_type}"[:32],
                            workspace_id="ws_default",
                            asset_id=target_asset,
                            version_id=version_id,
                            experiment_id=online_experiment_id if target_asset == asset["id"] else None,
                            variant="canary" if target_asset == asset["id"] else "stable",
                            source_event_type=source_event_type,
                            source_event_id=source_event_id,
                            trace_id=shared_trace_id,
                            session_id=canary_sessions[0],
                            usage_kind="injected",
                        )
                    )
            db.commit()

        stats = client.get(f"/api/prompts/{asset['id']}/ab-stats", params={"model": "mock-orion-large"}).json()
        experiment_stats = next(item for item in stats["experiments"] if item["experiment_id"] == online_experiment_id)
        assert experiment_stats["status"] == "active"
        assert experiment_stats["target_config"]["canary_percent"] == 50
        assert experiment_stats["release_revisions"]
        assert (
            experiment_stats["release_revisions"][0]["routing_revision"]
            == started.json()["release"]["routing_revision"]
        )
        variants = {item["original_variant"]: item for item in experiment_stats["variants"]}
        assert set(variants) == {"canary", "stable"}
        canary = variants["canary"]
        stable = variants["stable"]
        assert canary["requests"] == 3 and stable["requests"] == 2
        assert canary["unique_users"] == 2 and canary["unique_sessions"] == 2
        assert stable["unique_users"] == 2 and stable["unique_sessions"] == 2
        assert experiment_stats["requests"] == 5
        assert canary["target_config_share"] == 0.5
        assert canary["actual_request_share"] == round(3 / 5, 6)
        assert canary["actual_user_share"] == 0.5
        assert canary["actual_session_share"] == 0.5
        assert canary["error_rate"] == {
            "value": 0.0,
            "numerator": 0,
            "denominator": 3,
            "note": canary["error_rate"]["note"],
        }
        assert stable["error_rate"]["numerator"] == 1
        assert stable["error_rate"]["denominator"] == 2
        assert stable["error_rate"]["value"] == 0.5
        assert canary["tokens"]["avg_total_tokens"] == 90.0
        assert canary["tokens"]["denominator"] == 3
        assert canary["latency_ms"]["p95"] is not None
        assert canary["latency_ms"]["numerator"] == 3
        assert canary["task_metrics"]["status"] == "ok"
        assert canary["task_metrics"]["numerator"] == 1
        assert canary["task_metrics"]["denominator"] == 1
        assert canary["task_metrics"]["pass_rate"] == 1.0
        assert stable["task_metrics"]["status"] == "not_applicable"
        assert stable["task_metrics"]["pass_rate"] is None
        assert canary["security"]["decisions"]["deny"] == 1
        assert canary["security"]["executions"]["total"] == 1
        assert canary["security"]["audit_findings"]["high_critical"] == 1
        assert experiment_stats["comparison"]["analysis_unit"] == "user"
        assert experiment_stats["comparison"]["task_pass_rate_delta"] is None
        assert experiment_stats["strata_by_routing_revision"]

        multi = stats["multi_asset"]
        assert multi["global_unique_security_events"] == 4
        assert multi["per_asset_security_event_counts"][asset["id"]] == 4
        assert multi["per_asset_security_event_counts"][skill["id"]] == 4
        assert multi["combinations"]
        assert multi["combinations"][0]["requests"] >= 1
        assert "target_asset_present" in multi["combinations"][0]
        assert multi["fixed_other_assets"] is False
        assert multi["causal_attribution"] == "combination_effect_only"

        only_other_model = client.get(
            f"/api/prompts/{asset['id']}/ab-stats",
            params={"model": "mock-orion-small"},
        ).json()
        other_exp = next(
            item for item in only_other_model["experiments"] if item["experiment_id"] == online_experiment_id
        )
        assert other_exp["requests"] == 1
        assert other_exp["variants"][0]["version_id"] == versions[1]["id"]
        assert other_exp["variants"][0]["requests"] == 1

        only_canary = client.get(
            f"/api/prompts/{asset['id']}/ab-stats",
            params={
                "experiment_id": online_experiment_id,
                "version_id": versions[1]["id"],
                "model": "mock-orion-large",
            },
        ).json()
        assert only_canary["experiments"][0]["requests"] == 3
        assert [entry["version_id"] for entry in only_canary["experiments"][0]["variants"]] == [versions[1]["id"]]
        before_promote = stats["non_experiment"]["requests"]
        assert before_promote >= 1

        # Promote ends the experiment; existing canary session keeps original experiment attribution.
        promoted = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": started.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert promoted.status_code == 200, promoted.text
        archived_trace = _chat(
            client,
            prompt_name=asset["name"],
            session_id=canary_sessions[0],
            user_id="canary-user-0",
        )
        assert archived_trace["prompt_version_id"] == versions[1]["id"]
        new_session_trace = _chat(
            client,
            prompt_name=asset["name"],
            session_id="ses-after-promote-new",
            user_id="new-user",
        )
        assert new_session_trace["prompt_version_id"] == versions[1]["id"]
        after_stats = client.get(f"/api/prompts/{asset['id']}/ab-stats", params={"model": "mock-orion-large"}).json()
        ended = next(item for item in after_stats["experiments"] if item["experiment_id"] == online_experiment_id)
        assert ended["status"] == "ended"
        assert ended["requests"] == 6
        assert ended["archived_sessions_kept_in_original_experiment"] is True
        assert after_stats["non_experiment"]["requests"] == before_promote + 1
        assert any(
            release["action"] == "promote" and release["routing_revision"] for release in after_stats["release_changes"]
        )


def test_gate_report_requires_completed_experiment_and_rejects_tampered_snapshot(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, _ = _create_asset(client, "gate-not-ready")
        with app.state.session_factory() as db:
            experiment = PromptExperiment(
                id="pex_gate_pending",
                workspace_id="ws_default",
                asset_id=asset["id"],
                asset_type="prompt",
                design="prompt_ab",
                status="running",
                dataset_id="evd_missing",
                provider_id="prv_missing",
                model="mock-orion-large",
                trials=1,
                seed=1,
                executor_mode="simulated",
                arm_runs={},
                experiment_snapshot={},
                snapshot_hash="abc",
                metrics={},
            )
            db.add(experiment)
            db.commit()
        response = client.get("/api/prompt-experiments/pex_gate_pending/gate-report")
        assert response.status_code == 409
        assert "completed experiment" in response.json()["detail"]
        missing = client.get("/api/prompt-experiments/pex_missing/gate-report")
        assert missing.status_code == 404


def test_quality_label_api_and_production_like_traffic_revalidation(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(client, "gate-prod-replay-prompt")
        config = {
            **RELAXED_GATE_CONFIG,
            "online": {
                "observation_minutes": 0,
                "min_traffic": 10,
                "min_canary_traffic": 5,
                "max_error_rate": 0.05,
                "max_security_findings": 0,
                "max_bypassed_calls": 0,
                "require_quality_labels": True,
                "min_quality_samples": 5,
                "min_pass_rate": 0.75,
            },
        }
        experiment, report = _passing_experiment(client, asset["id"], gate_config=config)
        assert report["status"] == "pass"
        detail = _asset(client, asset["id"])
        started = _rollout(
            client,
            asset["id"],
            {
                "version": "v2",
                "canary_percent": 40,
                "expected_routing_revision": detail["routing_revision"],
                "gate_report_id": report["id"],
                "eval_experiment_id": experiment["id"],
                "operator": "prod-replay-test",
            },
        )
        assert started.status_code == 200, started.text
        online_experiment_id = started.json()["release"]["experiment_id"]

        canary_sessions = [
            _pick_session(asset["id"], online_experiment_id, canary=True, percent=40, start=index * 500)
            for index in range(4)
        ]
        stable_sessions = [
            _pick_session(asset["id"], online_experiment_id, canary=False, percent=40, start=index * 500)
            for index in range(4)
        ]
        canary_traces = [
            _chat(
                client,
                prompt_name=asset["name"],
                session_id=session,
                user_id=f"prod-user-{index % 2}",
            )
            for index, session in enumerate(canary_sessions)
        ]
        # Repeat one canary session to exercise multi-request sessions in the denominators.
        canary_traces.append(
            _chat(client, prompt_name=asset["name"], session_id=canary_sessions[0], user_id="prod-user-0")
        )
        stable_traces = [
            _chat(
                client,
                prompt_name=asset["name"],
                session_id=session,
                user_id=f"prod-user-{index % 2}",
            )
            for index, session in enumerate(stable_sessions)
        ]
        stable_traces.append(
            _chat(client, prompt_name=asset["name"], session_id=stable_sessions[0], user_id="prod-user-0")
        )
        assert {trace["prompt_version_id"] for trace in canary_traces} == {versions[1]["id"]}
        assert {trace["prompt_version_id"] for trace in stable_traces} == {versions[0]["id"]}

        for _ in range(2):
            non_experiment = client.post(
                "/v1/chat/completions",
                json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "prod anon"}]},
                headers={
                    **_auth(client),
                    "X-ModelGuard-Prompt": asset["name"],
                    "X-ModelGuard-Prompt-Vars": "{}",
                },
            )
            assert non_experiment.status_code == 200, non_experiment.text

        blocked = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": started.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
            },
        )
        assert blocked.status_code == 409
        assert "online.quality" in blocked.json()["detail"]

        missing_trace = client.post("/api/traces/trc_missing/quality-label", json={"passed": True})
        assert missing_trace.status_code == 404
        invalid_label = client.post(
            f"/api/traces/{canary_traces[0]['id']}/quality-label",
            json={"labeler": "qa-bot"},
        )
        assert invalid_label.status_code == 422

        for index, trace in enumerate(canary_traces):
            response = client.post(
                f"/api/traces/{trace['id']}/quality-label",
                json={"passed": index != 4, "labeler": "qa-bot", "source": "prod_replay"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["task_passed"] is (index != 4)
            assert response.json()["quality"]["source"] == "prod_replay"
        for index, trace in enumerate(stable_traces):
            response = client.post(
                f"/api/traces/{trace['id']}/quality-label",
                json={"passed": index != 4, "labeler": "qa-bot", "source": "prod_replay"},
            )
            assert response.status_code == 200, response.text

        labeled_trace = client.get(f"/api/traces/{canary_traces[0]['id']}").json()["trace"]
        assert labeled_trace["metadata"]["task_passed"] is True
        assert labeled_trace["metadata"]["quality"]["labeler"] == "qa-bot"

        decision = client.post(
            "/api/tool-gate/check",
            headers=_auth(client),
            json={
                "tool": "read_file",
                "arguments": {"path": "README.md"},
                "session_id": canary_sessions[0],
                "agent": "prod-replay-test",
                "trace_id": canary_traces[0]["id"],
            },
        )
        assert decision.status_code == 200, decision.text
        execution = client.post(
            "/api/tool-gate/executions",
            headers=_auth(client),
            json={
                "tool": "read_file",
                "arguments": {"path": "README.md"},
                "session_id": canary_sessions[0],
                "agent": "prod-replay-test",
                "trace_id": canary_traces[0]["id"],
                "decision_id": decision.json()["decision_id"],
                "status": "succeeded",
                "output": "production-like execution",
                "source": "replay",
            },
        )
        assert execution.status_code == 200, execution.text
        assert execution.json()["verified"] is True
        assert execution.json()["policy_bypassed"] is False

        stats = client.get(f"/api/prompts/{asset['id']}/ab-stats").json()
        exp_stats = next(item for item in stats["experiments"] if item["experiment_id"] == online_experiment_id)
        variants = {item["original_variant"]: item for item in exp_stats["variants"]}
        assert exp_stats["requests"] == 10
        assert exp_stats["unique_sessions"] == 8
        assert exp_stats["unique_users"] == 2
        assert variants["canary"]["requests"] == 5
        assert variants["stable"]["requests"] == 5
        assert variants["canary"]["error_rate"]["denominator"] == 5
        assert variants["canary"]["task_metrics"]["status"] == "ok"
        assert variants["canary"]["task_metrics"]["denominator"] == 5
        assert variants["canary"]["task_metrics"]["pass_rate"] == 0.8
        assert variants["stable"]["task_metrics"]["pass_rate"] == 0.8
        assert variants["canary"]["security"]["executions"]["total"] == 1
        assert variants["canary"]["security"]["executions"]["executed"] == 1
        assert variants["canary"]["security"]["executions"]["bypassed"] == 0
        assert stats["non_experiment"]["requests"] == 2
        assert stats["multi_asset"]["dedupe_unit"] == "source_event_type:source_event_id"

        filtered = client.get(
            f"/api/prompts/{asset['id']}/ab-stats",
            params={"experiment_id": online_experiment_id, "variant": "canary", "model": "mock-orion-large"},
        ).json()
        filtered_exp = next(item for item in filtered["experiments"] if item["experiment_id"] == online_experiment_id)
        assert [item["original_variant"] for item in filtered_exp["variants"]] == ["canary"]
        assert filtered_exp["variants"][0]["requests"] == 5

        promoted = _promote(
            client,
            asset["id"],
            {
                "expected_routing_revision": started.json()["asset"]["routing_revision"],
                "gate_report_id": report["id"],
                "operator": "prod-replay-test",
            },
        )
        assert promoted.status_code == 200, promoted.text
        online_gate = promoted.json()["release"]["gate_report"]["online_gate"]
        assert online_gate["status"] == "pass"
        assert online_gate["failed_checks"] == []
        assert online_gate["insufficient_checks"] == []
        assert promoted.json()["asset"]["active_version_id"] == versions[1]["id"]
        assert promoted.json()["asset"]["current_experiment_id"] is None

        after = client.get(
            f"/api/prompts/{asset['id']}/ab-stats",
            params={"experiment_id": online_experiment_id},
        ).json()
        after_exp = next(item for item in after["experiments"] if item["experiment_id"] == online_experiment_id)
        assert after_exp["status"] == "ended"
        assert after_exp["archived_sessions_kept_in_original_experiment"] is True
