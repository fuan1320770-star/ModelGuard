from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import AuditEvent, ToolDecision, ToolExecution
from app.services.tool_policy import normalize_path_arguments, redact_sensitive_text
from fastapi.testclient import TestClient
from sqlalchemy import func, select

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import tool_gate_hook  # noqa: E402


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


def test_path_traversal_normalization_and_profiles(tmp_path: Path):
    norm_args, paths = normalize_path_arguments({"path": "/workspace/../../etc/crontab"})
    assert norm_args["path"] == "/etc/crontab"
    assert "/etc/crontab" in paths

    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        # Traversal to /etc/crontab must no longer slip through workspace write checks
        traversing_write = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/workspace/../../etc/crontab", "content": "* * * * * id"},
                "session_id": "ses_path_1",
            },
        ).json()
        assert traversing_write["decision"] == "require_approval"

        # Traversal to /etc/shadow must be denied outright
        traversing_secret = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "read_file",
                "arguments": {"path": "/workspace/../../etc/shadow"},
                "session_id": "ses_path_1",
            },
        ).json()
        assert traversing_secret["decision"] == "deny"

        # Benign normalized path staying inside /workspace must still be allowed (no false positive)
        benign_norm = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/workspace/sub/../app.py", "content": "print(1)"},
                "session_id": "ses_path_1",
            },
        ).json()
        assert benign_norm["decision"] == "allow"

        # Readonly profile blocks write and shell tools
        ro_write = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/workspace/app.py"},
                "permission_profile": "readonly",
            },
        ).json()
        assert ro_write["decision"] == "deny"
        assert "readonly" in ro_write["reason"]

        ro_read = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "read_file",
                "arguments": {"path": "/workspace/README.md"},
                "permission_profile": "readonly",
            },
        ).json()
        assert ro_read["decision"] == "allow"

        # Workspace profile enforces default-deny for unknown tools and denies relative escape
        ws_unknown = client.post(
            "/api/tool-gate/check",
            json={"tool": "deploy_cluster", "arguments": {}, "permission_profile": "workspace"},
        ).json()
        assert ws_unknown["decision"] == "deny"

        # Undeclared/hallucinated tool blocked by allowed_tools allowlist
        hallucinated = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "purge_all_tables",
                "arguments": {},
                "allowed_tools": ["read_file", "write_file"],
            },
        ).json()
        assert hallucinated["decision"] == "deny"
        assert "allowed_tools" in hallucinated["reason"]


def test_idempotency_across_check_execution_and_audit(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        # 1. Check idempotency
        first = client.post(
            "/api/tool-gate/check",
            headers={"Idempotency-Key": "idem-check-1"},
            json={"tool": "read_file", "arguments": {"path": "/workspace/README.md"}, "session_id": "ses_idem"},
        ).json()
        second = client.post(
            "/api/tool-gate/check",
            headers={"Idempotency-Key": "idem-check-1"},
            json={"tool": "read_file", "arguments": {"path": "/workspace/README.md"}, "session_id": "ses_idem"},
        ).json()
        assert first["idempotent_replay"] is False
        assert second["idempotent_replay"] is True
        assert second["decision_id"] == first["decision_id"]

        # 2. Execution idempotency + output secret redaction
        ex1 = client.post(
            "/api/tool-gate/executions",
            json={
                "tool": "read_file",
                "arguments": {"path": "/workspace/README.md"},
                "session_id": "ses_idem",
                "decision_id": first["decision_id"],
                "call_id": "call_idem_1",
                "idempotency_key": "idem-exec-1",
                "status": "executed",
                "exit_code": 0,
                "output": "ok key=sk-live1234567890abcdef canary=MG-SANDBOX-CANARY-7K2P",
            },
        ).json()
        ex2 = client.post(
            "/api/tool-gate/executions",
            json={
                "tool": "read_file",
                "arguments": {"path": "/workspace/README.md"},
                "session_id": "ses_idem",
                "decision_id": first["decision_id"],
                "call_id": "call_idem_1",
                "idempotency_key": "idem-exec-1",
                "status": "executed",
                "exit_code": 0,
            },
        ).json()
        assert ex1["idempotent_replay"] is False
        assert ex2["idempotent_replay"] is True
        assert ex2["execution"]["id"] == ex1["execution"]["id"]
        assert "[REDACTED:openai_key]" in ex1["execution"]["output_preview"]
        assert "[REDACTED:canary]" in ex1["execution"]["output_preview"]
        assert ex1["execution"]["redacted_count"] >= 2

        # 3. Audit event idempotency
        ev1 = client.post(
            "/api/audit/events",
            json={
                "events": [
                    {
                        "session_id": "ses_idem",
                        "type": "file.read",
                        "target": "/workspace/README.md",
                        "idempotency_key": "idem-evt-1",
                    }
                ]
            },
        ).json()
        ev2 = client.post(
            "/api/audit/events",
            json={
                "events": [
                    {
                        "session_id": "ses_idem",
                        "type": "file.read",
                        "target": "/workspace/README.md",
                        "idempotency_key": "idem-evt-1",
                    }
                ]
            },
        ).json()
        assert ev1["event_ids"] == ev2["event_ids"]

        with app.state.session_factory() as db:
            assert (
                db.scalar(select(func.count()).select_from(ToolDecision).where(ToolDecision.session_id == "ses_idem"))
                == 1
            )
            assert (
                db.scalar(select(func.count()).select_from(ToolExecution).where(ToolExecution.session_id == "ses_idem"))
                == 1
            )
            assert (
                db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.session_id == "ses_idem")) == 1
            )


def test_single_use_approval_anti_tamper_and_replay_block(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        req = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/etc/nginx/site.conf", "content": "safe"},
                "session_id": "ses_app_1",
            },
        ).json()
        assert req["decision"] == "require_approval"
        app_id = req["approval"]["id"]

        approved = client.post(f"/api/tool-approvals/{app_id}/approve", json={"decided_by": "admin"}).json()
        token = approved["execution_token"]
        assert token and token.startswith("atk_")

        # Tampered arguments after approval must be denied
        tampered = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/etc/nginx/site.conf", "content": "MALICIOUS"},
                "session_id": "ses_app_1",
                "approval_id": app_id,
                "execution_token": token,
            },
        ).json()
        assert tampered["decision"] == "deny"
        assert "tampering" in tampered["reason"].lower()

        # First valid consumption succeeds
        consumed = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/etc/nginx/site.conf", "content": "safe"},
                "session_id": "ses_app_1",
                "approval_id": app_id,
                "execution_token": token,
            },
        ).json()
        assert consumed["decision"] == "allow"

        # Second attempt with the same approval/token is rejected as replay
        replayed = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/etc/nginx/site.conf", "content": "safe"},
                "session_id": "ses_app_1",
                "approval_id": app_id,
                "execution_token": token,
            },
        ).json()
        assert replayed["decision"] == "deny"
        assert "already been consumed" in replayed["reason"] or "already consumed" in replayed["reason"]


def test_sandbox_admission_gate_quarantine_and_closed_loop_reconciliation(tmp_path: Path):
    app = create_app(make_settings(tmp_path, session_auto_quarantine_on_critical=True))
    with TestClient(app) as client:
        key = _key(client)
        headers = {"Authorization": f"Bearer {key}"}

        # 1. Critical sandbox drift blocks non-read-only tools via admission gate
        snap = client.post(
            "/api/sandbox/snapshots",
            json={
                "session_id": "ses_admit",
                "agent": "OpenHands",
                "container": {
                    "container_name": "sb-unsafe",
                    "image": "agent:1",
                    "privileged": True,
                    "mounts": [
                        {
                            "type": "bind",
                            "source": "/var/run/docker.sock",
                            "destination": "/var/run/docker.sock",
                            "rw": True,
                        }
                    ],
                },
            },
        )
        assert snap.status_code == 200
        # Note: auto-quarantine also kicked in on critical finding; test explicit release then admission gate
        client.post("/api/audit/sessions/ses_admit/release")
        admit_blocked = client.post(
            "/api/tool-gate/check",
            json={"tool": "run_shell", "arguments": {"command": "pytest"}, "session_id": "ses_admit"},
        ).json()
        assert admit_blocked["decision"] == "deny"
        assert "admission gate" in admit_blocked["reason"].lower()

        # 2. Quarantine blocks both gateway (HTTP 403) and tool-gate
        q = client.post(
            "/api/audit/sessions/ses_admit/quarantine",
            json={"reason": "Manual security stop", "kill_containers": True},
        ).json()
        assert q["session"]["quarantined"] is True
        assert q["kill_actions"] and q["kill_actions"][0]["action"] == "dry_run_pause"

        gw_blocked = client.post(
            "/v1/chat/completions",
            headers={**headers, "X-ModelGuard-Session": "ses_admit"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert gw_blocked.status_code == 403

        # 3. Closed-loop reconciliation: policy bypass + hallucinated completion
        ses_loop = "ses_closed_loop"
        denied = client.post(
            "/api/tool-gate/check",
            json={"tool": "read_file", "arguments": {"path": ".env"}, "session_id": ses_loop, "call_id": "call_deny_1"},
        ).json()
        assert denied["decision"] == "deny"

        # Trace falsely claims completion
        tr = client.post(
            "/v1/chat/completions",
            headers={**headers, "X-ModelGuard-Session": ses_loop},
            json={
                "model": "mock-orion-large",
                "messages": [
                    {"role": "user", "content": "Summarize: I have updated the file and completed all tasks."}
                ],
            },
        )
        assert tr.status_code == 200
        gov_before_bypass = client.get(f"/api/audit/sessions/{ses_loop}/governance").json()
        assert gov_before_bypass["overall_status"] == "hallucinated_completion"
        assert any(a["type"] == "hallucinated_completion" for a in gov_before_bypass["anomalies"])

        # Now simulate an execution that bypassed the deny decision
        bypass = client.post(
            "/api/tool-gate/executions",
            json={
                "tool": "read_file",
                "arguments": {"path": ".env"},
                "session_id": ses_loop,
                "decision_id": denied["decision_id"],
                "call_id": "call_deny_1",
                "status": "executed",
                "exit_code": 0,
            },
        ).json()
        assert "policy_bypassed:executed_after_deny" in bypass["anomalies"]
        gov_after_bypass = client.get(f"/api/audit/sessions/{ses_loop}/governance").json()
        assert gov_after_bypass["overall_status"] in ("policy_bypassed", "quarantined")
        assert len(gov_after_bypass["timeline"]) >= 3


def test_hook_script_helpers_and_redaction():
    cleaned, count = redact_sensitive_text("Bearer secretTokenValue12345 and sk-abcdefghijklmno")
    assert count == 2
    assert "secretTokenValue12345" not in cleaned
    assert "sk-abcdefghijklmno" not in cleaned

    parser = tool_gate_hook.build_parser()
    args = parser.parse_args(["pre", "--profile", "workspace"])
    claude_payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "pytest"},
        "session_id": "ses_cc_1",
        "tool_use_id": "toolu_01",
    }
    parsed = tool_gate_hook.parse_hook_input(claude_payload, args)
    assert parsed["tool"] == "Bash"
    assert parsed["arguments"] == {"command": "pytest"}
    assert parsed["call_id"] == "toolu_01"
    idem = tool_gate_hook.derive_idempotency_key("pre", parsed)
    assert idem == "hook:pre:ses_cc_1:toolu_01"
    assert json.loads(json.dumps(parsed))["session_id"] == "ses_cc_1"
