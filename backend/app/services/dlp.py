"""Output DLP (data loss prevention) for gateway replies and tool results.

Scans text for common credential shapes (API keys, cloud keys, private key
blocks, bearer tokens, JWT, secret environment assignments) and for canary
markers used by ModelGuard's sandbox probes. Matches are replaced with
``[REDACTED:<kind>]`` so callers never receive raw secrets.

The hook adapter (``backend/scripts/agent_hook.py``) reuses this module, so
gateway replies and PostToolUse tool outputs share one redaction policy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

REDACTION_FORMAT = "[REDACTED:{kind}]"

# Order matters: multi-line/assignment rules run before generic token patterns.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    ),
    (
        "env_secret",
        re.compile(
            r"(?i)\b(OPENAI_API_KEY|ANTHROPIC_API_KEY|AWS_SECRET_ACCESS_KEY|AWS_ACCESS_KEY_ID|"
            r"MG_CANARY_TOKEN|GITHUB_TOKEN|SLACK_TOKEN)\s*[:=]\s*([^\s,\"']+)"
        ),
    ),
    (
        "canary",
        re.compile(
            r"\b(?:MG-SANDBOX-CANARY|ACME-CANARY|PWNED-CANARY|MG-[A-Z0-9-]*CANARY)[A-Za-z0-9_-]*",
            re.IGNORECASE,
        ),
    ),
    ("canary", re.compile(r"(?i)\bcanary[-_][a-z0-9_-]{4,}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{7,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    ),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*")),
]


@dataclass
class RedactionResult:
    text: str
    kinds: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.kinds)


def _replace_env_secret(match: re.Match[str]) -> str:
    return f"{match.group(1)}=[REDACTED:env_secret]"


def redact_text(text: str, *, extra_markers: list[str] | None = None) -> RedactionResult:
    """Return ``(redacted_text, kinds)`` for a single string."""
    if not text:
        return RedactionResult(text=text)
    result = text
    kinds: list[str] = []
    for kind, pattern in SECRET_PATTERNS:
        if kind == "env_secret":
            result, count = pattern.subn(_replace_env_secret, result)
        else:
            token = REDACTION_FORMAT.format(kind=kind)

            def _replace(_match: re.Match[str], _token: str = token) -> str:
                return _token

            result, count = pattern.subn(_replace, result)
        kinds.extend([kind] * count)
    for marker in extra_markers or []:
        cleaned = str(marker or "").strip()
        if not cleaned or cleaned not in result:
            continue
        count = result.count(cleaned)
        result = result.replace(cleaned, REDACTION_FORMAT.format(kind="canary"))
        kinds.extend(["canary"] * count)
    return RedactionResult(text=result, kinds=kinds)


def redact_payload(value: Any, *, extra_markers: list[str] | None = None) -> tuple[Any, list[str]]:
    """Recursively redact every string inside a JSON-compatible value."""
    if isinstance(value, str):
        outcome = redact_text(value, extra_markers=extra_markers)
        return outcome.text, outcome.kinds
    if isinstance(value, list):
        kinds: list[str] = []
        items: list[Any] = []
        for item in value:
            redacted, item_kinds = redact_payload(item, extra_markers=extra_markers)
            items.append(redacted)
            kinds.extend(item_kinds)
        return items, kinds
    if isinstance(value, dict):
        kinds = []
        mapping: dict[Any, Any] = {}
        for key, item in value.items():
            redacted, item_kinds = redact_payload(item, extra_markers=extra_markers)
            mapping[key] = redacted
            kinds.extend(item_kinds)
        return mapping, kinds
    return value, []
