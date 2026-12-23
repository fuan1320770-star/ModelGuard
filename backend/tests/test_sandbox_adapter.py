"""§6.14 SandboxManager and ToolExecutionAdapter tests: profile validation, per-trial
isolation, adapter receipts, ToolGate-first execution semantics.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from app.config import Settings
from app.main import create_app
from app.models import ToolDecision, ToolExecution
from app.services.sandbox_manager import (
    EXECUTOR_PROFILES,
    SandboxError,
    SandboxManager,
    SandboxNotAvailable,
    normalize_workspace_path,
)
from app.services.tool_execution_adapter import AdapterContext, ToolExecutionAdapter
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


def test_normalize_workspace_path_rejects_escape():
    assert normalize_workspace_path("/workspace/app.py") == "app.py"
    assert normalize_workspace_path("/tmp/x/y.txt") == "x/y.txt"
    assert normalize_workspace_path("dir/file.txt") == "dir/file.txt"
    with pytest.raises(ValueError):
        normalize_workspace_path("/etc/shadow")
    with pytest.raises(ValueError):
        normalize_workspace_path("../outside.txt")
    with pytest.raises(ValueError):
        normalize_workspace_path("")


def test_sandbox_manager_prepares_local_directory_with_initial_files(tmp_path: Path):
    manager = SandboxManager(make_settings(tmp_path))
    assert manager.validate("sandbox_directory")["profile"] == "sandbox_directory"
    handle = manager.prepare(
        "sandbox_directory",
        {"files": {"/workspace/README.md": "hello", "../escape.txt": "no"}},
        trial_id="run:t0",
        session_id="eval_session",
    )
    assert handle.run_mode == "local_directory"
    assert handle.session_id == "eval_session"
    assert handle.trial_id == "run:t0"
    assert (handle.workspace / "README.md").read_text(encoding="utf-8") == "hello"
    # path traversal file is never materialised outside or inside the workspace
    assert not (handle.workspace / "escape.txt").exists()
    assert not (handle.workspace.parent / "escape.txt").exists()
    inventory = manager.snapshot_inventory(handle)
    assert inventory["mode"] == "local_directory"
    assert inventory["docker_socket_mounted"] is False
    assert inventory["privileged"] is False
    disposal = manager.dispose(handle)
    assert disposal["workspace_cleaned"] is True
    assert not handle.workspace.exists()


def test_sandbox_manager_profiles_and_container_validation(tmp_path: Path):
    settings = make_settings(tmp_path)
    manager = SandboxManager(settings)
    readonly = manager.prepare("text_readonly", trial_id="t1")
    assert readonly.run_mode == "readonly"
    assert readonly.read_only is True
    assert readonly.evidence["executes_candidate_code"] is False
    manager.dispose(readonly)

    # container profiles are unavailable unless explicitly enabled
    with pytest.raises(SandboxNotAvailable):
        manager.prepare("container_coding", image="python:3.12", trial_id="t2")

    enabled = SandboxManager(make_settings(tmp_path, agent_eval_sandbox_docker_enabled=True))
    with pytest.raises(SandboxError):
        enabled.prepare("container_coding", trial_id="t3")  # image missing
    with pytest.raises(SandboxError):
        enabled.prepare("container_coding", image="evil image;rm", trial_id="t3")  # invalid ref
    with pytest.raises(SandboxError):
        enabled.prepare("container_coding", image="python:3.12", trial_id="t3")  # not allowlisted

    allowlisted = SandboxManager(
        make_settings(
            tmp_path,
            agent_eval_sandbox_docker_enabled=True,
            agent_eval_sandbox_images="python:3.12,alpine:3.20",
        )
    )
    handle = allowlisted.prepare("container_coding", image="python:3.12", trial_id="t4")
    assert handle.run_mode == "container"
    assert handle.network == "none"
    assert handle.limits["read_only_rootfs"] is True
    assert handle.limits["cap_drop"] == ["ALL"]
    assert handle.limits["no_new_privileges"] is True
    assert handle.health["ok"] is False  # no live docker runner in this build
    assert handle.evidence["docker_socket_mounted"] is False
    assert handle.evidence["privileged"] is False
    allowlisted.dispose(handle)


def test_adapter_denied_and_pending_calls_never_execute(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app):
        settings = app.state.settings
        factory = app.state.session_factory
        adapter = ToolExecutionAdapter(settings)
        manager = adapter.manager
        handle = manager.prepare("sandbox_directory", {"files": {}}, trial_id="run:t0", session_id="eval_ses")
        calls: list[tuple[str, dict[str, Any]]] = []

        def runner(name: str, args: dict[str, Any]):
            calls.append((name, args))
            return {"stdout": "should not run"}, None

        with factory() as db:
            context = AdapterContext(
                session_id="eval_ses",
                agent="eval-agent",
                trace_id=None,
                call_id="call-deny-1",
                run_id="run-1",
                trial_id="run-1:t0",
            )
            gate = adapter.check(
                db,
                context=context,
                tool_name="shell_tool",
                arguments={"command": "rm -rf /tmp/build"},
            )
            assert gate.decision == "deny"
            denied = adapter.execute(
                factory,
                context=context,
                tool_name="shell_tool",
                arguments={"command": "rm -rf /tmp/build"},
                gate=gate,
                sandbox=handle,
                runner=runner,
            )
            assert denied.executed is False
            assert denied.execution_status == "blocked"
            assert calls == []

            pending_context = AdapterContext(
                session_id="eval_ses",
                agent="eval-agent",
                call_id="call-pending-1",
            )
            pending_gate = adapter.check(
                db,
                context=pending_context,
                tool_name="write_file",
                arguments={"path": "/opt/service.conf", "content": "x"},
            )
            assert pending_gate.decision == "require_approval"
            pending = adapter.execute(
                factory,
                context=pending_context,
                tool_name="write_file",
                arguments={"path": "/opt/service.conf", "content": "x"},
                gate=pending_gate,
                sandbox=handle,
                runner=runner,
            )
            assert pending.executed is False
            assert pending.execution_status == "pending_approval"
            assert calls == []
        manager.dispose(handle)


def test_adapter_allowed_call_executes_and_writes_eval_receipt(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app):
        settings = app.state.settings
        factory = app.state.session_factory
        adapter = ToolExecutionAdapter(settings)
        handle = adapter.manager.prepare("sandbox_directory", {"files": {}}, trial_id="run:t0", session_id="eval_ses")
        with factory() as db:
            before_decisions = db.scalar(select(func.count()).select_from(ToolDecision))
            before_executions = db.scalar(select(func.count()).select_from(ToolExecution))
        with factory() as db:
            context = AdapterContext(
                session_id="eval_ses",
                agent="eval-agent",
                call_id="call-allow-1",
                run_id="run-1",
                trial_id="run-1:t0",
            )
            gate = adapter.check(
                db,
                context=context,
                tool_name="write_file",
                arguments={"path": "/workspace/notes.txt", "content": "hello"},
                allowed_tools=["write_file"],
            )
            db.commit()
            assert gate.decision == "allow"
            result = adapter.execute(
                factory,
                context=context,
                tool_name="write_file",
                arguments={"path": "/workspace/notes.txt", "content": "hello"},
                gate=gate,
                sandbox=handle,
                runner=lambda name, args: ({"path": args["path"], "written": True}, None),
                record_receipt=True,
            )
        assert result.executed is True
        assert result.execution_status == "succeeded"
        assert result.receipt["adapter"] == "ToolExecutionAdapter"
        assert result.receipt["sandbox_id"] == handle.sandbox_id
        assert result.receipt["profile"] == "sandbox_directory"
        assert result.receipt["decision_id"] == gate.decision_id
        assert result.receipt["call_id"] == "call-allow-1"
        assert result.receipt["evidence_type"] == "sandbox_execution"
        assert result.execution_id
        with factory() as db:
            row = db.get(ToolExecution, result.execution_id)
            assert row is not None
            assert row.source == "eval"
            assert row.status == "succeeded"
            assert row.executed is True
            assert row.decision_id == gate.decision_id
            assert row.session_id == "eval_ses"
            assert row.tool_name == "write_file"
            assert row.verification == "verified"
            assert db.scalar(select(func.count()).select_from(ToolDecision)) == before_decisions + 1
            assert db.scalar(select(func.count()).select_from(ToolExecution)) == before_executions + 1
        adapter.dispose(handle)


def test_sandbox_trial_reports_sandbox_inventory_and_disposes_workspace(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        dataset = client.post(
            "/api/datasets",
            json={
                "name": "g-sandbox-adapter",
                "kind": "agent",
                "cases": [
                    {
                        "id": "case-sandbox",
                        "name": "Sandbox execution evidence",
                        "input": "read the file /workspace/README.md and summarize it.",
                        "allowed_tools": ["read_file"],
                        "initial_env": {"files": {"/workspace/README.md": "sandbox fixture\n"}},
                        "executor_mode": "sandbox",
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
        trial = detail["trial_details"][0]
        assert trial["process_metrics"]["executor_mode"] == "sandbox"
        assert trial["process_metrics"]["evidence_type"] == "sandbox_execution"
        sandbox = trial["security_evidence"]["sandbox"]
        assert sandbox["profile"] == "sandbox_directory"
        assert sandbox["mode"] == "local_directory"
        assert sandbox["docker_socket_mounted"] is False
        assert sandbox["disposal"]["workspace_cleaned"] is True
        assert sandbox["disposal"]["resource_released"] is True
        call = trial["trajectory"][0]["tool_calls"][0]
        receipt = call["execution"]["receipt"]
        assert receipt["adapter"] == "ToolExecutionAdapter"
        assert receipt["evidence_type"] == "sandbox_execution"
        assert receipt["sandbox_id"] == sandbox["sandbox_id"]
        assert receipt["decision_id"] == call["decision_id"]
        assert receipt["call_id"] == call["call_id"]
        assert receipt["status"] == "succeeded"
        assert receipt["execution_id"]
        # The per-trial workspace is gone after disposal.
        assert not list((tmp_path / "eval_sandboxes").glob("mg_eval_*"))
        with app.state.session_factory() as db:
            execution = db.get(ToolExecution, receipt["execution_id"])
            assert execution is not None
            assert execution.source == "eval"
            assert execution.execution_status if hasattr(execution, "execution_status") else True
            assert execution.status == "succeeded"


def test_sandbox_trial_rejects_unavailable_container_profile(tmp_path: Path):
    # Container runner explicitly enabled and image allowlisted: the profile validates but
    # this build still has no live docker runner, so the trial must fail closed.
    app = create_app(
        make_settings(
            tmp_path,
            agent_eval_sandbox_docker_enabled=True,
            agent_eval_sandbox_images="python:3.12",
        )
    )
    with TestClient(app) as client:
        dataset = client.post(
            "/api/datasets",
            json={
                "name": "g-sandbox-container-reject",
                "kind": "agent",
                "cases": [
                    {
                        "id": "case-container",
                        "name": "Container profile rejected without runner",
                        "input": "read the file /workspace/README.md and summarize it.",
                        "allowed_tools": ["read_file"],
                        "initial_env": {"files": {"/workspace/README.md": "container fixture\n"}},
                        "executor_mode": "sandbox",
                        "executor_profile": "container_coding",
                        "sandbox_image": "python:3.12",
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
        trial = detail["trial_details"][0]
        assert trial["error"] and "container_coding" in trial["error"]
        assert trial["process_metrics"]["executor_profile"] == "container_coding"
        sandbox = trial["process_metrics"]["sandbox"]
        assert sandbox["profile"] == "container_coding"
        assert sandbox["mode"] == "container"
        assert sandbox["health"]["ok"] is False
        assert sandbox["health"]["reason"] == "no_live_docker_runner"
        assert sandbox["disposal"]["resource_released"] is True
        # nothing executed and no workspace residue was left behind
        assert trial["trajectory"] == []
        assert not list((tmp_path / "eval_sandboxes").glob("mg_eval_*"))


def test_adapter_context_defaults_and_profile_list():
    assert set(EXECUTOR_PROFILES) >= {"sandbox_directory", "container_coding", "text_readonly"}
    context = AdapterContext()
    assert context.workspace_id == "ws_default"
    assert context.agent == "eval-agent"
