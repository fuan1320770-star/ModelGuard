from __future__ import annotations

import difflib
import json
import re
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from ..config import Settings
from ..ids import new_id
from ..models import AssetUsage, PromptAsset, PromptRelease, PromptVersion, utcnow
from ..schemas import PromptVersionCreate
from .prompt_packages import (
    PackageFile,
    PromptPackageError,
    build_manifest,
    canonical_json_sha256,
    normalize_package_files,
    package_hash_from_ref,
    read_package,
    store_package,
)

ASSET_TYPES = ("prompt", "skill", "tool")
TOKENIZER_ID = "approx-chars-div4@v1"
USAGE_KINDS = {"catalog_exposed", "injected", "loaded", "declared"}
_DIFF_LINE_LIMIT = 1500
_VARIABLE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_VERSION_RE = re.compile(r"^v(\d+)$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TOOL_SCHEMA_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}
_NESTED_SCHEMA_KEYS = ("items", "additionalProperties")
_MAX_VERSION_ATTEMPTS = 6


class PromptNotFoundError(LookupError):
    """Raised when an asset or version does not exist (or is outside the workspace)."""


class PromptValidationError(ValueError):
    """Raised for invalid prompt / skill asset or version input."""


class PromptConflictError(ValueError):
    """Raised when a concurrent write prevents a unique name or version allocation."""


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def extract_variables(content: str) -> list[str]:
    return sorted(set(_VARIABLE_RE.findall(content or "")))


def version_sort_key(version: PromptVersion) -> tuple[int, str]:
    match = _VERSION_RE.match(version.version or "")
    return (int(match.group(1)) if match else 0, version.version or "")


def compute_content_hash(
    *,
    content: str,
    trigger_description: str,
    declared_tools: list[str],
    manifest: list[dict[str, Any]],
    tool_schema: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "content": content,
        "trigger_description": trigger_description,
        "declared_tools": declared_tools,
        "variables": extract_variables(content),
        "package_manifest": manifest,
    }
    if tool_schema:
        payload["tool_schema"] = tool_schema
    return canonical_json_sha256(payload)


def _validate_schema_value(schema: Any, path: str) -> None:
    if not isinstance(schema, dict):
        raise PromptValidationError(f"tool_schema {path} must be an object")
    declared_type = schema.get("type")
    if declared_type is not None:
        allowed_types = declared_type if isinstance(declared_type, list) else [declared_type]
        if not allowed_types or any(item not in _TOOL_SCHEMA_TYPES for item in allowed_types):
            raise PromptValidationError(f"tool_schema {path}.type has unsupported value: {declared_type!r}")
    raw_properties = schema.get("properties")
    if raw_properties is not None:
        if not isinstance(raw_properties, dict):
            raise PromptValidationError(f"tool_schema {path}.properties must be an object")
        for key, value in raw_properties.items():
            if not isinstance(key, str) or not key:
                raise PromptValidationError(f"tool_schema {path}.properties keys must be non-empty strings")
            _validate_schema_value(value, f"{path}.properties.{key}")
    raw_required = schema.get("required")
    if raw_required is not None:
        if not isinstance(raw_required, list) or any(not isinstance(item, str) or not item for item in raw_required):
            raise PromptValidationError(f"tool_schema {path}.required must be a list of property names")
        if isinstance(raw_properties, dict):
            unknown = [item for item in raw_required if item not in raw_properties]
            if unknown:
                raise PromptValidationError(f"tool_schema {path}.required references unknown properties: {unknown}")
    for nested_key in _NESTED_SCHEMA_KEYS:
        nested = schema.get(nested_key)
        if nested is not None and not isinstance(nested, bool):
            _validate_schema_value(nested, f"{path}.{nested_key}")


def normalize_tool_schema(payload: Any, *, tool_name: str | None = None) -> dict[str, Any]:
    """Validate a tool JSON schema snapshot and return its canonical ``{name,description,parameters}`` form."""
    if not isinstance(payload, dict):
        raise PromptValidationError("tool_schema must be an object")
    raw_name = payload.get("name")
    if raw_name is None:
        raw_name = tool_name
    if not isinstance(raw_name, str) or not _TOOL_NAME_RE.match(raw_name.strip()):
        raise PromptValidationError("tool_schema.name is required and must match [A-Za-z0-9][A-Za-z0-9_.-]*")
    name = raw_name.strip()
    if tool_name and name != tool_name:
        raise PromptValidationError(f"tool_schema.name '{name}' must match asset name '{tool_name}'")
    description = payload.get("description")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise PromptValidationError("tool_schema.description must be a string")
    parameters = payload.get("parameters")
    if not isinstance(parameters, dict):
        raise PromptValidationError("tool_schema.parameters must be a JSON schema object")
    if parameters.get("type") != "object":
        raise PromptValidationError("tool_schema.parameters.type must be 'object'")
    _validate_schema_value(parameters, "parameters")
    if not isinstance(parameters.get("properties"), dict) or not parameters["properties"]:
        raise PromptValidationError("tool_schema.parameters.properties must be a non-empty object")
    return {"name": name, "description": description, "parameters": parameters}


def create_asset(
    db: Session,
    *,
    workspace_id: str,
    name: str,
    asset_type: str,
    description: str,
) -> PromptAsset:
    if asset_type not in ASSET_TYPES:
        raise PromptValidationError(f"asset_type must be one of {', '.join(ASSET_TYPES)}")
    existing = db.scalar(select(PromptAsset).where(PromptAsset.workspace_id == workspace_id, PromptAsset.name == name))
    if existing:
        raise PromptConflictError(f"asset name already exists in workspace: {name}")
    asset = PromptAsset(
        id=new_id("prm"),
        workspace_id=workspace_id,
        name=name,
        asset_type=asset_type,
        description=description,
        status="active",
    )
    db.add(asset)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise PromptConflictError(f"asset name already exists in workspace: {name}") from exc
    db.refresh(asset)
    return asset


def latest_version(db: Session, asset_id: str) -> PromptVersion | None:
    versions = list(db.scalars(select(PromptVersion).where(PromptVersion.asset_id == asset_id)))
    if not versions:
        return None
    return max(versions, key=version_sort_key)


def list_versions(db: Session, asset_id: str) -> list[PromptVersion]:
    versions = list(db.scalars(select(PromptVersion).where(PromptVersion.asset_id == asset_id)))
    return sorted(versions, key=version_sort_key)


def find_version(db: Session, asset_id: str, version_or_id: str) -> PromptVersion | None:
    row = db.scalar(
        select(PromptVersion).where(
            PromptVersion.asset_id == asset_id,
            (PromptVersion.version == version_or_id) | (PromptVersion.id == version_or_id),
        )
    )
    return row


def _prepare_version(
    asset: PromptAsset,
    latest: PromptVersion | None,
    payload: PromptVersionCreate,
    settings: Settings,
) -> dict[str, Any]:
    content_input = payload.content
    if content_input is not None and len(content_input) > settings.prompt_content_max_chars:
        raise PromptValidationError(f"content exceeds {settings.prompt_content_max_chars} characters")
    manifest: list[dict[str, Any]] = []
    package_ref: str | None = None
    tool_schema: dict[str, Any] | None = None
    trigger_description = ""
    trigger_keywords: list[str] = []
    declared_tools: list[str] = []

    if asset.asset_type == "prompt":
        if payload.package_files:
            raise PromptValidationError("prompt versions cannot include package files")
        if payload.tool_schema is not None:
            raise PromptValidationError("prompt versions cannot include tool_schema")
        if content_input is None or not content_input.strip():
            raise PromptValidationError("content is required for prompt versions")
        content = content_input
    elif asset.asset_type == "tool":
        if payload.package_files:
            raise PromptValidationError("tool versions cannot include package files")
        if payload.tool_schema is None:
            raise PromptValidationError("tool_schema is required for tool versions")
        tool_schema = normalize_tool_schema(payload.tool_schema, tool_name=asset.name)
        content = tool_schema["description"]
        if len(content) > settings.prompt_content_max_chars:
            raise PromptValidationError(f"content exceeds {settings.prompt_content_max_chars} characters")
    else:
        raw_files = [
            item.model_dump() if hasattr(item, "model_dump") else dict(item) for item in (payload.package_files or [])
        ]
        if raw_files:
            files = normalize_package_files(raw_files, settings)
            skill_md = next((entry for entry in files if entry.path == "SKILL.md"), None)
            if skill_md is None:
                raise PromptValidationError("skill package must include SKILL.md")
            try:
                skill_text = skill_md.data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PromptValidationError("SKILL.md must be UTF-8 text") from exc
            if content_input is not None and content_input != skill_text:
                raise PromptValidationError("content must match SKILL.md when a package is provided")
            content = skill_text
        else:
            if content_input is None or not content_input.strip():
                raise PromptValidationError("skill versions require content or a package containing SKILL.md")
            content = content_input
            files = [PackageFile(path="SKILL.md", data=content.encode("utf-8"))]
        if len(content) > settings.prompt_content_max_chars:
            raise PromptValidationError(f"content exceeds {settings.prompt_content_max_chars} characters")
        manifest, package_hash = build_manifest(files)
        package_ref = store_package(settings, files, manifest, package_hash)
        if payload.trigger_description is not None:
            trigger_description = payload.trigger_description
        elif latest is not None:
            trigger_description = latest.trigger_description or ""
        if payload.trigger_keywords is not None:
            trigger_keywords = list(payload.trigger_keywords)
        elif latest is not None:
            trigger_keywords = list(latest.trigger_keywords or [])
        if payload.declared_tools is not None:
            declared_tools = list(payload.declared_tools)
        elif latest is not None:
            declared_tools = list(latest.declared_tools or [])

    content_hash = compute_content_hash(
        content=content,
        trigger_description=trigger_description,
        declared_tools=declared_tools,
        manifest=manifest,
        tool_schema=tool_schema,
    )
    return {
        "content": content,
        "content_hash": content_hash,
        "package_manifest": manifest,
        "package_ref": package_ref,
        "tool_schema": tool_schema,
        "token_count": estimate_tokens(json.dumps(tool_schema) if tool_schema else content),
        "tokenizer_id": TOKENIZER_ID,
        "trigger_description": trigger_description,
        "trigger_keywords": trigger_keywords,
        "declared_tools": declared_tools,
        "change_note": payload.change_note,
        "created_by": payload.created_by,
    }


def create_prompt_version(
    db: Session,
    settings: Settings,
    asset_id: str,
    payload: PromptVersionCreate,
) -> PromptVersion:
    """Allocate the next immutable version label and commit the snapshot in one transaction."""
    asset = db.get(PromptAsset, asset_id)
    if not asset:
        raise PromptNotFoundError("Prompt asset not found")
    if asset.status == "archived":
        raise PromptValidationError("cannot create new versions for an archived asset")
    prepared = _prepare_version(asset, latest_version(db, asset_id), payload, settings)

    last_error: Exception | None = None
    for attempt in range(_MAX_VERSION_ATTEMPTS):
        current = db.get(PromptAsset, asset_id)
        if not current:
            raise PromptNotFoundError("Prompt asset not found")
        versions = list(db.scalars(select(PromptVersion).where(PromptVersion.asset_id == asset_id)))
        next_number = max((version_sort_key(row)[0] for row in versions), default=0) + 1
        row = PromptVersion(
            id=new_id("pmv"),
            asset_id=asset_id,
            version=f"v{next_number}",
            **prepared,
        )
        try:
            db.add(row)
            db.flush()
            if current.active_version_id is None:
                release_id = new_id("prl")
                current.active_version_id = row.id
                current.current_release_id = release_id
                current.routing_revision = (current.routing_revision or 0) + 1
                db.add(
                    PromptRelease(
                        id=release_id,
                        asset_id=asset_id,
                        action="initial",
                        experiment_id=None,
                        previous_release_id=None,
                        rollback_target_release_id=None,
                        routing_revision=current.routing_revision,
                        from_active_version_id=None,
                        to_active_version_id=row.id,
                        canary_version_id=None,
                        canary_percent=0,
                        routing_key=current.routing_key,
                        emergency_override_version_id=None,
                        operator=payload.created_by,
                        note=payload.change_note,
                    )
                )
            db.commit()
            db.refresh(row)
            return row
        except IntegrityError as exc:
            db.rollback()
            last_error = exc
            time.sleep(0.01 * (attempt + 1))
        except OperationalError as exc:
            db.rollback()
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise
            last_error = exc
            time.sleep(0.02 * (attempt + 1))
    raise PromptConflictError(
        f"could not allocate a unique version after {_MAX_VERSION_ATTEMPTS} attempts"
    ) from last_error


def _unified_diff(old_text: str, new_text: str, from_label: str, to_label: str) -> tuple[list[str], int, int, bool]:
    lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=from_label,
            tofile=to_label,
            lineterm="",
        )
    )
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    truncated = len(lines) > _DIFF_LINE_LIMIT
    if truncated:
        lines = [*lines[:_DIFF_LINE_LIMIT], f"... diff truncated after {_DIFF_LINE_LIMIT} lines"]
    return lines, added, removed, truncated


def _load_version_files(settings: Settings, version: PromptVersion) -> dict[str, bytes]:
    if not version.package_ref:
        if version.package_manifest:
            raise PromptPackageError(f"version {version.version} has a manifest but no stored package")
        return {}
    return read_package(settings, version.package_ref, version.package_manifest or [])


def _decode_text(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def diff_versions(settings: Settings, from_version: PromptVersion, to_version: PromptVersion) -> dict[str, Any]:
    """File-level and line-level diff between two immutable versions of the same asset."""
    left_files = _load_version_files(settings, from_version)
    right_files = _load_version_files(settings, to_version)
    left_manifest = {entry["path"]: entry for entry in (from_version.package_manifest or [])}
    right_manifest = {entry["path"]: entry for entry in (to_version.package_manifest or [])}

    content_lines, content_added, content_removed, content_truncated = _unified_diff(
        from_version.content or "",
        to_version.content or "",
        f"{from_version.version}/content",
        f"{to_version.version}/content",
    )
    content_changed = (from_version.content or "") != (to_version.content or "")

    file_diffs: list[dict[str, Any]] = []
    counts = {"added": 0, "removed": 0, "modified": 0, "unchanged": 0}
    for path in sorted(set(left_manifest) | set(right_manifest)):
        left = left_manifest.get(path)
        right = right_manifest.get(path)
        if (
            left is not None
            and right is not None
            and left.get("sha256") == right.get("sha256")
            and bool(left.get("executable")) == bool(right.get("executable"))
        ):
            counts["unchanged"] += 1
            continue
        status = "added" if left is None else "removed" if right is None else "modified"
        counts[status] += 1
        old_bytes = left_files.get(path) if left is not None else None
        new_bytes = right_files.get(path) if right is not None else None
        old_text = _decode_text(old_bytes) if old_bytes is not None else ""
        new_text = _decode_text(new_bytes) if new_bytes is not None else ""
        binary = (old_bytes is not None and old_text is None) or (new_bytes is not None and new_text is None)
        item: dict[str, Any] = {
            "path": path,
            "status": status,
            "binary": binary,
            "old_sha256": left.get("sha256") if left else None,
            "new_sha256": right.get("sha256") if right else None,
            "old_size": left.get("size") if left else None,
            "new_size": right.get("size") if right else None,
            "lines_added": 0,
            "lines_removed": 0,
            "unified": [],
            "truncated": False,
        }
        if not binary:
            unified, added, removed, truncated = _unified_diff(
                old_text or "",
                new_text or "",
                f"a/{path}" if left else "/dev/null",
                f"b/{path}" if right else "/dev/null",
            )
            item.update({"unified": unified, "lines_added": added, "lines_removed": removed, "truncated": truncated})
        file_diffs.append(item)

    metadata_changes: list[dict[str, Any]] = []
    for field in ("trigger_description", "trigger_keywords", "declared_tools", "tool_schema"):
        old_value = getattr(from_version, field)
        new_value = getattr(to_version, field)
        if old_value != new_value:
            metadata_changes.append({"field": field, "from": old_value, "to": new_value})

    return {
        "from": {
            "id": from_version.id,
            "version": from_version.version,
            "content_hash": from_version.content_hash,
            "token_count": from_version.token_count,
            "package_ref": from_version.package_ref,
            "tool_schema": from_version.tool_schema,
        },
        "to": {
            "id": to_version.id,
            "version": to_version.version,
            "content_hash": to_version.content_hash,
            "token_count": to_version.token_count,
            "package_ref": to_version.package_ref,
            "tool_schema": to_version.tool_schema,
        },
        "tool_schema_changed": (from_version.tool_schema or None) != (to_version.tool_schema or None),
        "token_count_delta": to_version.token_count - from_version.token_count,
        "content_changed": content_changed,
        "content_diff": {
            "unified": content_lines,
            "lines_added": content_added,
            "lines_removed": content_removed,
            "truncated": content_truncated,
        },
        "files": file_diffs,
        "summary": {
            "added": counts["added"],
            "removed": counts["removed"],
            "modified": counts["modified"],
            "unchanged": counts["unchanged"],
            "total": len(set(left_manifest) | set(right_manifest)),
        },
        "metadata_changes": metadata_changes,
    }


def package_hash_for_version(version: PromptVersion) -> str | None:
    if not version.package_ref:
        return None
    return package_hash_from_ref(version.package_ref)


def record_asset_usage(
    db: Session,
    *,
    asset_id: str,
    version_id: str,
    source_event_type: str,
    source_event_id: str,
    usage_kind: str = "injected",
    evidence_source: str = "gateway",
    workspace_id: str = "ws_default",
    release_id: str | None = None,
    experiment_id: str | None = None,
    variant: str | None = None,
    trace_id: str | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
    tool_call_id: str | None = None,
    tool_decision_id: str | None = None,
    tool_execution_id: str | None = None,
    audit_event_id: str | None = None,
    audit_finding_id: str | None = None,
    token_overhead: int = 0,
) -> tuple[AssetUsage, bool]:
    """Record one event -> asset version reference; replays return the existing row.

    Returns ``(row, created)``. The caller owns the surrounding transaction.
    """
    if usage_kind not in USAGE_KINDS:
        raise PromptValidationError(f"usage_kind must be one of {sorted(USAGE_KINDS)}")
    if not source_event_type or not source_event_id:
        raise PromptValidationError("source_event_type and source_event_id are required")
    version = db.get(PromptVersion, version_id)
    if not version or version.asset_id != asset_id:
        raise PromptValidationError("version does not belong to the referenced asset")
    asset = db.get(PromptAsset, asset_id)
    if not asset or asset.workspace_id != workspace_id:
        raise PromptValidationError("asset does not belong to the referenced workspace")

    criteria = (
        AssetUsage.workspace_id == workspace_id,
        AssetUsage.source_event_type == source_event_type,
        AssetUsage.source_event_id == source_event_id,
        AssetUsage.asset_id == asset_id,
        AssetUsage.version_id == version_id,
        AssetUsage.usage_kind == usage_kind,
    )
    existing = db.scalar(select(AssetUsage).where(*criteria))
    if existing:
        return existing, False
    row = AssetUsage(
        id=new_id("asu"),
        workspace_id=workspace_id,
        asset_id=asset_id,
        version_id=version_id,
        release_id=release_id,
        experiment_id=experiment_id,
        variant=variant,
        source_event_type=source_event_type,
        source_event_id=source_event_id,
        trace_id=trace_id,
        task_id=task_id,
        session_id=session_id,
        tool_call_id=tool_call_id,
        tool_decision_id=tool_decision_id,
        tool_execution_id=tool_execution_id,
        audit_event_id=audit_event_id,
        audit_finding_id=audit_finding_id,
        usage_kind=usage_kind,
        evidence_source=evidence_source,
        token_overhead=token_overhead,
        created_at=utcnow(),
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        existing = db.scalar(select(AssetUsage).where(*criteria))
        if existing:
            return existing, False
        raise
    return row, True
