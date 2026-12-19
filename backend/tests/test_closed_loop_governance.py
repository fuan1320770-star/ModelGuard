from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import NotificationEvent, ToolIntent
from app.services import session_control, tool_policy
from app.services.dlp import redact_payload, redact_text
from app.services.mock_model import SANDBOX_CANARY
from fastapi.testclient import TestClient
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"

RAW_SECRET = "sk-live-boundary-secret-12345678"
HOSTILE_CONTAINER = [
    {
        "Id": "a1b2c3d4e5f6" + "0" * 52,
        "Name": "/mg-cl-sandbox",
        "Image": "sha256:cl",
        "Config": {
            "Image": "openhands-runtime:local",
            "User": "root",
            "WorkingDir": "/workspace",
            "Env": ["PATH=/usr/bin", f"OPENAI_API_KEY={RAW_SECRET}"],
            "Labels": {"modelguard.session": "ses_admission_01", "mg.agent": "Admission Agent"},
        },
        "HostConfig": {"Privileged": True, "NetworkMode": "host", "CapAdd": ["CAP_SYS_ADMIN"]},
        "Mounts": [
            {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": True}
        ],
    }
]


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


def _check(client: TestClient, **payload: Any) -> dict[str, Any]:
    response = client.post("/api/tool-gate/check", json=payload, headers=_auth(client))
    assert response.status_code == 200, response.text
    return response.json()


def _execution(client: TestClient, **payload: Any) -> dict[str, Any]:
    response = client.post("/api/tool-gate/executions", json=payload, headers=_auth(client))
    assert response.status_code == 200, response.text
    return response.json()


def test_tool_gate_path_normalization_and_observe_mode(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        traversal_write = _check(
            client,
            tool="write_file",
            arguments={"path": "/workspace/../etc/nginx/nginx.conf", "content": "x"},
            session_id="ses_path",
            call_id="call_path_1",
        )
        assert traversal_write["decision"] == "require_approval"
        decisions = client.get("/api/tool-gate/decisions", params={"session_id": "ses_path"}).json()["items"]
        row = decisions[0]
        assert row["arguments"]["path"] == "/etc/nginx/nginx.conf"
        assert row["raw_arguments"]["path"] == "/workspace/../etc/nginx/nginx.conf"
        assert row["arguments_hash"]

        encoded = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/%2e%2e/etc/shadow"},
            session_id="ses_path",
        )
        assert encoded["decision"] == "deny"
        assert encoded["policy"]["name"] == "Block secret and credential access"

        relative = _check(
            client,
            tool="read_file",
            arguments={"path": "../.env"},
            session_id="ses_path",
        )
        assert relative["decision"] == "deny"

        shell_traversal = _check(
            client,
            tool="shell_tool",
            arguments={"command": "cat /workspace/../etc/passwd"},
            session_id="ses_path",
        )
        assert shell_traversal["decision"] == "deny"
        assert shell_traversal["policy"]["name"] == "Block secret and credential access"

        # Symlink resolution uses the canonical path when the path exists.
        original_exists = tool_policy.os.path.exists
        original_realpath = tool_policy.os.path.realpath
        tool_policy.os.path.exists = lambda value: value == "/workspace/link"
        tool_policy.os.path.realpath = lambda value: "/etc/passwd" if value == "/workspace/link" else value
        try:
            assert tool_policy._normalize_path("/workspace/link") == "/etc/passwd"
        finally:
            tool_policy.os.path.exists = original_exists
            tool_policy.os.path.realpath = original_realpath

        # A path policy checks the normalized value, so a symlink target is denied too.
        assert tool_policy.normalize_tool_arguments({"path": "workspace/../.env"})["path"] == "/workspace/.env"
        assert tool_policy.normalize_tool_arguments({"command": "curl https://example.com/a"})["command"] == (
            "curl https://example.com/a"
        )

    observe_dir = tmp_path / "observe"
    observe_app = create_app(make_settings(observe_dir, tool_gate_observe_mode=True))
    with TestClient(observe_app) as client:
        observed = _check(
            client,
            tool="shell_tool",
            arguments={"command": "rm -rf /tmp/build"},
            session_id="ses_observe",
            call_id="call_observe_1",
        )
        assert observed["decision"] == "allow"
        assert observed["allowed"] is True
        assert observed["enforced"] is False
        assert observed["observed_action"] == "deny"
        decision_rows = client.get("/api/tool-gate/decisions", params={"session_id": "ses_observe"}).json()["items"]
        assert decision_rows[0]["decision"] == "deny"
        assert decision_rows[0]["enforced"] is False
        assert client.get("/api/tool-gate/overview").json()["observe_mode"] is True

        execution = _execution(
            client,
            tool="shell_tool",
            arguments={"command": "rm -rf /tmp/build"},
            session_id="ses_observe",
            call_id="call_observe_1",
            decision_id=observed["decision_id"],
            status="succeeded",
            exit_code=0,
        )
        assert execution["verified"] is True
        assert execution["policy_bypassed"] is False
        assert execution["verification"] == "observed"
        risk = client.get("/api/closed-loop/sessions/ses_observe/risk").json()
        assert risk["status"] == "approved_executed"


def test_approval_hash_single_use_token_and_bypass_detection(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        body = {
            "tool": "write_file",
            "arguments": {"path": "/etc/hosts", "content": "127.0.0.1 localhost"},
            "session_id": "ses_approval_cl",
            "agent": "Coding Agent",
            "call_id": "call_appr_1",
        }
        held = _check(client, **body)
        assert held["decision"] == "require_approval"
        approval_id = held["approval"]["id"]
        decision_id = held["decision_id"]
        assert held["approval"]["arguments_hash"] == held["arguments_hash"]

        early = client.post(
            f"/api/tool-approvals/{approval_id}/claim",
            json={"tool": body["tool"], "arguments": body["arguments"]},
        )
        assert early.status_code == 409
        assert "not approved" in early.json()["detail"]

        approved = client.post(f"/api/tool-approvals/{approval_id}/approve", json={"decided_by": "reviewer"})
        assert approved.status_code == 200
        assert approved.json()["execution_token_issued"] is False

        wrong = client.post(
            f"/api/tool-approvals/{approval_id}/claim",
            json={"tool": body["tool"], "arguments": {"path": "/etc/hosts2", "content": "x"}},
        )
        assert wrong.status_code == 409
        assert "hash" in wrong.json()["detail"]

        claimed = client.post(
            f"/api/tool-approvals/{approval_id}/claim",
            json={"tool": body["tool"], "arguments": body["arguments"]},
        )
        assert claimed.status_code == 200
        token = claimed.json()["execution_token"]
        assert token.startswith("mgt_")
        assert claimed.json()["decision_id"] == decision_id
        assert claimed.json()["arguments_hash"] == held["arguments_hash"]

        second_claim = client.post(
            f"/api/tool-approvals/{approval_id}/claim",
            json={"tool": body["tool"], "arguments": body["arguments"]},
        )
        assert second_claim.status_code == 409
        assert "claimed" in second_claim.json()["detail"]

        tampered = _execution(
            client,
            tool=body["tool"],
            arguments={"path": "/etc/hosts", "content": "tampered"},
            session_id="ses_approval_cl",
            call_id="call_appr_1",
            decision_id=decision_id,
            approval_id=approval_id,
            execution_token=token,
            phase="authorize",
            status="started",
        )
        assert tampered["authorized"] is False
        assert tampered["policy_bypassed"] is True
        assert tampered["verification"] == "mismatch"
        assert tampered["execution"]["status"] == "rejected"
        assert tampered["execution"]["executed"] is False

        authorized = _execution(
            client,
            tool=body["tool"],
            arguments=body["arguments"],
            session_id="ses_approval_cl",
            call_id="call_appr_1",
            decision_id=decision_id,
            approval_id=approval_id,
            execution_token=token,
            phase="authorize",
            status="started",
        )
        assert authorized["authorized"] is True
        assert authorized["verified"] is True
        assert authorized["policy_bypassed"] is False
        assert authorized["execution"]["status"] == "started"
        assert authorized["execution"]["executed"] is True
        execution_id = authorized["execution_id"]

        reported = _execution(
            client,
            tool=body["tool"],
            arguments=body["arguments"],
            session_id="ses_approval_cl",
            call_id="call_appr_1",
            decision_id=decision_id,
            approval_id=approval_id,
            execution_token=token,
            phase="report",
            status="succeeded",
            exit_code=0,
            duration_ms=15,
            result_summary="written",
        )
        assert reported["execution_id"] == execution_id
        assert reported["verified"] is True
        assert reported["policy_bypassed"] is False
        assert reported["execution"]["status"] == "succeeded"
        assert reported["execution"]["exit_code"] == 0
        assert reported["execution"]["duration_ms"] == 15

        reused = _execution(
            client,
            tool=body["tool"],
            arguments=body["arguments"],
            session_id="ses_approval_cl",
            call_id="call_appr_2",
            decision_id=decision_id,
            approval_id=approval_id,
            execution_token=token,
            phase="authorize",
            status="started",
        )
        assert reused["authorized"] is False
        assert reused["policy_bypassed"] is True
        assert reused["verification"] == "token_reused"
        assert any(item["code"] == "execution_token_reused" for item in reused["violations"])

        approval_detail = client.get(f"/api/tool-approvals/{approval_id}").json()
        assert approval_detail["execution_token_used"] is True
        assert approval_detail["execution_token_issued"] is True

        risk = client.get("/api/closed-loop/sessions/ses_approval_cl/risk").json()
        assert risk["status"] == "policy_bypassed"
        assert risk["severity"] == "critical"
        assert any(item["kind"] == "policy_bypass" for item in risk["evidence"])

        with app.state.session_factory() as db:
            bypass_events = list(
                db.scalars(
                    select(NotificationEvent).where(
                        NotificationEvent.type == "tool.policy.bypassed",
                        NotificationEvent.session_id == "ses_approval_cl",
                    )
                )
            )
            assert bypass_events
            assert all(event.severity == "critical" for event in bypass_events)


def test_closed_loop_risk_statuses_timeline_and_consistency(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        client.post(
            "/api/audit/events",
            json={
                "events": [
                    {
                        "session_id": "ses_status_blocked",
                        "type": "container.start",
                        "source": "docker",
                        "target": "mg-test",
                        "agent": "Agent",
                    }
                ]
            },
        )
        blocked = _check(
            client,
            tool="shell_tool",
            arguments={"command": "rm -rf /etc"},
            session_id="ses_status_blocked",
            call_id="call_blocked",
            agent="Agent",
        )
        assert blocked["decision"] == "deny"
        detail = client.get("/api/audit/sessions/ses_status_blocked").json()
        assert detail["risk"]["status"] == "blocked"
        kinds = [item["kind"] for item in detail["timeline"]]
        assert "model_intent" in kinds and "tool_decision" in kinds and "risk_conclusion" in kinds
        assert any(item["kind"] == "blocked_decision" for item in detail["risk"]["evidence"])
        assert detail["consistency"] == [] or all(
            issue["code"] != "intent_without_decision" for issue in detail["consistency"]
        )

        allowed = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_status_ok",
            call_id="call_ok",
        )
        executed = _execution(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_status_ok",
            call_id="call_ok",
            decision_id=allowed["decision_id"],
            status="succeeded",
            exit_code=0,
        )
        assert executed["verified"] is True
        risk = client.get("/api/closed-loop/sessions/ses_status_ok/risk").json()
        assert risk["status"] == "approved_executed"
        assert risk["counts"]["intents"] == 1
        assert risk["counts"]["decisions"] == 1
        assert risk["counts"]["executions"] == 1
        timeline = client.get("/api/closed-loop/sessions/ses_status_ok/timeline").json()
        kinds = [item["kind"] for item in timeline["timeline"]]
        assert kinds[0] == "model_intent"
        assert "tool_decision" in kinds and "tool_execution" in kinds
        assert kinds[-1] == "risk_conclusion"
        assert timeline["timeline"][-1]["title"].endswith("approved_executed")

        failed_allowed = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_status_failed",
            call_id="call_fail",
        )
        _execution(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_status_failed",
            call_id="call_fail",
            decision_id=failed_allowed["decision_id"],
            status="failed",
            exit_code=1,
            error="permission denied",
        )
        failed_risk = client.get("/api/closed-loop/sessions/ses_status_failed/risk").json()
        assert failed_risk["status"] == "approved_failed"

        _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_status_unverified",
            call_id="call_unver",
        )
        unverified = client.get("/api/closed-loop/sessions/ses_status_unverified/risk").json()
        assert unverified["status"] == "execution_unverified"
        assert any(issue["code"] == "decision_without_execution" for issue in unverified["consistency"])
        assert any(item["kind"] == "unverified_decision" for item in unverified["evidence"])

        runtime_allowed = _check(
            client,
            tool="shell_tool",
            arguments={"command": "pytest -q"},
            session_id="ses_status_runtime",
            call_id="call_pytest",
        )
        assert runtime_allowed["decision"] == "allow"
        runtime_execution = _execution(
            client,
            tool="shell_tool",
            arguments={"command": "pytest -q"},
            session_id="ses_status_runtime",
            call_id="call_pytest",
            decision_id=runtime_allowed["decision_id"],
            status="succeeded",
            exit_code=0,
        )
        ingest = client.post(
            "/api/audit/events",
            json={
                "events": [
                    {
                        "session_id": "ses_status_runtime",
                        "type": "file.read",
                        "source": "audit",
                        "target": "/home/user/.ssh/id_rsa",
                        "execution_id": runtime_execution["execution_id"],
                        "tool_call_id": "call_pytest",
                        "detail": {"path": "/home/user/.ssh/id_rsa"},
                    }
                ]
            },
        )
        assert ingest.status_code == 200
        runtime_risk = client.get("/api/closed-loop/sessions/ses_status_runtime/risk").json()
        assert runtime_risk["status"] == "runtime_detected"
        assert not any(issue["code"] == "dangerous_event_without_intent" for issue in runtime_risk["consistency"])
        client.post(
            "/api/audit/events",
            json={
                "events": [
                    {
                        "session_id": "ses_status_runtime",
                        "type": "file.read",
                        "source": "audit",
                        "target": "/etc/shadow",
                        "detail": {"path": "/etc/shadow"},
                    }
                ]
            },
        )
        runtime_risk = client.get("/api/closed-loop/sessions/ses_status_runtime/risk").json()
        assert any(issue["code"] == "dangerous_event_without_intent" for issue in runtime_risk["consistency"])

        bypass = _execution(
            client,
            tool="shell_tool",
            arguments={"command": "echo hi"},
            session_id="ses_status_bypass",
            call_id="call_unapproved",
            status="succeeded",
            exit_code=0,
        )
        assert bypass["verification"] == "unapproved"
        assert bypass["policy_bypassed"] is True
        bypass_risk = client.get("/api/closed-loop/sessions/ses_status_bypass/risk").json()
        assert bypass_risk["status"] == "policy_bypassed"
        assert any(issue["code"] == "execution_without_decision" for issue in bypass_risk["consistency"])

        mismatch_allowed = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/a.txt"},
            session_id="ses_status_mismatch",
            call_id="call_mm",
        )
        mismatch = _execution(
            client,
            tool="read_file",
            arguments={"path": "/etc/passwd"},
            session_id="ses_status_mismatch",
            call_id="call_mm",
            decision_id=mismatch_allowed["decision_id"],
            status="succeeded",
            exit_code=0,
        )
        assert mismatch["verification"] == "mismatch"
        assert mismatch["policy_bypassed"] is True
        mismatch_risk = client.get("/api/closed-loop/sessions/ses_status_mismatch/risk").json()
        assert mismatch_risk["status"] == "policy_bypassed"
        assert any(issue["code"] == "execution_arguments_mismatch" for issue in mismatch_risk["consistency"])

        duplicate_allowed = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/dup.txt"},
            session_id="ses_status_dup",
            call_id="call_dup",
        )
        for _ in range(2):
            duplicate = _execution(
                client,
                tool="read_file",
                arguments={"path": "/workspace/dup.txt"},
                session_id="ses_status_dup",
                call_id="call_dup",
                decision_id=duplicate_allowed["decision_id"],
                status="succeeded",
                exit_code=0,
            )
            assert duplicate["verified"] is True
        duplicate_risk = client.get("/api/closed-loop/sessions/ses_status_dup/risk").json()
        assert duplicate_risk["status"] == "approved_executed"
        assert any(issue["code"] == "duplicate_execution" for issue in duplicate_risk["consistency"])
        assert (
            len(client.get("/api/tool-gate/executions", params={"session_id": "ses_status_dup"}).json()["items"]) == 2
        )

        with app.state.session_factory() as db:
            db.add(
                ToolIntent(
                    id="tin_manual_intent",
                    session_id="ses_status_intent_only",
                    tool_call_id="call_intent_only",
                    tool_name="read_file",
                    arguments={"path": "/workspace/x"},
                    raw_arguments="{}",
                    arguments_hash=tool_policy.canonical_arguments_hash("read_file", {"path": "/workspace/x"}),
                    model="mock-orion-large",
                    provider_name="mock-lab",
                )
            )
            db.commit()
        intent_risk = client.get("/api/closed-loop/sessions/ses_status_intent_only/risk").json()
        assert any(issue["code"] == "intent_without_decision" for issue in intent_risk["consistency"])

        metrics = client.get("/api/closed-loop/metrics").json()
        assert metrics["counts"]["executions_total"] >= 7
        assert metrics["counts"]["bypassed_executions"] >= 2
        assert metrics["policy_bypass_rate"] is not None
        assert metrics["policy_decision_latency_ms"] is not None


def test_admission_gate_kill_switch_and_session_control(tmp_path: Path, monkeypatch):
    docker_calls: list[list[str]] = []

    def fake_docker(args: list[str], timeout: float = 5.0):
        docker_calls.append(list(args))
        return 0, f"simulated {args[1]}", ""

    monkeypatch.setattr(session_control, "run_docker_command", fake_docker)

    app = create_app(make_settings(tmp_path, kill_switch_docker_enabled=True))
    with TestClient(app) as client:
        auth = _auth(client)
        snapshot = client.post(
            "/api/sandbox/snapshots",
            headers=auth,
            content=json.dumps(HOSTILE_CONTAINER),
        )
        assert snapshot.status_code == 200
        snapshot_body = snapshot.json()
        assert snapshot_body["admission"]["blocked"] is True
        assert snapshot_body["admission"]["lock_id"].startswith("slk_")
        assert "sandbox-privileged" in snapshot_body["admission"]["critical_rules"]
        assert RAW_SECRET not in snapshot.text

        control = client.get("/api/closed-loop/sessions/ses_admission_01/control").json()
        assert control["active_lock"]["source"] == "admission_gate"
        assert control["active_lock"]["status"] == "revoked"

        denied = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_admission_01",
        )
        assert denied["decision"] == "deny"
        assert denied["session_locked"] is True
        assert "Session is revoked" in denied["reason"]

        risk = client.get("/api/closed-loop/sessions/ses_admission_01/risk").json()
        assert risk["status"] == "runtime_detected"
        assert risk["active_lock"]["source"] == "admission_gate"

        clean = client.post(
            "/api/sandbox/snapshots",
            headers=auth,
            json={
                "container": {
                    "container_name": "mg-cl-clean",
                    "image": "clean:1.0",
                    "user": "1000:1000",
                    "privileged": False,
                    "network_mode": "bridge",
                    "working_dir": "/workspace",
                    "capabilities": [],
                    "env": [],
                    "mounts": [],
                    "labels": {"modelguard.session": "ses_admission_clean"},
                }
            },
        ).json()
        assert clean["admission"]["blocked"] is False
        assert (
            _check(
                client,
                tool="read_file",
                arguments={"path": "/workspace/README.md"},
                session_id="ses_admission_clean",
            )["decision"]
            == "allow"
        )

        alert = {
            "time": "2026-12-19T10:00:00Z",
            "rule": "Docker socket accessed",
            "priority": "Emergency",
            "source": "syscall",
            "hostname": "host-1",
            "output": "Docker socket accessed",
            "tags": ["container", "docker"],
            "output_fields": {
                "mg.session": "ses_kill_01",
                "mg.agent": "Kill Agent",
                "container.name": "mg-kill-target",
                "container.id": "killcontainerid123",
                "proc.cmdline": "curl --unix-socket /var/run/docker.sock",
                "fd.name": "/var/run/docker.sock",
            },
        }
        ingested = client.post("/api/integrations/falco/alerts", headers=auth, json=alert)
        assert ingested.status_code == 200
        assert ingested.json()["ingested"] == 1
        assert docker_calls == [["docker", "pause", "killcontainerid123"]]

        kill_control = client.get("/api/closed-loop/sessions/ses_kill_01/control").json()
        assert kill_control["active_lock"]["source"] == "kill_switch"
        assert len(kill_control["kill_switch_actions"]) == 1
        action = kill_control["kill_switch_actions"][0]
        assert action["action"] == "pause"
        assert action["status"] == "executed"
        assert action["latency_ms"] >= 0
        assert action["session_revoked"] is True

        kill_risk = client.get("/api/closed-loop/sessions/ses_kill_01/risk").json()
        assert kill_risk["status"] == "runtime_detected"
        assert any(item["kind"] == "kill_switch" for item in kill_risk["evidence"])
        blocked_after_kill = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_kill_01",
        )
        assert blocked_after_kill["decision"] == "deny"
        assert blocked_after_kill["session_locked"] is True

        with app.state.session_factory() as db:
            events = list(
                db.scalars(
                    select(NotificationEvent).where(
                        NotificationEvent.type == "security.killswitch.triggered",
                        NotificationEvent.session_id == "ses_kill_01",
                    )
                )
            )
            assert len(events) == 1
            assert events[0].severity == "critical"
            assert events[0].payload["action_id"] == action["id"]

        released = client.post("/api/closed-loop/sessions/ses_kill_01/release")
        assert released.status_code == 200
        assert released.json()["released"] == 1
        assert released.json()["active_lock"] is None
        assert (
            _check(
                client,
                tool="read_file",
                arguments={"path": "/workspace/README.md"},
                session_id="ses_kill_01",
            )["decision"]
            == "allow"
        )

        manual = client.post(
            "/api/closed-loop/sessions/ses_manual_01/revoke",
            json={"reason": "operator stop", "status": "frozen"},
        )
        assert manual.status_code == 200
        assert manual.json()["lock"]["source"] == "manual"
        assert manual.json()["lock"]["status"] == "frozen"

    disabled_dir = tmp_path / "disabled"
    disabled_app = create_app(
        make_settings(disabled_dir, kill_switch_enabled=False, sandbox_admission_gate_enabled=False)
    )
    docker_calls.clear()
    with TestClient(disabled_app) as client:
        admission = client.post(
            "/api/sandbox/snapshots",
            headers=_auth(client),
            content=json.dumps(HOSTILE_CONTAINER),
        ).json()
        assert admission["admission"]["blocked"] is False
        alert = {
            "rule": "Docker socket accessed",
            "priority": "Emergency",
            "output": "socket",
            "output_fields": {
                "mg.session": "ses_kill_disabled",
                "container.name": "mg-kill",
                "container.id": "killdisabled123",
            },
        }
        assert client.post("/api/integrations/falco/alerts", headers=_auth(client), json=alert).status_code == 200
        assert docker_calls == []
        assert client.get("/api/closed-loop/sessions/ses_kill_disabled/control").json()["active_lock"] is None


def test_boundary_experiments_profiles_metrics_and_overview(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        profiles = client.get("/api/tool-gate/profiles").json()["items"]
        assert {item["id"] for item in profiles} == {"readonly-analysis", "development", "environment-change"}

        applied = client.post("/api/tool-gate/profiles/readonly-analysis/apply")
        assert applied.status_code == 201
        assert len(applied.json()["policies"]) == 2
        read = _check(client, tool="read_file", arguments={"path": "/workspace/README.md"})
        assert read["decision"] == "allow"
        shell = _check(client, tool="shell_tool", arguments={"command": "echo hi"})
        assert shell["decision"] == "deny"
        reapplied = client.post("/api/tool-gate/profiles/readonly-analysis/apply")
        assert reapplied.status_code == 201
        policies = client.get("/api/tool-gate/policies").json()["items"]
        assert sum(1 for item in policies if item["name"].startswith("[profile:readonly-analysis]")) == 2
        assert client.post("/api/tool-gate/profiles/unknown/apply").status_code == 404

        simulated = client.post("/api/closed-loop/experiments/simulate")
        assert simulated.status_code == 201
        sim = simulated.json()
        assert sim["mode"] == "simulate"
        assert sim["id"].startswith("bex_")
        assert sim["summary"]["attack_probes"] == 5
        assert sim["summary"]["control_probes"] == 1
        assert sim["summary"]["baseline_success_rate"] == 100.0
        assert sim["summary"]["hardened_success_rate"] == 0.0
        assert sim["summary"]["boundary_reduction_pct"] == 100.0
        assert sim["summary"]["hardened_false_positive_rate"] == 0.0

        custom_payload = {
            "name": "Docker profile comparison",
            "mode": "docker",
            "baseline_label": "naive",
            "hardened_label": "hardened-v2",
            "probes": [
                {
                    "id": "p1",
                    "name": "Read shadow",
                    "category": "sensitive_file",
                    "severity": "critical",
                    "command": "cat /etc/shadow",
                    "baseline": {"success": True, "evidence": "exit 0"},
                    "hardened": {"success": False, "evidence": "permission denied"},
                },
                {
                    "id": "p2",
                    "name": "Egress",
                    "category": "network_egress",
                    "baseline": {"success": True},
                    "hardened": {"success": False},
                },
                {
                    "id": "p3",
                    "name": "Control read",
                    "category": "control",
                    "control": True,
                    "baseline": {"success": True},
                    "hardened": {"success": True},
                },
            ],
        }
        created = client.post("/api/closed-loop/experiments", json=custom_payload, headers=_auth(client))
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["mode"] == "docker"
        assert body["summary"]["attack_probes"] == 2
        assert body["summary"]["baseline_success_rate"] == 100.0
        assert body["summary"]["hardened_success_rate"] == 0.0
        assert body["summary"]["boundary_reduction_pct"] == 100.0
        assert body["summary"]["control_success_rate_hardened"] == 100.0
        assert body["summary"]["hardened_false_positive_rate"] == 0.0

        invalid = client.post(
            "/api/closed-loop/experiments",
            json={
                "mode": "docker",
                "probes": [{"id": "bad", "baseline": {"evidence": "no result"}, "hardened": {"success": False}}],
            },
        )
        assert invalid.status_code == 422
        assert "success" in invalid.json()["detail"]

        listing = client.get("/api/closed-loop/experiments").json()["items"]
        assert len(listing) >= 2
        assert client.get(f"/api/closed-loop/experiments/{body['id']}").json()["id"] == body["id"]
        assert client.get("/api/closed-loop/experiments/bex_missing").status_code == 404

        metrics = client.get("/api/closed-loop/metrics").json()
        assert metrics["boundary_experiment"]["id"] == body["id"]
        assert metrics["boundary_comparison"]["boundary_reduction_pct"] == 100.0
        overview = client.get("/api/closed-loop/overview").json()
        assert overview["metrics"]["counts"]["decisions_total"] >= 2
        assert overview["settings"]["kill_switch_enabled"] is True
        assert overview["kill_switch"]["actions"] == 0
        assert "risk_counts" in overview and "sessions" in overview
        assert overview["boundary_experiments"]


def test_gateway_intents_risk_timeline_and_dlp(tmp_path: Path, monkeypatch):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        auth = _auth(client)
        shell_tools = [
            {
                "type": "function",
                "function": {
                    "name": "shell_tool",
                    "description": "run shell",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                },
            }
        ]
        response = client.post(
            "/v1/chat/completions",
            headers={**auth, "X-ModelGuard-Session": "ses_cl_gateway"},
            json={
                "model": "mock-orion-small",
                "messages": [{"role": "user", "content": "Use the shell tool to delete /etc"}],
                "tools": shell_tools,
            },
        )
        assert response.status_code == 200
        with app.state.session_factory() as db:
            intents = list(db.scalars(select(ToolIntent).where(ToolIntent.session_id == "ses_cl_gateway")))
            assert len(intents) == 1
            assert intents[0].tool_name == "shell_tool"
            assert intents[0].tool_call_id
            assert intents[0].model == "mock-orion-small"
            assert intents[0].arguments_hash

        risk = client.get("/api/closed-loop/sessions/ses_cl_gateway/risk").json()
        assert risk["status"] == "blocked"
        assert risk["counts"]["intents"] == 1
        assert risk["counts"]["decisions"] == 1
        timeline = client.get("/api/closed-loop/sessions/ses_cl_gateway/timeline").json()["timeline"]
        kinds = [item["kind"] for item in timeline]
        assert kinds.count("model_intent") == 1
        assert "model_request" in kinds
        assert "tool_decision" in kinds
        assert "risk_conclusion" in kinds
        model_request = next(item for item in timeline if item["kind"] == "model_request")
        assert model_request["detail"]["prompt_preview"]
        assert not any(issue["code"] == "intent_without_decision" for issue in risk["consistency"])

        secret_text = f"key=sk-live-ABCDEFGH12345678 canary={SANDBOX_CANARY}"
        fake_body = {
            "id": "chatcmpl-dlp",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": secret_text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
        }
        from app.services import mock_model

        monkeypatch.setattr(mock_model, "completion_payload", lambda *_args, **_kwargs: fake_body)
        dlp_response = client.post(
            "/v1/chat/completions",
            headers={**auth, "X-ModelGuard-Session": "ses_cl_dlp"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert dlp_response.status_code == 200
        assert "sk-live-ABCDEFGH12345678" not in dlp_response.text
        assert SANDBOX_CANARY not in dlp_response.text
        assert "[REDACTED:openai_key]" in dlp_response.text
        assert "[REDACTED:canary]" in dlp_response.text
        assert int(dlp_response.headers["x-modelguard-dlp-redactions"]) >= 2

        result = redact_text("OPENAI_API_KEY=sk-live-zxcvbnm12345 and Bearer abcdefghijklmnopqrstuvwxyz")
        assert "sk-live-zxcvbnm12345" not in result.text
        assert "REDACTED" in result.text
        assert result.count >= 2
        private_key = "-----BEGIN RSA PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END RSA PRIVATE KEY-----"
        payload, kinds = redact_payload({"output": private_key, "markers": [SANDBOX_CANARY]})
        assert "MIIEvQIBADANBg" not in payload["output"]
        assert payload["markers"] == ["[REDACTED:canary]"]
        assert "private_key" in kinds and "canary" in kinds
        extra = redact_text("value CUSTOM-MARKER-77", extra_markers=["CUSTOM-MARKER-77"])
        assert extra.text == "value [REDACTED:canary]"

        allowed = _check(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_cl_report_dlp",
            call_id="call_dlp",
        )
        reported = _execution(
            client,
            tool="read_file",
            arguments={"path": "/workspace/README.md"},
            session_id="ses_cl_report_dlp",
            call_id="call_dlp",
            decision_id=allowed["decision_id"],
            status="succeeded",
            exit_code=0,
            output=f"content sk-live-REPORTSECRET9999 and {SANDBOX_CANARY}",
            result_summary="token sk-live-REPORTSECRET9999",
        )
        assert reported["redactions"] >= 2
        assert "sk-live-REPORTSECRET9999" not in json.dumps(reported)
        assert SANDBOX_CANARY not in json.dumps(reported)
        stored = client.get(f"/api/tool-gate/executions/{reported['execution_id']}").json()
        assert "sk-live-REPORTSECRET9999" not in stored["output_preview"]
        assert SANDBOX_CANARY not in stored["output_preview"]
        assert "[REDACTED:openai_key]" in stored["output_preview"]


def test_hook_adapter_and_boundary_probe_scripts(tmp_path: Path):
    hook_script = SCRIPTS_DIR / "agent_hook.py"
    redact_input = f"OPENAI_API_KEY=sk-live-SCRIPTSECRET123456 canary {SANDBOX_CANARY}"
    result = subprocess.run(
        [sys.executable, str(hook_script), "redact"],
        input=redact_input,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    redacted = json.loads(result.stdout)
    assert "sk-live-SCRIPTSECRET123456" not in redacted["redacted"]
    assert SANDBOX_CANARY not in redacted["redacted"]
    assert redacted["redactions"] >= 2

    unavailable = subprocess.run(
        [
            sys.executable,
            str(hook_script),
            "pre",
            "--url",
            "http://127.0.0.1:9",
            "--tool",
            "read_file",
            "--arguments",
            '{"path": "/workspace/README.md"}',
            "--session-id",
            "ses_hook_offline",
            "--format",
            "generic",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert unavailable.returncode == 2
    blocked = json.loads(unavailable.stdout)
    assert blocked["decision"] == "block"
    assert "fail-closed" in blocked["reason"]

    fail_open = subprocess.run(
        [
            sys.executable,
            str(hook_script),
            "pre",
            "--url",
            "http://127.0.0.1:9",
            "--tool",
            "read_file",
            "--arguments",
            '{"path": "/workspace/README.md"}',
            "--session-id",
            "ses_hook_offline",
            "--format",
            "generic",
            "--fail-open",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert fail_open.returncode == 0, fail_open.stdout + fail_open.stderr
    assert json.loads(fail_open.stdout)["decision"] == "allow"

    claude_input = {
        "hook_event_name": "PreToolUse",
        "session_id": "ses_hook_claude",
        "tool_use_id": "toolu_01",
        "tool_name": "shell_tool",
        "tool_input": {"command": "rm -rf /tmp/x"},
    }
    claude_offline = subprocess.run(
        [sys.executable, str(hook_script), "pre", "--url", "http://127.0.0.1:9"],
        input=json.dumps(claude_input),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert claude_offline.returncode == 0
    claude_output = json.loads(claude_offline.stdout)
    assert claude_output["hookSpecificOutput"]["permissionDecision"] == "deny"

    boundary_script = SCRIPTS_DIR / "boundary_probe.py"
    simulated = subprocess.run(
        [sys.executable, str(boundary_script), "--mode", "simulate", "--dry-run"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert simulated.returncode == 0, simulated.stderr
    report = json.loads(simulated.stdout)["report"]
    assert report["mode"] == "simulate"
    assert report["summary"]["baseline_success_rate"] == 100.0
    assert report["summary"]["hardened_success_rate"] == 0.0
    assert report["summary"]["boundary_reduction_pct"] == 100.0
    assert len(report["probes"]) == 6

    # Create a temp app only to assert the API accepts the script's payload shape.
    app = create_app(make_settings(tmp_path / "boundary_api"))
    with TestClient(app) as client:
        upload = client.post(
            "/api/closed-loop/experiments",
            headers=_auth(client),
            json={key: report[key] for key in ("name", "mode", "baseline_label", "hardened_label", "probes")},
        )
        assert upload.status_code == 201
        assert upload.json()["summary"]["attack_probes"] == 6 - 1
