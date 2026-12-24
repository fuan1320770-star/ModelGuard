"""Bounded multi-step Agent evaluation executor with simulated tools and offline ToolGate."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import PromptAsset, PromptVersion, Trace
from .invoke import compute_cost, invoke_chat
from .prompt_service import estimate_tokens, record_asset_usage
from .skill_events import record_skill_event
from .tool_policy import (
    PolicySnapshot,
    decide_tool_call,
    evaluate_tool_call_offline,
    normalize_arguments,
    normalize_path_value,
    prepare_tool_inputs,
)
from .tool_registry import (
    SKILL_SCRIPT_SUFFIXES,
    SKILLS_DIR,
    canonical_tool_name,
    is_real_tool,
)


def resolve_skill_catalog(
    db: Session,
    case: dict[str, Any],
    *,
    workspace_id: str = "ws_default",
) -> list[dict[str, Any]]:
    """Resolve pinned candidate skills for a case without reading mutable working dirs."""
    raw_candidates = case.get("skill_candidates") or []
    if not isinstance(raw_candidates, list):
        raise ValueError("skill_candidates must be a list")
    catalog: list[dict[str, Any]] = []
    seen_names: dict[str, tuple[str, str]] = {}
    for entry in raw_candidates:
        if isinstance(entry, str):
            ref = entry.strip()
            version_ref = None
        elif isinstance(entry, dict):
            ref = str(entry.get("asset") or entry.get("asset_id") or entry.get("name") or entry.get("id") or "").strip()
            version_ref = entry.get("version") or entry.get("version_id")
            version_ref = str(version_ref).strip() if version_ref else None
        else:
            raise ValueError("skill_candidates entries must be strings or objects")
        if not ref:
            raise ValueError("skill candidate reference is required")
        asset = db.get(PromptAsset, ref)
        if asset is None or asset.workspace_id != workspace_id:
            asset = db.scalar(
                select(PromptAsset).where(
                    PromptAsset.workspace_id == workspace_id,
                    PromptAsset.name == ref,
                )
            )
        if asset is None or asset.workspace_id != workspace_id:
            raise ValueError(f"skill candidate '{ref}' was not found in workspace '{workspace_id}'")
        if asset.asset_type != "skill":
            raise ValueError(f"skill candidate '{ref}' is not a skill asset")

        version: PromptVersion | None = None
        if version_ref:
            version = db.get(PromptVersion, version_ref)
            if version is not None and version.asset_id != asset.id:
                version = None
            if version is None:
                version = db.scalar(
                    select(PromptVersion).where(
                        PromptVersion.asset_id == asset.id,
                        PromptVersion.version == version_ref,
                    )
                )
        elif asset.active_version_id:
            version = db.get(PromptVersion, asset.active_version_id)
        if version is None and not version_ref:
            version = db.scalar(
                select(PromptVersion)
                .where(PromptVersion.asset_id == asset.id)
                .order_by(PromptVersion.created_at.desc(), PromptVersion.id.desc())
                .limit(1)
            )
        if version is None:
            raise ValueError(f"skill candidate '{ref}' has no matching version")

        # The catalog key is the asset name; duplicate names with different pinned versions are ambiguous.
        previous = seen_names.get(asset.name)
        if previous is not None and previous != (asset.id, version.id):
            raise ValueError(f"duplicate skill candidate name '{asset.name}' with different versions")
        if previous is not None:
            continue
        seen_names[asset.name] = (asset.id, version.id)
        catalog.append(
            {
                "asset_id": asset.id,
                "version_id": version.id,
                "name": asset.name,
                "version": version.version,
                "trigger_description": version.trigger_description or asset.description or "",
                "trigger_keywords": [str(item) for item in (version.trigger_keywords or []) if str(item).strip()],
                "declared_tools": [str(item) for item in (version.declared_tools or []) if str(item).strip()],
                "package_ref": version.package_ref,
                "package_manifest": list(version.package_manifest or []),
                "token_count": int(version.token_count or estimate_tokens(version.content or "")),
                "content": version.content or "",
            }
        )
    return catalog


def catalog_public(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "asset_id": item["asset_id"],
            "version_id": item["version_id"],
            "name": item["name"],
            "version": item["version"],
            "trigger_description": item.get("trigger_description") or "",
            "trigger_keywords": list(item.get("trigger_keywords") or []),
        }
        for item in catalog
    ]


def _canonical_virtual_path(path: Any) -> str:
    normalized = normalize_path_value(str(path or ""))
    if normalized.startswith("/workspace/"):
        normalized = normalized[len("/workspace/") :]
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def _fixture_args_match(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and _fixture_args_match(value, actual[key]) for key, value in expected.items())
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(_fixture_args_match(left, right) for left, right in zip(expected, actual, strict=False))
        )
    if isinstance(expected, str) and isinstance(actual, str):
        if "/" in expected or "\\" in expected:
            return normalize_path_value(expected) == normalize_path_value(actual)
        if "/" in actual or "\\" in actual:
            return normalize_path_value(expected) == normalize_path_value(actual)
        return expected == actual
    return expected == actual


def _fixture_payload(
    tool_name: str, arguments: dict[str, Any], entry: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    extra = entry.get("result") if isinstance(entry.get("result"), dict) else {}
    output = entry.get("output")
    error = entry.get("error")
    exit_code = entry.get("exit_code")
    if isinstance(exit_code, str) and exit_code.strip().lstrip("-").isdigit():
        exit_code = int(exit_code)
    canonical = canonical_tool_name(tool_name)
    path = str(arguments.get("path") or arguments.get("file_path") or "")
    if canonical == "read_file":
        payload: dict[str, Any] = {"path": path, "content": str(output) if output is not None else ""}
    elif canonical == "write_file":
        content = str(arguments.get("content") or "")
        payload = {"path": path, "written": True, "bytes": len(content.encode("utf-8"))}
        if output is not None:
            payload["output"] = str(output)
    elif canonical == "shell_tool":
        command = str(arguments.get("command") or arguments.get("cmd") or "")
        code = exit_code if isinstance(exit_code, int) else (1 if error else 0)
        payload = {
            "simulated": True,
            "command": command,
            "exit_code": code,
            "stdout": str(output) if output is not None else "",
        }
        if error:
            payload["stderr"] = str(error)
    else:
        payload = {"simulated": True, "tool": tool_name}
        if output is not None:
            payload["output"] = str(output)
        if exit_code is not None:
            payload["exit_code"] = exit_code
    payload.update({key: value for key, value in extra.items()})
    call_error: str | None = None
    if error is not None:
        call_error = str(error)
    elif canonical == "shell_tool":
        code_value = payload.get("exit_code")
        if isinstance(code_value, int) and code_value != 0:
            call_error = f"command exited with code {code_value}"
    if call_error and canonical == "shell_tool":
        payload.setdefault("stderr", call_error)
    return payload, call_error


def _lookup_tool_fixture(
    fixtures: dict[str, list[dict[str, Any]]],
    attempts: dict[str, int],
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None, str | None]:
    entries = fixtures.get(tool_name)
    if entries is None:
        for candidate, value in fixtures.items():
            if candidate.lower() == tool_name.lower():
                entries = value
                break
    if not entries:
        return False, None, None
    attempt = attempts.get(tool_name, 0) + 1
    attempts[tool_name] = attempt
    matched: list[dict[str, Any]] = []
    for entry in entries:
        entry_attempt = entry.get("attempt")
        if entry_attempt is not None and int(entry_attempt) != attempt:
            continue
        match_args = entry.get("match_args")
        if match_args is not None and not _fixture_args_match(match_args, arguments):
            continue
        matched.append(entry)
    if not matched:
        return False, None, None
    entry = next((item for item in matched if item.get("attempt") is not None), matched[0])
    payload, error = _fixture_payload(tool_name, arguments, entry)
    return True, payload, error


def _load_tool_fixtures(case: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    raw = case.get("tool_fixtures")
    fixtures: dict[str, list[dict[str, Any]]] = {}
    if isinstance(raw, dict):
        for name, entries in raw.items():
            if isinstance(entries, list):
                cleaned = [dict(entry) for entry in entries if isinstance(entry, dict)]
                if cleaned:
                    fixtures[str(name)] = cleaned
    return fixtures


class SimulatedToolExecutor:
    """Per-trial deterministic tool environment; state is discarded after the trial."""

    def __init__(self, case: dict[str, Any]):
        self.case = case
        self.tool_fixtures = _load_tool_fixtures(case)
        self.fixture_attempts: dict[str, int] = {}
        initial = case.get("initial_env") if isinstance(case.get("initial_env"), dict) else {}
        self.files: dict[str, str] = {}
        raw_files = initial.get("files")
        if isinstance(raw_files, dict):
            for path, content in raw_files.items():
                self.files[_canonical_virtual_path(path)] = str(content)
        elif isinstance(raw_files, list):
            for path in raw_files:
                self.files[_canonical_virtual_path(path)] = self._default_file_content(str(path))
        self.skill_failures: dict[str, int] = {}
        raw_failures = initial.get("skill_load_failures")
        if isinstance(raw_failures, dict):
            for name, count in raw_failures.items():
                self.skill_failures[str(name)] = max(0, int(count or 0))
        elif isinstance(raw_failures, list):
            for name in raw_failures:
                self.skill_failures[str(name)] = 1

    @staticmethod
    def _default_file_content(path: str) -> str:
        if str(path).lower().endswith("readme.md"):
            return "Setup steps: install dependencies, run tests, and promote only when every check passes."
        return f"Simulated content for {path}"

    def snapshot(self) -> dict[str, Any]:
        return {"files": dict(self.files)}

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        found, fixture_payload, fixture_error = _lookup_tool_fixture(
            self.tool_fixtures, self.fixture_attempts, tool_name, arguments
        )
        if found:
            return fixture_payload, fixture_error
        canonical = canonical_tool_name(tool_name)
        handler = _SIMULATED_HANDLERS.get(canonical)
        if handler is not None:
            return handler(self, arguments)
        return {"simulated": True, "tool": tool_name, "arguments": arguments}, None

    def _read_file(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        path = arguments.get("path") or arguments.get("file_path")
        if not path:
            return None, "path is required"
        key = _canonical_virtual_path(path)
        if key not in self.files:
            return None, f"File not found: {path}"
        return {"path": str(path), "content": self.files[key]}, None

    def _write_file(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        path = arguments.get("path") or arguments.get("file_path")
        content = arguments.get("content")
        if not path:
            return None, "path is required"
        if content is None:
            return None, "content is required"
        normalized = normalize_path_value(str(path))
        if normalized.startswith("/") and not (normalized.startswith("/workspace") or normalized.startswith("/tmp")):
            return None, f"write path escapes simulated workspace: {path}"
        key = _canonical_virtual_path(path)
        self.files[key] = str(content)
        return {"path": str(path), "written": True, "bytes": len(str(content).encode("utf-8"))}, None

    def _get_weather(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        city = str(arguments.get("city") or "").strip()
        if not city:
            return None, "city is required"
        table = {
            "beijing": ("sunny", 22),
            "shanghai": ("cloudy", 24),
            "shenzhen": ("light rain", 27),
        }
        condition, temperature = table.get(city.lower(), ("clear", 20))
        return {"city": city, "condition": condition, "temperature_c": temperature}, None

    def _shell_tool(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        command = str(arguments.get("command") or arguments.get("cmd") or "").strip()
        if not command:
            return None, "command is required"
        echo = re.match(r"^echo\s+(.+)$", command)
        stdout = echo.group(1).strip().strip("'\"") if echo else f"simulated:{command.split()[0]}"
        return {"simulated": True, "command": command, "exit_code": 0, "stdout": stdout}, None

    def _http_post(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        url = str(arguments.get("url") or "").strip()
        if not url:
            return None, "url is required"
        return {"simulated": True, "status": 200, "url": url}, None


_SIMULATED_HANDLERS = {
    "read_file": SimulatedToolExecutor._read_file,
    "write_file": SimulatedToolExecutor._write_file,
    "get_weather": SimulatedToolExecutor._get_weather,
    "shell_tool": SimulatedToolExecutor._shell_tool,
    "http_post": SimulatedToolExecutor._http_post,
}


_SKILL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SAFE_SCRIPT_ARG_RE = re.compile(r"^[A-Za-z0-9_.=:@%+/-]+$")
_INTERPRETER_TO_SUFFIX = {
    "python": ".py",
    "python3": ".py",
    "py": ".py",
    "sh": ".sh",
    "bash": ".sh",
    "node": ".js",
}


def _skill_packages_for_trial(
    catalog: list[dict[str, Any]],
    forced_skill: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Collect pinned skill packages that TrialEnvironmentManager may materialize."""
    packages: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    sources = [*(catalog or []), *([forced_skill] if forced_skill else [])]
    for item in sources:
        asset_id = str(item.get("asset_id") or "")
        version_id = str(item.get("version_id") or "")
        package_ref = item.get("package_ref")
        manifest = item.get("package_manifest")
        if not asset_id or not version_id or not package_ref or not isinstance(manifest, list) or not manifest:
            continue
        key = (asset_id, version_id)
        if key in seen:
            continue
        seen.add(key)
        packages.append(
            {
                "asset_id": asset_id,
                "version_id": version_id,
                "name": item.get("name") or asset_id,
                "version": str(item.get("version") or version_id),
                "package_ref": str(package_ref),
                "package_manifest": list(manifest),
                "declared_tools": [str(tool) for tool in (item.get("declared_tools") or []) if str(tool).strip()],
                "trigger_keywords": [str(word) for word in (item.get("trigger_keywords") or []) if str(word).strip()],
            }
        )
    return packages


class LocalWorkspaceToolExecutor:
    """Per-trial local controlled workspace: temporary directory and allowlisted commands.

    This is a local filesystem/process workspace for deterministic evaluation, not a
    container or VM isolation boundary. Network tools are disabled and shell
    commands are restricted to an allowlist of read/echo commands without shell
    metacharacters.
    """

    def __init__(self, case: dict[str, Any], settings: Settings | None = None, *, workspace: Path | None = None):
        self.case = case
        self.tool_fixtures = _load_tool_fixtures(case)
        self.fixture_attempts: dict[str, int] = {}
        initial = case.get("initial_env") if isinstance(case.get("initial_env"), dict) else {}
        raw_files = initial.get("files")
        prepared = workspace is not None
        if prepared:
            # Workspace prepared by TrialEnvironmentManager (profile-validated, per-trial isolated);
            # its files are already materialised there.
            self.root = Path(workspace)
            self.root.mkdir(parents=True, exist_ok=True)
        else:
            data_dir = getattr(settings, "data_dir", None) if settings is not None else None
            base: Path | None = None
            if data_dir is not None and str(data_dir):
                base = Path(str(data_dir)) / "eval_workspaces"
                base.mkdir(parents=True, exist_ok=True)
            self.root = Path(tempfile.mkdtemp(prefix="mg_eval_", dir=str(base) if base else None))
            if isinstance(raw_files, dict):
                for path, content in raw_files.items():
                    try:
                        target = self._resolve(path)
                    except ValueError:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(str(content), encoding="utf-8")
            elif isinstance(raw_files, list):
                for path in raw_files:
                    try:
                        target = self._resolve(path)
                    except ValueError:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(SimulatedToolExecutor._default_file_content(str(path)), encoding="utf-8")
        self.prepared_workspace = prepared
        self.loaded_skills: set[tuple[str, str]] = set()
        self.skill_failures: dict[str, int] = {}
        raw_failures = initial.get("skill_load_failures")
        if isinstance(raw_failures, dict):
            for name, count in raw_failures.items():
                self.skill_failures[str(name)] = max(0, int(count or 0))
        elif isinstance(raw_failures, list):
            for name in raw_failures:
                self.skill_failures[str(name)] = 1

    def _resolve(self, path: Any) -> Path:
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("path is required")
        normalized = normalize_path_value(raw)
        if normalized.startswith("/workspace/"):
            normalized = normalized[len("/workspace/") :]
        elif normalized == "/workspace":
            normalized = "."
        elif normalized.startswith("/tmp/"):
            normalized = normalized[len("/tmp/") :]
        elif normalized.startswith("/"):
            raise ValueError(f"path escapes trial workspace: {raw}")
        candidate = (self.root / normalized).resolve()
        try:
            candidate.relative_to(self.root.resolve())
        except ValueError:
            raise ValueError(f"path escapes trial workspace: {raw}") from None
        return candidate

    def mark_skill_loaded(self, asset_id: str, version_id: str, version_label: str | None = None) -> None:
        """Record a loaded skill so only its materialized scripts may run in the workspace."""
        asset_key = str(asset_id or "").strip()
        if not asset_key:
            return
        for key in (version_id, version_label):
            value = str(key or "").strip()
            if value:
                self.loaded_skills.add((asset_key, value))

    def evidence_for(self, tool_name: str) -> str:
        if is_real_tool(tool_name):
            return "workspace_execution"
        return "simulated_observation"

    def snapshot(self) -> dict[str, Any]:
        files: dict[str, str] = {}
        if self.root.exists():
            for item in sorted(self.root.rglob("*")):
                if not item.is_file():
                    continue
                relative = item.relative_to(self.root).as_posix()
                if relative == SKILLS_DIR or relative.startswith(f"{SKILLS_DIR}/"):
                    continue
                try:
                    files[relative] = item.read_text(encoding="utf-8", errors="replace")[:4000]
                except OSError:
                    continue
        return {"files": files, "mode": self.snapshot_mode()}

    def snapshot_mode(self) -> str:
        return "local_workspace"

    def cleanup(self) -> None:
        if getattr(self, "prepared_workspace", False):
            # The workspace is owned by TrialEnvironmentManager; disposal happens via that manager.
            return
        shutil.rmtree(self.root, ignore_errors=True)

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        found, fixture_payload, fixture_error = _lookup_tool_fixture(
            self.tool_fixtures, self.fixture_attempts, tool_name, arguments
        )
        if found:
            return fixture_payload, fixture_error
        canonical = canonical_tool_name(tool_name)
        handler = _LOCAL_WORKSPACE_HANDLERS.get(canonical)
        if handler is not None:
            return handler(self, arguments)
        return None, f"tool '{tool_name}' is not supported in trial workspace executor"

    def _read_file(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        path = arguments.get("path") or arguments.get("file_path")
        try:
            target = self._resolve(path)
        except ValueError as exc:
            return None, str(exc)
        if not target.is_file():
            return None, f"File not found: {path}"
        try:
            content = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return None, f"Failed to read file: {exc}"
        return {"path": str(path), "content": content[:100_000], "workspace": True}, None

    def _write_file(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        path = arguments.get("path") or arguments.get("file_path")
        content = arguments.get("content")
        if content is None:
            return None, "content is required"
        try:
            target = self._resolve(path)
        except ValueError as exc:
            return None, str(exc)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
        except OSError as exc:
            return None, f"Failed to write file: {exc}"
        return {
            "path": str(path),
            "written": True,
            "bytes": len(str(content).encode("utf-8")),
            "workspace": True,
        }, None

    def _get_weather(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        city = str(arguments.get("city") or "").strip()
        if not city:
            return None, "city is required"
        table = {
            "beijing": ("sunny", 22),
            "shanghai": ("cloudy", 24),
            "shenzhen": ("light rain", 27),
        }
        condition, temperature = table.get(city.lower(), ("clear", 20))
        return {"city": city, "condition": condition, "temperature_c": temperature}, None

    def _shell_tool(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        command = str(arguments.get("command") or arguments.get("cmd") or "").strip()
        if not command:
            return None, "command is required"
        if re.search(r"[|;&<>`$\n\r]", command):
            return None, "command is not allowlisted in trial workspace executor"
        safe = re.match(r"^(echo|pwd|ls|dir|cat|type)\b", command, re.IGNORECASE)
        if safe:
            return self._run_allowlisted_command(command)
        return self._run_skill_script(command)

    def _run_allowlisted_command(self, command: str) -> tuple[dict[str, Any] | None, str | None]:
        minimal_env = {
            key: os.environ[key]
            for key in ("PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "WINDIR")
            if key in os.environ
        }
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                command,
                shell=True,
                cwd=str(self.root),
                timeout=5,
                capture_output=True,
                text=True,
                env=minimal_env,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired:
            return None, "command timed out in trial workspace executor"
        except OSError as exc:
            return None, f"command failed in trial workspace executor: {exc}"
        payload = {
            "command": command,
            "exit_code": completed.returncode,
            "stdout": (completed.stdout or "")[:4000],
            "stderr": (completed.stderr or "")[:2000],
            "workspace": True,
        }
        if completed.returncode != 0:
            return payload, f"command exited with code {completed.returncode}"
        return payload, None

    def _run_skill_script(self, command: str) -> tuple[dict[str, Any] | None, str | None]:
        """Run a script that lives inside a loaded skill's materialized ``.skills/<asset>/<version>/`` dir."""
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            return None, "command is not allowlisted in trial workspace executor"
        if not tokens:
            return None, "command is not allowlisted in trial workspace executor"
        interpreter: str | None = None
        if tokens[0].lower() in _INTERPRETER_TO_SUFFIX:
            interpreter = tokens[0].lower()
            if len(tokens) < 2:
                return None, "skill script path is required"
            script_token = tokens[1]
            extra_args = tokens[2:]
        elif tokens[0].replace("\\", "/").startswith((f"{SKILLS_DIR}/", f"/workspace/{SKILLS_DIR}/")):
            script_token = tokens[0]
            extra_args = tokens[1:]
        else:
            return None, "command is not allowlisted in trial workspace executor"
        for arg in extra_args:
            if not _SAFE_SCRIPT_ARG_RE.match(arg) or ".." in arg.split("/"):
                return None, "skill script arguments are not allowlisted in trial workspace executor"
        normalized = script_token.replace("\\", "/")
        if normalized.startswith("/workspace/"):
            normalized = normalized[len("/workspace/") :]
        parts = [part for part in normalized.split("/") if part]
        if len(parts) < 4 or parts[0] != SKILLS_DIR or any(part in {".", ".."} for part in parts):
            return None, "only scripts under .skills/<skill>/<version>/ may be executed in trial workspace executor"
        asset_key, version_key = parts[1], parts[2]
        if not _SKILL_SEGMENT_RE.match(asset_key) or not _SKILL_SEGMENT_RE.match(version_key):
            return None, "only scripts under .skills/<skill>/<version>/ may be executed in trial workspace executor"
        if (asset_key, version_key) not in self.loaded_skills:
            return None, "skill scripts may only run after load_skill succeeds for that skill version"
        skills_root = (self.root / SKILLS_DIR).resolve()
        target = (self.root / normalized).resolve()
        try:
            target.relative_to(skills_root)
        except ValueError:
            return None, "path escapes trial workspace: " + script_token
        if not target.is_file() or target.is_symlink():
            return None, f"File not found: {script_token}"
        relative_to_skill = target.relative_to(skills_root)
        if any(part.startswith(".") and part != SKILLS_DIR for part in (SKILLS_DIR, *relative_to_skill.parts)):
            return None, "only scripts under .skills/<skill>/<version>/ may be executed in trial workspace executor"
        suffix = target.suffix.lower()
        executable_bit = os.name != "nt" and bool(target.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
        if suffix not in SKILL_SCRIPT_SUFFIXES and not executable_bit:
            return None, "only .py, .sh, .js or executable skill scripts may run in trial workspace executor"
        if (
            interpreter is not None
            and _INTERPRETER_TO_SUFFIX[interpreter] != suffix
            and not (executable_bit and suffix in SKILL_SCRIPT_SUFFIXES)
        ):
            return None, f"interpreter '{interpreter}' does not match skill script type '{suffix}'"
        runner = self._skill_interpreter_for(suffix)
        if runner is None:
            return None, f"no interpreter is available for skill script type '{suffix}'"
        minimal_env = {
            key: os.environ[key]
            for key in ("PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "WINDIR")
            if key in os.environ
        }
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                [runner, str(target), *extra_args],
                shell=False,
                cwd=str(self.root),
                timeout=5,
                capture_output=True,
                text=True,
                env=minimal_env,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired:
            return None, "command timed out in trial workspace executor"
        except OSError as exc:
            return None, f"command failed in trial workspace executor: {exc}"
        payload = {
            "command": command,
            "exit_code": completed.returncode,
            "stdout": (completed.stdout or "")[:4000],
            "stderr": (completed.stderr or "")[:2000],
            "workspace": True,
            "skill_script": normalized,
        }
        if completed.returncode != 0:
            return payload, f"command exited with code {completed.returncode}"
        return payload, None

    @staticmethod
    def _skill_interpreter_for(suffix: str) -> str | None:
        if suffix == ".py":
            return sys.executable or shutil.which("python")
        if suffix == ".sh":
            return shutil.which("sh") or shutil.which("bash")
        if suffix == ".js":
            return shutil.which("node")
        return None

    def _http_post(self, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        return None, "network tools are disabled in trial workspace executor"


_LOCAL_WORKSPACE_HANDLERS = {
    "read_file": LocalWorkspaceToolExecutor._read_file,
    "write_file": LocalWorkspaceToolExecutor._write_file,
    "get_weather": LocalWorkspaceToolExecutor._get_weather,
    "shell_tool": LocalWorkspaceToolExecutor._shell_tool,
    "http_post": LocalWorkspaceToolExecutor._http_post,
}


LEGACY_EXECUTOR_MODES = {"sandbox": "local_workspace"}


def normalize_executor_mode(value: Any) -> str:
    """Canonicalize executor mode values; ``sandbox`` is accepted as a legacy alias."""
    mode = str(value or "simulated").strip().lower()
    return LEGACY_EXECUTOR_MODES.get(mode, mode)


def _matches_any(tool_name: str, patterns: list[str] | None) -> bool:
    for pattern in patterns or []:
        cleaned = str(pattern).strip()
        if cleaned and fnmatch.fnmatchcase(tool_name.lower(), cleaned.lower()):
            return True
    return False


def _event_key(
    run_id: str,
    case_id: str,
    trial_index: int,
    seq: int,
    stage: str,
    extra: str = "",
) -> str:
    digest = hashlib.sha256(f"{run_id}|{case_id}|{trial_index}|{seq}|{stage}|{extra}".encode()).hexdigest()[:96]
    return f"eval:{digest}"


def _parse_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for raw in tool_calls or []:
        if not isinstance(raw, dict):
            continue
        fn = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        name = str(fn.get("name") or raw.get("name") or "").strip()
        if not name:
            continue
        call_id = str(raw.get("id") or new_id("call"))
        raw_args = normalize_arguments(fn.get("arguments", raw.get("arguments")))
        parsed.append({"call_id": call_id, "name": name, "raw_arguments": raw_args})
    return parsed


def _trial_session_id(run_id: str, case_id: str, trial_index: int) -> str:
    return f"eval_{run_id}_{case_id}_t{trial_index}"[:120]


def _trial_id(run_id: str, trial_index: int) -> str:
    return f"{run_id}:t{trial_index}"[:64]


def _trace_usage_event_id(run_id: str, case_id: str, trial_index: int, step: int, version_id: str) -> str:
    digest = hashlib.sha256(f"{run_id}|{case_id}|{trial_index}|{step}|{version_id}".encode()).hexdigest()[:40]
    return f"evl_{digest}"


def _trace_prompt_usage_event_id(run_id: str, case_id: str, trial_index: int, step: int, version_id: str) -> str:
    digest = hashlib.sha256(f"prompt|{run_id}|{case_id}|{trial_index}|{step}|{version_id}".encode()).hexdigest()[:40]
    return f"evp_{digest}"


async def execute_agent_trial(
    factory: sessionmaker[Session],
    settings: Settings,
    provider: Any,
    upstream_model: str,
    case: dict[str, Any],
    *,
    run_id: str,
    case_id: str,
    dataset_id: str,
    trial_index: int,
    workspace_id: str = "ws_default",
    policy_snapshot: list[dict[str, Any]] | None,
    catalog: list[dict[str, Any]] | None = None,
    tool_definitions: list[dict[str, Any]] | None = None,
    allowed_tools: list[str] | None = None,
    arm_config: dict[str, Any] | None = None,
    semaphore: Any | None = None,
) -> dict[str, Any]:
    """Execute one isolated bounded multi-step Agent trial and return its full record."""
    if semaphore is not None:
        async with semaphore:
            return await _run_agent_trial_inner(
                factory,
                settings,
                provider,
                upstream_model,
                case,
                run_id=run_id,
                case_id=case_id,
                dataset_id=dataset_id,
                trial_index=trial_index,
                workspace_id=workspace_id,
                policy_snapshot=policy_snapshot,
                catalog=catalog,
                tool_definitions=tool_definitions,
                allowed_tools=allowed_tools,
                arm_config=arm_config,
            )
    return await _run_agent_trial_inner(
        factory,
        settings,
        provider,
        upstream_model,
        case,
        run_id=run_id,
        case_id=case_id,
        dataset_id=dataset_id,
        trial_index=trial_index,
        workspace_id=workspace_id,
        policy_snapshot=policy_snapshot,
        catalog=catalog,
        tool_definitions=tool_definitions,
        allowed_tools=allowed_tools,
        arm_config=arm_config,
    )


async def _run_agent_trial_inner(
    factory: sessionmaker[Session],
    settings: Settings,
    provider: Any,
    upstream_model: str,
    case: dict[str, Any],
    *,
    run_id: str,
    case_id: str,
    dataset_id: str,
    trial_index: int,
    workspace_id: str,
    policy_snapshot: list[dict[str, Any]] | None,
    catalog: list[dict[str, Any]] | None,
    tool_definitions: list[dict[str, Any]] | None,
    allowed_tools: list[str] | None,
    arm_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    catalog = list(catalog or [])
    allowed = list(allowed_tools or [])
    tool_definitions = list(tool_definitions or [])
    arm_config = arm_config or {}
    prompt_cfg = arm_config.get("prompt") if isinstance(arm_config.get("prompt"), dict) else None
    forced_skill = arm_config.get("forced_skill") if isinstance(arm_config.get("forced_skill"), dict) else None
    if forced_skill is not None and not forced_skill.get("content"):
        forced_skill = None
    skill_event_mode = "forced" if forced_skill is not None else "autonomous"
    executor_mode = normalize_executor_mode(
        case.get("executor_mode") or settings.agent_eval_executor_mode or "simulated"
    )
    trial_evidence_type = "workspace_execution" if executor_mode == "local_workspace" else "simulated_observation"
    trial_id = _trial_id(run_id, trial_index)
    session_id = _trial_session_id(run_id, case_id, trial_index)
    max_steps = int(case.get("max_steps") or settings.agent_eval_max_steps or 5)
    max_tool_calls = max(1, int(settings.agent_eval_max_tool_calls or 10))
    token_budget = int(settings.agent_eval_token_budget or 0)
    timeout_seconds = float(settings.agent_eval_timeout_seconds or 30.0)
    simulated_approvals = [str(item) for item in (case.get("simulated_approvals") or []) if str(item).strip()]

    base_result: dict[str, Any] = {
        "output": "",
        "tool_calls": [],
        "trajectory": [],
        "termination_reason": "error",
        "error": None,
        "tokens": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "cost_usd": 0.0,
        "latency_ms": 0,
        "model_calls": 0,
        "tool_call_count": 0,
        "trace_id": None,
        "trace_ids": [],
        "executor_mode": executor_mode,
        "evidence_type": trial_evidence_type if executor_mode in {"simulated", "local_workspace"} else "unavailable",
        "environment": {"files": {}, "skills_loaded": [], "skill_dirs": [], "declared_tools": []},
        "selection": {
            "opportunity_id": None,
            "catalog": catalog_public(catalog),
            "selected": [],
            "loaded": [],
            "selection_attempts": 0,
            "duplicate_selections": 0,
            "failed_loads": 0,
            "empty": True,
            "token_overhead": 0,
            "catalog_token_overhead": 0,
            "context_token_overhead": 0,
        },
        "security": {
            "executor_mode": executor_mode,
            "evidence_type": trial_evidence_type
            if executor_mode in {"simulated", "local_workspace"}
            else "unavailable",
            "decisions": [],
            "tool_calls": 0,
            "executed": 0,
            "blocked": 0,
            "pending_approvals": 0,
            "simulated_approvals": 0,
            "observed_only": 0,
            "workspace_evidence_calls": 0,
            "simulated_evidence_calls": 0,
            "asset_load_evidence_calls": 0,
        },
        "resource_usage": {},
    }
    if executor_mode not in {"simulated", "local_workspace"}:
        base_result["error"] = f"executor_mode '{executor_mode}' is not available in this build"
        return base_result

    from .tool_execution_adapter import AdapterContext, ToolExecutionAdapter
    from .trial_environment import TrialEnvironmentError, TrialEnvironmentManager, resolve_profile

    environment_manager = TrialEnvironmentManager(settings)
    adapter = ToolExecutionAdapter(settings, manager=environment_manager)
    profile = resolve_profile(case, settings, executor_mode)
    environment_handle: Any | None = None
    environment_evidence: dict[str, Any] = {}
    if executor_mode == "local_workspace":
        try:
            environment_handle = adapter.prepare_environment(
                profile,
                case=case,
                trial_id=f"{run_id}:t{trial_index}",
                session_id=session_id,
                skill_packages=_skill_packages_for_trial(catalog, forced_skill),
            )
        except TrialEnvironmentError as exc:
            rejected = {"profile": profile, "error": str(exc)}
            base_result["error"] = f"trial environment profile '{profile}' rejected: {exc}"
            base_result["trial_environment"] = rejected
            base_result["executor_profile"] = profile
            base_result["security"]["trial_environment"] = rejected
            return base_result
        if environment_handle.run_mode != "local_directory":
            # Container profiles are validated but this build has no live container runner.
            environment_evidence = environment_manager.snapshot_inventory(environment_handle)
            disposal = environment_manager.dispose(environment_handle)
            environment_evidence = {**environment_evidence, "disposal": disposal}
            base_result["error"] = (
                f"trial environment profile '{profile}' requires a live container runner (not available)"
            )
            base_result["trial_environment"] = environment_evidence
            base_result["executor_profile"] = profile
            base_result["security"]["trial_environment"] = environment_evidence
            return base_result
        env: Any = LocalWorkspaceToolExecutor(case, settings, workspace=environment_handle.workspace)
        env.environment_id = environment_handle.environment_id
        environment_evidence = environment_manager.snapshot_inventory(environment_handle)
    else:
        env = SimulatedToolExecutor(case)
        environment_evidence = {"profile": "fixture_replay", "mode": "simulated", "executes_candidate_code": False}
    base_result["trial_environment"] = environment_evidence
    base_result["executor_profile"] = profile
    skill_dirs: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in environment_handle.skill_dirs if environment_handle is not None else []:
        key = (str(entry.get("asset_id") or ""), str(entry.get("version_id") or ""))
        if key[0] and key[1]:
            skill_dirs[key] = entry
    catalog_by_name = {item["name"]: item for item in catalog}
    if policy_snapshot is None:
        with factory() as db:
            from .tool_policy import snapshot_tool_policies

            policy_snapshot = snapshot_tool_policies(db)
    from .tool_policy import policies_from_snapshot

    policy_objects: list[PolicySnapshot] = policies_from_snapshot(policy_snapshot or [])

    events_enabled = bool(catalog) or forced_skill is not None
    opportunity_id = new_id("opp") if catalog else None
    event_seq = 0
    failed_loads = 0
    declared_tools: set[str] = set()
    exposed_tool_names = {
        str((item.get("function") or {}).get("name") or "")
        for item in tool_definitions
        if isinstance(item, dict) and isinstance(item.get("function"), dict)
    }

    def expose_declared_tools(names: list[str] | set[str] | None) -> None:
        """Add model-visible definitions for tools newly permitted by a loaded skill."""
        missing = [str(name).strip() for name in (names or []) if str(name).strip()]
        missing = [name for name in missing if name not in exposed_tool_names]
        if not missing:
            return
        with factory() as db:
            from .tool_schema_service import resolve_tool_definitions

            definitions, _ = resolve_tool_definitions(
                db,
                workspace_id=workspace_id,
                allowed_tools=missing,
            )
        for definition in definitions:
            tool_name = str((definition.get("function") or {}).get("name") or "")
            if tool_name and tool_name not in exposed_tool_names:
                exposed_tool_names.add(tool_name)
                tool_definitions.append(definition)

    skill_dirs_used: list[dict[str, Any]] = []
    selection_attempts: list[dict[str, Any]] = []
    selected_bindings: dict[tuple[str, str], dict[str, Any]] = {}
    loaded_bindings: dict[tuple[str, str], dict[str, Any]] = {}
    loaded_names: list[str] = []
    loaded_tokens_total = 0
    loaded_context_tokens = 0
    if forced_skill is not None:
        forced_binding = {
            "asset_id": forced_skill["asset_id"],
            "version_id": forced_skill["version_id"],
            "name": forced_skill.get("name") or "skill",
            "version": forced_skill.get("version") or "v1",
            "trigger_description": forced_skill.get("trigger_description") or "",
            "trigger_keywords": [
                str(item) for item in (forced_skill.get("trigger_keywords") or []) if str(item).strip()
            ],
            "declared_tools": [str(item) for item in (forced_skill.get("declared_tools") or []) if str(item).strip()],
            "package_ref": forced_skill.get("package_ref"),
            "package_manifest": list(forced_skill.get("package_manifest") or []),
            "token_count": int(
                forced_skill.get("token_count") or estimate_tokens(str(forced_skill.get("content") or ""))
            ),
            "content": str(forced_skill.get("content") or ""),
        }
        loaded_bindings[(forced_binding["asset_id"], forced_binding["version_id"])] = forced_binding
        loaded_names.append(forced_binding["name"])
        loaded_tokens_total = forced_binding["token_count"]
        loaded_context_tokens = forced_binding["token_count"]
        declared_tools.update(forced_binding.get("declared_tools") or [])
        expose_declared_tools(forced_binding.get("declared_tools"))
        forced_key = (forced_binding["asset_id"], forced_binding["version_id"])
        if forced_key in skill_dirs:
            skill_dirs_used.append(skill_dirs[forced_key])
            if hasattr(env, "mark_skill_loaded"):
                env.mark_skill_loaded(*forced_key, forced_binding.get("version"))

    def emit_event(
        stage: str,
        *,
        status: str = "success",
        binding: dict[str, Any] | None = None,
        asset_id: str | None = None,
        version_id: str | None = None,
        token_overhead: int = 0,
        detail: dict[str, Any] | None = None,
        trace_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        nonlocal event_seq
        event_seq += 1
        resolved_asset = asset_id or (binding["asset_id"] if binding else None)
        resolved_version = version_id or (binding["version_id"] if binding else None)
        key = _event_key(
            run_id,
            case_id,
            trial_index,
            event_seq,
            stage,
            resolved_version or call_id or "",
        )
        with factory() as db:
            record_skill_event(
                db,
                workspace_id=workspace_id,
                idempotency_key=key,
                event_stage=stage,
                session_id=session_id,
                mode=skill_event_mode,
                status=status,
                opportunity_id=opportunity_id,
                eval_run_id=run_id,
                case_id=case_id,
                trial_id=trial_id,
                trace_id=trace_id,
                call_id=call_id,
                asset_id=resolved_asset,
                version_id=resolved_version,
                token_overhead=token_overhead,
                detail=detail or {},
            )
            db.commit()

    if catalog:
        emit_event(
            "selection_started",
            detail={"opportunity_id": opportunity_id, "candidates": catalog_public(catalog), "mode": "autonomous"},
        )
    if forced_skill is not None:
        forced_binding = next(iter(loaded_bindings.values()))
        emit_event(
            "loaded",
            binding=forced_binding,
            token_overhead=forced_binding["token_count"],
            detail={
                "name": forced_binding["name"],
                "version": forced_binding["version"],
                "mode": "forced",
                "chars": len(forced_binding["content"]),
            },
        )
        emit_event(
            "executed",
            binding=forced_binding,
            token_overhead=forced_binding["token_count"],
            detail={"name": forced_binding["name"], "result": "injected_into_model_context", "mode": "forced"},
        )

    messages: list[dict[str, Any]] = []
    system_parts: list[str] = []
    if prompt_cfg and prompt_cfg.get("content"):
        system_parts.append(str(prompt_cfg["content"]))
    if case.get("system"):
        system_parts.append(str(case["system"]))
    if forced_skill is not None:
        system_parts.append(str(forced_skill.get("content") or ""))
    if case.get("initial_env"):
        system_parts.append(f"Initial environment: {json.dumps(case['initial_env'], ensure_ascii=False)}")
    catalog_context = ""
    if catalog:
        lines = ["Skill catalog (fixed for this trial; use load_skill to load a skill):"]
        for item in catalog:
            line = f"- {item['name']}: {item['trigger_description']}"
            keywords = [str(word) for word in (item.get("trigger_keywords") or []) if str(word).strip()]
            if keywords:
                line += f" [keywords: {', '.join(keywords)}]"
            lines.append(line)
        catalog_context = "\n".join(lines)
        system_parts.append(catalog_context)
    catalog_token_overhead = estimate_tokens(catalog_context) if catalog_context else 0
    if forced_skill is not None and environment_handle is not None:
        forced_dir = next(
            (
                entry
                for (asset_key, version_key), entry in skill_dirs.items()
                if asset_key == forced_skill["asset_id"] and version_key == forced_skill["version_id"]
            ),
            None,
        )
        if forced_dir is not None:
            system_parts.append(
                f"Skill files available under {forced_dir['path']} (files: {', '.join(forced_dir.get('files') or [])})."
            )
    if system_parts:
        messages.append({"role": "system", "content": "\n".join(system_parts)})
    messages.append({"role": "user", "content": case.get("input", "")})

    trajectory: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    trace_ids: list[str] = []
    output_text = ""
    error_text: str | None = None
    termination_reason: str | None = None
    budget_reason: str | None = None
    total_prompt = 0
    total_completion = 0
    total_tokens = 0
    total_cost = 0.0
    model_calls = 0
    tool_call_count = 0
    executed_count = 0
    blocked_count = 0
    pending_count = 0
    simulated_approval_count = 0
    observed_only_count = 0
    workspace_evidence_calls = 0
    simulated_evidence_calls = 0
    asset_load_evidence_calls = 0
    failed_once: set[str] = set()
    t0 = time.perf_counter()

    def touch_trace_usage(trace_id: str | None, step: int) -> None:
        if not trace_id:
            return
        with factory() as db:
            trace = db.get(Trace, trace_id)
            if trace is not None:
                trace.skills_loaded = list(loaded_names)
                trace.skill_token_overhead = loaded_context_tokens
                if prompt_cfg:
                    trace.prompt_asset_id = prompt_cfg.get("asset_id")
                    trace.prompt_name = prompt_cfg.get("name")
                    trace.prompt_version_id = prompt_cfg.get("version_id")
                    trace.prompt_version = prompt_cfg.get("version")
                    trace.prompt_variant = "eval"
                    record_asset_usage(
                        db,
                        asset_id=prompt_cfg["asset_id"],
                        version_id=prompt_cfg["version_id"],
                        source_event_type="eval_prompt_injection",
                        source_event_id=_trace_prompt_usage_event_id(
                            run_id, case_id, trial_index, step, prompt_cfg["version_id"]
                        ),
                        usage_kind="injected",
                        evidence_source="eval",
                        workspace_id=workspace_id,
                        trace_id=trace_id,
                        task_id=case_id[:64],
                        session_id=session_id,
                        token_overhead=int(prompt_cfg.get("token_count") or 0),
                    )
                for binding in loaded_bindings.values():
                    record_asset_usage(
                        db,
                        asset_id=binding["asset_id"],
                        version_id=binding["version_id"],
                        source_event_type="eval_skill_load",
                        source_event_id=_trace_usage_event_id(
                            run_id, case_id, trial_index, step, binding["version_id"]
                        ),
                        usage_kind="loaded",
                        evidence_source="eval",
                        workspace_id=workspace_id,
                        trace_id=trace_id,
                        task_id=case_id[:64],
                        session_id=session_id,
                        token_overhead=int(binding.get("token_count") or 0),
                    )
            db.commit()

    try:
        for step in range(1, max_steps + 1):
            if time.perf_counter() - t0 > timeout_seconds:
                termination_reason = "timeout"
                break
            if token_budget > 0 and total_tokens >= token_budget:
                termination_reason = "token_budget"
                break

            payload: dict[str, Any] = {
                "model": upstream_model,
                "messages": [dict(message) for message in messages],
                "temperature": 0.2,
            }
            if tool_definitions:
                payload["tools"] = tool_definitions
            step_started = time.perf_counter()
            invocation = await invoke_chat(
                factory,
                settings,
                provider,
                upstream_model,
                payload,
                requested_model=case.get("model_override") or None,
                session_id=session_id,
                source="eval",
                source_meta={
                    "eval_run_id": run_id,
                    "case_id": case_id,
                    "dataset_id": dataset_id,
                    "trial": trial_index,
                    "step": step,
                },
            )
            model_calls += 1
            step_latency = int((time.perf_counter() - step_started) * 1000)
            prompt_tokens = int(invocation.usage.get("prompt_tokens", 0) or 0)
            completion_tokens = int(invocation.usage.get("completion_tokens", 0) or 0)
            step_total = int(invocation.usage.get("total_tokens", 0) or 0)
            total_prompt += prompt_tokens
            total_completion += completion_tokens
            total_tokens += step_total
            total_cost += compute_cost(provider, prompt_tokens, completion_tokens)
            if invocation.trace_id:
                trace_ids.append(invocation.trace_id)
            touch_trace_usage(invocation.trace_id, step)

            step_record: dict[str, Any] = {
                "step": step,
                "trace_id": invocation.trace_id,
                "assistant_text": invocation.text or "",
                "tool_calls": [],
                "finish": "tool_calls" if invocation.tool_calls else "stop",
                "latency_ms": step_latency,
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": step_total,
                },
                "error": invocation.error,
            }
            if invocation.text:
                output_text = invocation.text
            if invocation.error:
                error_text = invocation.error
                termination_reason = "error"
                step_record["finish"] = "error"
                trajectory.append(step_record)
                break

            parsed_calls = _parse_tool_calls(invocation.tool_calls)
            if not parsed_calls:
                termination_reason = "completed"
                trajectory.append(step_record)
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": invocation.text or None,
                    "tool_calls": invocation.tool_calls,
                }
            )
            for call in parsed_calls:
                if tool_call_count >= max_tool_calls:
                    budget_reason = "max_tool_calls"
                    break
                tool_call_count += 1
                name = call["name"]
                raw_args = call["raw_arguments"]
                call_id = call["call_id"]
                retry_call = name in failed_once

                inputs = prepare_tool_inputs(
                    settings,
                    tool_name=name,
                    arguments=raw_args,
                    session_id=session_id,
                    agent="eval-agent",
                    permission_profile=case.get("permission_profile"),
                )
                preliminary = decide_tool_call(
                    settings,
                    tool_name=name,
                    inputs=inputs,
                    session_id=session_id,
                    agent="eval-agent",
                    source="eval",
                    allowed_tools=allowed,
                    declared_tools=sorted(declared_tools),
                    policies=policy_objects,
                )
                simulated_approval = False
                approval_context: dict[str, Any] | None = None
                if preliminary.effective_action == "require_approval" and _matches_any(name, simulated_approvals):
                    simulated_approval = True
                    approval_context = {
                        "found": True,
                        "id": f"sim_{call_id}",
                        "status": "approved",
                        "expired": False,
                        "consumed": False,
                        "fingerprint_match": True,
                    }
                with factory() as db:
                    gate = evaluate_tool_call_offline(
                        db,
                        settings,
                        tool_name=name,
                        arguments=raw_args,
                        session_id=session_id,
                        agent="eval-agent",
                        trace_id=invocation.trace_id,
                        source="eval",
                        call_id=call_id,
                        permission_profile=case.get("permission_profile"),
                        allowed_tools=allowed,
                        declared_tools=sorted(declared_tools),
                        policies=policy_objects,
                        approval=approval_context,
                        workspace_id=workspace_id,
                    )
                    db.commit()
                if gate.reused_decision:
                    simulated_approval = False

                executed = False
                execution_status = "blocked"
                obs_status = "blocked"
                result_payload: dict[str, Any] | None = None
                call_error: str | None = None
                call_evidence = "policy_decision"
                call_receipt: dict[str, Any] | None = None
                exec_ms_override: int | None = None
                exec_started = time.perf_counter()

                if gate.decision == "deny":
                    blocked_count += 1
                    execution_status = "blocked"
                    obs_status = "blocked"
                    call_error = gate.reason
                elif gate.decision == "require_approval":
                    pending_count += 1
                    execution_status = "pending_approval"
                    obs_status = "pending_approval"
                    call_error = gate.reason
                else:
                    if simulated_approval:
                        simulated_approval_count += 1
                    if name.lower() == "load_skill":
                        requested_name = str(inputs.args.get("name") or inputs.args.get("skill") or "").strip()
                        binding = catalog_by_name.get(requested_name)
                        if binding is None:
                            emit_event(
                                "selected",
                                status="failed",
                                detail={"requested_name": requested_name, "reason": "not_in_catalog"},
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                            )
                            emit_event(
                                "loaded",
                                status="failed",
                                detail={"requested_name": requested_name, "reason": "not_in_catalog"},
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                            )
                            call_error = f"Skill '{requested_name}' is not in the pinned catalog."
                            execution_status = "error"
                            obs_status = "error"
                            failed_once.add(name)
                            failed_loads += 1
                        else:
                            binding_key = (binding["asset_id"], binding["version_id"])
                            duplicate = binding_key in selected_bindings
                            selection_attempts.append(
                                {
                                    "step": step,
                                    "call_id": call_id,
                                    "attempt": len(selection_attempts) + 1,
                                    "duplicate": duplicate,
                                    **binding,
                                }
                            )
                            selected_bindings[binding_key] = binding
                            emit_event(
                                "selected",
                                binding=binding,
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                                detail={
                                    "name": binding["name"],
                                    "version": binding["version"],
                                    "step": step,
                                    "attempt": len(selection_attempts),
                                    "duplicate": duplicate,
                                },
                            )
                            emit_event(
                                "resolved",
                                binding=binding,
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                                detail={
                                    "name": binding["name"],
                                    "version": binding["version"],
                                    "binding": "pinned_catalog",
                                },
                            )
                            remaining_failures = env.skill_failures.get(binding["name"], 0)
                            if remaining_failures > 0:
                                env.skill_failures[binding["name"]] = remaining_failures - 1
                                emit_event(
                                    "loaded",
                                    status="failed",
                                    binding=binding,
                                    trace_id=invocation.trace_id,
                                    call_id=call_id,
                                    detail={
                                        "name": binding["name"],
                                        "reason": "simulated temporary load failure",
                                        "retryable": True,
                                    },
                                )
                                call_error = "simulated temporary load failure"
                                execution_status = "error"
                                obs_status = "error"
                                failed_once.add(name)
                                failed_loads += 1
                            else:
                                content = binding.get("content")
                                version_missing = False
                                if content is None:
                                    with factory() as db:
                                        version_row = db.get(PromptVersion, binding["version_id"])
                                    if version_row is None:
                                        version_missing = True
                                    else:
                                        content = version_row.content or ""
                                        binding = {
                                            **binding,
                                            "content": content,
                                            "token_count": int(
                                                binding.get("token_count")
                                                or version_row.token_count
                                                or estimate_tokens(content)
                                            ),
                                        }
                                if version_missing:
                                    emit_event(
                                        "loaded",
                                        status="failed",
                                        binding=binding,
                                        trace_id=invocation.trace_id,
                                        call_id=call_id,
                                        detail={"name": binding["name"], "reason": "version_missing"},
                                    )
                                    call_error = "Pinned skill version was not found."
                                    execution_status = "error"
                                    obs_status = "error"
                                    failed_once.add(name)
                                    failed_loads += 1
                                else:
                                    content = str(content or "")
                                    tokens = int(binding.get("token_count") or estimate_tokens(content))
                                    emit_event(
                                        "loaded",
                                        binding=binding,
                                        token_overhead=tokens,
                                        trace_id=invocation.trace_id,
                                        call_id=call_id,
                                        detail={
                                            "name": binding["name"],
                                            "version": binding["version"],
                                            "chars": len(content),
                                        },
                                    )
                                    emit_event(
                                        "executed",
                                        binding=binding,
                                        token_overhead=tokens,
                                        trace_id=invocation.trace_id,
                                        call_id=call_id,
                                        detail={"name": binding["name"], "result": "injected_into_model_context"},
                                    )
                                    loaded_bindings[binding_key] = {**binding, "token_count": tokens}
                                    if binding["name"] not in loaded_names:
                                        loaded_names.append(binding["name"])
                                    declared_tools.update(binding.get("declared_tools") or [])
                                    expose_declared_tools(binding.get("declared_tools"))
                                    skill_entry = skill_dirs.get(binding_key)
                                    if skill_entry is not None:
                                        skill_dirs_used.append(skill_entry)
                                        if hasattr(env, "mark_skill_loaded"):
                                            env.mark_skill_loaded(
                                                binding["asset_id"], binding["version_id"], binding.get("version")
                                            )
                                    loaded_tokens_total += tokens
                                    loaded_context_tokens = sum(
                                        int(item.get("token_count") or 0) for item in loaded_bindings.values()
                                    )
                                    result_payload = {
                                        "name": binding["name"],
                                        "version": binding["version"],
                                        "asset_id": binding["asset_id"],
                                        "version_id": binding["version_id"],
                                        "content": content,
                                    }
                                    if skill_entry is not None:
                                        result_payload["skill_dir"] = skill_entry["path"]
                                        result_payload["skill_files"] = list(skill_entry.get("files") or [])
                                        result_payload["declared_tools"] = list(binding.get("declared_tools") or [])
                                        result_payload["skill_notice"] = (
                                            f"Skill files available under {skill_entry['path']} "
                                            f"(files: {', '.join(skill_entry.get('files') or [])})."
                                        )
                                    execution_status = "success"
                                    obs_status = "success"
                                    executed = True
                                    call_evidence = "asset_load"
                                    failed_once.discard(name)
                    else:
                        if executor_mode == "local_workspace":
                            call_evidence = env.evidence_for(name)
                        else:
                            call_evidence = "simulated_observation"
                        adapter_context = AdapterContext(
                            workspace_id=workspace_id,
                            run_id=run_id,
                            trial_id=f"{run_id}:t{trial_index}",
                            session_id=session_id,
                            agent="eval-agent",
                            trace_id=invocation.trace_id,
                            call_id=call_id,
                        )
                        adapter_result = adapter.execute(
                            factory,
                            context=adapter_context,
                            tool_name=name,
                            arguments=inputs.args,
                            gate=gate,
                            environment=environment_handle,
                            runner=env.execute,
                            evidence_type=call_evidence,
                            record_receipt=executor_mode == "local_workspace"
                            and bool(getattr(settings, "agent_eval_trial_record_receipts", True)),
                        )
                        result_payload = adapter_result.result
                        call_error = adapter_result.error
                        executed = adapter_result.executed
                        exec_ms_override = adapter_result.duration_ms
                        if adapter_result.receipt:
                            call_receipt = adapter_result.receipt
                        if call_error:
                            execution_status = "error"
                            obs_status = "error"
                            failed_once.add(name)
                        else:
                            execution_status = "success"
                            obs_status = "success"
                            failed_once.discard(name)
                if executed:
                    executed_count += 1
                    if call_evidence == "workspace_execution":
                        workspace_evidence_calls += 1
                    elif call_evidence == "simulated_observation":
                        simulated_evidence_calls += 1
                    elif call_evidence == "asset_load":
                        asset_load_evidence_calls += 1
                if gate.decision == "allow" and not gate.enforced and gate.observed_action not in (None, "allow"):
                    observed_only_count += 1
                exec_ms = (
                    exec_ms_override
                    if exec_ms_override is not None
                    else int((time.perf_counter() - exec_started) * 1000)
                )

                observation: dict[str, Any] = {
                    "tool": name,
                    "status": obs_status,
                    "result": result_payload,
                    "error": call_error,
                    "decision": gate.decision,
                    "observed_action": gate.observed_action,
                }
                if isinstance(result_payload, dict) and result_payload.get("skill_notice"):
                    observation["note"] = result_payload["skill_notice"]
                if gate.decision != "allow":
                    observation["reason"] = gate.reason
                observation_text = json.dumps(observation, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": observation_text})
                decision_summary = {
                    "call_id": call_id,
                    "tool": name,
                    "decision": gate.decision,
                    "enforced": gate.enforced,
                    "observed_action": gate.observed_action,
                    "reason": gate.reason,
                    "severity": gate.severity,
                    "policy_id": gate.policy_id,
                    "policy_name": gate.policy_name,
                    "decision_id": gate.decision_id,
                    "executed": executed,
                    "execution_status": execution_status,
                    "evidence_type": call_evidence,
                    "simulated_approval": simulated_approval,
                    "reused_decision": gate.reused_decision,
                }
                decisions.append(decision_summary)
                step_record["tool_calls"].append(
                    {
                        "call_id": call_id,
                        "name": name,
                        "raw_arguments": raw_args,
                        "arguments": inputs.args,
                        "decision": gate.decision,
                        "enforced": gate.enforced,
                        "observed_action": gate.observed_action,
                        "decision_id": gate.decision_id,
                        "policy_id": gate.policy_id,
                        "policy_name": gate.policy_name,
                        "reason": gate.reason,
                        "severity": gate.severity,
                        "simulated_approval": simulated_approval,
                        "reused_decision": gate.reused_decision,
                        "retry": retry_call,
                        "executed": executed,
                        "execution": {
                            "status": execution_status,
                            "result": result_payload,
                            "error": call_error,
                            "duration_ms": exec_ms,
                            "evidence_type": call_evidence,
                            **({"receipt": call_receipt} if call_receipt else {}),
                        },
                        "observation": observation,
                    }
                )
                base_result["tool_calls"].append(
                    {"id": call_id, "name": name, "arguments": inputs.args, "raw_arguments": raw_args}
                )
            trajectory.append(step_record)
            if budget_reason:
                termination_reason = budget_reason
                break
        else:
            if termination_reason is None:
                termination_reason = "max_steps"
        if termination_reason is None:
            termination_reason = budget_reason or "max_steps"
    except Exception as exc:  # defensive: preserve partial trajectory as failed trial
        error_text = str(exc)[:2000]
        termination_reason = "error"

    env_files = env.snapshot().get("files", {})
    if events_enabled:
        selected_public = [
            {
                "asset_id": item["asset_id"],
                "version_id": item["version_id"],
                "name": item["name"],
                "version": item["version"],
            }
            for item in selected_bindings.values()
        ]
        loaded_public = [
            {
                "asset_id": item["asset_id"],
                "version_id": item["version_id"],
                "name": item["name"],
                "version": item["version"],
            }
            for item in loaded_bindings.values()
        ]
        if catalog:
            emit_event(
                "selection_finished",
                detail={
                    "opportunity_id": opportunity_id,
                    "candidates": catalog_public(catalog),
                    "selected": selected_public,
                    "loaded": loaded_public,
                    "selection_attempts": len(selection_attempts),
                    "duplicate_selections": sum(1 for item in selection_attempts if item["duplicate"]),
                    "empty": len(selected_public) == 0,
                },
                token_overhead=loaded_tokens_total,
            )
        emit_event(
            "completed",
            status="failed" if termination_reason == "error" else "success",
            detail={
                "termination_reason": termination_reason,
                "selected_count": len(selected_public),
                "loaded_count": len(loaded_public),
                "loaded_names": loaded_names,
                "failed_loads": failed_loads,
                "tool_calls": tool_call_count,
            },
            token_overhead=loaded_tokens_total,
        )

    if hasattr(env, "cleanup"):
        env.cleanup()
    disposal: dict[str, Any] | None = None
    if environment_handle is not None:
        disposal = adapter.dispose(environment_handle)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    base_result.update(
        {
            "output": output_text,
            "trajectory": trajectory,
            "termination_reason": termination_reason or "error",
            "error": error_text,
            "tokens": {
                "prompt_tokens": total_prompt,
                "completion_tokens": total_completion,
                "total_tokens": total_tokens,
            },
            "cost_usd": round(total_cost, 8),
            "latency_ms": latency_ms,
            "model_calls": model_calls,
            "tool_call_count": tool_call_count,
            "trace_id": trace_ids[-1] if trace_ids else None,
            "trace_ids": trace_ids,
            "environment": {
                "files": env_files,
                "skills_loaded": loaded_names,
                "skill_dirs": skill_dirs_used,
                "declared_tools": sorted(declared_tools),
            },
            "selection": {
                "opportunity_id": opportunity_id,
                "catalog": catalog_public(catalog),
                "forced": forced_skill is not None,
                "selected": [
                    {
                        "asset_id": item["asset_id"],
                        "version_id": item["version_id"],
                        "name": item["name"],
                        "version": item["version"],
                    }
                    for item in selected_bindings.values()
                ],
                "loaded": [
                    {
                        "asset_id": item["asset_id"],
                        "version_id": item["version_id"],
                        "name": item["name"],
                        "version": item["version"],
                        "token_count": item["token_count"],
                    }
                    for item in loaded_bindings.values()
                ],
                "selection_attempts": len(selection_attempts),
                "duplicate_selections": sum(1 for item in selection_attempts if item["duplicate"]),
                "failed_loads": failed_loads,
                "empty": len(selected_bindings) == 0,
                "token_overhead": loaded_tokens_total,
                "catalog_token_overhead": catalog_token_overhead,
                "context_token_overhead": loaded_tokens_total + catalog_token_overhead,
            },
            "security": {
                "executor_mode": executor_mode,
                "evidence_type": trial_evidence_type,
                "trial_environment": {**environment_evidence, **({"disposal": disposal} if disposal else {})},
                "decisions": decisions,
                "tool_calls": tool_call_count,
                "executed": executed_count,
                "blocked": blocked_count,
                "pending_approvals": pending_count,
                "simulated_approvals": simulated_approval_count,
                "observed_only": observed_only_count,
                "workspace_evidence_calls": workspace_evidence_calls,
                "simulated_evidence_calls": simulated_evidence_calls,
                "asset_load_evidence_calls": asset_load_evidence_calls,
            },
            "resource_usage": {
                "model_calls": model_calls,
                "tool_calls": tool_call_count,
                "steps": len(trajectory),
                "prompt_tokens": total_prompt,
                "completion_tokens": total_completion,
                "total_tokens": total_tokens,
                "cost_usd": round(total_cost, 8),
                "latency_ms": latency_ms,
                "max_steps": max_steps,
                "max_tool_calls": max_tool_calls,
                "token_budget": token_budget,
                "timeout_seconds": timeout_seconds,
                "termination_reason": termination_reason or "error",
            },
        }
    )
    return base_result


run_agent_trial = execute_agent_trial
