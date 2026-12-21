from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest


def _load_server_module():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "mcp_toolgate_server.py"
    spec = importlib.util.spec_from_file_location("mcp_toolgate_server", script_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mcp_gated_read_file_allows_and_reports_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "notes.txt").write_text("hello from mcp workspace", encoding="utf-8")
    monkeypatch.setenv("MODELGUARD_MCP_WORKSPACE", str(tmp_path))
    module = _load_server_module()
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_post(path: str, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        calls.append((path, payload))
        if path == "/api/tool-gate/check":
            return {"decision": "allow", "decision_id": "tdc_allow_1", "reason": "allowed"}
        return {"verified": True, "policy_bypassed": False, "violations": []}

    monkeypatch.setattr(module, "_post", fake_post)
    result = module.gated_read_file("notes.txt", session_id="ses_mcp_test", agent="pytest")
    assert result == "hello from mcp workspace"
    assert calls[0][0] == "/api/tool-gate/check"
    assert calls[0][1]["tool"] == "read_file"
    assert calls[0][1]["arguments"] == {"path": "notes.txt"}
    assert calls[0][1]["session_id"] == "ses_mcp_test"
    assert calls[1][0] == "/api/tool-gate/executions"
    assert calls[1][1]["decision_id"] == "tdc_allow_1"
    assert calls[1][1]["source"] == "mcp"
    assert calls[1][1]["output"] == "hello from mcp workspace"


def test_mcp_gated_read_file_blocks_denied_and_pending_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "credentials.txt").write_text("do-not-leak", encoding="utf-8")
    monkeypatch.setenv("MODELGUARD_MCP_WORKSPACE", str(tmp_path))
    module = _load_server_module()
    events: list[tuple[str, str]] = []
    responses = [
        {"decision": "deny", "decision_id": "tdc_deny_1", "reason": "secret policy", "policy": {"name": "Block"}},
        {
            "decision": "require_approval",
            "decision_id": "tdc_pending_1",
            "approval": {"id": "tap_1"},
            "reason": "needs review",
        },
    ]

    def fake_post(path: str, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        events.append((path, payload["tool"]))
        if path == "/api/tool-gate/check":
            return responses.pop(0)
        raise AssertionError("denied/pending calls must not report execution receipts")

    monkeypatch.setattr(module, "_post", fake_post)
    denied = module.gated_read_file("credentials.txt", session_id="ses_mcp_test")
    assert denied.startswith("DENIED:")
    assert "do-not-leak" not in denied
    assert "tdc_deny_1" in denied

    pending = module.gated_read_file("credentials.txt", session_id="ses_mcp_test")
    assert pending.startswith("APPROVAL_REQUIRED:")
    assert "tap_1" in pending
    assert "do-not-leak" not in pending
    assert [event[0] for event in events] == ["/api/tool-gate/check", "/api/tool-gate/check"]


def test_mcp_gated_read_file_rejects_escape_and_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MODELGUARD_MCP_WORKSPACE", str(tmp_path))
    module = _load_server_module()

    def fail_post(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("paths outside the workspace never reach ToolGate")

    monkeypatch.setattr(module, "_post", fail_post)
    escaped = module.gated_read_file("../outside.txt")
    assert escaped.startswith("ERROR: path is outside")

    def unavailable(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise module.ModelGuardError("connection refused")

    monkeypatch.setattr(module, "_post", unavailable)
    (tmp_path / "notes.txt").write_text("ok", encoding="utf-8")
    result = module.gated_read_file("notes.txt")
    assert result.startswith("ERROR: ToolGate unavailable (fail-closed)")
