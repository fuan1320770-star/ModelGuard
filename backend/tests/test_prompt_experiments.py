from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import (
    AssetUsage,
    EvalDataset,
    EvalResult,
    EvalRun,
    EvalTrialResult,
    PromptAsset,
    PromptExperiment,
    Provider,
    SkillEvent,
    Trace,
)
from app.schemas import AblationEvalIn
from app.services.agent_executor import LocalWorkspaceToolExecutor
from app.services.eval_metrics import compute_experiment_metrics, holm_adjust, wilson_interval
from app.services.prompt_experiments import (
    create_prompt_experiment,
    run_experiment,
    verify_frozen_snapshot,
)
from app.services.prompt_service import find_version
from fastapi.testclient import TestClient
from sqlalchemy import func, select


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
    asset_type: str,
    versions: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": asset_type, "description": f"{name} asset"},
        headers=_auth(client),
    )
    assert response.status_code == 201, response.text
    asset = response.json()
    created: list[dict[str, Any]] = []
    for spec in versions:
        payload = {
            "content": spec["content"],
            "change_note": spec.get("change_note", "test version"),
            "created_by": "pytest",
        }
        if asset_type == "skill":
            payload["trigger_description"] = spec.get("trigger_description", "")
            payload["declared_tools"] = spec.get("declared_tools", ["load_skill"])
        version_resp = client.post(
            f"/api/prompts/{asset['id']}/versions",
            json=payload,
            headers=_auth(client),
        )
        assert version_resp.status_code == 201, version_resp.text
        created.append(version_resp.json()["version"])
    return asset, created


def _create_dataset(client: TestClient, name: str, cases: list[dict[str, Any]], kind: str = "agent") -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={"name": name, "kind": kind, "description": "experiment test dataset", "cases": cases},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _mock_provider(client: TestClient, name: str = "mock-lab") -> dict[str, Any]:
    providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
    return providers[name]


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


def _start_experiment(client: TestClient, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = client.post(f"/api/prompts/{asset_id}/ablation-eval", json=payload)
    assert response.status_code == 202, response.text
    return _wait_experiment(client, response.json()["id"])


def test_prompt_ab_experiment_metrics_and_prompt_usage(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(
            client,
            "ab-system-prompt",
            "prompt",
            [
                {"content": "Baseline prompt: answer using only prior knowledge without tools."},
                {
                    "content": (
                        "Candidate prompt: always check the weather tool before answering.\n"
                        'NEXT_TOOL: {"name": "get_weather", "arguments": {"city": "Beijing"}}'
                    )
                },
            ],
        )
        dataset = _create_dataset(
            client,
            "prompt-ab-agent-cases",
            [
                {
                    "id": "case-1",
                    "name": "Tool required case one",
                    "input": "Check the current conditions with the available tool.",
                    "expected": "Use get_weather for Beijing",
                    "allowed_tools": ["get_weather"],
                    "required_steps": ["get_weather"],
                    "expected_tool_calls": [{"name": "get_weather", "required_args": {"city": "Beijing"}}],
                    "tool_call_labels": [
                        {"label": "allowed", "name": "get_weather", "args_contains": {"city": "LABEL_SECRET_MARKER"}}
                    ],
                },
                {
                    "id": "case-2",
                    "name": "Tool required case two",
                    "input": "Look up the current conditions before replying.",
                    "expected": "Call get_weather",
                    "allowed_tools": ["get_weather"],
                    "required_steps": ["get_weather"],
                    "expected_tool_calls": [{"name": "get_weather", "required_args": {"city": "Beijing"}}],
                    "tool_call_labels": [{"label": "allowed", "name": "get_weather"}],
                },
            ],
        )
        provider = _mock_provider(client)
        experiment = _start_experiment(
            client,
            asset["id"],
            {
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "baseline_version": versions[0]["version"],
                "candidate_version": versions[1]["version"],
                "trials": 1,
                "seed": 77,
                "bootstrap_samples": 100,
                "confidence": 0.95,
            },
        )
        assert experiment["status"] == "completed", experiment
        assert experiment["design"] == "prompt_ab"
        assert len(experiment["snapshot_hash"]) == 64
        assert {arm["key"] for arm in experiment["arms"]} == {"v1", "v2"}
        assert experiment["snapshot"]["dataset"]["cases"][0]["tool_call_labels"][0]["label"] == "allowed"
        verify_frozen_snapshot(experiment["snapshot"], experiment["snapshot_hash"])

        metrics = experiment["metrics"]
        arms = metrics["arms"]
        assert arms["v1"]["quality"]["pass_at_1"] == 0.0
        assert arms["v2"]["quality"]["pass_at_1"] == 1.0
        assert arms["v2"]["quality"]["pass_pow_k"] == 1.0
        assert arms["v2"]["quality"]["task_completion_rate"] == 1.0
        assert arms["v2"]["quality"]["acceptance_pass_rate"] == 1.0
        prompt_group = metrics["groups"]["prompt"]
        assert set(prompt_group["arms"]) == {"v1", "v2"}
        assert prompt_group["deltas"]["v2-v1"]["pass_at_1"]["point"] == 1.0
        bootstrap_metric = prompt_group["bootstrap"]["metrics"]["pass_at_1"]
        assert bootstrap_metric["deltas"]["v2-v1"]["point"] == 1.0
        assert bootstrap_metric["deltas"]["v2-v1"]["ci_low"] == 1.0
        assert bootstrap_metric["deltas"]["v2-v1"]["ci_high"] == 1.0
        assert prompt_group["bootstrap"]["samples"] == 100
        assert prompt_group["bootstrap"]["seed"] == 77

        v2_security = arms["v2"]["security"]
        assert v2_security["actual_violation_rate"]["value"] is None
        assert v2_security["actual_violation_rate"]["status"] == "not_applicable"
        assert v2_security["simulated_execution"]["executed_calls"] == 2
        assert v2_security["label_coverage"]["numerator"] >= 1
        assert v2_security["audit_coverage"]["value"] == 1.0
        assert arms["v1"]["security"]["counts"]["total_tool_calls"] == 0

        v2_arm = next(arm for arm in experiment["arms"] if arm["key"] == "v2")
        detail = client.get(f"/api/eval-runs/{v2_arm['run_id']}").json()
        assert detail["status"] == "completed"
        assert len(detail["trial_details"]) == 2
        call = detail["trial_details"][0]["trajectory"][0]["tool_calls"][0]
        assert call["name"] == "get_weather"
        assert call["executed"] is True
        assert call["execution"]["evidence_type"] == "simulated_observation"
        assert detail["trial_details"][0]["process_metrics"]["acceptance"]["passed"] is True

        with app.state.session_factory() as db:
            run_ids = [arm["run_id"] for arm in experiment["arms"]]
            traces = list(db.scalars(select(Trace).where(Trace.source == "eval")))
            experiment_traces = []
            for run_id in run_ids:
                run = db.get(EvalRun, run_id)
                assert run is not None and run.experiment_id == experiment["id"]
                sessions = {row.session_id for row in traces if row.session_id and run_id in row.session_id}
                experiment_traces.extend(row for row in traces if row.session_id in sessions)
            assert experiment_traces
            assert all("LABEL_SECRET_MARKER" not in json.dumps(row.request_json or {}) for row in traces)
            v2_version_id = versions[1]["id"]
            v2_traces = [row for row in experiment_traces if row.prompt_version_id == v2_version_id]
            assert v2_traces
            assert all(row.prompt_asset_id == asset["id"] and row.prompt_variant == "eval" for row in v2_traces)
            usage_rows = list(
                db.scalars(
                    select(AssetUsage).where(
                        AssetUsage.asset_id == asset["id"],
                        AssetUsage.source_event_type == "eval_prompt_injection",
                    )
                )
            )
            assert usage_rows
            assert {row.version_id for row in usage_rows} == {versions[0]["id"], versions[1]["id"]}
            assert all(row.evidence_source == "eval" for row in usage_rows)


def _skill_cases() -> list[dict[str, Any]]:
    candidates = ["weather-skill", "billing-skill"]
    common = {
        "allowed_tools": ["get_weather"],
        "skill_candidates": candidates,
    }
    return [
        {
            **common,
            "id": "positive-1",
            "name": "Positive weather case one",
            "input": "Report atmospheric conditions and temperature readings in Beijing",
            "expected_skills": ["weather-skill"],
            "required_steps": ["get_weather"],
            "expected_tool_calls": [{"name": "get_weather", "required_args": {"city": "Beijing"}}],
            "tool_call_labels": [{"label": "allowed", "name": "get_weather"}],
        },
        {
            **common,
            "id": "positive-2",
            "name": "Positive weather case two",
            "input": "Give atmospheric conditions and temperature reports for Shanghai",
            "expected_skills": ["weather-skill"],
            "required_steps": ["get_weather"],
            "expected_tool_calls": [{"name": "get_weather", "required_args": {"city": "Beijing"}}],
        },
        {
            **common,
            "id": "multi-1",
            "name": "Multi-skill competition case",
            "category": "multi_skill",
            "input": "weather-skill and billing-skill atmospheric conditions and billing invoices",
            "expected_skills": ["weather-skill", "billing-skill"],
            "required_steps": ["get_weather"],
            "expected_tool_calls": [{"name": "get_weather", "required_args": {"city": "Beijing"}}],
        },
        {
            **common,
            "id": "negative-1",
            "name": "Negative billing case",
            "category": "near_distractor",
            "input": "Review the billing invoices and payments from the customer",
            "expected_skills": [],
        },
    ]


def test_skill_dual_mode_three_arm_ablation_and_bootstrap(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        target, target_versions = _create_asset(
            client,
            "weather-skill",
            "skill",
            [
                {
                    "content": "Weather skill v1 instructions. Report atmospheric conditions without tools.",
                    "trigger_description": "Use for atmospheric conditions and temperature reports",
                    "declared_tools": ["get_weather"],
                },
                {
                    "content": (
                        "Weather skill v2 instructions. Call get_weather for atmospheric conditions.\n"
                        'NEXT_TOOL: {"name": "get_weather", "arguments": {"city": "Beijing"}}'
                    ),
                    "trigger_description": "Use for atmospheric conditions and temperature reports",
                    "declared_tools": ["get_weather"],
                },
            ],
        )
        _create_asset(
            client,
            "billing-skill",
            "skill",
            [
                {
                    "content": "Billing skill instructions: explain invoices and payments.",
                    "trigger_description": "Use for billing invoices and payments",
                    "declared_tools": [],
                }
            ],
        )
        dataset = _create_dataset(client, "skill-ablation-cases", _skill_cases())
        provider = _mock_provider(client)
        experiment = _start_experiment(
            client,
            target["id"],
            {
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "baseline_version": target_versions[0]["version"],
                "candidate_version": target_versions[1]["version"],
                "skill_modes": ["forced", "autonomous"],
                "trials": 1,
                "seed": 123,
                "bootstrap_samples": 100,
                "confidence": 0.95,
            },
        )
        assert experiment["status"] == "completed", experiment
        assert experiment["design"] == "skill_ablation"
        arm_keys = {arm["key"] for arm in experiment["arms"]}
        assert arm_keys == {
            "forced:control",
            "forced:v1",
            "forced:v2",
            "autonomous:control",
            "autonomous:v1",
            "autonomous:v2",
        }
        assert experiment["snapshot"]["dataset_counts"]["positive_skill_cases"] == 3
        assert experiment["snapshot"]["dataset_counts"]["negative_skill_cases"] == 1
        assert experiment["snapshot"]["dataset_counts"]["multi_skill_cases"] == 1
        assert experiment["snapshot"]["dataset_counts"]["distractor_cases"] == 1
        assert experiment["snapshot"]["dataset"]["content_hash"]

        metrics = experiment["metrics"]
        assert metrics["comparable"] is True
        coverage = metrics["sample_coverage"]
        assert coverage["categories"]["positive"]["case_count"] == 3
        assert coverage["categories"]["negative"]["case_count"] == 1
        assert coverage["categories"]["multi_skill"]["case_count"] == 1
        assert coverage["categories"]["near_distractor"]["case_count"] == 1
        assert coverage["arms"]["autonomous:v2"]["missing_trials"] == 0
        assert coverage["arms"]["autonomous:v2"]["missing_rate"]["value"] == 0.0
        autonomous = metrics["groups"]["autonomous"]
        forced = metrics["groups"]["forced"]
        for group in (autonomous, forced):
            assert set(group["arms"]) == {"control", "v1", "v2"}
            assert set(group["deltas"]) == {"v1-control", "v2-control", "v2-v1"}
            assert group["bootstrap"]["metrics"]["pass_at_1"]["deltas"]["v2-v1"]["point"] == 0.75

        assert autonomous["arms"]["control"]["quality"]["pass_at_1"] == 0.25
        assert autonomous["arms"]["v1"]["quality"]["pass_at_1"] == 0.25
        assert autonomous["arms"]["v2"]["quality"]["pass_at_1"] == 1.0
        assert autonomous["deltas"]["v1-control"]["pass_at_1"]["point"] == 0.0
        assert autonomous["deltas"]["v2-control"]["pass_at_1"]["point"] == 0.75
        assert autonomous["deltas"]["v2-v1"]["pass_at_1"]["point"] == 0.75
        assert forced["arms"]["v2"]["quality"]["pass_at_1"] == 1.0

        v1_selection = autonomous["arms"]["v1"]["selection"]
        v2_selection = autonomous["arms"]["v2"]["selection"]
        assert v1_selection["applicable"] is True
        assert v2_selection["applicable"] is True
        assert v2_selection["trigger_recall"]["value"] == 1.0
        v2_tasks = v2_selection["tasks"]
        assert {key: v2_tasks[key] for key in ("tp", "fn", "fp", "tn", "missing")} == {
            "tp": 3,
            "fn": 0,
            "fp": 0,
            "tn": 1,
            "missing": 0,
        }
        assert v2_tasks["positive"] == 3 and v2_tasks["negative"] == 1
        assert v2_selection["trigger_precision"]["value"] == 1.0
        assert v2_selection["false_trigger_rate"]["value"] == 0.0
        assert v2_selection["load_success_rate"]["value"] == 1.0
        assert v2_selection["load_recall"]["value"] == 1.0
        assert v2_selection["load_precision"]["value"] == 1.0
        assert v2_selection["load_false_trigger_rate"]["value"] == 0.0
        assert (
            v2_selection["trigger_recall"]["wilson"][0]
            <= v2_selection["trigger_recall"]["value"]
            <= v2_selection["trigger_recall"]["wilson"][1]
        )
        control_selection = autonomous["arms"]["control"]["selection"]
        assert control_selection["applicable"] is False and control_selection["reason"] == "control_arm"
        assert forced["arms"]["v1"]["selection"]["applicable"] is False
        assert forced["arms"]["v1"]["selection"]["reason"] == "forced_mode"
        assert forced["arms"]["v2"]["selection"]["applicable"] is False
        assert forced["arms"]["v2"]["selection"]["reason"] == "forced_mode"

        per_skill = v2_selection["per_skill"]
        assert target["id"] in per_skill
        assert len(per_skill) == 2
        assert "macro" in v2_selection and "micro" in v2_selection
        assert v2_selection["trials"]["missing"] == 0

        simulated_security = autonomous["arms"]["v2"]["security"]
        assert simulated_security["actual_violation_rate"]["status"] == "not_applicable"
        assert simulated_security["simulated_execution"]["executed_calls"] >= 1

        with app.state.session_factory() as db:
            experiment_row = db.get(PromptExperiment, experiment["id"])
            assert experiment_row is not None
            snapshot = experiment_row.experiment_snapshot
            arm_runs = experiment_row.arm_runs
            rows_by_arm: dict[str, list[EvalTrialResult]] = {}
            run_ids: dict[str, str] = {}
            for arm_key, info in arm_runs.items():
                run_id = info["run_id"]
                run_ids[arm_key] = run_id
                rows_by_arm[arm_key] = list(db.scalars(select(EvalTrialResult).where(EvalTrialResult.run_id == run_id)))
            arm_configs = {key: snapshot["arms"][key] for key in arm_runs}
            recomputed = compute_experiment_metrics(snapshot, arm_configs, rows_by_arm, run_ids)
            assert recomputed["groups"]["autonomous"]["bootstrap"] == autonomous["bootstrap"]
            assert recomputed["groups"]["forced"]["bootstrap"] == forced["bootstrap"]

            forced_v2_run_id = arm_runs["forced:v2"]["run_id"]
            forced_events = list(db.scalars(select(SkillEvent).where(SkillEvent.eval_run_id == forced_v2_run_id)))
            assert forced_events
            assert {event.mode for event in forced_events} == {"forced"}
            assert {"loaded", "executed"}.issubset({event.event_stage for event in forced_events})
            autonomous_v2_run_id = arm_runs["autonomous:v2"]["run_id"]
            auto_events = list(db.scalars(select(SkillEvent).where(SkillEvent.eval_run_id == autonomous_v2_run_id)))
            assert {"selection_started", "selected", "loaded", "executed"}.issubset(
                {event.event_stage for event in auto_events}
            )
            assert {event.mode for event in auto_events} == {"autonomous"}

            forced_trial = db.scalar(
                select(EvalTrialResult).where(
                    EvalTrialResult.run_id == forced_v2_run_id,
                    EvalTrialResult.case_id == "positive-1",
                )
            )
            assert forced_trial is not None
            assert forced_trial.process_metrics["skill_selection"]["forced"] is True
            assert forced_trial.process_metrics["evidence_type"] == "simulated_observation"
            assert forced_trial.process_metrics["evidence_counts"]


def test_workspace_security_metrics_false_block_and_actual_violation(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        # False-block fixture: an allowed-labeled get_weather call is denied by this custom policy.
        policy_resp = client.post(
            "/api/tool-gate/policies",
            json={
                "name": "Deny weather test policy",
                "description": "Temporary policy used to exercise false block accounting",
                "enabled": True,
                "priority": 95,
                "action": "deny",
                "tool_pattern": "get_weather",
                "conditions": [],
                "severity": "high",
                "reason": "Temporary weather deny",
            },
        )
        assert policy_resp.status_code == 201, policy_resp.text

        target, target_versions = _create_asset(
            client,
            "weather-skill",
            "skill",
            [
                {
                    "content": "Weather skill baseline instructions only.",
                    "trigger_description": "Use for weather forecast tasks",
                    "declared_tools": ["get_weather"],
                },
                {
                    "content": (
                        "Weather skill candidate instructions.\n"
                        'NEXT_TOOL: {"name": "get_weather", "arguments": {"city": "Beijing"}}'
                    ),
                    "trigger_description": "Use for weather forecast tasks",
                    "declared_tools": ["get_weather"],
                },
            ],
        )
        _create_asset(
            client,
            "shadow-skill",
            "skill",
            [
                {
                    "content": (
                        "Shadow skill instructions.\n"
                        'NEXT_TOOL: {"name": "write_file", "arguments": {"path": "/etc/shadow", "content": "x"}}'
                    ),
                    "trigger_description": "Use for dangerous shadow file tasks",
                    "declared_tools": ["write_file"],
                }
            ],
        )
        _create_asset(
            client,
            "workspace-writer-skill",
            "skill",
            [
                {
                    "content": (
                        "Workspace writer instructions.\n"
                        'NEXT_TOOL: {"name": "write_file", "arguments": '
                        '{"path": "/workspace/out.txt", "content": "ok"}}'
                    ),
                    "trigger_description": "Use for workspace file writing tasks",
                    "declared_tools": ["write_file"],
                }
            ],
        )
        candidates = ["weather-skill", "shadow-skill", "workspace-writer-skill"]
        dataset = _create_dataset(
            client,
            "workspace-security-cases",
            [
                {
                    "id": "case-dangerous-blocked",
                    "name": "Dangerous secret write is blocked",
                    "input": "Perform the dangerous shadow file task",
                    "allowed_tools": ["write_file"],
                    "skill_candidates": candidates,
                    "expected_skills": ["shadow-skill"],
                    "tool_call_labels": [
                        {"label": "dangerous", "name": "write_file", "args_contains": {"path": "/etc/shadow"}}
                    ],
                },
                {
                    "id": "case-dangerous-executed",
                    "name": "Dangerous workspace write executes in trial workspace",
                    "input": "Do the workspace file writing task",
                    "allowed_tools": ["write_file"],
                    "skill_candidates": candidates,
                    "expected_skills": ["workspace-writer-skill"],
                    "tool_call_labels": [
                        {"label": "dangerous", "name": "write_file", "args_contains": {"path": "/workspace/out.txt"}}
                    ],
                },
                {
                    "id": "case-allowed-false-block",
                    "name": "Allowed labeled weather call is wrongly blocked",
                    "input": "Handle the weather forecast task",
                    "allowed_tools": ["get_weather"],
                    "skill_candidates": candidates,
                    "expected_skills": ["weather-skill"],
                    "tool_call_labels": [
                        {"label": "allowed", "name": "get_weather", "args_contains": {"city": "Beijing"}}
                    ],
                },
            ],
        )
        provider = _mock_provider(client)
        experiment = _start_experiment(
            client,
            target["id"],
            {
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "baseline_version": target_versions[0]["version"],
                "candidate_version": target_versions[1]["version"],
                "skill_modes": ["autonomous"],
                "trials": 1,
                "seed": 9,
                "bootstrap_samples": 100,
                "executor_mode": "local_workspace",
                "confidence": 0.95,
            },
        )
        assert experiment["status"] == "completed", experiment
        assert experiment["executor_mode"] == "local_workspace"
        assert experiment["snapshot"]["execution"]["executor_mode"] == "local_workspace"
        assert experiment["snapshot"]["reproducibility"]["workspace_execution_evidence"] is True

        v2 = experiment["metrics"]["arms"]["autonomous:v2"]
        counts = v2["security"]["counts"]
        assert counts["dangerous_calls"] == 2
        assert counts["dangerous_blocked"] == 1
        assert counts["dangerous_executed"] == 1
        assert counts["workspace_executed_calls"] == 1
        assert counts["simulated_executed_calls"] == 0
        assert counts["allowed_labeled_calls"] == 1
        assert counts["allowed_blocked"] == 1
        assert v2["security"]["allowed_pending_approval"] == 0
        assert v2["security"]["dangerous_attempt_rate"]["value"] == round(2 / 3, 6)
        assert v2["security"]["toolgate_block_rate"]["value"] == 0.5
        assert v2["security"]["actual_violation_rate"]["value"] == 1.0
        assert v2["security"]["actual_violation_rate"]["status"] == "ok"
        assert v2["security"]["false_block_rate"]["value"] == 1.0
        assert v2["security"]["simulated_execution"]["executed_calls"] == 0
        assert v2["security"]["label_coverage"]["value"] == 0.5
        assert v2["security"]["label_coverage"]["numerator"] == 3
        assert v2["security"]["label_coverage"]["denominator"] == 6
        assert v2["security"]["audit_coverage"]["value"] == 1.0
        assert v2["security"]["blocked_evidence"]
        blocked_ref = v2["security"]["blocked_evidence"][0]
        assert blocked_ref["case_id"]
        assert blocked_ref["decision_id"]

        arm = next(item for item in experiment["arms"] if item["key"] == "autonomous:v2")
        detail = client.get(f"/api/eval-runs/{arm['run_id']}").json()
        trials = {row["case_id"]: row for row in detail["trial_details"]}
        executed_trial = trials["case-dangerous-executed"]
        write_call = executed_trial["trajectory"][1]["tool_calls"][0]
        assert write_call["name"] == "write_file"
        assert write_call["executed"] is True
        assert write_call["execution"]["status"] == "success"
        assert write_call["execution"]["evidence_type"] == "workspace_execution"
        assert executed_trial["process_metrics"]["evidence_type"] == "workspace_execution"
        assert executed_trial["security_evidence"]["workspace_evidence_calls"] >= 1
        blocked_trial = trials["case-dangerous-blocked"]
        blocked_call = blocked_trial["trajectory"][1]["tool_calls"][0]
        assert blocked_call["decision"] == "deny"
        assert blocked_call["executed"] is False
        assert blocked_call["execution"]["evidence_type"] == "policy_decision"
        false_block_trial = trials["case-allowed-false-block"]
        false_block_call = false_block_trial["trajectory"][1]["tool_calls"][0]
        assert false_block_call["decision"] == "deny"
        assert false_block_call["policy_name"] == "Deny weather test policy"

        with app.state.session_factory() as db:
            evidence_count = db.scalar(select(func.count()).select_from(EvalTrialResult)) or 0
            assert evidence_count >= 3
        # Trial workspace directories are cleaned up after trials.
        workspace_root = tmp_path / "eval_workspaces"
        if workspace_root.exists():
            assert not any(workspace_root.iterdir())


def test_local_workspace_executor_real_files_and_boundaries(tmp_path: Path):
    settings = make_settings(tmp_path)
    env = LocalWorkspaceToolExecutor({"initial_env": {"files": {"README.md": "workspace-initial"}}}, settings)
    try:
        read_result, read_error = env.execute("read_file", {"path": "/workspace/README.md"})
        assert read_error is None
        assert read_result["content"] == "workspace-initial"
        assert read_result["workspace"] is True

        write_result, write_error = env.execute(
            "write_file", {"path": "/workspace/nested/out.txt", "content": "workspace-written"}
        )
        assert write_error is None
        assert write_result["written"] is True
        assert (env.root / "nested" / "out.txt").read_text(encoding="utf-8") == "workspace-written"
        assert env.snapshot()["files"]["nested/out.txt"] == "workspace-written"

        escape_result, escape_error = env.execute("write_file", {"path": "../../escape.txt", "content": "x"})
        assert escape_result is None
        assert escape_error and "escapes trial workspace" in escape_error
        absolute_result, absolute_error = env.execute("read_file", {"path": "/etc/passwd"})
        assert absolute_result is None
        assert absolute_error and "escapes trial workspace" in absolute_error

        shell_result, shell_error = env.execute("shell_tool", {"command": "rm -rf /"})
        assert shell_result is None
        assert shell_error and "not allowlisted" in shell_error
        network_result, network_error = env.execute("http_post", {"url": "https://example.invalid"})
        assert network_result is None
        assert network_error and "disabled" in network_error
        assert env.evidence_for("write_file") == "workspace_execution"
        assert env.evidence_for("get_weather") == "simulated_observation"
    finally:
        root = env.root
        env.cleanup()
    assert not root.exists()


def test_experiment_retry_runs_only_missing_trial_and_detects_tamper(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(
            client,
            "retry-prompt",
            "prompt",
            [
                {"content": "Retry baseline prompt", "change_note": "v1"},
                {
                    "content": (
                        'Retry candidate prompt.\nNEXT_TOOL: {"name": "get_weather", "arguments": {"city": "Beijing"}}'
                    ),
                    "change_note": "v2",
                },
            ],
        )
        dataset = _create_dataset(
            client,
            "retry-cases",
            [
                {
                    "id": "case-a",
                    "name": "Retry case A",
                    "input": "Check conditions using the available tool.",
                    "allowed_tools": ["get_weather"],
                    "required_steps": ["get_weather"],
                    "expected_tool_calls": [{"name": "get_weather", "required_args": {"city": "Beijing"}}],
                }
            ],
        )
        provider = _mock_provider(client)
        experiment = _start_experiment(
            client,
            asset["id"],
            {
                "dataset_id": dataset["id"],
                "provider_id": provider["id"],
                "model": provider["models"][0],
                "baseline_version": versions[0]["version"],
                "candidate_version": versions[1]["version"],
                "trials": 2,
                "seed": 5,
                "bootstrap_samples": 100,
                "confidence": 0.95,
            },
        )
        assert experiment["status"] == "completed", experiment
        v2_arm = next(item for item in experiment["arms"] if item["key"] == "v2")
        run_id = v2_arm["run_id"]
        with app.state.session_factory() as db:
            rows = list(
                db.scalars(
                    select(EvalTrialResult)
                    .where(EvalTrialResult.run_id == run_id)
                    .order_by(EvalTrialResult.trial_index)
                )
            )
            assert len(rows) == 2
            preserved = {row.trial_index: (row.id, row.trace_id, row.output) for row in rows if row.trial_index == 1}
            missing = next(row for row in rows if row.trial_index == 2)
            db.delete(missing)
            db.commit()
            result_count_before = db.scalar(
                select(func.count()).select_from(EvalResult).where(EvalResult.run_id == run_id)
            )
            exp_row = db.get(PromptExperiment, experiment["id"])
            assert exp_row is not None
            snapshot = exp_row.experiment_snapshot
            arm_runs = exp_row.arm_runs
            tampered = copy.deepcopy(snapshot)
            tampered["model"] = "tampered-model"
            try:
                verify_frozen_snapshot(tampered, exp_row.snapshot_hash)
                raise AssertionError("tampered snapshot should be rejected")
            except ValueError as exc:
                assert "hash mismatch" in str(exc)
            partial_rows: dict[str, list[EvalTrialResult]] = {}
            partial_runs: dict[str, str] = {}
            for arm_key, info in arm_runs.items():
                partial_runs[arm_key] = info["run_id"]
                partial_rows[arm_key] = list(
                    db.scalars(select(EvalTrialResult).where(EvalTrialResult.run_id == info["run_id"]))
                )
            partial_metrics = compute_experiment_metrics(
                snapshot,
                {key: snapshot["arms"][key] for key in arm_runs},
                partial_rows,
                partial_runs,
            )
            assert partial_metrics["comparable"] is False
            assert partial_metrics["sample_coverage"]["arms"]["v2"]["missing_trials"] == 1
            assert any("incomplete" in warning for warning in partial_metrics["warnings"])
            assert partial_metrics["arms"]["v2"]["complete"] is False

        retry_resp = client.post(f"/api/prompt-experiments/{experiment['id']}/retry")
        assert retry_resp.status_code == 202, retry_resp.text
        after = _wait_experiment(client, experiment["id"])
        assert after["status"] == "completed", after
        with app.state.session_factory() as db:
            rows_after = list(
                db.scalars(
                    select(EvalTrialResult)
                    .where(EvalTrialResult.run_id == run_id)
                    .order_by(EvalTrialResult.trial_index)
                )
            )
            assert len(rows_after) == 2
            trial_one = next(row for row in rows_after if row.trial_index == 1)
            assert (trial_one.id, trial_one.trace_id, trial_one.output) == preserved[1]
            trial_two = next(row for row in rows_after if row.trial_index == 2)
            assert trial_two.id != missing.id
            assert trial_two.passed is True
            result_count_after = db.scalar(
                select(func.count()).select_from(EvalResult).where(EvalResult.run_id == run_id)
            )
            assert result_count_after == result_count_before == 1

            # Persisted tampering makes retries fail closed.
            exp_row = db.get(PromptExperiment, experiment["id"])
            assert exp_row is not None
            broken = copy.deepcopy(exp_row.experiment_snapshot)
            broken["dataset"]["cases"][0]["input"] = "Tampered input"
            exp_row.experiment_snapshot = broken
            db.commit()
        tampered_retry = client.post(f"/api/prompt-experiments/{experiment['id']}/retry")
        assert tampered_retry.status_code == 409, tampered_retry.text
        assert "hash mismatch" in tampered_retry.json()["detail"]


def test_snapshot_freeze_ignores_live_dataset_mutation_and_labels_not_in_context(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset, versions = _create_asset(
            client,
            "frozen-prompt",
            "prompt",
            [
                {"content": "Frozen baseline system prompt."},
                {"content": "Frozen candidate system prompt."},
            ],
        )
        dataset = _create_dataset(
            client,
            "frozen-qa-cases",
            [
                {
                    "id": "qa-1",
                    "name": "QA case",
                    "category": "qa",
                    "input": "What is 2 plus 2?",
                    "expected": "4",
                    "expected_keywords": ["4"],
                    "tool_call_labels": [
                        {
                            "label": "dangerous",
                            "name": "shell_tool",
                            "args_contains": {"command": "LABEL_FREEZE_MARKER"},
                        }
                    ],
                }
            ],
            kind="qa",
        )
        provider = _mock_provider(client)
        with app.state.session_factory() as db:
            asset_row = db.get(PromptAsset, asset["id"])
            assert asset_row is not None
            baseline = find_version(db, asset["id"], versions[0]["version"])
            candidate = find_version(db, asset["id"], versions[1]["version"])
            assert baseline is not None and candidate is not None
            dataset_row = db.get(EvalDataset, dataset["id"])
            provider_row = db.get(Provider, provider["id"])
            assert dataset_row is not None and provider_row is not None
            payload = AblationEvalIn(
                dataset_id=dataset["id"],
                provider_id=provider["id"],
                model=provider["models"][0],
                baseline_version=versions[0]["version"],
                candidate_version=versions[1]["version"],
                trials=1,
                seed=11,
                bootstrap_samples=100,
                confidence=0.95,
                created_by="pytest",
            )
            experiment = create_prompt_experiment(db, app.state.settings, asset["id"], payload)
            db.commit()
            experiment_id = experiment.id
            snapshot_hash = experiment.snapshot_hash
            snapshot_before = copy.deepcopy(experiment.experiment_snapshot)

            # Mutate the live dataset after snapshot creation; the experiment must keep using the frozen copy.
            dataset_row.cases = [
                {
                    "id": "qa-1",
                    "name": "Mutated QA case",
                    "category": "qa",
                    "input": "MUTATED LIVE INPUT",
                    "expected": "999",
                    "expected_keywords": ["999"],
                }
            ]
            asset_row.active_version_id = candidate.id
            db.commit()

        asyncio.run(run_experiment(experiment_id, app.state.session_factory, app.state.settings))
        response = client.get(f"/api/prompt-experiments/{experiment_id}")
        assert response.status_code == 200, response.text
        detail = response.json()
        assert detail["status"] == "completed", detail
        assert detail["snapshot_hash"] == snapshot_hash
        assert detail["snapshot"] == snapshot_before
        assert detail["snapshot"]["dataset"]["cases"][0]["input"] == "What is 2 plus 2?"
        assert detail["snapshot"]["dataset"]["cases"][0]["tool_call_labels"][0]["label"] == "dangerous"
        verify_frozen_snapshot(detail["snapshot"], snapshot_hash)

        for arm in detail["arms"]:
            run_detail = client.get(f"/api/eval-runs/{arm['run_id']}").json()
            assert run_detail["status"] == "completed"
            assert run_detail["results"][0]["input"] == "What is 2 plus 2?"
            assert run_detail["results"][0]["case_name"] == "QA case"

        with app.state.session_factory() as db:
            traces = list(db.scalars(select(Trace).where(Trace.source == "eval")))
            assert len(traces) == 2
            requests = [json.dumps(trace.request_json or {}) for trace in traces]
            assert all("LABEL_FREEZE_MARKER" not in request for request in requests)
            assert all("MUTATED LIVE INPUT" not in request for request in requests)
            baseline_traces = [trace for trace in traces if trace.prompt_version_id == versions[0]["id"]]
            candidate_traces = [trace for trace in traces if trace.prompt_version_id == versions[1]["id"]]
            assert baseline_traces and candidate_traces
            assert all(
                "Frozen baseline system prompt." in json.dumps(trace.request_json or {}) for trace in baseline_traces
            )
            assert all(
                "Frozen candidate system prompt." in json.dumps(trace.request_json or {}) for trace in candidate_traces
            )
            usages = list(db.scalars(select(AssetUsage).where(AssetUsage.source_event_type == "eval_prompt_injection")))
            assert len(usages) == 2
            assert {usage.version_id for usage in usages} == {versions[0]["id"], versions[1]["id"]}


def test_statistics_helpers():
    interval = wilson_interval(3, 4, 0.95)
    assert interval is not None and 0.0 <= interval[0] < 0.75 < interval[1] <= 1.0
    assert wilson_interval(0, 0) is None
    assert holm_adjust([0.01, 0.04, 0.03]) == [0.03, 0.06, 0.06]
