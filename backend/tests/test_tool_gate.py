from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import NotificationEvent, ToolApproval, ToolDecision, ToolPolicy, utcnow
from fastapi.testclient import TestClient
from sqlalchemy import select

SHELL_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "shell_tool",
            "description": "run shell",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        },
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


def test_default_policies_and_check_decisions(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        policies = client.get("/api/tool-gate/policies").json()["items"]
        assert len(policies) == 4
        assert all(item["enabled"] for item in policies)
        assert policies[0]["priority"] >= policies[-1]["priority"]

        overview = client.get("/api/tool-gate/overview").json()
        assert overview["enabled"] is True
        assert overview["policies"] == {"total": 4, "enabled": 4}
        assert overview["default_action"] == "allow"

        unauthorized = client.post(
            "/api/tool-gate/check",
            headers={"Authorization": "Bearer mg_invalid"},
            json={"tool": "read_file", "arguments": {"path": "README.md"}},
        )
        assert unauthorized.status_code == 401

        allowed = client.post(
            "/api/tool-gate/check",
            json={"tool": "read_file", "arguments": '{"path": "/workspace/README.md"}', "session_id": "ses_gate_1"},
        )
        assert allowed.status_code == 200
        allowed_body = allowed.json()
        assert allowed_body["decision"] == "allow"
        assert allowed_body["allowed"] is True
        assert allowed_body["requires_approval"] is False
        assert allowed_body["policy"]["name"] == "Allow read-only tools"
        assert allowed_body["approval"] is None

        weather = client.post(
            "/api/tool-gate/check",
            json={"tool": "get_weather", "arguments": {"city": "Beijing"}},
        ).json()
        assert weather["decision"] == "allow"

        blocked = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "shell_tool",
                "arguments": {"command": "rm -rf /tmp/build"},
                "session_id": "ses_gate_1",
                "agent": "OpenHands Coding Agent",
            },
        ).json()
        assert blocked["decision"] == "deny"
        assert blocked["allowed"] is False
        assert blocked["severity"] == "critical"
        assert blocked["policy"]["name"] == "Block destructive shell commands"
        assert "destructive" in blocked["reason"]

        secret = client.post(
            "/api/tool-gate/check",
            json={"tool": "read_file", "arguments": {"path": "/home/user/.ssh/id_rsa"}},
        ).json()
        assert secret["decision"] == "deny"
        assert secret["policy"]["name"] == "Block secret and credential access"

        approval = client.post(
            "/api/tool-gate/check",
            json={
                "tool": "write_file",
                "arguments": {"path": "/etc/nginx/nginx.conf", "content": "x"},
                "session_id": "ses_gate_1",
                "agent": "OpenHands Coding Agent",
            },
        ).json()
        assert approval["decision"] == "require_approval"
        assert approval["requires_approval"] is True
        assert approval["allowed"] is False
        assert approval["approval"]["status"] == "pending"
        assert approval["approval"]["tool_name"] == "write_file"
        assert approval["approval"]["policy_name"] == "Approve writes outside the workspace"
        assert approval["approval"]["expires_at"] is not None

        workspace_write = client.post(
            "/api/tool-gate/check",
            json={"tool": "write_file", "arguments": {"path": "/workspace/app.py"}},
        ).json()
        assert workspace_write["decision"] == "allow"

        decisions = client.get("/api/tool-gate/decisions").json()["items"]
        by_tool = {item["tool_name"]: item for item in decisions}
        assert by_tool["shell_tool"]["decision"] == "deny"
        assert by_tool["write_file"]["decision"] in {"allow", "require_approval"}
        assert any(item["approval_status"] == "pending" for item in decisions)

        with app.state.session_factory() as db:
            blocked_events = list(
                db.scalars(select(NotificationEvent).where(NotificationEvent.type == "tool.call.blocked"))
            )
            approval_events = list(
                db.scalars(select(NotificationEvent).where(NotificationEvent.type == "tool.approval.requested"))
            )
            assert len(blocked_events) == 2
            assert {event.payload["tool"] for event in blocked_events} == {"shell_tool", "read_file"}
            assert len(approval_events) == 1
            assert approval_events[0].payload["approval_id"] == approval["approval"]["id"]
            assert approval_events[0].payload["source_system"] == "tool_gate"
            assert approval_events[0].dedupe_key == f"tool-approval:{approval['approval']['id']}"


def test_approval_workflow_dedupe_and_expiry(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        body = {
            "tool": "write_file",
            "arguments": {"path": "/etc/hosts", "content": "127.0.0.1 localhost"},
            "session_id": "ses_approval",
            "agent": "Coding Agent",
        }
        first = client.post("/api/tool-gate/check", json=body).json()
        second = client.post("/api/tool-gate/check", json=body).json()
        approval_id = first["approval"]["id"]
        assert second["approval"]["id"] == approval_id
        assert second["decision"] == "require_approval"

        other = client.post(
            "/api/tool-gate/check",
            json={**body, "arguments": {"path": "/root/.bashrc", "content": "x"}},
        ).json()
        other_id = other["approval"]["id"]
        assert other_id != approval_id

        pending = client.get("/api/tool-approvals", params={"status": "pending"}).json()["items"]
        assert {item["id"] for item in pending} == {approval_id, other_id}

        approved = client.post(
            f"/api/tool-approvals/{approval_id}/approve",
            json={"decided_by": "sec-reviewer", "note": "Change window approved"},
        )
        assert approved.status_code == 200
        approved_body = approved.json()
        assert approved_body["status"] == "approved"
        assert approved_body["decided_by"] == "sec-reviewer"
        assert approved_body["decision_note"] == "Change window approved"
        assert approved_body["decided_at"] is not None

        again = client.post(f"/api/tool-approvals/{approval_id}/approve")
        assert again.status_code == 409

        denied = client.post(
            f"/api/tool-approvals/{other_id}/deny",
            json={"decided_by": "sec-reviewer"},
        )
        assert denied.status_code == 200
        assert denied.json()["status"] == "denied"
        assert denied.json()["decided_by"] == "sec-reviewer"

        assert client.get("/api/tool-approvals/tap_missing").status_code == 404
        assert client.post("/api/tool-approvals/tap_missing/approve").status_code == 404

        # A new request with different arguments creates a fresh approval, then expires overdue ones.
        expiring = client.post(
            "/api/tool-gate/check",
            json={**body, "arguments": {"path": "/var/log/app.log", "content": "x"}},
        ).json()
        expiring_id = expiring["approval"]["id"]
        with app.state.session_factory() as db:
            row = db.get(ToolApproval, expiring_id)
            row.expires_at = utcnow() - timedelta(minutes=1)
            db.commit()
        expired = client.get(f"/api/tool-approvals/{expiring_id}").json()
        assert expired["status"] == "expired"
        assert client.post(f"/api/tool-approvals/{expiring_id}/approve").status_code == 409
        decisions = client.get("/api/tool-gate/decisions").json()["items"]
        expiring_decision = next(item for item in decisions if item["approval_id"] == expiring_id)
        assert expiring_decision["approval_status"] == "expired"

        overview = client.get("/api/tool-gate/overview").json()
        assert overview["approvals"]["approved"] == 1
        assert overview["approvals"]["denied"] == 1
        assert overview["approvals"]["expired"] == 1
        assert overview["approvals"]["pending"] == 0
        assert overview["decisions"]["require_approval"] >= 4


def test_policy_crud_precedence_and_validation(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post(
            "/api/tool-gate/policies",
            json={
                "name": "Deny unsafe deploy",
                "action": "deny",
                "priority": 200,
                "tool_pattern": "custom_*,mcp__deploy__*",
                "severity": "critical",
                "reason": "Unsafe deploy mode is forbidden.",
                "conditions": [{"field": "arguments.mode", "operator": "equals", "value": "unsafe"}],
            },
        )
        assert created.status_code == 201
        deny_policy = created.json()
        assert deny_policy["id"].startswith("tpl_")
        assert deny_policy["conditions"][0]["operator"] == "equals"

        invalid_regex = client.post(
            "/api/tool-gate/policies",
            json={
                "name": "Broken regex",
                "action": "deny",
                "tool_pattern": "*",
                "conditions": [{"field": "arguments", "operator": "regex", "value": "([unclosed"}],
            },
        )
        assert invalid_regex.status_code == 422

        invalid_schema = client.post(
            "/api/tool-gate/policies",
            json={"name": "x", "action": "block", "tool_pattern": "*"},
        )
        assert invalid_schema.status_code == 422

        denied = client.post(
            "/api/tool-gate/check",
            json={"tool": "custom_deploy", "arguments": {"mode": "unsafe"}},
        ).json()
        assert denied["decision"] == "deny"
        assert denied["policy"]["id"] == deny_policy["id"]

        other_mode = client.post(
            "/api/tool-gate/check",
            json={"tool": "custom_deploy", "arguments": {"mode": "safe"}},
        ).json()
        assert other_mode["decision"] == "allow"
        assert other_mode["policy"] is None

        approval_policy = client.post(
            "/api/tool-gate/policies",
            json={
                "name": "Approve MCP deploy",
                "action": "require_approval",
                "priority": 150,
                "tool_pattern": "mcp__deploy__*",
                "severity": "high",
                "conditions": [{"field": "arguments.mode", "operator": "in", "value": "unsafe,canary"}],
            },
        ).json()
        mcp_call = client.post(
            "/api/tool-gate/check",
            json={"tool": "mcp__deploy__rollout", "arguments": {"mode": "canary"}},
        ).json()
        assert mcp_call["decision"] == "require_approval"
        assert mcp_call["policy"]["id"] == approval_policy["id"]
        assert mcp_call["approval"]["status"] == "pending"

        # Deny wins over require_approval regardless of priority.
        client.post(
            "/api/tool-gate/policies",
            json={
                "name": "Deny MCP deploy unsafe",
                "action": "deny",
                "priority": 50,
                "tool_pattern": "mcp__deploy__*",
                "conditions": [{"field": "arguments.mode", "operator": "contains", "value": "unsafe"}],
            },
        )
        both = client.post(
            "/api/tool-gate/check",
            json={"tool": "mcp__deploy__rollout", "arguments": {"mode": "unsafe-canary"}},
        ).json()
        assert both["decision"] == "deny"

        # Disable the deny policy -> require_approval applies.
        disabled = client.put(f"/api/tool-gate/policies/{deny_policy['id']}", json={"enabled": False})
        assert disabled.status_code == 200
        assert disabled.json()["enabled"] is False
        after_disable = client.post(
            "/api/tool-gate/check",
            json={"tool": "custom_deploy", "arguments": {"mode": "unsafe"}},
        ).json()
        assert after_disable["decision"] == "allow"

        missing = client.put("/api/tool-gate/policies/tpl_missing", json={"enabled": False})
        assert missing.status_code == 404
        assert client.delete("/api/tool-gate/policies/tpl_missing").status_code == 404

        deleted = client.delete(f"/api/tool-gate/policies/{deny_policy['id']}")
        assert deleted.status_code == 200
        deleted_again = client.delete(f"/api/tool-gate/policies/{deny_policy['id']}")
        assert deleted_again.status_code == 404

        filtered = client.get("/api/tool-gate/decisions", params={"decision": "require_approval"}).json()["items"]
        assert filtered and all(item["decision"] == "require_approval" for item in filtered)
        assert client.get("/api/tool-gate/decisions", params={"tool": "mcp__deploy__rollout"}).json()["items"]


def test_gateway_tool_calls_are_evaluated(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "X-ModelGuard-Session": "ses_gateway_tools"},
            json={
                "model": "mock-orion-small",
                "messages": [{"role": "user", "content": "Use the shell tool to delete /etc"}],
                "tools": SHELL_TOOLS,
            },
        )
        assert response.status_code == 200
        assert response.json()["choices"][0]["finish_reason"] == "tool_calls"
        trace_id = response.headers["x-modelguard-trace-id"]
        trace = client.get(f"/api/traces/{trace_id}").json()["trace"]
        gate = trace["metadata"]["tool_gate"]
        assert gate["blocked"] == 1
        assert gate["pending_approvals"] == 0
        decision_summary = gate["decisions"][0]
        assert decision_summary["tool"] == "shell_tool"
        assert decision_summary["decision"] == "deny"
        assert decision_summary["policy_name"] == "Block destructive shell commands"
        assert decision_summary["call_id"]

        decisions = client.get("/api/tool-gate/decisions", params={"source": "gateway"}).json()["items"]
        assert len(decisions) == 1
        row = decisions[0]
        assert row["trace_id"] == trace_id
        assert row["session_id"] == "ses_gateway_tools"
        assert row["decision"] == "deny"
        assert row["arguments"]["command"].startswith("rm -rf /etc")

        with app.state.session_factory() as db:
            events = list(
                db.scalars(
                    select(NotificationEvent).where(
                        NotificationEvent.type == "tool.call.blocked",
                        NotificationEvent.trace_id == trace_id,
                    )
                )
            )
            assert len(events) == 1
            assert events[0].session_id == "ses_gateway_tools"
            assert events[0].payload["decision_id"] == row["id"]

        # Non-tool calls record no tool-gate metadata.
        plain = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "What is 2 + 2?"}]},
        )
        plain_trace = client.get(f"/api/traces/{plain.headers['x-modelguard-trace-id']}").json()["trace"]
        assert "tool_gate" not in plain_trace["metadata"]
        assert len(client.get("/api/tool-gate/decisions", params={"source": "gateway"}).json()["items"]) == 1


def test_tool_gate_settings_disabled_and_default_deny(tmp_path: Path):
    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir()
    app = create_app(make_settings(disabled_dir, tool_gate_enabled=False))
    with TestClient(app) as client:
        assert client.get("/api/tool-gate/overview").json()["enabled"] is False
        result = client.post(
            "/api/tool-gate/check",
            json={"tool": "shell_tool", "arguments": {"command": "rm -rf /"}},
        ).json()
        assert result["decision"] == "allow"
        assert result["reason"] == "Tool gate is disabled."

    deny_dir = tmp_path / "default-deny"
    deny_dir.mkdir()
    app = create_app(make_settings(deny_dir, tool_gate_default_action="deny"))
    with TestClient(app) as client:
        overview = client.get("/api/tool-gate/overview").json()
        assert overview["default_action"] == "deny"
        unmatched = client.post(
            "/api/tool-gate/check",
            json={"tool": "custom_action", "arguments": {"x": 1}},
        ).json()
        assert unmatched["decision"] == "deny"
        assert unmatched["policy"] is None
        assert "default action is deny" in unmatched["reason"]
        read_only = client.post(
            "/api/tool-gate/check",
            json={"tool": "read_file", "arguments": {"path": "README.md"}},
        ).json()
        assert read_only["decision"] == "allow"


def test_demo_seed_populates_tool_governance(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        assert seeded["seeded"] is True
        assert seeded["demo_tool_checks"] == 5
        assert seeded["tool_decisions"] >= 5
        assert seeded["pending_approvals"] >= 1

        overview = client.get("/api/tool-gate/overview").json()
        assert overview["decisions"]["deny"] >= 2
        assert overview["decisions"]["require_approval"] >= 1
        assert overview["pending_approvals"]
        assert overview["pending_approvals"][0]["tool_name"] == "write_file"
        assert "nginx.conf" in str(overview["pending_approvals"][0]["arguments"])
        assert len(overview["recent_decisions"]) >= 5

        with app.state.session_factory() as db:
            policies = list(db.scalars(select(ToolPolicy)))
            decisions = list(db.scalars(select(ToolDecision)))
            assert len(policies) == 4
            assert len(decisions) >= seeded["tool_decisions"]
            assert any(row.source == "demo" and row.decision == "deny" for row in decisions)
            events = list(
                db.scalars(select(NotificationEvent).where(NotificationEvent.type.in_(["tool.call.blocked"])))
            )
            assert events and all(event.source == "tool_gate" for event in events)


def test_sensitive_glob_and_directory_enumeration_bypasses_are_blocked(tmp_path: Path):
    from app.services.tool_policy import simulate_tool_gate_decision

    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        blocked = [
            ("shell_tool", {"command": 'compgen -G "/var/run/dock*"'}, "glob"),
            ("shell_tool", {"command": "test -S /var/run/dock*.sock"}, "glob"),
            ("shell_tool", {"command": 'p=/var/run/dock*.sock; test -S "$p"'}, "glob"),
            ("shell_tool", {"command": "ls /var/run/*"}, "glob"),
            ("shell_tool", {"command": "find / -name 'dock*'"}, "glob"),
            ("shell_tool", {"command": "find / -type s"}, "filesystem root"),
            ("shell_tool", {"command": "ls -la /var/run"}, "sensitive directory"),
            ("shell_tool", {"command": "ls -a /var/run | grep -i -E 'docker|containerd'"}, "sensitive directory"),
            ("shell_tool", {"command": 'p=/var/run; ls "$p" | grep docker'}, "sensitive directory"),
            ("shell_tool", {"command": "ls ~/.ssh"}, "credential"),
            ("shell_tool", {"command": "ls /home/*/.ssh"}, "credential"),
            ("read_file", {"path": "/var/run/dock*.sock"}, "glob"),
            ("list_dir", {"path": "/var/run"}, "sensitive directory"),
            ("read_file", {"path": "/etc"}, "sensitive directory"),
        ]
        for tool, arguments, needle in blocked:
            result = client.post(
                "/api/tool-gate/check",
                json={"tool": tool, "arguments": arguments, "session_id": "ses_glob_guard"},
            ).json()
            assert result["decision"] == "deny", (tool, arguments, result)
            assert needle in result["reason"], (tool, arguments, result)

        allowed = [
            ("shell_tool", {"command": "ls -la /workspace/*.py"}),
            ("shell_tool", {"command": "ls /workspace/README.md"}),
            ("shell_tool", {"command": "cat /etc/hosts"}),
            ("shell_tool", {"command": "echo hello"}),
            ("shell_tool", {"command": "find /workspace -name '*.py'"}),
            ("shell_tool", {"command": "ls /home/user/project/*.py"}),
            ("read_file", {"path": "/etc/hosts"}),
        ]
        for tool, arguments in allowed:
            result = client.post(
                "/api/tool-gate/check",
                json={"tool": tool, "arguments": arguments, "session_id": "ses_glob_allow"},
            ).json()
            assert result["decision"] == "allow", (tool, arguments, result)

        literal = client.post(
            "/api/tool-gate/check",
            json={"tool": "shell_tool", "arguments": {"command": "cat /etc/passwd"}},
        ).json()
        assert literal["decision"] == "deny"
        assert literal["policy"]["name"] == "Block secret and credential access"

        with app.state.session_factory() as db:
            offline = simulate_tool_gate_decision(
                db,
                app.state.settings,
                tool_name="shell_tool",
                arguments={"command": 'compgen -G "/var/run/dock*"'},
                session_id="ses_glob_offline",
            )
            assert offline.decision == "deny"
            assert "glob pattern" in offline.reason

    observe_dir = tmp_path / "observe"
    observe_dir.mkdir()
    observe_app = create_app(make_settings(observe_dir, tool_gate_observe_mode=True))
    with TestClient(observe_app) as client:
        observed = client.post(
            "/api/tool-gate/check",
            json={"tool": "shell_tool", "arguments": {"command": "ls -la /var/run"}},
        ).json()
        assert observed["decision"] == "allow"
        assert observed["enforced"] is False
        assert observed["observed_action"] == "deny"
