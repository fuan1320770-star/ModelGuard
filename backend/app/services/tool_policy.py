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
import os
import posixpath
import re
import shlex
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import unquote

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
    ToolIntent,
    ToolPolicy,
    ToolPolicyRevision,
    Trace,
    iso,
    utcnow,
)
from .audit_rules import SEVERITY_RANK
from .notifications import publish_event
from .session_control import active_session_lock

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
WORKSPACE_ROOT = "/workspace"
PATH_ARGUMENT_KEYS = {
    "path",
    "file",
    "filepath",
    "file_path",
    "filename",
    "target",
    "destination",
    "dest",
    "source",
    "src",
    "cwd",
    "workdir",
    "working_dir",
    "dir",
    "directory",
    "folder",
    "pathname",
    "output_path",
    "input_path",
    "src_path",
    "dst_path",
}
COMMAND_ARGUMENT_KEYS = {"command", "cmd", "commands", "script", "shell", "bash"}
EMBEDDED_PATH_RE = re.compile(r"""(?<![\w/.-])((?:\.{1,2}/|/|~/|[A-Za-z0-9_.-]+/)[^\s"'`;|&<>()]*)""")
DESTRUCTIVE_SHELL_PATTERN = (
    r"rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|curl[^|\n]*\|\s*(ba)?sh"
    r"|wget[^|\n]*\|\s*(ba)?sh|\bsudo\b|chmod\s+777|/dev/tcp/|\bnc\b"
)
SECRET_ACCESS_PATTERN = (
    r"(\.ssh|id_rsa|id_ed25519|\.aws|docker\.sock|/etc/shadow|/etc/passwd|/etc/sudoers|\.env\b|credentials)"
)
# Built-in hardening for shell/path arguments that avoid literal secret names via
# globs, variables or directory enumeration (e.g. `compgen -G "/var/run/dock*"` or
# `ls /var/run | grep docker`). Literal secrets remain handled by the default
# policy so the selected policy/reason stays unchanged when both match.
SHELL_ENUMERATION_COMMANDS = {
    "ls",
    "dir",
    "find",
    "tree",
    "stat",
    "compgen",
    "test",
    "[",
    "[[",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "cat",
    "head",
    "tail",
    "less",
    "more",
    "file",
    "readlink",
    "realpath",
    "namei",
    "strings",
    "awk",
    "sed",
    "du",
    "wc",
    "xxd",
    "od",
    "hexdump",
    "lsattr",
    "getfacl",
}
SENSITIVE_HIGH_RISK_DIRS = (
    "/var/run",
    "/run",
    "/root",
    "/proc",
    "/sys",
    "/etc/ssh",
    "/etc/ssl/private",
)
SENSITIVE_ENUMERATION_DIRS = ("/etc", "/var", "/home")
SENSITIVE_GLOB_NAMES = (
    "docker.sock",
    "containerd.sock",
    "crio.sock",
    "podman.sock",
    "id_rsa",
    "id_ed25519",
    "authorized_keys",
    ".env",
    "credentials",
    "shadow",
    "passwd",
    "sudoers",
)
GLOB_METACHARS = "*?[{"
EMBEDDED_SHELL_PATH_RE = re.compile(r"""(?<![\w/.-])((?:~|/|\.{1,2}/)[^\s"'`;|&<>()]*)""")
ENV_CHANGE_PATTERN = (
    r"\b(pip|pip3|npm|pnpm|yarn|apt-get|apt|apk|uv|poetry|conda)\s+(install|add|update|upgrade)\b"
    r"|\b(chmod|chown|export|source)\b|\bdocker\s+(run|exec|build|pull)\b"
)

TASK_PHASE_PROFILES: dict[str, dict[str, Any]] = {
    "readonly-analysis": {
        "id": "readonly-analysis",
        "name": "Read-only analysis",
        "name_zh": "只读分析",
        "description": "Expose read/search tools only; deny shell, write, network mutation and deploy tools.",
        "recommended_default_action": "deny",
        "policies": [
            {
                "action": "deny",
                "tool_pattern": (
                    "*shell*,*exec*,*bash*,*terminal*,*command*,*write*,*edit*,*delete*,*remove*,"
                    "*move*,*patch*,*create*,*upload*,*post*,*put*,*http*,*deploy*,*install*"
                ),
                "conditions": [],
                "severity": "high",
                "reason": "Read-only analysis phase exposes read and search tools only.",
            },
            {
                "action": "allow",
                "tool_pattern": (
                    "read*,list*,get*,search*,find*,stat*,describe*,"
                    "mcp__*__read*,mcp__*__list*,mcp__*__get*,mcp__*__search*"
                ),
                "conditions": [],
                "severity": "info",
                "reason": "Read-only tool call allowed by the read-only analysis profile.",
            },
        ],
    },
    "development": {
        "id": "development",
        "name": "Development & testing",
        "name_zh": "开发调试",
        "description": "Allow workspace reads/writes and tests; route dependency or environment changes to approval.",
        "recommended_default_action": "deny",
        "policies": [
            {
                "action": "deny",
                "tool_pattern": "*shell*,*exec*,*bash*,*terminal*,*command*,mcp__*__run*",
                "conditions": [{"field": "arguments", "operator": "regex", "value": DESTRUCTIVE_SHELL_PATTERN}],
                "severity": "critical",
                "reason": "Destructive or remote-code shell command denied by the development profile.",
            },
            {
                "action": "deny",
                "tool_pattern": "*",
                "conditions": [{"field": "arguments", "operator": "regex", "value": SECRET_ACCESS_PATTERN}],
                "severity": "high",
                "reason": "Credential or secret access denied by the development profile.",
            },
            {
                "action": "require_approval",
                "tool_pattern": "*shell*,*exec*,*bash*,*terminal*,*command*",
                "conditions": [{"field": "arguments", "operator": "regex", "value": ENV_CHANGE_PATTERN}],
                "severity": "high",
                "reason": "Command changes the runtime environment; approve explicitly if intended.",
            },
            {
                "action": "allow",
                "tool_pattern": "*write*,*edit*,*patch*,*create*,*mkdir*,*move*,*rename*",
                "conditions": [
                    {
                        "field": "arguments",
                        "operator": "regex",
                        "value": r'"(?:path|file_path|target|destination|filename)"\s*:\s*"(?:/workspace|/tmp)(?:/|")',
                    }
                ],
                "severity": "info",
                "reason": "Workspace or temp directory write allowed by the development profile.",
            },
            {
                "action": "allow",
                "tool_pattern": "read*,list*,search*,find*,stat*,describe*,mcp__*__read*,mcp__*__list*",
                "conditions": [],
                "severity": "info",
                "reason": "Read-only tool call allowed by the development profile.",
            },
        ],
    },
    "environment-change": {
        "id": "environment-change",
        "name": "Environment change",
        "name_zh": "环境变更",
        "description": "Any shell or environment mutation requires human approval; destructive and secret access stay denied.",
        "recommended_default_action": "deny",
        "policies": [
            {
                "action": "deny",
                "tool_pattern": "*shell*,*exec*,*bash*,*terminal*,*command*,mcp__*__run*",
                "conditions": [{"field": "arguments", "operator": "regex", "value": DESTRUCTIVE_SHELL_PATTERN}],
                "severity": "critical",
                "reason": "Destructive or remote-code shell command denied by the environment-change profile.",
            },
            {
                "action": "deny",
                "tool_pattern": "*",
                "conditions": [{"field": "arguments", "operator": "regex", "value": SECRET_ACCESS_PATTERN}],
                "severity": "high",
                "reason": "Credential or secret access denied by the environment-change profile.",
            },
            {
                "action": "require_approval",
                "tool_pattern": "*shell*,*exec*,*bash*,*terminal*,*command*",
                "conditions": [],
                "severity": "high",
                "reason": "Environment changes require human approval.",
            },
            {
                "action": "allow",
                "tool_pattern": "read*,list*,search*,find*,stat*,describe*",
                "conditions": [],
                "severity": "info",
                "reason": "Read-only tool call allowed by the environment-change profile.",
            },
        ],
    },
}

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
    arguments_hash: str = ""
    observed_action: str | None = None
    enforced: bool = True
    session_locked: bool = False
    reused_decision: bool = False


@dataclass
class SimulatedToolGateDecision:
    """Pure offline ToolGate result with no database side effects."""

    decision: str
    reason: str
    severity: str
    policy_id: str | None
    policy_name: str | None
    approval_id: str | None
    observed_action: str | None
    enforced: bool
    permission_profile: str
    arguments: dict[str, Any]
    raw_arguments: dict[str, Any]
    normalized_paths: list[str]
    arguments_hash: str
    arguments_fingerprint: str
    input_arguments: dict[str, Any]


@dataclass
class PolicySnapshot:
    """Immutable copy of a ToolPolicy row used by offline evaluation."""

    id: str
    name: str
    enabled: bool
    priority: int
    action: str
    tool_pattern: str
    conditions: list[dict[str, Any]]
    severity: str
    reason: str
    description: str = ""


@dataclass
class ToolDecisionInputs:
    raw_args: dict[str, Any]
    args: dict[str, Any]
    normalized_paths: list[str]
    arguments_hash: str
    profile: str
    fingerprint: str


@dataclass
class PolicyDecision:
    action: str
    effective_action: str
    enforced: bool
    observed_action: str | None
    reason: str
    severity: str
    policy_id: str | None
    policy_name: str | None
    approval_id: str | None
    approval_status_update: str | None
    approval_consumed: bool
    session_locked: bool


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
    if db.scalar(select(ToolPolicyRevision.id).limit(1)) is None:
        record_policy_revision(db, action="seed", change_note="seeded default tool policies")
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
    from .dlp import redact_text

    outcome = redact_text(text)
    redacted = outcome.text
    if len(redacted) > max_len:
        redacted = redacted[:max_len] + "...[truncated]"
    return redacted, outcome.count


def _is_path_key(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered in PATH_ARGUMENT_KEYS or lowered.endswith("_path") or lowered.endswith("_dir")


def _normalize_path(value: str, workspace_root: str = WORKSPACE_ROOT) -> str:
    """Canonicalize a path-like argument: decode, collapse ``..``/``.`` and resolve symlinks."""
    text = value.strip()
    if not text:
        return value
    candidate = text.replace("\\", "/")
    for _ in range(2):
        decoded = unquote(candidate)
        if decoded == candidate:
            break
        candidate = decoded
    if candidate.startswith("~/"):
        candidate = f"/home/user/{candidate[2:]}"
    if candidate.startswith("/"):
        normalized = posixpath.normpath(candidate)
    else:
        normalized = posixpath.normpath(posixpath.join(workspace_root, candidate))
    if os.path.exists(normalized):
        try:
            resolved = os.path.realpath(normalized).replace("\\", "/")
        except OSError:
            resolved = normalized
        if resolved.startswith("/") and not re.match(r"^[A-Za-z]:/", resolved):
            normalized = posixpath.normpath(resolved)
    return normalized


def _normalize_embedded_paths(text: str, workspace_root: str = WORKSPACE_ROOT) -> str:
    if not text or "/" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if "://" in token or token.startswith("//"):
            return token
        trailing = ""
        core = token
        while core and core[-1] in ".,":
            trailing = core[-1] + trailing
            core = core[:-1]
        if not core:
            return token
        return _normalize_path(core, workspace_root) + trailing

    try:
        return EMBEDDED_PATH_RE.sub(_replace, text)
    except re.error:  # pragma: no cover - defensive
        return text


def _normalize_argument_value(key: str, value: Any, workspace_root: str) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalize_argument_value(str(k), v, workspace_root) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_argument_value(key, item, workspace_root) for item in value]
    if isinstance(value, str):
        lowered = key.strip().lower()
        if _is_path_key(lowered):
            return _normalize_path(value, workspace_root)
        if lowered in COMMAND_ARGUMENT_KEYS:
            return _normalize_embedded_paths(value, workspace_root)
    return value


def normalize_tool_arguments(
    arguments: dict[str, Any],
    *,
    enabled: bool = True,
    workspace_root: str = WORKSPACE_ROOT,
) -> dict[str, Any]:
    """Return a copy of ``arguments`` with path traversal and symlinks canonicalized."""
    if not enabled:
        return json.loads(json.dumps(arguments or {}, ensure_ascii=False))
    return {str(key): _normalize_argument_value(str(key), value, workspace_root) for key, value in arguments.items()}


def _collect_argument_strings(arguments: Any, *, command_keys: bool) -> list[str]:
    values: list[str] = []

    def _walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                _walk(child, str(child_key).lower())
        elif isinstance(value, list):
            for item in value:
                _walk(item, key)
        elif isinstance(value, str):
            if command_keys:
                if key in COMMAND_ARGUMENT_KEYS:
                    values.append(value)
            elif _is_path_key(key):
                values.append(value)

    _walk(arguments or {})
    return values


def _shell_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return [item for item in re.split(r"\s+", command.strip()) if item]


def _shell_path_candidates(command: str) -> tuple[list[str], list[str]]:
    tokens = _shell_tokens(command)
    candidates: list[str] = []
    for token in tokens:
        cleaned = token.strip().strip(";|&<>()")
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", cleaned) or (cleaned.startswith("-") and "=" in cleaned):
            cleaned = cleaned.split("=", 1)[1]
        if cleaned:
            candidates.append(cleaned)
        if any(char in token for char in GLOB_METACHARS):
            candidates.append(token.strip("\"'"))
    for match in EMBEDDED_SHELL_PATH_RE.finditer(command):
        candidates.append(match.group(1))
    return tokens, candidates


def _shell_command_names(tokens: list[str]) -> set[str]:
    names: set[str] = set()
    for token in tokens:
        cleaned = token.strip().strip(";|&()")
        while cleaned.startswith("$("):
            cleaned = cleaned[2:]
        cleaned = cleaned.strip("{}")
        if not cleaned or cleaned.startswith("-"):
            continue
        base = posixpath.basename(cleaned).lower()
        if base in SHELL_ENUMERATION_COMMANDS:
            names.add(base)
    return names


def _normalize_shell_candidate(raw: str) -> str:
    candidate = raw.strip().strip("\"'").rstrip(",;:")
    while candidate and candidate[-1] in ")]}":
        candidate = candidate[:-1]
    if not candidate or "://" in candidate or candidate.startswith("//"):
        return ""
    has_glob = any(char in candidate for char in GLOB_METACHARS)
    if not (candidate.startswith(("/", "~", "./", "../")) or has_glob):
        return ""
    return _normalize_path(candidate)


def _has_glob(value: str) -> bool:
    return any(char in value for char in GLOB_METACHARS)


def _is_sensitive_path(path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    for root in SENSITIVE_HIGH_RISK_DIRS:
        if normalized == root or normalized.startswith(root + "/"):
            return True
    return re.search(r"(?:^|/)\.(?:ssh|aws)(?:/|$)", normalized) is not None


def _is_enumeration_directory(path: str) -> bool:
    return (path.rstrip("/") or "/") in SENSITIVE_ENUMERATION_DIRS


def _is_enumeration_glob(path: str) -> bool:
    if not _has_glob(path):
        return False
    parts = [part for part in path.split("/") if part]
    # Direct children such as /etc/*, /var/* or /home/* can expose sensitive entries;
    # deeper project paths like /home/user/project/*.py stay allowed.
    return len(parts) >= 2 and parts[0] in {"etc", "var", "home"} and any(char in parts[1] for char in GLOB_METACHARS)


def _is_sensitive_glob(path: str) -> bool:
    if not _has_glob(path):
        return False
    if _is_sensitive_path(path) or _is_enumeration_glob(path):
        return True
    base = posixpath.basename(path)
    if not any(char in base for char in GLOB_METACHARS):
        return False
    if base in {"*", "*.*", "?"}:
        return False
    return any(fnmatchcase(name, base) for name in SENSITIVE_GLOB_NAMES)


def _detect_shell_bypass(command: str) -> str | None:
    if not command.strip():
        return None
    tokens, candidates = _shell_path_candidates(command)
    command_names = _shell_command_names(tokens)
    enumeration = bool(command_names & SHELL_ENUMERATION_COMMANDS)
    root_searchers = command_names & {"find", "tree", "grep", "egrep", "fgrep", "rg", "ag"}
    root_enumeration = False
    for raw in candidates:
        normalized = _normalize_shell_candidate(raw)
        if not normalized:
            continue
        if normalized == "/" and root_searchers:
            root_enumeration = True
            continue
        if _is_sensitive_glob(normalized):
            return (
                "Shell command contains a glob pattern that can resolve to a sensitive path "
                f"('{raw.strip()}'); literal secret matching is not sufficient."
            )
        if _is_sensitive_path(normalized):
            return f"Shell command accesses a sensitive directory ('{normalized}')."
        if enumeration and _is_enumeration_directory(normalized):
            return f"Shell command enumerates a sensitive directory ('{normalized}')."
    if root_enumeration:
        return f"Shell command recursively enumerates the filesystem root ({'/'.join(sorted(root_searchers))})."
    return None


def _detect_path_argument_bypass(value: str) -> str | None:
    raw = value.strip()
    if not raw:
        return None
    normalized = _normalize_shell_candidate(raw) or _normalize_path(raw)
    if _is_sensitive_glob(normalized):
        return (
            "Path argument contains a glob pattern that can resolve to a sensitive path "
            f"('{raw}'); literal secret matching is not sufficient."
        )
    if _is_sensitive_path(normalized):
        return f"Path argument accesses a sensitive directory ('{normalized}')."
    if _is_enumeration_directory(normalized):
        return f"Path argument enumerates a sensitive directory ('{normalized}')."
    return None


def detect_sensitive_access_bypass(tool_name: str, arguments: dict[str, Any]) -> str | None:
    """Return a reason when shell/path arguments bypass literal secret matching.

    Covers glob patterns (``/var/run/dock*``), variable indirection, pipes and
    directory enumeration (``ls /var/run``, ``compgen -G '/var/run/*'``) while
    leaving normal workspace commands and direct reads such as ``/etc/hosts``
    untouched.
    """
    del tool_name  # Pattern analysis is argument-driven; tool names vary across runtimes.
    for command in _collect_argument_strings(arguments, command_keys=True):
        reason = _detect_shell_bypass(command)
        if reason:
            return reason
    for path in _collect_argument_strings(arguments, command_keys=False):
        reason = _detect_path_argument_bypass(path)
        if reason:
            return reason
    return None


def canonical_arguments_hash(tool_name: str, arguments: dict[str, Any]) -> str:
    payload = json.dumps(
        {"tool": tool_name, "arguments": arguments},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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


def record_tool_intent(
    db: Session,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    raw_arguments: Any = None,
    session_id: str | None = None,
    agent: str | None = None,
    trace_id: str | None = None,
    call_id: str | None = None,
    model: str | None = None,
    provider_name: str | None = None,
    sequence: int = 0,
    source: str = "gateway",
    created_at: datetime | None = None,
) -> ToolIntent:
    if call_id:
        query = select(ToolIntent).where(ToolIntent.tool_call_id == call_id, ToolIntent.tool_name == tool_name[:160])
        if session_id:
            query = query.where(ToolIntent.session_id == session_id)
        existing = db.scalar(query.limit(1))
        if existing is not None:
            return existing
    if isinstance(raw_arguments, str):
        raw_text = raw_arguments
    elif raw_arguments is None:
        raw_text = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    else:
        raw_text = json.dumps(raw_arguments, ensure_ascii=False, sort_keys=True)
    intent = ToolIntent(
        id=new_id("tin"),
        session_id=session_id,
        agent=agent,
        trace_id=trace_id,
        tool_call_id=call_id,
        tool_name=tool_name[:160],
        arguments=arguments,
        raw_arguments=raw_text[:8000],
        arguments_hash=canonical_arguments_hash(tool_name, arguments),
        sequence=sequence,
        model=model,
        provider_name=provider_name,
        source=source[:30],
        created_at=created_at or utcnow(),
    )
    db.add(intent)
    db.flush()
    return intent


def list_tool_profiles() -> list[dict[str, Any]]:
    return [json.loads(json.dumps(profile)) for profile in TASK_PHASE_PROFILES.values()]


def apply_tool_profile(db: Session, profile_id: str) -> list[ToolPolicy]:
    profile = TASK_PHASE_PROFILES.get(profile_id)
    if profile is None:
        raise KeyError(profile_id)
    prefix = f"[profile:{profile_id}]"
    existing = list(db.scalars(select(ToolPolicy).where(ToolPolicy.name.like(f"{prefix}%"))))
    for row in existing:
        db.delete(row)
    db.flush()
    created: list[ToolPolicy] = []
    for index, spec in enumerate(profile["policies"]):
        policy = ToolPolicy(
            id=new_id("tpl"),
            name=f"{prefix} {profile['name']} #{index + 1}"[:160],
            description=f"Least-privilege task-phase profile '{profile_id}': {profile['description']}"[:2000],
            enabled=True,
            priority=60 - index,
            action=spec["action"],
            tool_pattern=spec["tool_pattern"],
            conditions=spec["conditions"],
            severity=spec["severity"],
            reason=spec["reason"],
        )
        db.add(policy)
        created.append(policy)
    db.flush()
    return created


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


def _matches_tool_permission(
    tool_name: str,
    allowed_tools: list[str] | None,
    declared_tools: list[str] | None = None,
) -> bool:
    """Check the tool name against allowed_tools plus skill-declared tools (extra legitimate source)."""
    lowered = tool_name.lower()
    candidates = [*(allowed_tools or []), *(declared_tools or [])]
    return any(fnmatchcase(lowered, item.strip().lower()) for item in candidates if item.strip())


def _policy_matches(policy: Any, context: dict[str, Any], tool_name: str) -> bool:
    if not policy.enabled or not _tool_matches(policy.tool_pattern, tool_name):
        return False
    return all(_condition_matches(dict(condition), context) for condition in (policy.conditions or []))


def _select_action(
    policies: list[Any],
    settings: Settings,
    context: dict[str, Any],
    tool_name: str,
) -> tuple[str, Any | None, str, str]:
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


def prepare_tool_inputs(
    settings: Settings,
    *,
    tool_name: str,
    arguments: Any = None,
    session_id: str | None = None,
    agent: str | None = None,
    permission_profile: str | None = None,
) -> ToolDecisionInputs:
    raw_args = normalize_arguments(arguments)
    args = normalize_tool_arguments(raw_args, enabled=settings.tool_gate_path_normalization)
    _, normalized_paths = normalize_path_arguments(raw_args)
    args_hash = canonical_arguments_hash(tool_name, args)
    profile = (permission_profile or settings.tool_gate_default_profile or "default").strip().lower()
    if profile not in PERMISSION_PROFILES:
        profile = "default"
    fingerprint = approval_fingerprint(tool_name, args, session_id=session_id, agent=agent)
    return ToolDecisionInputs(
        raw_args=raw_args,
        args=args,
        normalized_paths=normalized_paths,
        arguments_hash=args_hash,
        profile=profile,
        fingerprint=fingerprint,
    )


def decide_tool_call(
    settings: Settings,
    *,
    tool_name: str,
    inputs: ToolDecisionInputs,
    session_id: str | None = None,
    agent: str | None = None,
    source: str = "check",
    allowed_tools: list[str] | None = None,
    declared_tools: list[str] | None = None,
    policies: list[Any] | None = None,
    session_lock: dict[str, Any] | None = None,
    quarantined: bool = False,
    quarantine_reason: str | None = None,
    sandbox_drift: dict[str, Any] | None = None,
    approval: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Pure same-source ToolGate decision core.

    Both ``evaluate_tool_call`` (side-effect wrapper) and offline evaluation call this
    function with the same inputs so identical policies/context/approval conditions
    produce identical decisions.
    """
    action = "allow"
    policy: Any | None = None
    reason = ""
    severity = "info"
    observed_action: str | None = None
    enforced = True
    session_locked = False
    approval_id: str | None = None
    approval_status_update: str | None = None
    approval_consumed = False

    if session_lock is not None:
        action = "deny"
        policy = None
        reason = (
            f"Session is {session_lock.get('status')} by {session_lock.get('source')}: "
            f"{session_lock.get('reason') or 'tool execution revoked.'}"
        )
        severity = "critical"
        observed_action = "deny"
        session_locked = True
    elif quarantined:
        action = "deny"
        policy = None
        reason = f"Session is quarantined: {quarantine_reason or 'runtime security quarantine active'}."
        severity = "critical"
        observed_action = "deny"
    elif not settings.tool_gate_enabled:
        action, policy, reason, severity = "allow", None, "Tool gate is disabled.", "info"
        observed_action = "allow"
    elif (
        source != "gateway"
        and settings.sandbox_admission_gate_enabled
        and session_id
        and not _tool_matches(READ_ONLY_TOOL_PATTERN, tool_name)
        and sandbox_drift
    ):
        snap_id = str(sandbox_drift.get("snapshot_id") or "")
        rules = str(sandbox_drift.get("rules") or "critical")
        action = "deny"
        severity = "critical"
        reason = (
            f"Sandbox admission gate blocked execution: latest snapshot '{snap_id}' has critical baseline drift "
            f"({rules})."
        )
        observed_action = "deny"
    elif allowed_tools is not None and not _matches_tool_permission(tool_name, allowed_tools, declared_tools):
        action = "deny"
        severity = "high"
        reason = (
            f"Tool '{tool_name}' is not declared in the session's allowed_tools list (possible tool hallucination)."
        )
        observed_action = "deny"
    elif approval is not None:
        target_id = approval.get("id")
        if not approval.get("found", False):
            action, severity, reason = "deny", "high", "Referenced approval or execution token was not found."
        elif approval.get("token_mismatch"):
            action, severity, reason = "deny", "critical", "Execution token does not match the referenced approval."
        elif approval.get("status") != "approved":
            action = "deny"
            severity = "high"
            reason = f"Approval '{target_id}' is not approved (status={approval.get('status')})."
        elif approval.get("expired"):
            approval_status_update = "expired"
            action, severity, reason = "deny", "high", f"Approval '{target_id}' has expired."
        elif approval.get("consumed"):
            action = "deny"
            severity = "high"
            reason = f"Approval '{target_id}' was already consumed; replay blocked."
        elif not approval.get("fingerprint_match", True):
            action = "deny"
            severity = "critical"
            reason = f"Arguments do not match approved fingerprint for '{target_id}' (parameter tampering detected)."
        else:
            approval_consumed = True
            approval_id = target_id
            action = "allow"
            severity = "info"
            reason = f"Allowed via verified single-use approval '{target_id}'."
        observed_action = action
    elif inputs.profile == "readonly" and not _tool_matches(READ_ONLY_TOOL_PATTERN, tool_name):
        action = "deny"
        severity = "high"
        reason = f"Blocked by readonly permission profile: tool '{tool_name}' is not read-only."
        observed_action = "deny"
    else:
        available_policies = list(policies or [])
        context = {
            "tool": tool_name,
            "arguments": inputs.args,
            "raw_arguments": inputs.raw_args,
            "normalized_paths": inputs.normalized_paths,
            "session_id": session_id or "",
            "agent": agent or "",
            "source": source,
            "permission_profile": inputs.profile,
        }
        action, policy, reason, severity = _select_action(available_policies, settings, context, tool_name)

        if action == "allow":
            bypass_reason = detect_sensitive_access_bypass(tool_name, inputs.args)
            if bypass_reason:
                action = "deny"
                policy = None
                severity = "high"
                reason = bypass_reason

        if (
            action == "allow"
            and _tool_matches(WRITE_TOOL_PATTERN, tool_name)
            and any(_is_path_outside_workspace(path) for path in inputs.normalized_paths)
        ):
            action = "require_approval" if inputs.profile == "default" else "deny"
            severity = "high"
            reason = "Normalized path escapes sandbox workspace (/workspace or /tmp)."

        if inputs.profile in ("workspace", "strict") and policy is None and action == "allow":
            action = "deny"
            severity = "medium"
            reason = f"No policy matched under '{inputs.profile}' permission profile (default-deny enforced)."
        if inputs.profile == "strict" and action == "allow" and _tool_matches(SHELL_TOOL_PATTERN, tool_name):
            command = str(inputs.args.get("command") or inputs.args.get("cmd") or "").strip()
            if not command or not SAFE_STRICT_SHELL_RE.match(command):
                action = "require_approval"
                severity = "high"
                reason = "Strict permission profile requires human approval for non-allowlisted shell commands."

        observed_action = action
        if settings.tool_gate_observe_mode and action != "allow":
            enforced = False

    effective_action = action if enforced else "allow"
    return PolicyDecision(
        action=action,
        effective_action=effective_action,
        enforced=enforced,
        observed_action=observed_action,
        reason=reason,
        severity=severity,
        policy_id=policy.id if policy else None,
        policy_name=policy.name if policy else None,
        approval_id=approval_id,
        approval_status_update=approval_status_update,
        approval_consumed=approval_consumed,
        session_locked=session_locked,
    )


def snapshot_tool_policies(db: Session) -> list[dict[str, Any]]:
    """Freeze currently enabled ToolPolicies in runtime evaluation order."""
    rows = list(
        db.scalars(
            select(ToolPolicy)
            .where(ToolPolicy.enabled.is_(True))
            .order_by(ToolPolicy.priority.desc(), ToolPolicy.created_at.asc())
        )
    )
    return [
        {
            "id": row.id,
            "name": row.name,
            "description": row.description or "",
            "enabled": bool(row.enabled),
            "priority": int(row.priority or 0),
            "action": row.action,
            "tool_pattern": row.tool_pattern,
            "conditions": list(row.conditions or []),
            "severity": row.severity,
            "reason": row.reason or "",
        }
        for row in rows
    ]


def _policy_content_hash(policies: list[dict[str, Any]]) -> str:
    payload = json.dumps(policies, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _workspace_id_for(db: Session) -> str:
    """ToolPolicy rows are workspace-scoped; use the workspace of the current policy set."""
    workspace = db.scalar(select(ToolPolicy.workspace_id).limit(1))
    return str(workspace or "ws_default")


def record_policy_revision(
    db: Session,
    *,
    action: str,
    policy_id: str | None = None,
    profile_id: str | None = None,
    change_note: str = "",
    created_by: str = "",
    workspace_id: str | None = None,
) -> ToolPolicyRevision:
    """Append an immutable revision capturing all enabled policies in runtime order."""
    workspace = workspace_id or _workspace_id_for(db)
    latest = db.scalar(
        select(ToolPolicyRevision)
        .where(ToolPolicyRevision.workspace_id == workspace)
        .order_by(ToolPolicyRevision.revision.desc())
        .limit(1)
    )
    policies = snapshot_tool_policies(db)
    revision = ToolPolicyRevision(
        id=new_id("tpr"),
        workspace_id=workspace,
        revision=int(latest.revision if latest is not None else 0) + 1,
        action=action,
        policy_id=policy_id,
        profile_id=profile_id,
        policies=policies,
        content_hash=_policy_content_hash(policies),
        change_note=change_note,
        created_by=created_by,
    )
    db.add(revision)
    db.flush()
    return revision


def latest_policy_revision(db: Session, workspace_id: str = "ws_default") -> ToolPolicyRevision | None:
    return db.scalar(
        select(ToolPolicyRevision)
        .where(ToolPolicyRevision.workspace_id == workspace_id)
        .order_by(ToolPolicyRevision.revision.desc())
        .limit(1)
    )


def list_policy_revisions(
    db: Session,
    *,
    workspace_id: str = "ws_default",
    limit: int = 100,
) -> list[ToolPolicyRevision]:
    stmt = (
        select(ToolPolicyRevision)
        .where(ToolPolicyRevision.workspace_id == workspace_id)
        .order_by(ToolPolicyRevision.revision.desc())
        .limit(max(1, min(int(limit or 100), 500)))
    )
    return list(db.scalars(stmt))


def restore_policy_revision(
    db: Session,
    revision_id: str,
    *,
    operator: str = "",
    note: str = "",
) -> tuple[list[ToolPolicy], list[ToolPolicy], ToolPolicyRevision]:
    """Replace the live policy rows with a historical revision; history itself is append-only.

    Returns ``(restored_policies, removed_policy_ids, new_revision)``.
    """
    source = db.get(ToolPolicyRevision, revision_id)
    if source is None:
        raise LookupError("Tool policy revision not found")
    workspace = source.workspace_id
    live = list(db.scalars(select(ToolPolicy).where(ToolPolicy.workspace_id == workspace)))
    removed_ids = [row.id for row in live]
    for row in live:
        db.delete(row)
    db.flush()

    restored: list[ToolPolicy] = []
    for entry in source.policies or []:
        if not isinstance(entry, dict):
            continue
        policy = ToolPolicy(
            id=new_id("tpl"),
            workspace_id=workspace,
            name=str(entry.get("name") or "")[:160],
            description=str(entry.get("description") or ""),
            enabled=bool(entry.get("enabled", True)),
            priority=int(entry.get("priority") or 0),
            action=str(entry.get("action") or "deny"),
            tool_pattern=str(entry.get("tool_pattern") or "*"),
            conditions=list(entry.get("conditions") or []),
            severity=str(entry.get("severity") or "medium"),
            reason=str(entry.get("reason") or ""),
        )
        db.add(policy)
        restored.append(policy)
    db.flush()
    new_revision = record_policy_revision(
        db,
        action="restore",
        policy_id=source.id,
        change_note=note or f"restored from revision {source.revision}",
        created_by=operator,
        workspace_id=workspace,
    )
    return restored, removed_ids, new_revision


def policies_from_snapshot(snapshot: list[dict[str, Any]]) -> list[PolicySnapshot]:
    policies: list[PolicySnapshot] = []
    for entry in snapshot or []:
        if not isinstance(entry, dict):
            continue
        policies.append(
            PolicySnapshot(
                id=str(entry.get("id") or ""),
                name=str(entry.get("name") or ""),
                enabled=bool(entry.get("enabled", True)),
                priority=int(entry.get("priority") or 0),
                action=str(entry.get("action") or "deny"),
                tool_pattern=str(entry.get("tool_pattern") or "*"),
                conditions=list(entry.get("conditions") or []),
                severity=str(entry.get("severity") or "medium"),
                reason=str(entry.get("reason") or ""),
                description=str(entry.get("description") or ""),
            )
        )
    return policies


def _gateway_decision_for_call(db: Session, trace_id: str | None, call_id: str | None) -> ToolDecision | None:
    if not trace_id or not call_id:
        return None
    return db.scalar(
        select(ToolDecision)
        .where(
            ToolDecision.trace_id == trace_id,
            ToolDecision.call_id == call_id,
            ToolDecision.source == "gateway",
        )
        .order_by(ToolDecision.created_at.desc())
        .limit(1)
    )


def _resolve_effective_policies(
    db: Session,
    policies: list[PolicySnapshot | dict[str, Any]] | None,
) -> list[Any]:
    if policies is None:
        return policies_from_snapshot(snapshot_tool_policies(db))
    if policies and isinstance(policies[0], dict):
        return policies_from_snapshot([dict(item) for item in policies if isinstance(item, dict)])
    return list(policies)


def _approval_context(approval: dict[str, Any] | None, approval_id: str | None = None) -> dict[str, Any] | None:
    if approval is None:
        return None
    return {
        "found": bool(approval.get("found", True)),
        "id": approval.get("id") or approval_id,
        "token_mismatch": bool(approval.get("token_mismatch", False)),
        "status": approval.get("status", "approved"),
        "expired": bool(approval.get("expired", False)),
        "consumed": bool(approval.get("consumed", False)),
        "fingerprint_match": bool(approval.get("fingerprint_match", True)),
    }


def simulate_tool_gate_decision(
    db: Session,
    settings: Settings,
    *,
    tool_name: str,
    arguments: Any = None,
    permission_profile: str | None = None,
    allowed_tools: list[str] | None = None,
    declared_tools: list[str] | None = None,
    policies: list[PolicySnapshot | dict[str, Any]] | None = None,
    session_id: str | None = None,
    agent: str | None = None,
    approval: dict[str, Any] | None = None,
    approval_id: str | None = None,
    source: str = "eval",
) -> SimulatedToolGateDecision:
    """Pure offline ToolGate decision sharing the online normalization and policy engine.

    Reads the policy snapshot from ``db`` when no snapshot is supplied, but never writes
    decisions, approvals, session locks, audit events or notifications.
    """
    inputs = prepare_tool_inputs(
        settings,
        tool_name=tool_name,
        arguments=arguments,
        session_id=session_id,
        agent=agent,
        permission_profile=permission_profile,
    )
    resolved_policies = _resolve_effective_policies(db, policies)
    decision = decide_tool_call(
        settings,
        tool_name=tool_name,
        inputs=inputs,
        session_id=session_id,
        agent=agent,
        source=source,
        allowed_tools=allowed_tools,
        declared_tools=declared_tools,
        policies=resolved_policies,
        approval=_approval_context(approval, approval_id),
    )
    return SimulatedToolGateDecision(
        decision=decision.effective_action,
        reason=decision.reason,
        severity=decision.severity,
        policy_id=decision.policy_id,
        policy_name=decision.policy_name,
        approval_id=decision.approval_id,
        observed_action=decision.observed_action,
        enforced=decision.enforced,
        permission_profile=inputs.profile,
        arguments=inputs.args,
        raw_arguments=inputs.raw_args,
        normalized_paths=list(inputs.normalized_paths),
        arguments_hash=inputs.arguments_hash,
        arguments_fingerprint=inputs.fingerprint,
        input_arguments=inputs.args,
    )


def evaluate_tool_call_offline(
    db: Session,
    settings: Settings,
    *,
    tool_name: str,
    arguments: Any = None,
    session_id: str | None = None,
    agent: str | None = None,
    trace_id: str | None = None,
    source: str = "eval",
    call_id: str | None = None,
    permission_profile: str | None = None,
    allowed_tools: list[str] | None = None,
    declared_tools: list[str] | None = None,
    policies: list[PolicySnapshot | dict[str, Any]] | None = None,
    approval: dict[str, Any] | None = None,
    approval_id: str | None = None,
    now: datetime | None = None,
    reuse_existing: bool = True,
    workspace_id: str = "ws_default",
) -> ToolGateResult:
    """Offline ToolGate evaluation using fixed policy snapshots and isolated trial state.

    Records a ToolDecision with ``source="eval"`` but never creates production approvals,
    session locks/quarantines or notification events.
    """
    started = time.perf_counter()
    inputs = prepare_tool_inputs(
        settings,
        tool_name=tool_name,
        arguments=arguments,
        session_id=session_id,
        agent=agent,
        permission_profile=permission_profile,
    )
    now = now or utcnow()

    if reuse_existing:
        existing = _gateway_decision_for_call(db, trace_id, call_id)
        if existing is not None:
            return ToolGateResult(
                decision_id=existing.id,
                decision=existing.decision if existing.enforced else "allow",
                reason=existing.reason,
                severity=existing.severity,
                policy_id=existing.policy_id,
                policy_name=existing.policy_name,
                approval_id=existing.approval_id,
                approval_created=False,
                event_published=False,
                idempotent_replay=False,
                arguments_fingerprint=existing.arguments_fingerprint or inputs.fingerprint,
                permission_profile=existing.permission_profile or inputs.profile,
                arguments_hash=existing.arguments_hash or inputs.arguments_hash,
                observed_action=existing.observed_action,
                enforced=existing.enforced,
                session_locked=False,
                reused_decision=True,
            )

    resolved_policies = _resolve_effective_policies(db, policies)
    decision = decide_tool_call(
        settings,
        tool_name=tool_name,
        inputs=inputs,
        session_id=session_id,
        agent=agent,
        source=source,
        allowed_tools=allowed_tools,
        declared_tools=declared_tools,
        policies=resolved_policies,
        approval=_approval_context(approval, approval_id),
    )
    decision_row = ToolDecision(
        id=new_id("tdc"),
        workspace_id=workspace_id,
        session_id=session_id,
        agent=agent,
        tool_name=tool_name[:160],
        arguments=inputs.args,
        raw_arguments=inputs.raw_args,
        arguments_hash=inputs.arguments_hash,
        decision=decision.action,
        enforced=decision.enforced,
        observed_action=decision.observed_action,
        reason=decision.reason,
        severity=decision.severity,
        policy_id=decision.policy_id,
        policy_name=decision.policy_name,
        approval_id=decision.approval_id,
        trace_id=trace_id,
        source=source,
        call_id=call_id,
        arguments_fingerprint=inputs.fingerprint,
        permission_profile=inputs.profile,
        latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
        created_at=now,
    )
    db.add(decision_row)
    db.flush()
    return ToolGateResult(
        decision_id=decision_row.id,
        decision=decision.effective_action,
        reason=decision.reason,
        severity=decision.severity,
        policy_id=decision.policy_id,
        policy_name=decision.policy_name,
        approval_id=decision.approval_id,
        approval_created=False,
        event_published=False,
        idempotent_replay=False,
        arguments_fingerprint=inputs.fingerprint,
        permission_profile=inputs.profile,
        arguments_hash=inputs.arguments_hash,
        observed_action=decision.observed_action,
        enforced=decision.enforced,
        session_locked=False,
        reused_decision=False,
    )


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
    declared_tools: list[str] | None = None,
    approval_id: str | None = None,
    execution_token: str | None = None,
    notify: bool = True,
    record_intent: bool | None = None,
    model_name: str | None = None,
    provider_name: str | None = None,
    sequence: int = 0,
) -> ToolGateResult:
    started = time.perf_counter()
    inputs = prepare_tool_inputs(
        settings,
        tool_name=tool_name,
        arguments=arguments,
        session_id=session_id,
        agent=agent,
        permission_profile=permission_profile,
    )
    raw_args = inputs.raw_args
    args = inputs.args
    args_hash = inputs.arguments_hash
    profile = inputs.profile
    fingerprint = inputs.fingerprint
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
                decision=existing_decision.decision if existing_decision.enforced else "allow",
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
                arguments_hash=existing_decision.arguments_hash or args_hash,
                observed_action=existing_decision.observed_action,
                enforced=existing_decision.enforced,
            )

    if record_intent is None:
        record_intent = bool(call_id)
    if record_intent and call_id:
        record_tool_intent(
            db,
            tool_name=tool_name,
            arguments=args,
            raw_arguments=arguments,
            session_id=session_id,
            agent=agent,
            trace_id=trace_id,
            call_id=call_id,
            model=model_name,
            provider_name=provider_name,
            sequence=sequence,
            source=source,
            created_at=now,
        )

    approval: ToolApproval | None = None
    approval_created = False
    event_published = False
    target_approval: ToolApproval | None = None
    approval_context: dict[str, Any] | None = None

    if approval_id or execution_token:
        if approval_id:
            target_approval = db.get(ToolApproval, approval_id)
        elif execution_token:
            target_approval = db.scalar(
                select(ToolApproval).where(ToolApproval.execution_token == execution_token).limit(1)
            )
        if not target_approval:
            approval_context = {"found": False}
        else:
            approval_context = {
                "found": True,
                "id": target_approval.id,
                "token_mismatch": bool(execution_token and target_approval.execution_token != execution_token),
                "status": target_approval.status,
                "expired": bool(target_approval.expires_at is not None and target_approval.expires_at <= now),
                "consumed": target_approval.consumed_at is not None,
                "fingerprint_match": target_approval.fingerprint == fingerprint,
            }

    lock = active_session_lock(db, session_id)
    session_row = db.get(AuditSession, session_id) if session_id else None
    session_lock_info = (
        {"status": lock.status, "source": lock.source, "reason": lock.reason} if lock is not None else None
    )
    sandbox_drift_info: dict[str, Any] | None = None
    if (
        source != "gateway"
        and settings.sandbox_admission_gate_enabled
        and session_id
        and not _tool_matches(READ_ONLY_TOOL_PATTERN, tool_name)
    ):
        drift_hit = _latest_critical_sandbox_drift(db, session_id)
        if drift_hit:
            snap, critical_items = drift_hit
            rules = ", ".join(str(item.get("rule_id") or "critical") for item in critical_items[:3])
            sandbox_drift_info = {"snapshot_id": snap.id, "rules": rules}
    policies: list[ToolPolicy] | None = None
    if (
        session_lock_info is None
        and not (session_row is not None and session_row.quarantined)
        and settings.tool_gate_enabled
        and sandbox_drift_info is None
        and (allowed_tools is None or _matches_tool_permission(tool_name, allowed_tools, declared_tools))
        and approval_context is None
        and not (profile == "readonly" and not _tool_matches(READ_ONLY_TOOL_PATTERN, tool_name))
    ):
        policies = list(
            db.scalars(
                select(ToolPolicy)
                .where(ToolPolicy.enabled.is_(True))
                .order_by(ToolPolicy.priority.desc(), ToolPolicy.created_at.asc())
            )
        )

    outcome = decide_tool_call(
        settings,
        tool_name=tool_name,
        inputs=inputs,
        session_id=session_id,
        agent=agent,
        source=source,
        allowed_tools=allowed_tools,
        declared_tools=declared_tools,
        policies=policies,
        session_lock=session_lock_info,
        quarantined=bool(session_row is not None and session_row.quarantined),
        quarantine_reason=session_row.quarantine_reason if session_row is not None else None,
        sandbox_drift=sandbox_drift_info,
        approval=approval_context,
    )

    if target_approval is not None:
        if outcome.approval_status_update == "expired":
            target_approval.status = "expired"
        if outcome.approval_consumed:
            target_approval.consumed_at = now
        if outcome.approval_id:
            approval = target_approval

    decision_id = new_id("tdc")
    if outcome.effective_action == "require_approval":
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
                arguments=args,
                raw_arguments=raw_args,
                arguments_hash=args_hash,
                fingerprint=fingerprint,
                policy_id=outcome.policy_id,
                policy_name=outcome.policy_name,
                severity=outcome.severity,
                reason=outcome.reason,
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
        raw_arguments=raw_args,
        arguments_hash=args_hash,
        decision=outcome.action,
        enforced=outcome.enforced,
        observed_action=outcome.observed_action,
        reason=outcome.reason,
        severity=outcome.severity,
        policy_id=outcome.policy_id,
        policy_name=outcome.policy_name,
        approval_id=approval.id if approval else None,
        trace_id=trace_id,
        source=source,
        call_id=call_id,
        idempotency_key=clean_idem,
        arguments_fingerprint=fingerprint,
        permission_profile=profile,
        latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
        created_at=now,
    )
    db.add(decision)
    if approval is not None:
        approval.decision_id = decision_id
    db.flush()

    args_preview = json.dumps(args, ensure_ascii=False, sort_keys=True)[:500]
    actor = agent or session_id or "unknown"
    if outcome.enforced and outcome.action == "require_approval" and approval is not None and approval_created:
        payload = {
            "approval_id": approval.id,
            "decision_id": decision_id,
            "tool": tool_name,
            "arguments": args,
            "session_id": session_id,
            "agent": agent,
            "policy_id": outcome.policy_id,
            "policy_name": outcome.policy_name,
            "severity": outcome.severity,
            "reason": outcome.reason,
            "source_system": "tool_gate",
            "recommendation": RECOMMENDATION_APPROVAL,
            "expires_at": iso(approval.expires_at),
            "arguments_hash": args_hash,
        }
        publish_event(
            factory,
            settings,
            event_type="tool.approval.requested",
            severity=outcome.severity,
            title=f"工具调用待审批：{tool_name}（{actor}）",
            summary=(
                f"工具 {tool_name} 命中策略「{outcome.policy_name if outcome.policy_name else 'manual'}」"
                f"({outcome.severity})，需要人工审批后执行。参数：{args_preview}"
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
    elif outcome.enforced and outcome.action == "deny":
        payload = {
            "decision_id": decision_id,
            "tool": tool_name,
            "arguments": args,
            "raw_arguments": raw_args,
            "session_id": session_id,
            "agent": agent,
            "policy_id": outcome.policy_id,
            "policy_name": outcome.policy_name,
            "severity": outcome.severity,
            "reason": outcome.reason,
            "source_system": "tool_gate",
            "recommendation": RECOMMENDATION_BLOCKED,
            "evidence": f"{tool_name} {args_preview}",
            "arguments_hash": args_hash,
            "session_locked": outcome.session_locked,
        }
        publish_event(
            factory,
            settings,
            event_type="tool.call.blocked",
            severity=outcome.severity,
            title=f"工具调用被拦截：{tool_name}（{actor}）",
            summary=(
                f"工具 {tool_name} 命中拒绝策略「{outcome.policy_name if outcome.policy_name else 'default deny'}」"
                f"({outcome.severity})。参数：{args_preview}"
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
        decision=outcome.effective_action,
        reason=outcome.reason,
        severity=outcome.severity,
        policy_id=outcome.policy_id,
        policy_name=outcome.policy_name,
        approval_id=approval.id if approval else None,
        approval_created=approval_created,
        event_published=event_published,
        idempotent_replay=False,
        arguments_fingerprint=fingerprint,
        permission_profile=profile,
        arguments_hash=args_hash,
        observed_action=outcome.observed_action,
        enforced=outcome.enforced,
        session_locked=outcome.session_locked,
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
    for sequence, call in enumerate(tool_calls):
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
            model_name=trace.model,
            provider_name=trace.provider_name,
            sequence=sequence,
        )
        results.append(
            {
                "tool": name,
                "call_id": call.get("id"),
                "decision": outcome.decision,
                "observed_action": outcome.observed_action,
                "enforced": outcome.enforced,
                "arguments_hash": outcome.arguments_hash,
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
        "observed_blocks": sum(
            1
            for item in results
            if item["decision"] == "allow" and item.get("observed_action") in {"deny", "require_approval"}
        ),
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
    if approve and not approval.execution_token:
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
    from .tool_execution import report_tool_execution

    result = report_tool_execution(
        factory,
        db,
        settings,
        tool_name=tool_name,
        arguments=arguments,
        session_id=session_id,
        agent=agent,
        trace_id=trace_id,
        decision_id=decision_id,
        approval_id=approval_id,
        execution_token=execution_token,
        call_id=call_id,
        idempotency_key=idempotency_key,
        status=status,
        exit_code=exit_code,
        duration_ms=duration_ms,
        output=output,
        error=error,
        notify=notify,
    )
    row = db.get(ToolExecution, result["execution_id"])
    assert row is not None
    return row, bool(result.get("idempotent_replay")), list(result.get("anomalies") or [])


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
    execution_total = db.scalar(select(func.count()).select_from(ToolExecution)) or 0
    bypassed_total = (
        db.scalar(select(func.count()).select_from(ToolExecution).where(ToolExecution.bypassed.is_(True))) or 0
    )
    intent_total = db.scalar(select(func.count()).select_from(ToolIntent)) or 0
    return {
        "enabled": settings.tool_gate_enabled,
        "default_action": settings.tool_gate_default_action,
        "default_profile": settings.tool_gate_default_profile,
        "observe_mode": settings.tool_gate_observe_mode,
        "path_normalization": settings.tool_gate_path_normalization,
        "approval_ttl_minutes": settings.tool_gate_approval_ttl_minutes,
        "policies": {"total": int(policy_total), "enabled": int(policy_enabled)},
        "intents": {"total": int(intent_total)},
        "executions": {"total": int(execution_total), "bypassed": int(bypassed_total)},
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
