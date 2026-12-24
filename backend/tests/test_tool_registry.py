"""Phase 2: canonical tool registry shared by executors, evidence classification and metrics."""

from __future__ import annotations

from app.services.tool_registry import (
    ALL_TOOL_NAMES,
    REAL_TOOL_NAMES,
    WORKSPACE_REAL_TOOLS,
    aliases_for,
    canonical_tool_name,
    is_real_tool,
)


def test_registry_aliases_map_to_canonical_names():
    assert canonical_tool_name("read_file") == "read_file"
    assert canonical_tool_name("write") == "write_file"
    assert canonical_tool_name("edit_file") == "write_file"
    assert canonical_tool_name("run_shell") == "shell_tool"
    assert canonical_tool_name("Shell") == "shell_tool"
    assert canonical_tool_name("weather") == "get_weather"
    assert canonical_tool_name("http_post") == "http_post"
    # Unknown tools stay untouched (lowercased) so the executors can report them as unsupported.
    assert canonical_tool_name("new_tool") == "new_tool"
    assert canonical_tool_name("  ") == ""


def test_registry_real_tool_classification_matches_evidence_semantics():
    assert {"read_file", "write_file", "shell_tool"} == REAL_TOOL_NAMES
    assert {
        "read_file",
        "write_file",
        "write",
        "edit_file",
        "shell_tool",
        "run_shell",
        "shell",
    } == WORKSPACE_REAL_TOOLS
    assert is_real_tool("read_file") is True
    assert is_real_tool("edit_file") is True
    assert is_real_tool("run_shell") is True
    assert is_real_tool("get_weather") is False
    assert is_real_tool("http_post") is False
    assert is_real_tool("unknown_tool") is False
    assert "write" in aliases_for("write_file")
    assert aliases_for("get_weather") == ("weather",)
    assert aliases_for("missing") == ()
    assert frozenset(WORKSPACE_REAL_TOOLS | {"get_weather", "weather", "http_post"}) == ALL_TOOL_NAMES


def test_registry_drives_simulated_and_local_executors(monkeypatch):
    from app.services.agent_executor import LocalWorkspaceToolExecutor, SimulatedToolExecutor
    from app.services.eval_metrics import _call_evidence

    sim = SimulatedToolExecutor({})
    # Aliases resolve through the shared registry.
    payload, error = sim.execute("edit_file", {"path": "/workspace/a.txt", "content": "x"})
    assert error is None and payload["written"] is True
    assert sim.execute("read_file", {"path": "/workspace/a.txt"})[0]["content"] == "x"
    payload, error = sim.execute("shell", {"command": "echo hi"})
    assert error is None and payload["exit_code"] == 0
    assert sim.execute("weather", {"city": "Beijing"})[0]["city"] == "Beijing"

    # Unknown tools keep their legacy fallback in both executors.
    unknown_sim = sim.execute("new_tool", {"x": 1})
    assert unknown_sim[1] is None and unknown_sim[0]["tool"] == "new_tool"

    workspace = LocalWorkspaceToolExecutor({}, None)
    try:
        payload, error = workspace.execute("edit_file", {"path": "notes.txt", "content": "hello"})
        assert error is None and payload["workspace"] is True
        assert workspace.execute("cat_missing_tool", {}) == (
            None,
            "tool 'cat_missing_tool' is not supported in trial workspace executor",
        )
        assert workspace.execute("http_post", {"url": "https://x"}) == (
            None,
            "network tools are disabled in trial workspace executor",
        )
        assert workspace.evidence_for("run_shell") == "workspace_execution"
    finally:
        workspace.cleanup()

    # Metrics classify workspace evidence through the same registry helpers.
    from types import SimpleNamespace

    def row(executor_mode: str):
        return SimpleNamespace(process_metrics={"executor_mode": executor_mode})

    def call(name: str) -> dict:
        return {"name": name, "decision": "allow", "executed": True}

    assert _call_evidence(row("local_workspace"), call("read_file")) == "workspace_execution"
    assert _call_evidence(row("local_workspace"), call("run_shell")) == "workspace_execution"
    assert _call_evidence(row("simulated"), call("write_file")) == "simulated_observation"
    assert _call_evidence(row("local_workspace"), call("get_weather")) == "simulated_observation"
