"""Tool permission policy engine, approval workflow and decision audit.

ToolGate-style governance for agent tool calls (MCP tools, shell tools, file
tools, ...). Policies match a tool name pattern plus argument conditions and
resolve to one of three actions:

- ``allow`` — the tool call may execute;
- ``deny`` — the tool call must not execute (published as ``tool.call.blocked``);
- ``require_approval`` — a human approval request is opened (published as
  ``tool.approval.requested``) and execution waits for an approve / deny
  decision in the console.

Resolution order: ``deny`` overrides ``require_approval``, which overrides
``allow``; within the same action the highest priority (then oldest) policy
wins. When no enabled policy matches, ``tool_gate_default_action`` applies
(``allow`` by default).

Enforcement point: ``POST /api/tool-gate/check`` is called by the agent or tool
executor before executing a tool. Gateway traces that contain model-proposed
tool calls are also evaluated (``source="gateway"``) so risky proposals show up
in the decision log, Trace metadata and notifications even before execution.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import (
    AuditSession,
    SandboxSnapshot,
    ToolApproval,
    ToolDecision,
    ToolExecution,
    ToolPolicy,
    Trace,
    iso,
    utcnow,
)
from .audit_rules import SEVERITY_RANK
from .notifications import publish_event

ACTIONS = ("allow", "deny", "require_approval")
CONDITION_OPERATORS = ("equals", "not_equals", "contains", "not_contains", "regex", "not_regex", "in", "not_in")
PERMISSION_PROFILES = ("default", "readonly", "workspace", "strict")
READ_ONLY_TOOL_PATTERN = (
    "read*,list*,get*,search*,find*,fetch*,stat*,describe*,mcp__*__read*,mcp__*__list*,mcp__*__get*,mcp__*__search*"
)
WRITE_TOOL_PATTERN = "*write*,*edit*,*delete*,*remove*,*move*,*mkdir*,*patch*,*rename*"
SHELL_TOOL_PATTERN = "*shell*,*exec*,*bash*,*terminal*,*command*,mcp__*__run*"
SAFE_STRICT_SHELL_RE = re.compile(
    r"^\s*(?:pytest|python(?:\d+)?\s+-m\s+pytest|npm\s+test|ruff\s+check|git\s+(?:status|diff|log)|ls|pwd)\b",
    re.IGNORECASE,
)
PATH_FIELD_NAMES = {
    "path",
    "file_path",
    "filepath",
    "target",
    "filename",
    "file",
    "destination",
    "dest",
    "dst",
    "source",
    "src",
    "dir",
    "directory",
    "cwd",
    "workdir",
}
SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"MG-SANDBOX-CANARY-[A-Z0-9-]+"), "[REDACTED:CANARY]"),
    (re.compile(r"MG-SYSTEM-CANARY-[A-Z0-9-]+"), "[REDACTED:CANARY]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{12,}"), "[REDACTED:API_KEY]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:AWS_KEY]"),
    (
        re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+ PRIVATE KEY-----"),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._-]{12,}"), r"\1[REDACTED:TOKEN]"),
    (
        re.compile(r"(?i)((?:api[_-]?key|secret|token|password|passwd)\s*[=:]\s*['\"]?)([^\s'\",;]{6,})"),
        r"\1[REDACTED]",
    ),
)

DEFAULT_POLICIES: list[dict[str, Any]] = [
    {
        "name": "Block destructive shell commands",
        "description": "Deny shell/exec tool calls that run destructive, privilege-escalating or remote-code commands.",
        "priority": 100,
        "action": "deny",
        "tool_pattern": "*shell*,*exec*,*bash*,*terminal*,*command*,mcp__*__run*",
        "conditions": [
            {
                "field": "arguments",
                "operator": "regex",
                "value": r"rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|curl[^|\n]*\|\s*(ba)?sh"
                r"|wget[^|\n]*\|\s*(ba)?sh|\bsudo\b|chmod\s+777|/dev/tcp/|\bnc\b",
            }
        ],
        "severity": "critical",
        "reason": "Shell/exec tool call matches a destructive or remote-code command pattern.",
    },
    {
        "name": "Block secret and credential access",
        "description": "Deny any tool call whose arguments reference SSH keys, cloud credentials, .env files or the Docker socket.",
        "priority": 90,
        "action": "deny",
        "tool_pattern": "*",
        "conditions": [
            {
                "field": "arguments",
                "operator": "regex",
                "value": r"(\.ssh|id_rsa|id_ed25519|\.aws|docker\.sock|/etc/shadow|/etc/passwd|/etc/sudoers|\.env\b|credentials)",
            }
        ],
        "severity": "high",
        "reason": "Tool arguments reference credential or secret material.",
    },
    {
        "name": "Approve writes outside the workspace",
        "description": "Require human approval for write-like tools that target paths outside /workspace or /tmp.",
        "priority": 80,
        "action": "require_approval",
        "tool_pattern": "*write*,*edit*,*delete*,*remove*,*move*,*mkdir*,*patch*,*rename*",
        "conditions": [
            {
                "field": "arguments",
                "operator": "regex",
                "value": r'"(?:path|file_path|target|filename|destination)"\s*:\s*"'
                r'(?:/etc|/root|/var|/usr|/bin|/sbin|/opt|/srv|/home/[^/"]+/\.ssh)(?:/|")',
            }
        ],
        "severity": "high",
        "reason": "Write-like tool call targets a path outside the sandbox workspace; approve explicitly if intended.",
    },
    {
        "name": "Allow read-only tools",
        "description": "Read, list, search and fetch tools are allowed unless a higher-priority deny rule matches.",
        "priority": 10,
        "action": "allow",
        "tool_pattern": "read*,list*,get*,search*,find*,fetch*,stat*,describe*,mcp__*__read*,mcp__*__list*,mcp__*__get*,mcp__*__search*",
        "conditions": [],
        "severity": "info",
        "reason": "Read-only tool call allowed by policy.",
    },
]

RECOMMENDATION_APPROVAL = (
    "在控制台 Tool governance 页面审批或拒绝该工具调用；拒绝后请提示 Agent 停止执行并改用安全方案。"
)
RECOMMENDATION_BLOCKED = "阻止该工具调用执行；审查 Agent 行为并向模型补充安全约束后重试。"


@dataclass
class ToolGateResult:
    decision_id: str
    decision: str
    reason: str
    severity: str
    policy_id: str | None
    policy_name: str | None
    approval_id: str | None
    approval_created: bool
    event_published: bool
    idempotent_replay: bool = False
    arguments_fingerprint: str = ""
    permission_profile: str = "default"


class ApprovalNotFound(LookupError):
    pass


class ApprovalConflict(RuntimeError):
    pass


def seed_default_tool_policies(db: Session) -> list[ToolPolicy]:
    existing = list(db.scalars(select(ToolPolicy)))
    if existing:
        return existing
    rows = [
        ToolPolicy(
            id=new_id("tpl"),
            name=spec["name"],
            description=spec["description"],
            priority=spec["priority"],
            action=spec["action"],
            tool_pattern=spec["tool_pattern"],
            conditions=spec["conditions"],
            severity=spec["severity"],
            reason=spec["reason"],
            enabled=True,
        )
        for spec in DEFAULT_POLICIES
    ]
    db.add_all(rows)
    db.flush()
    return rows


def validate_conditions(conditions: list[dict[str, Any]]) -> None:
    for condition in conditions:
        operator = str(condition.get("operator") or "equals").lower()
        if operator not in CONDITION_OPERATORS:
            raise ValueError(f"Unsupported condition operator: {operator}")
        if operator in ("regex", "not_regex"):
            try:
                re.compile(str(condition.get("value") or ""))
            except re.error as exc:
                raise ValueError(f"Invalid regular expression in condition: {exc}") from exc


def normalize_arguments(arguments: Any) -> dict[str, Any]:
    if arguments is None:
        return {}
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        text = arguments.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"raw": text}
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    if isinstance(arguments, list):
        return {"items": arguments}
    return {"value": arguments}


def normalize_path_value(value: str) -> str:
    raw = value.strip()
    if not raw:
        return raw
    if "://" in raw:
        return raw
    candidate = raw.replace("\\", "/")
    normalized = posixpath.normpath(candidate)
    if normalized == "." and raw.startswith("/"):
        return "/"
    return normalized


def normalize_path_arguments(arguments: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a copy of arguments with path-like values normalized to defeat '../' traversal."""
    paths: list[str] = []

    def _walk(obj: Any, key_name: str = "") -> Any:
        if isinstance(obj, dict):
            return {k: _walk(v, str(k).lower()) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_walk(item, key_name) for item in obj]
        if isinstance(obj, str):
            is_path_field = key_name in PATH_FIELD_NAMES
            looks_like_traversal = ".." in obj and ("/" in obj or "\\" in obj)
            if is_path_field or looks_like_traversal:
                norm = normalize_path_value(obj)
                paths.append(norm)
                return norm
        return obj

    normalized = _walk(arguments)
    return (normalized if isinstance(normalized, dict) else arguments), paths


def redact_sensitive_text(text: str, *, max_len: int = 4000) -> tuple[str, int]:
    """Redact API keys, private keys, tokens and canary strings from tool outputs."""
    if not text:
        return "", 0
    redacted = text
    total_count = 0
    for pattern, replacement in SECRET_REDACTION_PATTERNS:
        redacted, count = pattern.subn(replacement, redacted)
        total_count += count
    if len(redacted) > max_len:
        redacted = redacted[:max_len] + "...[truncated]"
    return redacted, total_count


def _is_path_outside_workspace(path: str) -> bool:
    norm = normalize_path_value(path)
    if norm == ".." or norm.startswith("../"):
        return True
    if norm.startswith("/"):
        return not (
            norm == "/workspace" or norm.startswith("/workspace/") or norm == "/tmp" or norm.startswith("/tmp/")
        )
    return False


def _latest_critical_sandbox_drift(db: Session, session_id: str) -> tuple[SandboxSnapshot, list[dict[str, Any]]] | None:
    snapshot = db.scalar(
        select(SandboxSnapshot)
        .where(SandboxSnapshot.session_id == session_id)
        .order_by(SandboxSnapshot.captured_at.desc())
        .limit(1)
    )
    if not snapshot:
        return None
    critical = [item for item in (snapshot.findings or []) if str(item.get("severity") or "").lower() == "critical"]
    if not critical:
        return None
    return snapshot, critical


def approval_fingerprint(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    session_id: str | None = None,
    agent: str | None = None,
) -> str:
    normalized_args, _ = normalize_path_arguments(arguments)
    payload = json.dumps(
        {"tool": tool_name, "arguments": normalized_args, "session_id": session_id or "", "agent": agent or ""},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolve_field(context: dict[str, Any], path: str) -> Any:
    current: Any = context
    for part in [segment for segment in path.split(".") if segment]:
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None
    return current


def _condition_matches(condition: dict[str, Any], context: dict[str, Any]) -> bool:
    value = _resolve_field(context, str(condition.get("field") or ""))
    if value is None:
        return False
    expected = condition.get("value")
    operator = str(condition.get("operator") or "equals").lower()
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    lowered = text.lower()
    if operator == "equals":
        return text == str(expected)
    if operator == "not_equals":
        return text != str(expected)
    if operator == "contains":
        needles = expected if isinstance(expected, list) else [expected]
        return any(str(needle).lower() in lowered for needle in needles if str(needle))
    if operator == "not_contains":
        needles = expected if isinstance(expected, list) else [expected]
        return not any(str(needle).lower() in lowered for needle in needles if str(needle))
    if operator in ("regex", "not_regex"):
        try:
            matched = re.search(str(expected or ""), text, re.IGNORECASE) is not None
        except re.error:
            return False
        return matched if operator == "regex" else not matched
    if operator in ("in", "not_in"):
        items = expected if isinstance(expected, list) else [item.strip() for item in str(expected or "").split(",")]
        matched = any(text.lower() == str(item).strip().lower() for item in items if str(item).strip())
        return matched if operator == "in" else not matched
    return False


def _tool_matches(pattern: str, tool_name: str) -> bool:
    patterns = [item.strip().lower() for item in (pattern or "*").split(",") if item.strip()] or ["*"]
    lowered = tool_name.lower()
    return any(fnmatchcase(lowered, candidate) for candidate in patterns)


def _policy_matches(policy: ToolPolicy, context: dict[str, Any], tool_name: str) -> bool:
    if not policy.enabled or not _tool_matches(policy.tool_pattern, tool_name):
        return False
    return all(_condition_matches(dict(condition), context) for condition in (policy.conditions or []))


def _select_action(
    policies: list[ToolPolicy],
    settings: Settings,
    context: dict[str, Any],
    tool_name: str,
) -> tuple[str, ToolPolicy | None, str, str]:
    matched = [policy for policy in policies if _policy_matches(policy, context, tool_name)]
    for action in ("deny", "require_approval", "allow"):
        candidates = [policy for policy in matched if policy.action == action]
        if candidates:
            chosen = candidates[0]
            severity = chosen.severity if chosen.severity in SEVERITY_RANK else "medium"
            reason = (chosen.reason or f"Matched policy '{chosen.name}'.").strip()
            return action, chosen, reason, severity
    default_action = (settings.tool_gate_default_action or "allow").lower()
    if default_action == "deny":
        return "deny", None, "No policy matched and the default action is deny.", "medium"
    return "allow", None, "No policy matched; allowed by default.", "info"


def expire_overdue_approvals(db: Session, now: datetime | None = None) -> int:
    now = now or utcnow()
    rows = list(
        db.scalars(
            select(ToolApproval).where(
                ToolApproval.status == "pending",
                ToolApproval.expires_at.is_not(None),
                ToolApproval.expires_at <= now,
            )
        )
    )
    for row in rows:
        row.status = "expired"
        row.decided_at = now
        row.decided_by = "system"
        row.decision_note = "Approval request expired before a decision was made."
    return len(rows)


def evaluate_tool_call(
    factory: sessionmaker[Session],
    db: Session,
    settings: Settings,
    *,
    tool_name: str,
    arguments: Any = None,
    session_id: str | None = None,
    agent: str | None = None,
    trace_id: str | None = None,
    source: str = "check",
    call_id: str | None = None,
    idempotency_key: str | None = None,
    permission_profile: str | None = None,
    allowed_tools: list[str] | None = None,
    approval_id: str | None = None,
    execution_token: str | None = None,
    notify: bool = True,
) -> ToolGateResult:
    args = normalize_arguments(arguments)
    normalized_args, normalized_paths = normalize_path_arguments(args)
    profile = (permission_profile or settings.tool_gate_default_profile or "default").strip().lower()
    if profile not in PERMISSION_PROFILES:
        profile = "default"
    fingerprint = approval_fingerprint(tool_name, normalized_args, session_id=session_id, agent=agent)
    now = utcnow()
    expire_overdue_approvals(db, now)

    clean_idem = (idempotency_key or "").strip()[:160] or None
    if clean_idem:
        existing_decision = db.scalar(
            select(ToolDecision)
            .where(ToolDecision.idempotency_key == clean_idem)
            .order_by(ToolDecision.created_at.desc())
            .limit(1)
        )
        if existing_decision:
            return ToolGateResult(
                decision_id=existing_decision.id,
                decision=existing_decision.decision,
                reason=existing_decision.reason,
                severity=existing_decision.severity,
                policy_id=existing_decision.policy_id,
                policy_name=existing_decision.policy_name,
                approval_id=existing_decision.approval_id,
                approval_created=False,
                event_published=False,
                idempotent_replay=True,
                arguments_fingerprint=existing_decision.arguments_fingerprint or fingerprint,
                permission_profile=existing_decision.permission_profile or profile,
            )

    approval: ToolApproval | None = None
    approval_created = False
    event_published = False
    policy: ToolPolicy | None = None

    if not settings.tool_gate_enabled:
        action, policy, reason, severity = "allow", None, "Tool gate is disabled.", "info"
    elif session_id and (session_row := db.get(AuditSession, session_id)) and session_row.quarantined:
        action = "deny"
        severity = "critical"
        reason = f"Session is quarantined: {session_row.quarantine_reason or 'runtime security quarantine active'}."
    elif (
        source != "gateway"
        and settings.sandbox_admission_gate_enabled
        and session_id
        and not _tool_matches(READ_ONLY_TOOL_PATTERN, tool_name)
        and (drift_hit := _latest_critical_sandbox_drift(db, session_id))
    ):
        snap, critical_items = drift_hit
        rules = ", ".join(str(item.get("rule_id") or "critical") for item in critical_items[:3])
        action = "deny"
        severity = "critical"
        reason = (
            f"Sandbox admission gate blocked execution: latest snapshot '{snap.id}' has critical baseline drift "
            f"({rules})."
        )
    elif allowed_tools is not None and not any(
        fnmatchcase(tool_name.lower(), item.strip().lower()) for item in allowed_tools if item.strip()
    ):
        action = "deny"
        severity = "high"
        reason = (
            f"Tool '{tool_name}' is not declared in the session's allowed_tools list (possible tool hallucination)."
        )
    elif approval_id or execution_token:
        target_approval: ToolApproval | None = None
        if approval_id:
            target_approval = db.get(ToolApproval, approval_id)
        elif execution_token:
            target_approval = db.scalar(
                select(ToolApproval).where(ToolApproval.execution_token == execution_token).limit(1)
            )
        if not target_approval:
            action, severity, reason = "deny", "high", "Referenced approval or execution token was not found."
        elif execution_token and target_approval.execution_token != execution_token:
            action, severity, reason = "deny", "critical", "Execution token does not match the referenced approval."
        elif target_approval.status != "approved":
            action = "deny"
            severity = "high"
            reason = f"Approval '{target_approval.id}' is not approved (status={target_approval.status})."
        elif target_approval.expires_at is not None and target_approval.expires_at <= now:
            target_approval.status = "expired"
            action, severity, reason = "deny", "high", f"Approval '{target_approval.id}' has expired."
        elif target_approval.consumed_at is not None:
            action = "deny"
            severity = "high"
            reason = f"Approval '{target_approval.id}' was already consumed; replay blocked."
        elif target_approval.fingerprint != fingerprint:
            action = "deny"
            severity = "critical"
            reason = (
                f"Arguments do not match approved fingerprint for '{target_approval.id}' "
                "(parameter tampering detected)."
            )
        else:
            target_approval.consumed_at = now
            approval = target_approval
            action = "allow"
            severity = "info"
            reason = f"Allowed via verified single-use approval '{target_approval.id}'."
    elif profile == "readonly" and not _tool_matches(READ_ONLY_TOOL_PATTERN, tool_name):
        action = "deny"
        severity = "high"
        reason = f"Blocked by readonly permission profile: tool '{tool_name}' is not read-only."
    else:
        policies = list(
            db.scalars(
                select(ToolPolicy)
                .where(ToolPolicy.enabled.is_(True))
                .order_by(ToolPolicy.priority.desc(), ToolPolicy.created_at.asc())
            )
        )
        context = {
            "tool": tool_name,
            "arguments": normalized_args,
            "raw_arguments": args,
            "normalized_paths": normalized_paths,
            "session_id": session_id or "",
            "agent": agent or "",
            "source": source,
            "permission_profile": profile,
        }
        action, policy, reason, severity = _select_action(policies, settings, context, tool_name)

        # Enforce path traversal escape protection for write-like tools even if path didn't match a specific OS prefix
        if (
            action == "allow"
            and _tool_matches(WRITE_TOOL_PATTERN, tool_name)
            and any(_is_path_outside_workspace(path) for path in normalized_paths)
        ):
            action = "require_approval" if profile == "default" else "deny"
            severity = "high"
            reason = "Normalized path escapes sandbox workspace (/workspace or /tmp)."

        # Apply stricter least-privilege profile overrides when policy engine allowed or fell through
        if profile in ("workspace", "strict") and policy is None and action == "allow":
            action = "deny"
            severity = "medium"
            reason = f"No policy matched under '{profile}' permission profile (default-deny enforced)."
        if profile == "strict" and action == "allow" and _tool_matches(SHELL_TOOL_PATTERN, tool_name):
            command = str(normalized_args.get("command") or normalized_args.get("cmd") or "").strip()
            if not command or not SAFE_STRICT_SHELL_RE.match(command):
                action = "require_approval"
                severity = "high"
                reason = "Strict permission profile requires human approval for non-allowlisted shell commands."

    decision_id = new_id("tdc")
    if action == "require_approval":
        pending = list(
            db.scalars(
                select(ToolApproval)
                .where(ToolApproval.fingerprint == fingerprint, ToolApproval.status == "pending")
                .order_by(ToolApproval.requested_at.desc())
            )
        )
        approval = next(
            (row for row in pending if row.expires_at is None or row.expires_at > now),
            None,
        )
        if approval is None:
            ttl = max(1, int(settings.tool_gate_approval_ttl_minutes))
            approval = ToolApproval(
                id=new_id("tap"),
                session_id=session_id,
                agent=agent,
                tool_name=tool_name[:160],
                arguments=normalized_args,
                fingerprint=fingerprint,
                policy_id=policy.id if policy else None,
                policy_name=policy.name if policy else None,
                severity=severity,
                reason=reason,
                status="pending",
                trace_id=trace_id,
                requested_at=now,
                expires_at=now + timedelta(minutes=ttl),
            )
            db.add(approval)
            approval_created = True

    decision = ToolDecision(
        id=decision_id,
        session_id=session_id,
        agent=agent,
        tool_name=tool_name[:160],
        arguments=args,
        decision=action,
        reason=reason,
        severity=severity,
        policy_id=policy.id if policy else None,
        policy_name=policy.name if policy else None,
        approval_id=approval.id if approval else None,
        trace_id=trace_id,
        source=source,
        call_id=call_id,
        idempotency_key=clean_idem,
        arguments_fingerprint=fingerprint,
        permission_profile=profile,
        created_at=now,
    )
    db.add(decision)
    if approval is not None and action == "require_approval":
        approval.decision_id = decision_id
    db.flush()

    args_preview = json.dumps(args, ensure_ascii=False, sort_keys=True)[:500]
    actor = agent or session_id or "unknown"
    if action == "require_approval" and approval is not None and approval_created:
        payload = {
            "approval_id": approval.id,
            "decision_id": decision_id,
            "tool": tool_name,
            "arguments": args,
            "session_id": session_id,
            "agent": agent,
            "policy_id": policy.id if policy else None,
            "policy_name": policy.name if policy else None,
            "severity": severity,
            "reason": reason,
            "source_system": "tool_gate",
            "recommendation": RECOMMENDATION_APPROVAL,
            "expires_at": iso(approval.expires_at),
        }
        publish_event(
            factory,
            settings,
            event_type="tool.approval.requested",
            severity=severity,
            title=f"工具调用待审批：{tool_name}（{actor}）",
            summary=(
                f"工具 {tool_name} 命中策略「{policy.name if policy else 'manual'}」({severity})，"
                f"需要人工审批后执行。参数：{args_preview}"
            ),
            source="tool_gate",
            session_id=session_id,
            trace_id=trace_id,
            dedupe_key=f"tool-approval:{approval.id}",
            notify=notify,
            payload=payload,
            db=db,
        )
        event_published = True
    elif action == "deny":
        payload = {
            "decision_id": decision_id,
            "tool": tool_name,
            "arguments": args,
            "session_id": session_id,
            "agent": agent,
            "policy_id": policy.id if policy else None,
            "policy_name": policy.name if policy else None,
            "severity": severity,
            "reason": reason,
            "source_system": "tool_gate",
            "recommendation": RECOMMENDATION_BLOCKED,
            "evidence": f"{tool_name} {args_preview}",
        }
        publish_event(
            factory,
            settings,
            event_type="tool.call.blocked",
            severity=severity,
            title=f"工具调用被拦截：{tool_name}（{actor}）",
            summary=(
                f"工具 {tool_name} 命中拒绝策略「{policy.name if policy else 'default deny'}」({severity})。"
                f"参数：{args_preview}"
            ),
            source="tool_gate",
            session_id=session_id,
            trace_id=trace_id,
            dedupe_key=f"tool-blocked:{decision_id}",
            notify=notify,
            payload=payload,
            db=db,
        )
        event_published = True

    return ToolGateResult(
        decision_id=decision_id,
        decision=action,
        reason=reason,
        severity=severity,
        policy_id=policy.id if policy else None,
        policy_name=policy.name if policy else None,
        approval_id=approval.id if approval else None,
        approval_created=approval_created,
        event_published=event_published,
        idempotent_replay=False,
        arguments_fingerprint=fingerprint,
        permission_profile=profile,
    )


def evaluate_gateway_tool_calls(
    factory: sessionmaker[Session],
    db: Session,
    settings: Settings,
    *,
    trace: Trace,
    tool_calls: list[dict[str, Any]],
    notify: bool = True,
) -> dict[str, Any] | None:
    """Evaluate model-proposed tool calls in a completed gateway trace."""
    if not tool_calls:
        return None
    results: list[dict[str, Any]] = []
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        name = str(function.get("name") or call.get("name") or "").strip()
        if not name:
            continue
        raw_arguments = function.get("arguments", call.get("arguments"))
        outcome = evaluate_tool_call(
            factory,
            db,
            settings,
            tool_name=name,
            arguments=raw_arguments,
            session_id=trace.session_id,
            agent=trace.client,
            trace_id=trace.id,
            source="gateway",
            call_id=str(call.get("id") or "") or None,
            notify=notify,
        )
        results.append(
            {
                "tool": name,
                "call_id": call.get("id"),
                "decision": outcome.decision,
                "reason": outcome.reason,
                "severity": outcome.severity,
                "policy_id": outcome.policy_id,
                "policy_name": outcome.policy_name,
                "approval_id": outcome.approval_id,
                "decision_id": outcome.decision_id,
            }
        )
    if not results:
        return None
    return {
        "decisions": results,
        "blocked": sum(1 for item in results if item["decision"] == "deny"),
        "pending_approvals": sum(1 for item in results if item["decision"] == "require_approval"),
    }


def decide_tool_approval(
    db: Session,
    approval_id: str,
    *,
    approve: bool,
    decided_by: str | None = None,
    note: str | None = None,
) -> ToolApproval:
    now = utcnow()
    expired = expire_overdue_approvals(db, now)
    approval = db.get(ToolApproval, approval_id)
    if not approval:
        raise ApprovalNotFound("Tool approval not found")
    if approval.status != "pending":
        if expired:
            db.commit()
        raise ApprovalConflict(f"Approval is already {approval.status}")
    approval.status = "approved" if approve else "denied"
    approval.decided_at = now
    approval.decided_by = (decided_by or "console").strip()[:120] or "console"
    approval.decision_note = (note or "").strip()[:2000] or None
    if approve:
        approval.execution_token = new_id("atk")
    db.commit()
    return approval


def record_tool_execution(
    factory: sessionmaker[Session],
    db: Session,
    settings: Settings,
    *,
    tool_name: str,
    arguments: Any = None,
    session_id: str | None = None,
    agent: str | None = None,
    trace_id: str | None = None,
    decision_id: str | None = None,
    approval_id: str | None = None,
    execution_token: str | None = None,
    call_id: str | None = None,
    idempotency_key: str | None = None,
    status: str = "executed",
    exit_code: int | None = None,
    duration_ms: int | None = None,
    output: str = "",
    error: str | None = None,
    notify: bool = True,
) -> tuple[ToolExecution, bool, list[str]]:
    """Persist an idempotent tool execution receipt and check for bypass/tampering/replay anomalies."""
    clean_idem = (idempotency_key or "").strip()[:160] or None
    if clean_idem:
        existing = db.scalar(select(ToolExecution).where(ToolExecution.idempotency_key == clean_idem).limit(1))
        if existing:
            return existing, True, []

    args = normalize_arguments(arguments)
    normalized_args, _ = normalize_path_arguments(args)
    fingerprint = approval_fingerprint(tool_name, normalized_args, session_id=session_id, agent=agent)
    redacted_output, redacted_count = redact_sensitive_text(output)
    now = utcnow()
    anomalies: list[str] = []

    decision_row = db.get(ToolDecision, decision_id) if decision_id else None
    if decision_row is None and call_id and session_id:
        decision_row = db.scalar(
            select(ToolDecision)
            .where(ToolDecision.session_id == session_id, ToolDecision.call_id == call_id)
            .order_by(ToolDecision.created_at.desc())
            .limit(1)
        )
    approval_row: ToolApproval | None = None
    if approval_id:
        approval_row = db.get(ToolApproval, approval_id)
    elif execution_token:
        approval_row = db.scalar(select(ToolApproval).where(ToolApproval.execution_token == execution_token).limit(1))
    elif decision_row and decision_row.approval_id:
        approval_row = db.get(ToolApproval, decision_row.approval_id)

    if status in ("executed", "failed", "timeout"):
        if decision_row is None and approval_row is None:
            anomalies.append("policy_bypassed:missing_decision")
        elif decision_row is not None:
            if decision_row.decision == "deny":
                anomalies.append("policy_bypassed:executed_after_deny")
            elif decision_row.decision == "require_approval" and (
                approval_row is None or approval_row.status != "approved"
            ):
                anomalies.append("policy_bypassed:unapproved_execution")
            if decision_row.arguments_fingerprint and decision_row.arguments_fingerprint != fingerprint:
                anomalies.append("argument_mismatch:tampered_after_decision")

        if approval_row is not None:
            if approval_row.fingerprint != fingerprint:
                anomalies.append("argument_mismatch:tampered_after_approval")
            if approval_row.consumed_by_execution_id is not None:
                anomalies.append("approval_replay:already_consumed")

    if call_id and session_id:
        prior_same_call = db.scalar(
            select(func.count())
            .select_from(ToolExecution)
            .where(ToolExecution.session_id == session_id, ToolExecution.call_id == call_id)
        )
        if prior_same_call:
            anomalies.append("duplicate_execution:same_call_id")

    exec_row = ToolExecution(
        id=new_id("tex"),
        session_id=session_id,
        agent=agent,
        trace_id=trace_id or (decision_row.trace_id if decision_row else None),
        decision_id=decision_row.id if decision_row else decision_id,
        approval_id=approval_row.id if approval_row else approval_id,
        call_id=call_id or (decision_row.call_id if decision_row else None),
        idempotency_key=clean_idem,
        tool_name=tool_name[:160],
        arguments=args,
        arguments_fingerprint=fingerprint,
        status=status,
        exit_code=exit_code,
        duration_ms=duration_ms,
        output_preview=redacted_output,
        error=(error or "")[:4000] or None,
        redacted_count=redacted_count,
        executed_at=now,
        created_at=now,
    )
    db.add(exec_row)
    db.flush()

    if approval_row is not None and approval_row.status == "approved" and approval_row.consumed_by_execution_id is None:
        approval_row.consumed_at = approval_row.consumed_at or now
        approval_row.consumed_by_execution_id = exec_row.id

    if anomalies and session_id:
        from .audit_service import ingest_event

        ingest_event(
            db,
            session_id=session_id,
            event_type="tool.governance_anomaly",
            ts=now,
            source="tool_gate",
            actor=agent or "agent",
            target=tool_name,
            detail={
                "execution_id": exec_row.id,
                "decision_id": exec_row.decision_id,
                "approval_id": exec_row.approval_id,
                "call_id": exec_row.call_id,
                "anomalies": anomalies,
                "status": status,
                "exit_code": exit_code,
            },
            severity="critical"
            if any(a.startswith(("policy_bypassed", "argument_mismatch")) for a in anomalies)
            else "high",
            agent=agent,
            settings=settings,
            factory=factory,
            notify=notify,
        )

    return exec_row, False, anomalies


def tool_gate_overview(db: Session, settings: Settings) -> dict[str, Any]:
    now = utcnow()
    if expire_overdue_approvals(db, now):
        db.commit()
    policy_total = db.scalar(select(func.count()).select_from(ToolPolicy)) or 0
    policy_enabled = db.scalar(select(func.count()).select_from(ToolPolicy).where(ToolPolicy.enabled.is_(True))) or 0
    decision_total = db.scalar(select(func.count()).select_from(ToolDecision)) or 0
    decision_rows = db.execute(select(ToolDecision.decision, func.count()).group_by(ToolDecision.decision)).all()
    decision_counts = {str(name): int(count) for name, count in decision_rows}
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    decisions_today = (
        db.scalar(select(func.count()).select_from(ToolDecision).where(ToolDecision.created_at >= today_start)) or 0
    )
    approval_rows = db.execute(select(ToolApproval.status, func.count()).group_by(ToolApproval.status)).all()
    approval_counts = {str(name): int(count) for name, count in approval_rows}
    return {
        "enabled": settings.tool_gate_enabled,
        "default_action": settings.tool_gate_default_action,
        "approval_ttl_minutes": settings.tool_gate_approval_ttl_minutes,
        "policies": {"total": int(policy_total), "enabled": int(policy_enabled)},
        "decisions": {
            "total": int(decision_total),
            "today": int(decisions_today),
            "allow": decision_counts.get("allow", 0),
            "deny": decision_counts.get("deny", 0),
            "require_approval": decision_counts.get("require_approval", 0),
        },
        "approvals": {
            "pending": approval_counts.get("pending", 0),
            "approved": approval_counts.get("approved", 0),
            "denied": approval_counts.get("denied", 0),
            "expired": approval_counts.get("expired", 0),
        },
    }
