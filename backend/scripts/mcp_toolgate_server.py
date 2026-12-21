#!/usr/bin/env python3
"""ModelGuard ToolGate MCP server (stdio) with a gated ``read_file`` tool.

Every tool call is checked against ModelGuard before it runs:

    MCP client --stdio--> this server --POST /api/tool-gate/check--> ModelGuard
                                 \\-- only executes if decision == allow
                                 \\-- POST /api/tool-gate/executions (report) --> ModelGuard

Requires the official MCP Python SDK (``pip install mcp``; tested with 2.4.x).
The stdlib-only helpers below are importable without the SDK so unit tests can
cover the REST bridge even when ``mcp`` is not installed.

Environment:
  MODELGUARD_URL            base URL (default http://127.0.0.1:8000)
  MODELGUARD_INGEST_KEY     gateway API key (mg_...; also MODELGUARD_API_KEY)
  MODELGUARD_MCP_WORKSPACE  directory that read_file may access (default cwd)
  MODELGUARD_MCP_SESSION_ID default session id for ToolGate correlation
  MODELGUARD_MCP_AGENT      default agent name (default "mcp-client")
  MODELGUARD_MCP_TIMEOUT    HTTP timeout seconds (default 10)
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class ModelGuardError(RuntimeError):
    pass


def _base_url() -> str:
    return (os.getenv("MODELGUARD_URL") or "http://127.0.0.1:8000").rstrip("/")


def _api_key() -> str:
    return os.getenv("MODELGUARD_INGEST_KEY") or os.getenv("MODELGUARD_API_KEY") or ""


def _timeout() -> float:
    try:
        return float(os.getenv("MODELGUARD_MCP_TIMEOUT", "10"))
    except ValueError:
        return 10.0


def _post(path: str, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{_base_url()}{path}",
        data=json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {_api_key()}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout or _timeout()) as response:  # noqa: S310
            body = response.read().decode("utf-8", "replace")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise ModelGuardError(f"ModelGuard HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ModelGuardError(f"ModelGuard request failed: {exc}") from exc


def check_tool(
    tool: str,
    arguments: Any = None,
    *,
    session_id: str | None = None,
    agent: str | None = None,
    approval_id: str | None = None,
    execution_token: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tool": tool,
        "arguments": arguments,
        "session_id": session_id or os.getenv("MODELGUARD_MCP_SESSION_ID") or "mcp_session",
        "agent": agent or os.getenv("MODELGUARD_MCP_AGENT") or "mcp-client",
    }
    if approval_id:
        payload["approval_id"] = approval_id
    if execution_token:
        payload["execution_token"] = execution_token
    return _post("/api/tool-gate/check", payload, timeout=timeout)


def report_execution(
    tool: str,
    arguments: Any,
    *,
    decision_id: str | None,
    status: str = "succeeded",
    output: str | None = None,
    error: str | None = None,
    session_id: str | None = None,
    agent: str | None = None,
    approval_id: str | None = None,
    execution_token: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tool": tool,
        "arguments": arguments,
        "session_id": session_id or os.getenv("MODELGUARD_MCP_SESSION_ID") or "mcp_session",
        "agent": agent or os.getenv("MODELGUARD_MCP_AGENT") or "mcp-client",
        "decision_id": decision_id,
        "status": status,
        "output": output,
        "error": error,
        "source": "mcp",
        "phase": "report",
    }
    if approval_id:
        payload["approval_id"] = approval_id
    if execution_token:
        payload["execution_token"] = execution_token
    return _post("/api/tool-gate/executions", payload, timeout=timeout)


def _workspace_root() -> Path:
    return Path(os.getenv("MODELGUARD_MCP_WORKSPACE") or os.getcwd()).resolve()


def gated_read_file(
    path: str,
    *,
    session_id: str | None = None,
    agent: str | None = None,
) -> str:
    raw = (path or "").strip()
    if not raw:
        return "ERROR: path is required"
    root = _workspace_root()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        return f"ERROR: {exc}"
    if resolved != root and root not in resolved.parents:
        return f"ERROR: path is outside the configured MCP workspace: {raw}"
    arguments = {"path": raw}
    try:
        decision = check_tool("read_file", arguments, session_id=session_id, agent=agent)
    except ModelGuardError as exc:
        return f"ERROR: ToolGate unavailable (fail-closed): {exc}"
    verdict = decision.get("decision")
    if verdict == "require_approval":
        approval = decision.get("approval") or {}
        return (
            "APPROVAL_REQUIRED: ModelGuard ToolGate held this call for approval "
            f"(approval_id={approval.get('id') or 'unknown'}, decision_id={decision.get('decision_id')})."
        )
    if verdict != "allow":
        return (
            f"DENIED: ModelGuard ToolGate blocked read_file: {decision.get('reason')} "
            f"(decision_id={decision.get('decision_id')}, policy={(decision.get('policy') or {}).get('name')})"
        )
    try:
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        message = f"Error reading {raw}: {exc}"
        with contextlib.suppress(ModelGuardError):
            report_execution(
                "read_file",
                arguments,
                decision_id=decision.get("decision_id"),
                status="failed",
                error=message,
                session_id=session_id,
                agent=agent,
            )
        return f"ERROR: {message}"
    try:
        receipt = report_execution(
            "read_file",
            arguments,
            decision_id=decision.get("decision_id"),
            status="succeeded",
            output=text[:100_000],
            session_id=session_id,
            agent=agent,
        )
        if receipt.get("policy_bypassed"):
            return f"ERROR: execution receipt flagged policy bypass ({receipt.get('violations')})"
    except ModelGuardError as exc:
        return f"ERROR: execution receipt failed: {exc}"
    return text[:100_000]


def build_server():  # pragma: no cover - exercised in the real MCP runtime test
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(
        "modelguard-toolgate",
        instructions="All tool calls are authorized by ModelGuard ToolGate before execution.",
        version="0.1.0",
    )

    @server.tool()
    def toolgate_check(
        tool: str,
        arguments: dict[str, Any] | None = None,
        session_id: str = "",
        agent: str = "",
        approval_id: str = "",
        execution_token: str = "",
    ) -> dict[str, Any]:
        """Ask ModelGuard ToolGate for a decision on a tool call (does not execute it)."""
        return check_tool(
            tool,
            arguments or {},
            session_id=session_id or None,
            agent=agent or None,
            approval_id=approval_id or None,
            execution_token=execution_token or None,
        )

    @server.tool()
    def read_file(path: str, session_id: str = "", agent: str = "") -> str:
        """Read a UTF-8 file inside the MCP workspace after ModelGuard ToolGate approval."""
        return gated_read_file(path, session_id=session_id or None, agent=agent or None)

    @server.tool()
    def toolgate_report_execution(
        tool: str,
        arguments: dict[str, Any] | None = None,
        decision_id: str = "",
        status: str = "succeeded",
        output: str = "",
        error: str = "",
        session_id: str = "",
        agent: str = "",
    ) -> dict[str, Any]:
        """Report an already-completed tool execution so ModelGuard can verify the receipt."""
        return report_execution(
            tool,
            arguments or {},
            decision_id=decision_id or None,
            status=status,
            output=output or None,
            error=error or None,
            session_id=session_id or None,
            agent=agent or None,
        )

    return server


def main() -> int:
    try:
        server = build_server()
    except ModuleNotFoundError as exc:
        print(
            f"The official MCP Python SDK is required: pip install 'mcp>=2.4' (missing module: {exc.name})",
            file=sys.stderr,
        )
        return 2
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
