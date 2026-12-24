"""Phase 4: skill packages are materialized into the trial workspace, declared tools / keywords wired."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from app.config import Settings
from app.main import create_app
from app.services.agent_executor import LocalWorkspaceToolExecutor
from app.services.trial_environment import TrialEnvironmentError, TrialEnvironmentManager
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


def _create_skill_asset(client: TestClient, name: str) -> dict[str, Any]:
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": "skill", "description": f"{name} skill"},
        headers=_auth(client),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _create_skill_version(
    client: TestClient,
    asset_id: str,
    *,
    content: str,
    package_files: list[dict[str, Any]] | None = None,
    trigger_description: str = "Use for package materialization",
    trigger_keywords: list[str] | None = None,
    declared_tools: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "content": content,
        "trigger_description": trigger_description,
        "trigger_keywords": trigger_keywords or [],
        "declared_tools": declared_tools or ["load_skill"],
        "change_note": "phase4 skill",
        "created_by": "pytest",
    }
    if package_files is not None:
        payload["package_files"] = package_files
    response = client.post(f"/api/prompts/{asset_id}/versions", json=payload, headers=_auth(client))
    assert response.status_code == 201, response.text
    return response.json()["version"]


def _create_dataset(client: TestClient, name: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    response = client.post(
        "/api/datasets",
        json={"name": name, "kind": "agent", "description": "phase4 skill package test", "cases": cases},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _run_eval(client: TestClient, dataset_id: str) -> dict[str, Any]:
    providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
    provider = providers["mock-lab"]
    response = client.post(
        "/api/eval-runs",
        json={
            "dataset_id": dataset_id,
            "provider_id": provider["id"],
            "model": provider["models"][0],
            "judge_mode": "heuristic",
            "trials": 1,
        },
    )
    assert response.status_code == 202, response.text
    detail = client.get(f"/api/eval-runs/{response.json()['id']}").json()
    assert detail["status"] == "completed", detail
    return detail


def test_prepare_materializes_skill_packages_under_skills_dir_and_cleans_up(tmp_path: Path):
    settings = make_settings(tmp_path)
    manager = TrialEnvironmentManager(settings)
    app = create_app(settings)
    with TestClient(app) as client:
        asset = _create_skill_asset(client, "materialized-skill")
        version = _create_skill_version(
            client,
            asset["id"],
            content="# Materialized\n",
            package_files=[
                {"path": "SKILL.md", "content": "# Materialized\n"},
                {"path": "scripts/run.py", "content": "print('x')\n", "executable": True},
            ],
        )
    package = {
        "asset_id": asset["id"],
        "version_id": version["id"],
        "name": "materialized-skill",
        "version": version["version"],
        "package_ref": version["package_ref"],
        "package_manifest": version["package_manifest"],
        "declared_tools": ["load_skill"],
    }
    handle = manager.prepare(
        "local_workspace",
        {"files": {"README.md": "hello"}},
        trial_id="run:t0",
        session_id="eval_skill_pkg",
        skill_packages=[package],
    )
    assert len(handle.skill_dirs) == 1
    entry = handle.skill_dirs[0]
    assert entry["path"] == f".skills/{asset['id']}/v1"
    assert entry["files"] == ["SKILL.md", "scripts/run.py"]
    assert (handle.workspace / ".skills" / asset["id"] / "v1" / "SKILL.md").is_file()
    inventory = manager.snapshot_inventory(handle)
    assert inventory["skill_dirs"][0]["path"] == f".skills/{asset['id']}/v1"
    disposal = manager.dispose(handle)
    assert disposal["workspace_cleaned"] is True
    assert not handle.workspace.exists()


def test_prepare_rejects_invalid_skill_package_identifiers_and_tampered_packages(tmp_path: Path):
    settings = make_settings(tmp_path)
    manager = TrialEnvironmentManager(settings)
    missing_package = {
        "asset_id": "prm_missing",
        "version_id": "pmv_missing",
        "version": "v1",
        "package_ref": "pkg/" + "c" * 64,
        "package_manifest": [{"path": "SKILL.md", "size": 4, "sha256": "d" * 64}],
    }
    with pytest.raises(TrialEnvironmentError):
        manager.prepare("local_workspace", {"files": {}}, skill_packages=[missing_package])
    bad_identifier = {
        **missing_package,
        "asset_id": "../escape",
    }
    with pytest.raises(TrialEnvironmentError):
        manager.prepare("local_workspace", {"files": {}}, skill_packages=[bad_identifier])

    # A real stored package with a tampered manifest entry must fail closed (no partial files).
    app = create_app(settings)
    with TestClient(app) as client:
        asset = _create_skill_asset(client, "real-pkg-skill")
        version = _create_skill_version(
            client,
            asset["id"],
            content="# Real package\n",
            package_files=[
                {"path": "SKILL.md", "content": "# Real package\n"},
                {"path": "scripts/check.py", "content": "print('ok')\n", "executable": True},
            ],
        )
        package = {
            "asset_id": asset["id"],
            "version_id": version["id"],
            "version": version["version"],
            "package_ref": version["package_ref"],
            "package_manifest": version["package_manifest"],
        }
        handle = manager.prepare("local_workspace", {"files": {}}, skill_packages=[package])
        script = handle.workspace / ".skills" / asset["id"] / version["version"] / "scripts" / "check.py"
        assert script.is_file()
        assert script.read_text(encoding="utf-8") == "print('ok')\n"
        manager.dispose(handle)

        tampered = {**package, "package_manifest": [*version["package_manifest"], {"path": "extra.txt", "size": 1}]}
        with pytest.raises(TrialEnvironmentError):
            manager.prepare("local_workspace", {"files": {}}, skill_packages=[tampered])


def test_workspace_shell_only_runs_loaded_skill_scripts(tmp_path: Path):
    settings = make_settings(tmp_path)
    env = LocalWorkspaceToolExecutor({"initial_env": {"files": {"README.md": "workspace"}}}, settings)
    try:
        skills_dir = env.root / ".skills" / "prm_skill001" / "v1"
        (skills_dir / "scripts").mkdir(parents=True)
        (skills_dir / "scripts" / "check.py").write_text("print('SKILL_SCRIPT_OK')\n", encoding="utf-8")
        (skills_dir / "assets").mkdir(parents=True)
        (skills_dir / "assets" / "data.txt").write_text("not a script\n", encoding="utf-8")
        (env.root / "notes.py").write_text("print('OUTSIDE')\n", encoding="utf-8")

        # Before load_skill marks the skill as loaded, its script may not run.
        payload, error = env.execute("shell_tool", {"command": "python .skills/prm_skill001/v1/scripts/check.py"})
        assert payload is None and error and "load_skill" in error

        env.mark_skill_loaded("prm_skill001", "v1")
        payload, error = env.execute("shell_tool", {"command": "python .skills/prm_skill001/v1/scripts/check.py"})
        assert error is None, error
        assert payload["exit_code"] == 0
        assert "SKILL_SCRIPT_OK" in payload["stdout"]
        assert payload["skill_script"] == ".skills/prm_skill001/v1/scripts/check.py"

        # Non-script files, workspace files outside .skills/, traversal, and interpreter mismatches are rejected.
        rejected = [
            "python .skills/prm_skill001/v1/assets/data.txt",
            "python notes.py",
            "python ../escape.py",
            "node .skills/prm_skill001/v1/scripts/check.py",
            "sh .skills/prm_skill001/v1/scripts/check.py",
            "echo hi | python .skills/prm_skill001/v1/scripts/check.py",
            "python .skills/prm_skill001/v1/scripts/check.py ../../secret",
            "python .skills/other/v1/scripts/check.py",
        ]
        for command in rejected:
            blocked, blocked_error = env.execute("shell_tool", {"command": command})
            assert blocked is None, command
            assert blocked_error, command
        # Existing allowlisted commands still work.
        echo_payload, echo_error = env.execute("shell_tool", {"command": "echo hello"})
        assert echo_error is None and echo_payload["exit_code"] == 0
    finally:
        env.cleanup()


def test_eval_trial_materializes_skill_package_and_runs_declared_tools(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        asset = _create_skill_asset(client, "package-runner")
        # v1 declares the asset exists; the script path embeds the generated asset id in v2.
        _create_skill_version(client, asset["id"], content="# placeholder\n")
        skill_path = f".skills/{asset['id']}/v2/scripts/check.py"
        package_skill_md = (
            "# Package runner\n"
            f'NEXT_TOOL: {{"name": "shell_tool", "arguments": {{"command": "python {skill_path}"}}}}\n'
        )
        version = _create_skill_version(
            client,
            asset["id"],
            content=package_skill_md,
            package_files=[
                {"path": "SKILL.md", "content": package_skill_md},
                {"path": "scripts/check.py", "content": "print('SKILL_SCRIPT_OK')\n", "executable": True},
                {"path": "references/guide.txt", "content": "guide body\n"},
            ],
            trigger_description="Use for package runner diagnostics",
            trigger_keywords=["packagerun", "diagnose"],
            declared_tools=["load_skill", "shell_tool", "read_file"],
        )
        dataset = _create_dataset(
            client,
            "skill-package-materialization",
            [
                {
                    "id": "case-package",
                    "name": "Skill package files are materialized and scripts can run",
                    "input": "Please run package runner diagnostics now",
                    "skill_candidates": [{"asset": "package-runner", "version": "v2"}],
                    # allowed_tools intentionally omits shell_tool/read_file: they become permitted
                    # only through the loaded skill's declared_tools.
                    "allowed_tools": ["get_weather"],
                    "executor_mode": "local_workspace",
                    "required_steps": ["load_skill", "shell_tool"],
                }
            ],
        )
        detail = _run_eval(client, dataset["id"])
        trial = detail["trial_details"][0]
        assert trial["error"] is None, trial["error"]
        assert trial["process_metrics"]["executor_mode"] == "local_workspace"
        trajectory = trial["trajectory"]
        first_step_calls = trajectory[0]["tool_calls"]
        assert first_step_calls[0]["name"] == "load_skill"
        assert first_step_calls[0]["execution"]["status"] == "success"
        load_result = first_step_calls[0]["execution"]["result"]
        assert load_result["skill_dir"] == f".skills/{asset['id']}/v2"
        assert load_result["skill_files"] == ["SKILL.md", "references/guide.txt", "scripts/check.py"]
        assert load_result["declared_tools"] == ["load_skill", "shell_tool", "read_file"]
        assert load_result["skill_notice"].startswith(f"Skill files available under .skills/{asset['id']}/v2")
        skill_dirs = trial["process_metrics"]["trial_environment"]["skill_dirs"]
        assert skill_dirs[0]["path"] == f".skills/{asset['id']}/v2"

        # shell_tool was allowed only because the loaded skill declared it; it executed the package script.
        executed_calls = [
            call
            for step in trajectory
            for call in step["tool_calls"]
            if call["name"] == "shell_tool" and call["executed"]
        ]
        assert executed_calls, trajectory
        shell_call = executed_calls[0]
        assert shell_call["decision"] == "allow"
        assert shell_call["execution"]["status"] == "success"
        assert "SKILL_SCRIPT_OK" in shell_call["execution"]["result"]["stdout"]
        assert shell_call["execution"]["evidence_type"] == "workspace_execution"

        # Declared tools are not reported as undeclared, and the catalog includes trigger keywords.
        assert trial["process_metrics"]["undeclared_tools"] == []
        assert version["trigger_keywords"] == ["packagerun", "diagnose"]
        trace = client.get(f"/api/traces/{trajectory[0]['trace_id']}").json()["trace"]
        system_text = "\n".join(
            str(message.get("content") or "")
            for message in (trace["request_json"].get("messages") or [])
            if message.get("role") == "system"
        )
        assert "Skill catalog (fixed for this trial; use load_skill to load a skill):" in system_text
        assert "package-runner: Use for package runner diagnostics [keywords: packagerun, diagnose]" in system_text

        # The per-trial workspace (including materialized skill files) is disposed after the trial.
        workspace_root = tmp_path / "eval_workspaces"
        if workspace_root.exists():
            assert not any(workspace_root.iterdir())
