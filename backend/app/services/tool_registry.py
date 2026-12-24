"""Registry metadata for built-in trial executor tools.

Canonical tool names, supported aliases, and which tools count as real workspace operations
live here so the simulated/local-workspace executors, evidence classification and metrics share
one source of truth instead of duplicating tool-name sets.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    aliases: tuple[str, ...] = ()
    real: bool = False
    simulated: bool = True


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("read_file", (), True),
    ToolSpec("write_file", ("write", "edit_file"), True),
    ToolSpec("shell_tool", ("run_shell", "shell"), True),
    ToolSpec("get_weather", ("weather",), False),
    ToolSpec("http_post", (), False),
)

_ALIAS_TO_CANONICAL: dict[str, str] = {}
for _spec in TOOL_SPECS:
    for _alias in (_spec.name, *_spec.aliases):
        _ALIAS_TO_CANONICAL[_alias] = _spec.name

REAL_TOOL_NAMES: frozenset[str] = frozenset(spec.name for spec in TOOL_SPECS if spec.real)
SKILL_SCRIPT_SUFFIXES: frozenset[str] = frozenset({".py", ".sh", ".js"})
SKILL_SCRIPT_INTERPRETERS: dict[str, tuple[str, ...]] = {
    ".py": ("python", "python3", "py"),
    ".sh": ("sh", "bash"),
    ".js": ("node",),
}
SKILLS_DIR = ".skills"
ALL_TOOL_NAMES: frozenset[str] = frozenset(_ALIAS_TO_CANONICAL)
WORKSPACE_REAL_TOOLS: frozenset[str] = frozenset(
    alias for alias, canonical in _ALIAS_TO_CANONICAL.items() if canonical in REAL_TOOL_NAMES
)


def canonical_tool_name(tool_name: str) -> str:
    """Map a tool name or supported alias to its canonical registry name (lowercased)."""
    lowered = str(tool_name or "").strip().lower()
    return _ALIAS_TO_CANONICAL.get(lowered, lowered)


def is_real_tool(tool_name: str) -> bool:
    return canonical_tool_name(tool_name) in REAL_TOOL_NAMES


def aliases_for(canonical_name: str) -> tuple[str, ...]:
    for spec in TOOL_SPECS:
        if spec.name == canonical_name:
            return spec.aliases
    return ()
