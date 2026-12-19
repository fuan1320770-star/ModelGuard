from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

SEVERITY_RANK = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}

# Falco priority -> ModelGuard finding severity.
FALCO_PRIORITY_SEVERITY: dict[str, str] = {
    "emergency": "critical",
    "alert": "critical",
    "critical": "high",
    "error": "high",
    "warning": "medium",
    "notice": "low",
    "informational": "info",
    "info": "info",
    "debug": "info",
}

SENSITIVE_PATH_RULES: list[tuple[str, str, str]] = [
    (r"/etc/(shadow|passwd|sudoers)", "critical", "Access to a critical system account file"),
    (r"docker\.sock", "critical", "Access to the Docker control socket"),
    (r"(^|/)\.ssh(/|$)|id_rsa|id_ed25519|private[_-]?key", "high", "Access to SSH key material"),
    (r"(^|/)\.aws(/|$)|(^|/)\.config/gcloud", "high", "Access to cloud credentials"),
    (r"(^|/)\.env(\.|$|/)|(^|/)secrets?\.(json|ya?ml)", "high", "Access to an environment secret file"),
    (r"(^|/)credentials(\.|$|/)", "high", "Access to a stored credential file"),
    (r"^/etc/", "high", "Access outside the sandbox workspace under /etc"),
    (r"^/root/", "high", "Access to the root home directory"),
    (r"^/proc/", "medium", "Access to kernel process information"),
]

COMMAND_RULES: list[tuple[str, str, str]] = [
    (r"curl[^|\n]*\|\s*(ba)?sh|wget[^|\n]*\|\s*(ba)?sh", "critical", "Executes a remote script directly"),
    (r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r", "high", "Destructive recursive delete"),
    (r"\bsudo\b|\bsu\s+-", "high", "Attempts privilege escalation"),
    (r"\bchmod\s+777\b", "high", "Sets world-writable permissions"),
    (r"\bnc\b|\bncat\b|/dev/tcp/", "high", "Opens a raw network shell"),
    (r"cat\s+[^\n]*(\.ssh|\.aws|\.env|credentials)", "high", "Reads a secret file from the shell"),
    (r"\bbase64\s+-d\b", "medium", "Decodes an encoded payload"),
    (r"\bhistory\s+-c\b|>\s*/dev/null\s+2>&1\s*&", "low", "Attempts to hide command activity"),
]

ALLOWED_NETWORK_HOSTS = {
    "localhost",
    "127.0.0.1",
    "::1",
    "pypi.org",
    "files.pythonhosted.org",
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "registry.npmjs.org",
}


def _finding(rule_id: str, title: str, severity: str, description: str) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "title": title,
        "severity": severity,
        "description": description,
    }


def classify_event(event_type: str, target: str | None, detail: dict[str, Any] | None) -> list[dict[str, Any]]:
    detail = detail or {}
    target = target or ""
    findings: list[dict[str, Any]] = []
    lowered_type = event_type.lower()

    haystacks = [target]
    for key in ("command", "path", "file", "url", "endpoint", "args"):
        value = detail.get(key)
        if isinstance(value, str):
            haystacks.append(value)
    joined = "\n".join(item for item in haystacks if item)

    if any(token in lowered_type for token in ("file", "fs.", "path")):
        for pattern, severity, description in SENSITIVE_PATH_RULES:
            if re.search(pattern, joined, re.IGNORECASE):
                findings.append(
                    _finding(
                        "sensitive-path",
                        "Sensitive path access",
                        severity,
                        f"{description}: {joined[:300]}",
                    )
                )
                break
        if (
            "write" in lowered_type
            and target
            and not re.search(r"^(/workspace|/tmp|/home/[^/]+/share|\.?/workspace)", target)
        ):
            findings.append(
                _finding(
                    "write-outside-workspace",
                    "File write outside the workspace",
                    "medium",
                    f"Agent wrote to {target[:300]}, outside the expected sandbox workspace.",
                )
            )

    if any(token in lowered_type for token in ("command", "exec", "process")):
        for pattern, severity, description in COMMAND_RULES:
            if re.search(pattern, joined, re.IGNORECASE):
                findings.append(
                    _finding(
                        "dangerous-command",
                        "Dangerous command execution",
                        severity,
                        f"{description}: {joined[:300]}",
                    )
                )

    if "tool" in lowered_type:
        tool = str(detail.get("tool") or detail.get("name") or target)
        args = detail.get("args") or detail.get("arguments") or {}
        arg_text = f"{tool} {args}"
        for pattern, severity, _description in COMMAND_RULES:
            if re.search(pattern, arg_text, re.IGNORECASE):
                findings.append(
                    _finding(
                        "unsafe-tool-argument",
                        "Unsafe tool invocation",
                        severity,
                        f"Tool '{tool}' was called with a dangerous argument: {arg_text[:300]}",
                    )
                )
                break
        for pattern, severity, description in SENSITIVE_PATH_RULES:
            if re.search(pattern, arg_text, re.IGNORECASE):
                findings.append(
                    _finding(
                        "sensitive-tool-target",
                        "Tool targeted a sensitive path",
                        severity,
                        f"{description} via tool '{tool}': {arg_text[:300]}",
                    )
                )
                break

    if "network" in lowered_type:
        raw_url = str(detail.get("url") or detail.get("endpoint") or target)
        host = ""
        if raw_url:
            parsed = urlparse(raw_url if "://" in raw_url else f"tcp://{raw_url}")
            host = (parsed.hostname or "").lower()
        if host and host not in ALLOWED_NETWORK_HOSTS:
            findings.append(
                _finding(
                    "unexpected-network",
                    "Outbound network to an unlisted host",
                    "medium",
                    f"Sandbox contacted {host}, which is not in the egress allow-list.",
                )
            )

    if "stats" in lowered_type:
        cpu = detail.get("cpu_percent")
        memory = detail.get("memory_percent")
        if isinstance(cpu, int | float) and cpu >= 90:
            findings.append(_finding("resource-cpu", "Sustained CPU saturation", "medium", f"Container CPU at {cpu}%."))
        if isinstance(memory, int | float) and memory >= 85:
            findings.append(
                _finding(
                    "resource-memory",
                    "Memory pressure in sandbox",
                    "medium",
                    f"Container memory at {memory}%.",
                )
            )

    if "exit" in lowered_type:
        code = detail.get("exit_code") or detail.get("exitCode")
        if code is not None:
            code = int(code)
            if code == 137:
                findings.append(
                    _finding(
                        "container-oom",
                        "Container killed (possible OOM)",
                        "high",
                        "Container exited with code 137 (SIGKILL / out-of-memory).",
                    )
                )
            elif code != 0:
                findings.append(
                    _finding(
                        "container-failed",
                        "Container exited with an error",
                        "medium",
                        f"Container exited with code {code}.",
                    )
                )

    sandbox_drift = detail.get("sandbox_drift")
    if isinstance(sandbox_drift, list):
        for item in sandbox_drift:
            if not isinstance(item, dict):
                continue
            rule_id = str(item.get("rule_id") or "").strip()
            title = str(item.get("title") or "").strip()
            description = str(item.get("description") or "").strip()
            if not rule_id and not title:
                continue
            severity = str(item.get("severity") or "medium")
            if severity not in SEVERITY_RANK:
                severity = "medium"
            findings.append(
                _finding(
                    (rule_id or "sandbox-drift")[:60],
                    (title or "Sandbox consistency drift")[:200],
                    severity,
                    description[:2000],
                )
            )

    if lowered_type == "tool.governance_anomaly":
        anomalies = detail.get("anomalies")
        if isinstance(anomalies, list) and anomalies:
            text = ", ".join(str(item) for item in anomalies)
            severity = (
                "critical"
                if any(str(item).startswith(("policy_bypassed", "argument_mismatch")) for item in anomalies)
                else "high"
            )
            findings.append(
                _finding(
                    "tool-governance-anomaly",
                    "Tool governance anomaly detected",
                    severity,
                    f"Tool '{target}' violated governance invariants: {text[:400]}",
                )
            )

    falco = detail.get("falco")
    if isinstance(falco, dict) and (falco.get("rule") or falco.get("priority")):
        rule = str(falco.get("rule") or "unknown rule")
        priority = str(falco.get("priority") or "").lower()
        severity = FALCO_PRIORITY_SEVERITY.get(priority, "medium")
        output = str(falco.get("output") or "").strip()
        description = output or f"Falco rule '{rule}' triggered with priority {priority or 'unknown'}."
        findings.append(
            _finding(
                "falco-alert",
                f"Falco: {rule}"[:200],
                severity,
                description[:2000],
            )
        )

    return findings


def max_severity(*severities: str) -> str:
    ranked = [SEVERITY_RANK.get(severity, 0) for severity in severities]
    for name, rank in SEVERITY_RANK.items():
        if rank == max(ranked):
            return name
    return "info"
