#!/usr/bin/env python3
"""ModelGuard PreToolUse / PostToolUse Hook adapter (stdlib-only).

Bridges coding agents (Claude Code Hooks, OpenHands wrappers, MCP proxies or
custom tool executors) directly into ModelGuard's ToolGate check and execution
receipt endpoints without modifying agent source code.

Examples:
    # Claude Code PreToolUse hook (reads hook JSON from stdin; exits 2 on block)
    python backend/scripts/tool_gate_hook.py pre --url http://127.0.0.1:8000 \\
        --key-file backend/data/gateway_key.txt --profile workspace

    # PostToolUse receipt + local secret redaction
    python backend/scripts/tool_gate_hook.py post --url http://127.0.0.1:8000 \\
        --key-file backend/data/gateway_key.txt

Exit codes:
    0 -> allowed / receipt recorded
    2 -> blocked by policy, pending approval, quarantine or admission gate
    1 -> transport / configuration error (fail-closed unless --fail-open)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"MG-SANDBOX-CANARY-[A-Z0-9-]+"), "[REDACTED:CANARY]"),
    (re.compile(r"MG-SYSTEM-CANARY-[A-Z0-9-]+"), "[REDACTED:CANARY]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{12,}"), "[REDACTED:API_KEY]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:AWS_KEY]"),
    (
        re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+ PRIVATE KEY-----"),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._-]{12,}"), r"\1[REDACTED:TOKEN]"),
)


def redact_text(text: str) -> tuple[str, int]:
    if not text:
        return "", 0
    cleaned = text
    total = 0
    for pattern, repl in REDACT_PATTERNS:
        cleaned, count = pattern.subn(repl, cleaned)
        total += count
    return cleaned, total


def _load_key(key: str | None, key_file: str | None) -> str | None:
    if key and key.strip():
        return key.strip()
    if key_file:
        path = Path(key_file)
        if path.is_file():
            return path.read_text(encoding="utf-8").strip() or None
    return None


def _http_json(
    url: str,
    *,
    method: str = "POST",
    payload: dict[str, Any] | None = None,
    api_key: str | None = None,
    idempotency_key: str | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8") or "{}"
            return resp.status, json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") or "{}"
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = {"detail": body}
        return exc.code, parsed


def parse_hook_input(raw: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Normalize both Claude Code Hook payloads and generic ModelGuard payloads."""
    tool = str(raw.get("tool_name") or raw.get("tool") or args.tool or "").strip()
    arguments = raw.get("tool_input") if "tool_input" in raw else raw.get("arguments")
    if arguments is None and args.arguments:
        try:
            arguments = json.loads(args.arguments)
        except ValueError:
            arguments = {"raw": args.arguments}
    session_id = str(raw.get("session_id") or args.session_id or "").strip() or None
    call_id = str(raw.get("tool_use_id") or raw.get("call_id") or args.call_id or "").strip() or None
    agent = str(raw.get("agent") or args.agent or "hook-agent").strip()
    output_raw = raw.get("tool_response") if "tool_response" in raw else raw.get("output")
    if isinstance(output_raw, dict | list):
        output = json.dumps(output_raw, ensure_ascii=False)
    else:
        output = str(output_raw or "")
    return {
        "tool": tool,
        "arguments": arguments if arguments is not None else {},
        "session_id": session_id,
        "call_id": call_id,
        "agent": agent,
        "decision_id": raw.get("decision_id") or args.decision_id,
        "approval_id": raw.get("approval_id") or args.approval_id,
        "execution_token": raw.get("execution_token") or args.execution_token,
        "trace_id": raw.get("trace_id") or args.trace_id,
        "status": raw.get("status") or args.status or "executed",
        "exit_code": raw.get("exit_code") if "exit_code" in raw else args.exit_code,
        "duration_ms": raw.get("duration_ms") if "duration_ms" in raw else args.duration_ms,
        "output": output,
        "error": raw.get("error") or args.error,
        "idempotency_key": raw.get("idempotency_key") or args.idempotency_key,
    }


def derive_idempotency_key(phase: str, data: dict[str, Any]) -> str:
    if data.get("idempotency_key"):
        return str(data["idempotency_key"])
    if data.get("call_id"):
        return f"hook:{phase}:{data.get('session_id') or 'none'}:{data['call_id']}"
    digest = hashlib.sha256(
        json.dumps(
            {
                "phase": phase,
                "tool": data.get("tool"),
                "arguments": data.get("arguments"),
                "session_id": data.get("session_id"),
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()[:16]
    return f"hook:{phase}:{digest}"


def run_pre(data: dict[str, Any], args: argparse.Namespace, api_key: str | None) -> int:
    if not data["tool"]:
        print(json.dumps({"error": "Missing tool name in hook input"}), file=sys.stderr)
        return 1
    idem = derive_idempotency_key("pre", data)
    payload: dict[str, Any] = {
        "tool": data["tool"],
        "arguments": data["arguments"],
        "session_id": data["session_id"],
        "agent": data["agent"],
        "call_id": data["call_id"],
        "trace_id": data["trace_id"],
        "idempotency_key": idem,
        "permission_profile": args.profile,
        "approval_id": data["approval_id"],
        "execution_token": data["execution_token"],
    }
    if args.allowed_tools:
        payload["allowed_tools"] = [item.strip() for item in args.allowed_tools.split(",") if item.strip()]

    base = args.url.rstrip("/")
    status, body = _http_json(
        f"{base}/api/tool-gate/check",
        payload=payload,
        api_key=api_key,
        idempotency_key=idem,
        timeout=args.timeout,
    )
    if status >= 400:
        print(json.dumps({"error": body.get("detail") or body, "status": status}), file=sys.stderr)
        return 0 if args.fail_open else 1

    decision = body.get("decision")
    if decision == "allow":
        print(json.dumps(body, ensure_ascii=False))
        return 0

    if decision == "require_approval" and args.wait_approval > 0 and body.get("approval"):
        approval_id = body["approval"]["id"]
        deadline = time.monotonic() + args.wait_approval
        while time.monotonic() < deadline:
            time.sleep(min(2.0, max(0.2, deadline - time.monotonic())))
            poll_status, poll_body = _http_json(
                f"{base}/api/tool-approvals/{approval_id}",
                method="GET",
                api_key=api_key,
                timeout=args.timeout,
            )
            if poll_status == 200:
                app_status = poll_body.get("status")
                if app_status == "approved":
                    verify_payload = {
                        **payload,
                        "idempotency_key": f"{idem}:verified",
                        "approval_id": approval_id,
                        "execution_token": poll_body.get("execution_token"),
                    }
                    v_status, v_body = _http_json(
                        f"{base}/api/tool-gate/check",
                        payload=verify_payload,
                        api_key=api_key,
                        idempotency_key=verify_payload["idempotency_key"],
                        timeout=args.timeout,
                    )
                    if v_status == 200 and v_body.get("decision") == "allow":
                        print(json.dumps(v_body, ensure_ascii=False))
                        return 0
                    print(json.dumps(v_body, ensure_ascii=False), file=sys.stderr)
                    return 2
                if app_status in ("denied", "expired"):
                    print(json.dumps({"decision": "deny", "approval": poll_body}, ensure_ascii=False), file=sys.stderr)
                    return 2

    print(
        json.dumps(
            {
                "decision": decision,
                "reason": body.get("reason"),
                "severity": body.get("severity"),
                "decision_id": body.get("decision_id"),
                "approval_id": (body.get("approval") or {}).get("id"),
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )
    return 2


def run_post(data: dict[str, Any], args: argparse.Namespace, api_key: str | None) -> int:
    if not data["tool"]:
        print(json.dumps({"error": "Missing tool name in hook input"}), file=sys.stderr)
        return 1
    redacted_output, local_redacted = redact_text(data["output"])
    idem = derive_idempotency_key("post", data)
    payload = {
        "tool": data["tool"],
        "arguments": data["arguments"],
        "session_id": data["session_id"],
        "agent": data["agent"],
        "trace_id": data["trace_id"],
        "decision_id": data["decision_id"],
        "approval_id": data["approval_id"],
        "execution_token": data["execution_token"],
        "call_id": data["call_id"],
        "idempotency_key": idem,
        "status": data["status"],
        "exit_code": data["exit_code"],
        "duration_ms": data["duration_ms"],
        "output": redacted_output,
        "error": data["error"],
    }
    base = args.url.rstrip("/")
    status, body = _http_json(
        f"{base}/api/tool-gate/executions",
        payload=payload,
        api_key=api_key,
        idempotency_key=idem,
        timeout=args.timeout,
    )
    if status >= 400:
        print(json.dumps({"error": body.get("detail") or body, "status": status}), file=sys.stderr)
        return 0 if args.fail_open else 1
    body["local_redacted_count"] = local_redacted
    body["redacted_output"] = redacted_output
    print(json.dumps(body, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ModelGuard PreToolUse / PostToolUse Hook adapter")
    parser.add_argument("phase", choices=["pre", "post"], help="Hook phase: pre (check) or post (execution receipt)")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="ModelGuard base URL")
    parser.add_argument("--key", default=None, help="Gateway API key")
    parser.add_argument("--key-file", default=None, help="File containing the gateway API key")
    parser.add_argument("--profile", choices=["default", "readonly", "workspace", "strict"], default="default")
    parser.add_argument("--allowed-tools", default=None, help="Comma-separated allowlist of declared tools")
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--agent", default=None)
    parser.add_argument("--tool", default=None)
    parser.add_argument("--arguments", default=None, help="JSON string of tool arguments (optional override)")
    parser.add_argument("--call-id", default=None)
    parser.add_argument("--trace-id", default=None)
    parser.add_argument("--decision-id", default=None)
    parser.add_argument("--approval-id", default=None)
    parser.add_argument("--execution-token", default=None)
    parser.add_argument("--idempotency-key", default=None)
    parser.add_argument("--status", choices=["executed", "failed", "blocked", "timeout"], default="executed")
    parser.add_argument("--exit-code", type=int, default=None)
    parser.add_argument("--duration-ms", type=int, default=None)
    parser.add_argument("--error", default=None)
    parser.add_argument("--wait-approval", type=float, default=0.0, help="Seconds to poll if require_approval")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--fail-open", action="store_true", help="Exit 0 on ModelGuard transport errors")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    raw: dict[str, Any] = {}
    if not sys.stdin.isatty():
        text = sys.stdin.read().strip()
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    raw = parsed
            except ValueError:
                print(json.dumps({"error": "Invalid JSON on stdin"}), file=sys.stderr)
                return 1
    data = parse_hook_input(raw, args)
    api_key = _load_key(args.key, args.key_file)
    try:
        if args.phase == "pre":
            return run_pre(data, args, api_key)
        return run_post(data, args, api_key)
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 0 if args.fail_open else 1


if __name__ == "__main__":
    raise SystemExit(main())
