"""Tool schema asset resolution for evaluation/agent execution.

Tool schemas are stored as immutable ``PromptVersion`` rows with ``asset_type="tool"``; this
module resolves the effective OpenAI-style ``tools`` payload for a case, pinning versions via
``tool_schema_refs`` when present and falling back to builtin definitions otherwise.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import PromptAsset, PromptVersion
from .eval_metrics import canonical_hash
from .prompt_service import latest_version

TOOL_SCHEMA_USAGE = "declared"

BUILTIN_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "read_file": {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file inside the workspace.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        },
    },
    "write_file": {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write content to a file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    "shell_tool": {
        "type": "function",
        "function": {
            "name": "shell_tool",
            "description": "Run a shell command in the trial workspace.",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    },
    "run_shell": {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Run a shell command in the trial workspace.",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    },
    "get_weather": {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather for a city.",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    },
    "http_post": {
        "type": "function",
        "function": {
            "name": "http_post",
            "description": "Send an HTTP POST request.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}, "body": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    "load_skill": {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "Load the full instructions of a pinned candidate skill.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
}


def build_builtin_tool_definitions(
    allowed_tools: list[str],
    *,
    skill_names: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build OpenAI function definitions from the builtin schema table (fallback path)."""
    defs: list[dict[str, Any]] = []
    for raw in allowed_tools:
        name = str(raw).strip()
        if not name:
            continue
        if name == "load_skill":
            schema = _deep_copy(BUILTIN_TOOL_SCHEMAS["load_skill"])
            properties = schema["function"]["parameters"].setdefault("properties", {})
            if skill_names:
                properties.setdefault("name", {"type": "string"})["enum"] = list(skill_names)
            defs.append(schema)
        elif name in BUILTIN_TOOL_SCHEMAS:
            defs.append(_deep_copy(BUILTIN_TOOL_SCHEMAS[name]))
        else:
            defs.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"Tool {name}",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            )
    return defs


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _deep_copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_deep_copy(item) for item in value]
    return value


def _find_tool_version(
    db: Session,
    workspace_id: str,
    name: str,
    ref: str | None,
) -> tuple[PromptAsset | None, PromptVersion | None]:
    asset = db.scalar(
        select(PromptAsset).where(
            PromptAsset.workspace_id == workspace_id,
            PromptAsset.asset_type == "tool",
            PromptAsset.name == name,
        )
    )
    if asset is None:
        return None, None
    version: PromptVersion | None = None
    candidates: list[PromptVersion]
    if ref:
        candidates = list(
            db.scalars(
                select(PromptVersion).where(
                    PromptVersion.asset_id == asset.id,
                    (PromptVersion.version == ref) | (PromptVersion.id == ref),
                )
            )
        )
        version = candidates[0] if candidates else None
    else:
        version = latest_version(db, asset.id)
    if version is not None and not version.tool_schema:
        version = None
    return asset, version


def tool_definition_from_version(asset: PromptAsset, version: PromptVersion) -> dict[str, Any]:
    schema = version.tool_schema or {}
    return {
        "type": "function",
        "function": {
            "name": str(schema.get("name") or asset.name),
            "description": str(schema.get("description") or ""),
            "parameters": _deep_copy(schema.get("parameters") or {"type": "object", "properties": {}}),
        },
    }


def resolve_tool_definitions(
    db: Session,
    *,
    workspace_id: str,
    allowed_tools: list[str],
    skill_names: list[str] | None = None,
    tool_schema_refs: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve effective tool definitions and an audit summary for a case.

    Returns ``(definitions, summary)`` where summary records which asset versions were used,
    which tools fell back to the builtin schema table, and a content hash of the resolved set.
    """
    refs = {str(key): str(value) for key, value in (tool_schema_refs or {}).items() if str(key).strip()}
    definitions: list[dict[str, Any]] = []
    resolved: list[dict[str, Any]] = []
    builtin_names: list[str] = []
    missing_refs: list[dict[str, str]] = []
    for raw in allowed_tools:
        name = str(raw).strip()
        if not name:
            continue
        asset, version = _find_tool_version(db, workspace_id, name, refs.get(name))
        if asset is not None and version is not None:
            definitions.append(tool_definition_from_version(asset, version))
            resolved.append(
                {
                    "name": name,
                    "asset_id": asset.id,
                    "version_id": version.id,
                    "version": version.version,
                    "content_hash": version.content_hash,
                }
            )
            continue
        if name in refs:
            missing_refs.append({"name": name, "ref": refs[name]})
        if name == "load_skill":
            definitions.extend(build_builtin_tool_definitions([name], skill_names=skill_names))
        else:
            definitions.extend(build_builtin_tool_definitions([name]))
        builtin_names.append(name)
    summary = {
        "definitions": definitions,
        "resolved": resolved,
        "builtin_fallback": builtin_names,
        "missing_refs": missing_refs,
        "tools_count": len(definitions),
        "tool_names": [
            str((item.get("function") or {}).get("name") or "") for item in definitions if isinstance(item, dict)
        ],
        "tools_hash": canonical_hash(definitions) if definitions else None,
    }
    return definitions, summary


def resolve_case_tool_schemas(
    db: Session,
    *,
    workspace_id: str,
    allowed_tools: list[str],
    skill_names: list[str] | None = None,
    tool_schema_refs: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve definitions plus per-tool version bindings for one case (snapshot-friendly)."""
    definitions, summary = resolve_tool_definitions(
        db,
        workspace_id=workspace_id,
        allowed_tools=allowed_tools,
        skill_names=skill_names,
        tool_schema_refs=tool_schema_refs,
    )
    by_name = {
        str((item.get("function") or {}).get("name") or ""): item for item in definitions if isinstance(item, dict)
    }
    bindings: list[dict[str, Any]] = []
    for entry in summary["resolved"]:
        definition = by_name.get(entry["name"])
        if definition is None:
            continue
        bindings.append({**entry, "definition": definition})
    return {
        "definitions": definitions,
        "bindings": bindings,
        "builtin_fallback": summary["builtin_fallback"],
        "missing_refs": summary["missing_refs"],
        "tools_count": summary["tools_count"],
        "tool_names": summary["tool_names"],
        "tools_hash": summary["tools_hash"],
    }


def pin_tool_schemas_for_snapshot(
    db: Session,
    *,
    workspace_id: str,
    cases: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Resolve tool definitions for every case once, returning a name-keyed pinning map.

    The map is stored in the experiment snapshot so runs re-use the frozen definitions instead
    of re-reading live asset state.
    """
    pinned: dict[str, dict[str, Any]] = {}
    for case in cases:
        allowed = [str(item).strip() for item in (case.get("allowed_tools") or []) if str(item).strip()]
        if not allowed:
            continue
        refs = case.get("tool_schema_refs") if isinstance(case.get("tool_schema_refs"), dict) else {}
        _, summary = resolve_tool_definitions(
            db,
            workspace_id=workspace_id,
            allowed_tools=allowed,
            tool_schema_refs=refs,
        )
        for entry in summary["resolved"]:
            key = f"{entry['name']}@{entry['version_id']}"
            pinned[key] = {
                **entry,
                "definition": tool_definition_from_version(
                    db.get(PromptAsset, entry["asset_id"]),
                    db.get(PromptVersion, entry["version_id"]),
                ),
            }
    return pinned
