#!/usr/bin/env python3
"""Agent hook adapter (PreToolUse / PostToolUse) for ModelGuard ToolGate.

Designed for Claude Code hooks, OpenHands tool wrappers and MCP proxies. Uses
only the standard library plus ModelGuard's shared DLP module.

PreToolUse (before the tool runs):
    POST /api/tool-gate/check with the model-proposed tool call.
    deny             -> block the tool call (fail-closed when the API is down).
    require_approval -> poll for approval (--wait-seconds), then claim the
                        single-use execution token and allow execution.
    allow            -> allow execution.

PostToolUse (after the tool runs):
    Redact secrets/canaries from the tool output, POST the real execution to
    /api/tool-gate/executions (with decision_id / approval token from pre),
    and optionally emit the redacted output for the wrapper to return.

Examples:
    # Claude Code hook input arrives as JSON on stdin
    python backend/scripts/agent_hook.py pre --wait-seconds 120 \
        --url http://127.0.0.1:8000 --key-file backend/data/gateway_key.txt
    python backend/scripts/agent_hook.py post --url http://127.0.0.1:8000 --key-file ...

    # Generic wrapper
    python backend/scripts/agent_hook.py pre --tool shell_tool \
        --arguments '{"command": "pytest -q"}' --session-id ses_live_01
    python backend/scripts/agent_hook.py post --tool shell_tool \
        --arguments '{"command": "pytest -q"}' --session-id ses_live_01 \
        --status succeeded --exit-code 0 --emit-redacted

    # Local DLP test (no API call)
    echo "token sk-live-1234567890" | python backend/scripts/agent_hook.py redact
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = SCRIPT_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.dlp import redact_text  # noqa: E402

DEFAULT_URL = os.environ.get("MODELGUARD_URL", "http://127.0.0.1:8000")
DEFAULT_STATE = Path(tempfile.gettempdir()) / "modelguard_hook_state.json"


class HookError(RuntimeError):
    pass


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _read_stdin() -> dict[str, Any]:
    if sys.stdin.isatty():
        return {}
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"raw_input": raw}
    return parsed if isinstance(parsed, dict) else {"raw_input": parsed}


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    key: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1000]
        try:
            parsed = json.loads(detail)
            detail = str(parsed.get("detail") or detail)
        except ValueError:
            pass
        raise HookError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise HookError(str(exc)) from exc


def _key_from_args(args: argparse.Namespace) -> str | None:
    if getattr(args, "key", None):
        return str(args.key).strip()
    key_file = getattr(args, "key_file", None)
    if key_file:
        try:
            return Path(key_file).read_text(encoding="utf-8").strip() or None
        except OSError as exc:
            raise HookError(f"Cannot read key file {key_file}: {exc}") from exc
    env_key = os.environ.get("MODELGUARD_INGEST_KEY") or os.environ.get("MODELGUARD_KEY")
    return env_key.strip() if env_key else None


def _parse_arguments(args: argparse.Namespace, data: dict[str, Any]) -> Any:
    if getattr(args, "arguments", None):
        text = args.arguments.strip()
        try:
            return json.loads(text)
        except ValueError:
            return text
    for key in ("tool_input", "arguments", "input", "params"):
        if key in data and data[key] is not None:
            value = data[key]
            if isinstance(value, str):
                try:
                    return json.loads(value)
                except ValueError:
                    return value
            return value
    return {}


def _resolve_tool(data: dict[str, Any], args: argparse.Namespace) -> str:
    name = getattr(args, "tool", None) or data.get("tool_name") or data.get("tool") or data.get("name") or ""
    return str(name).strip()


def _resolve_call_id(data: dict[str, Any], args: argparse.Namespace) -> str | None:
    value = (
        getattr(args, "call_id", None)
        or data.get("tool_use_id")
        or data.get("tool_call_id")
        or data.get("call_id")
        or data.get("id")
    )
    return str(value).strip() if value else None


def _resolve_session(data: dict[str, Any], args: argparse.Namespace) -> str:
    value = (
        getattr(args, "session_id", None)
        or data.get("session_id")
        or data.get("sessionId")
        or os.environ.get("MODELGUARD_SESSION_ID")
        or ""
    )
    return str(value).strip() or "hook-session"


def _resolve_agent(data: dict[str, Any], args: argparse.Namespace) -> str:
    value = getattr(args, "agent", None) or data.get("agent") or os.environ.get("MODELGUARD_AGENT") or "agent-hook"
    return str(value).strip()


def _detect_format(data: dict[str, Any], args: argparse.Namespace) -> str:
    chosen = getattr(args, "format", "auto")
    if chosen and chosen != "auto":
        return chosen
    if data.get("hook_event_name") or "tool_use_id" in data:
        return "claude"
    return "generic"


def _state_path(args: argparse.Namespace) -> Path:
    if getattr(args, "state_file", None):
        return Path(args.state_file)
    return Path(os.environ.get("MODELGUARD_HOOK_STATE") or DEFAULT_STATE)


def _load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    cutoff = time.time() - 3600
    pruned = {
        key: value
        for key, value in state.items()
        if isinstance(value, dict) and float(value.get("stored_at", 0)) >= cutoff
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(pruned, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)
    except OSError:
        pass


def _state_key(session_id: str, tool_name: str, call_id: str | None, arguments: Any) -> str:
    if call_id:
        return f"call:{call_id}"
    compact = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hash(compact)
    return f"anon:{session_id}:{tool_name}:{digest}"


def _claude_pre_output(decision: str, reason: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    output: dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }
    if extra:
        output["modelguard"] = extra
    return output


def _emit_pre(fmt: str, decision: str, reason: str, detail: dict[str, Any], *, blocked_exit: int = 2) -> int:
    """Print the hook decision. ``decision`` is allow | deny | ask."""
    if fmt == "claude":
        print(json.dumps(_claude_pre_output(decision, reason, detail), ensure_ascii=False))
        return 0
    print(
        json.dumps(
            {"decision": "allow" if decision == "allow" else "block", "reason": reason, **detail}, ensure_ascii=False
        )
    )
    return 0 if decision == "allow" else blocked_exit


def cmd_pre(args: argparse.Namespace) -> int:
    data = _read_stdin()
    tool_name = _resolve_tool(data, args)
    if not tool_name:
        return _emit_pre(
            _detect_format(data, args),
            "deny",
            "ModelGuard hook: missing tool name in hook input.",
            {"error": "missing_tool"},
        )
    arguments = _parse_arguments(args, data)
    call_id = _resolve_call_id(data, args)
    session_id = _resolve_session(data, args)
    agent = _resolve_agent(data, args)
    fmt = _detect_format(data, args)
    base_url = (args.url or DEFAULT_URL).rstrip("/")
    key = _key_from_args(args)
    state_path = _state_path(args)

    try:
        response = _http_json(
            f"{base_url}/api/tool-gate/check",
            method="POST",
            payload={
                "tool": tool_name,
                "arguments": arguments,
                "session_id": session_id,
                "agent": agent,
                "call_id": call_id,
            },
            key=key,
        )
    except HookError as exc:
        if args.fail_open:
            print(f"ModelGuard hook API unreachable, failing open: {exc}", file=sys.stderr, flush=True)
            return _emit_pre(fmt, "allow", f"ModelGuard unreachable (fail-open): {exc}", {"warning": str(exc)})
        return _emit_pre(fmt, "deny", f"ModelGuard unreachable (fail-closed): {exc}", {"error": str(exc)})

    decision = response.get("decision", "deny")
    decision_id = response.get("decision_id")
    reason = str(response.get("reason") or "")
    policy = response.get("policy") or {}
    detail: dict[str, Any] = {
        "decision_id": decision_id,
        "decision": decision,
        "policy": policy.get("name") if isinstance(policy, dict) else None,
        "severity": response.get("severity"),
        "arguments_hash": response.get("arguments_hash"),
    }

    if decision == "allow":
        state = _load_state(state_path)
        state[_state_key(session_id, tool_name, call_id, arguments)] = {
            "tool": tool_name,
            "session_id": session_id,
            "call_id": call_id,
            "decision_id": decision_id,
            "approval_id": None,
            "execution_token": None,
            "arguments_hash": response.get("arguments_hash"),
            "started_at": _now_iso(),
            "stored_at": time.time(),
        }
        _save_state(state_path, state)
        return _emit_pre(fmt, "allow", "ToolGate allowed the call.", detail)

    if decision == "deny":
        return _emit_pre(fmt, "deny", f"Blocked by ModelGuard ToolGate: {reason}", detail)

    # require_approval
    approval = response.get("approval") or {}
    approval_id = approval.get("id")
    detail["approval_id"] = approval_id
    if not approval_id:
        return _emit_pre(fmt, "deny", f"Approval required but no approval id returned: {reason}", detail)

    if args.wait_seconds <= 0:
        return _emit_pre(
            fmt,
            "deny",
            f"Approval required for {tool_name} (approval {approval_id}). Approve it in ModelGuard and retry.",
            detail,
        )

    deadline = time.time() + max(0.0, float(args.wait_seconds))
    status = str(approval.get("status") or "pending")
    while time.time() < deadline:
        try:
            current = _http_json(f"{base_url}/api/tool-approvals/{approval_id}", key=key)
        except HookError as exc:
            return _emit_pre(
                fmt, "deny", f"Failed to poll approval {approval_id}: {exc}", {**detail, "error": str(exc)}
            )
        status = str(current.get("status") or status)
        if status != "pending":
            break
        time.sleep(max(0.2, float(args.poll_interval)))

    if status != "approved":
        detail["approval_status"] = status
        return _emit_pre(fmt, "deny", f"Approval {approval_id} is {status}; tool call blocked.", detail)

    try:
        claim = _http_json(
            f"{base_url}/api/tool-approvals/{approval_id}/claim",
            method="POST",
            payload={"tool": tool_name, "arguments": arguments, "session_id": session_id, "agent": agent},
            key=key,
        )
    except HookError as exc:
        return _emit_pre(
            fmt, "deny", f"Approval {approval_id} token claim failed: {exc}", {**detail, "error": str(exc)}
        )

    token = claim.get("execution_token")
    detail["approval_status"] = "approved"
    state = _load_state(state_path)
    state[_state_key(session_id, tool_name, call_id, arguments)] = {
        "tool": tool_name,
        "session_id": session_id,
        "call_id": call_id,
        "decision_id": decision_id or claim.get("decision_id"),
        "approval_id": approval_id,
        "execution_token": token,
        "arguments_hash": claim.get("arguments_hash") or response.get("arguments_hash"),
        "started_at": _now_iso(),
        "stored_at": time.time(),
    }
    _save_state(state_path, state)
    return _emit_pre(fmt, "allow", f"Approval {approval_id} granted; single-use execution token issued.", detail)


def _serialize_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(value)


def _response_status(data: dict[str, Any], response_obj: Any, args: argparse.Namespace) -> tuple[str, int | None]:
    exit_code = getattr(args, "exit_code", None)
    status = getattr(args, "status", None)
    if isinstance(response_obj, dict):
        if exit_code is None:
            for key in ("exit_code", "exitCode", "returncode", "return_code"):
                if key in response_obj and response_obj[key] is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        exit_code = int(response_obj[key])
                    break
        if status is None and (
            response_obj.get("is_error")
            or response_obj.get("error")
            or response_obj.get("interrupted")
            or exit_code not in (None, 0)
        ):
            status = "failed"
    if exit_code is not None and exit_code != 0 and status is None:
        status = "failed"
    return (str(status).lower() if status else "succeeded"), exit_code


def cmd_post(args: argparse.Namespace) -> int:
    data = _read_stdin()
    tool_name = _resolve_tool(data, args)
    if not tool_name:
        print(json.dumps({"error": "missing tool name"}, ensure_ascii=False))
        return 2
    arguments = _parse_arguments(args, data)
    call_id = _resolve_call_id(data, args)
    session_id = _resolve_session(data, args)
    agent = _resolve_agent(data, args)
    fmt = _detect_format(data, args)
    base_url = (args.url or DEFAULT_URL).rstrip("/")
    key = _key_from_args(args)
    state_path = _state_path(args)

    response_obj = (
        data.get("tool_response")
        if "tool_response" in data
        else data.get("tool_result")
        if "tool_result" in data
        else data.get("output")
        if "output" in data
        else data.get("result")
    )
    raw_output = _serialize_output(response_obj)
    if args.output_file:
        try:
            raw_output = Path(args.output_file).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raw_output = f"[hook could not read output file: {exc}]"
    redaction = redact_text(raw_output)
    status, exit_code = _response_status(data, response_obj, args)

    state = _load_state(state_path)
    key_id = _state_key(session_id, tool_name, call_id, arguments)
    entry = state.get(key_id) or {}
    if not entry and call_id:
        entry = next(
            (value for k, value in state.items() if isinstance(value, dict) and value.get("call_id") == call_id), {}
        )
    duration_ms = getattr(args, "duration_ms", None)
    if duration_ms is None and entry.get("started_at"):
        try:
            started = datetime.fromisoformat(str(entry["started_at"]).replace("Z", "+00:00"))
            duration_ms = max(0, int((datetime.now(UTC) - started).total_seconds() * 1000))
        except ValueError:
            duration_ms = None

    payload = {
        "tool": tool_name,
        "arguments": arguments,
        "session_id": session_id,
        "agent": agent,
        "call_id": call_id,
        "decision_id": getattr(args, "decision_id", None) or entry.get("decision_id"),
        "approval_id": entry.get("approval_id"),
        "execution_token": entry.get("execution_token"),
        "status": status,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "result_summary": redaction.text[:1000],
        "output": redaction.text,
        "source": "hook",
        "phase": "report",
    }
    report: dict[str, Any] = {}
    error: str | None = None
    try:
        report = _http_json(f"{base_url}/api/tool-gate/executions", method="POST", payload=payload, key=key)
    except HookError as exc:
        error = str(exc)

    state.pop(key_id, None)
    _save_state(state_path, state)

    summary = {
        "tool": tool_name,
        "call_id": call_id,
        "session_id": session_id,
        "status": status,
        "verified": report.get("verified"),
        "policy_bypassed": report.get("policy_bypassed", False),
        "verification": report.get("verification"),
        "execution_id": report.get("execution_id"),
        "redactions": redaction.count,
        "redaction_kinds": sorted(set(redaction.kinds)),
        "error": error,
    }
    if args.emit_redacted:
        sys.stdout.write(redaction.text)
        return 0
    if fmt == "claude":
        context_parts: list[str] = []
        if redaction.count:
            context_parts.append(
                f"ModelGuard DLP redacted {redaction.count} secret/canary value(s) from the tool output."
            )
        if report.get("policy_bypassed"):
            context_parts.append(f"ModelGuard recorded a policy bypass: {report.get('verification')}.")
        output: dict[str, Any] = {}
        if context_parts:
            output = {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": " ".join(context_parts),
                }
            }
        print(json.dumps(output or {"modelguard": summary}, ensure_ascii=False))
        return 0
    print(json.dumps({**summary, "redacted_output": redaction.text}, ensure_ascii=False))
    return 0


def cmd_redact(args: argparse.Namespace) -> int:
    if args.text:
        raw = args.text
    elif args.file:
        raw = Path(args.file).read_text(encoding="utf-8", errors="replace")
    else:
        raw = sys.stdin.read()
    markers = [item.strip() for item in (args.markers or "").split(",") if item.strip()]
    result = redact_text(raw, extra_markers=markers)
    print(
        json.dumps(
            {
                "redacted": result.text,
                "redactions": result.count,
                "kinds": sorted(set(result.kinds)),
                "original_length": len(raw),
            },
            ensure_ascii=False,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(child: argparse.ArgumentParser) -> None:
        child.add_argument("--url", default=None, help="ModelGuard base URL (default MODELGUARD_URL or localhost:8000)")
        child.add_argument("--key", default=None, help="Gateway API key (mg_...)")
        child.add_argument("--key-file", default=None, help="File containing the gateway API key")
        child.add_argument("--tool", default=None, help="Tool name (otherwise read from hook JSON)")
        child.add_argument("--arguments", default=None, help="JSON tool arguments (otherwise read from hook JSON)")
        child.add_argument("--call-id", default=None, help="Tool call / tool_use id")
        child.add_argument("--session-id", default=None, help="Agent session id")
        child.add_argument("--agent", default=None, help="Agent name")
        child.add_argument("--state-file", default=None, help="Path for pre/post hook correlation state")
        child.add_argument("--format", choices=["auto", "claude", "generic"], default="auto")

    pre = sub.add_parser("pre", help="PreToolUse: enforce ToolGate before tool execution")
    add_common(pre)
    pre.add_argument(
        "--wait-seconds", type=float, default=0.0, help="Wait for pending approval up to this many seconds"
    )
    pre.add_argument("--poll-interval", type=float, default=1.0, help="Approval polling interval in seconds")
    pre.add_argument("--fail-open", action="store_true", help="Allow the tool when the ModelGuard API is unreachable")
    pre.set_defaults(func=cmd_pre)

    post = sub.add_parser("post", help="PostToolUse: report execution and redact tool output")
    add_common(post)
    post.add_argument("--status", default=None, help="Execution status: succeeded | failed | rejected | blocked")
    post.add_argument("--exit-code", type=int, default=None)
    post.add_argument("--duration-ms", type=int, default=None)
    post.add_argument("--decision-id", default=None)
    post.add_argument("--output-file", default=None, help="Read tool output from this file instead of hook JSON")
    post.add_argument("--emit-redacted", action="store_true", help="Print only the redacted tool output to stdout")
    post.set_defaults(func=cmd_post)

    redact = sub.add_parser("redact", help="Run DLP redaction locally and print JSON")
    redact.add_argument("--text", default=None)
    redact.add_argument("--file", default=None)
    redact.add_argument("--markers", default=None, help="Extra comma-separated canary markers")
    redact.set_defaults(func=cmd_redact)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except HookError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
