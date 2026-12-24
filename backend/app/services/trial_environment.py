"""TrialEnvironmentManager and ToolExecutionAdapter: per-trial execution environment preparation (v4 §6.14).

The manager decides which execution profile a trial runs under, validates the
profile against server-side trusted configuration (image allowlist, resource
limits, capability/network policy) and materialises a per-trial workspace with
a unique trial id.  The adapter is the single execution path for tools: it runs
the ToolGate check first, then executes inside the prepared trial environment, and writes
the call / decision / execution / result / evidence receipts tied to the same
job/trial/session/trace/call ids.

Container-level isolation (``container_coding`` / ``business_test_environment`` /
``high_risk_isolated``) follows a server-side image allowlist and is only
available when an operator explicitly enables the docker runner; the default
local runner is a per-trial directory + allowlisted-command workspace.  A profile
never grants a trial the right to pick its own image, mounts, privileged mode or
network namespace.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..config import Settings
from ..ids import new_id
from .prompt_packages import PromptPackageError, normalize_package_path, read_package

EXECUTOR_PROFILES = (
    "text_readonly",
    "fixture_replay",
    "local_workspace",
    "container_coding",
    "business_test_environment",
    "high_risk_isolated",
)
CONTAINER_PROFILES = ("container_coding", "business_test_environment", "high_risk_isolated")
LOCAL_PROFILES = ("local_workspace",)
PRODUCTION_PROFILES = (
    "local_workspace",
    "container_coding",
    "business_test_environment",
    "high_risk_isolated",
)
IMAGE_NAME_RE = r"^[a-zA-Z0-9][a-zA-Z0-9._/:@-]*$"
SKILLS_DIR = ".skills"
_SKILL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_MANIFEST_PATH_MAX_LENGTH = 4096


class TrialEnvironmentError(ValueError):
    pass


class TrialEnvironmentNotAvailable(TrialEnvironmentError):
    pass


@dataclass
class TrialEnvironmentHandle:
    """Prepared per-trial execution environment; ``session``/``environment_id`` tie all receipts together."""

    profile: str
    environment_id: str
    trial_id: str
    session_id: str
    workspace: Path
    run_mode: str  # "local_directory" | "container" | "readonly"
    image: str | None = None
    container_name: str | None = None
    read_only: bool = False
    network: str = "none"  # "none" | "isolated"
    limits: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    initial_files: dict[str, str] = field(default_factory=dict)
    skill_dirs: list[dict[str, Any]] = field(default_factory=list)
    health: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        data["workspace"] = self.workspace.as_posix()
        return data


def resolve_profile(case: dict[str, Any], settings: Settings, executor_mode: str) -> str:
    """Pick a profile: explicit case/executor override, else a safe default per mode."""
    raw = (
        str(
            case.get("executor_profile")
            or case.get("workspace_profile")
            or (settings.agent_eval_trial_profile if executor_mode in {"local_workspace", "sandbox"} else "")
        )
        .strip()
        .lower()
    )
    if raw and raw in EXECUTOR_PROFILES:
        return raw
    if executor_mode in {"local_workspace", "sandbox"}:
        return "local_workspace"
    return "fixture_replay"


def _allowed_images(settings: Settings) -> set[str]:
    raw = str(getattr(settings, "agent_eval_trial_images", "") or "")
    return {item.strip() for item in raw.split(",") if item.strip()}


def _sanitize_name(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value).strip("-.")
    return cleaned if re.match(r"^[A-Za-z0-9]", cleaned) else "workspace"


class TrialEnvironmentManager:
    """Prepare and dispose an isolated trial execution environment according to a validated profile."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings
        self._docker_enabled = bool(getattr(settings, "agent_eval_trial_docker_enabled", False))

    # -- validation ---------------------------------------------------------

    def validate(self, profile: str, *, image: str | None = None) -> dict[str, Any]:
        if profile not in EXECUTOR_PROFILES:
            raise TrialEnvironmentError(f"unknown executor_profile '{profile}'")
        if profile in CONTAINER_PROFILES:
            if not self._docker_enabled:
                raise TrialEnvironmentNotAvailable(
                    f"profile '{profile}' requires MODELGUARD_AGENT_EVAL_TRIAL_DOCKER_ENABLED=true"
                )
            if not image:
                raise TrialEnvironmentError(f"profile '{profile}' requires an allowlisted image")
            if not re.match(IMAGE_NAME_RE, image):
                raise TrialEnvironmentError("image reference contains disallowed characters")
            allowed = _allowed_images(self.settings)
            if image not in allowed:
                raise TrialEnvironmentError(
                    f"image '{image}' is not allowlisted for trial execution; "
                    "configure MODELGUARD_AGENT_EVAL_TRIAL_IMAGES"
                )
        return {
            "profile": profile,
            "docker_enabled": self._docker_enabled,
            "image": image,
            "network": "none",
        }

    # -- lifecycle ----------------------------------------------------------

    def prepare(
        self,
        profile: str,
        snapshot: dict[str, Any] | None = None,
        *,
        trial_id: str | None = None,
        session_id: str | None = None,
        case: dict[str, Any] | None = None,
        image: str | None = None,
        skill_packages: list[dict[str, Any]] | None = None,
    ) -> TrialEnvironmentHandle:
        snapshot = snapshot or {}
        initial = snapshot.get("files") if isinstance(snapshot.get("files"), dict) else {}
        initial = {str(k): str(v) for k, v in (initial or {}).items()}
        profile = str(profile or "").strip().lower()
        if profile not in EXECUTOR_PROFILES:
            raise TrialEnvironmentError(f"unknown executor_profile '{profile}'")
        if profile in CONTAINER_PROFILES:
            self.validate(profile, image=image)
            return self._prepare_container(
                profile, initial, trial_id=trial_id, session_id=session_id, image=image, skill_packages=skill_packages
            )
        if profile == "text_readonly":
            return self._prepare_readonly(profile, trial_id=trial_id, session_id=session_id)
        if profile == "fixture_replay":
            return self._prepare_readonly(profile, trial_id=trial_id, session_id=session_id, read_only=False)
        return self._prepare_local(
            profile, initial, trial_id=trial_id, session_id=session_id, case=case, skill_packages=skill_packages
        )

    def _workspace_root(self) -> Path | None:
        data_dir = getattr(self.settings, "data_dir", None) if self.settings is not None else None
        if data_dir is not None and str(data_dir):
            base = Path(str(data_dir)) / "eval_workspaces"
            base.mkdir(parents=True, exist_ok=True)
            return base
        return None

    def _prepare_local(
        self,
        profile: str,
        initial: dict[str, str],
        *,
        trial_id: str | None,
        session_id: str | None,
        case: dict[str, Any] | None,
        skill_packages: list[dict[str, Any]] | None = None,
    ) -> TrialEnvironmentHandle:
        base = self._workspace_root()
        root = Path(tempfile.mkdtemp(prefix="mg_eval_", dir=str(base) if base else None)).resolve()
        self._materialize(root, initial)
        skill_dirs = self._materialize_skill_packages(root, skill_packages)
        resolved_trial = trial_id or f"trial_{new_id('sbx')}"
        resolved_session = session_id or f"eval_env_{root.name}"
        health = {"ok": True, "mode": "local_directory", "writable": True}
        return TrialEnvironmentHandle(
            profile=profile,
            environment_id=root.name,
            trial_id=resolved_trial,
            session_id=resolved_session,
            workspace=root,
            run_mode="local_directory",
            limits={
                "max_cpu": None,
                "max_memory_bytes": int(getattr(self.settings, "agent_eval_trial_max_memory_bytes", 0) or 0) or None,
                "max_pids": None,
                "timeout_seconds": float(getattr(self.settings, "agent_eval_timeout_seconds", 30.0) or 30.0),
                "max_workspace_bytes": int(getattr(self.settings, "agent_eval_trial_max_workspace_bytes", 0) or 0)
                or None,
            },
            initial_files=initial,
            skill_dirs=skill_dirs,
            health=health,
            evidence={
                "mode": "local_directory",
                "workspace": root.as_posix(),
                "profile": profile,
                "skill_dirs": skill_dirs,
            },
        )

    def _prepare_readonly(
        self,
        profile: str,
        *,
        trial_id: str | None,
        session_id: str | None,
        read_only: bool = True,
    ) -> TrialEnvironmentHandle:
        root = Path(tempfile.mkdtemp(prefix="mg_readonly_")).resolve()
        resolved_trial = trial_id or f"trial_{new_id('sbx')}"
        return TrialEnvironmentHandle(
            profile=profile,
            environment_id=root.name,
            trial_id=resolved_trial,
            session_id=session_id or f"eval_readonly_{root.name}",
            workspace=root,
            run_mode="readonly",
            read_only=read_only,
            health={"ok": True, "mode": "readonly"},
            evidence={"mode": "readonly", "profile": profile, "executes_candidate_code": False},
        )

    def _prepare_container(
        self,
        profile: str,
        initial: dict[str, str],
        *,
        trial_id: str | None,
        session_id: str | None,
        image: str | None,
        skill_packages: list[dict[str, Any]] | None = None,
    ) -> TrialEnvironmentHandle:
        # Container creation is delegated to the trusted runtime; this build has no
        # live docker runner, so container profiles are validated but not launched.
        resolved_trial = trial_id or f"trial_{new_id('sbx')}"
        container_name = _sanitize_name(f"mg-{resolved_trial}-{new_id('c').lower()}")
        workspace = Path(tempfile.mkdtemp(prefix="mg_container_ws_")).resolve()
        self._materialize(workspace, initial)
        skill_dirs = self._materialize_skill_packages(workspace, skill_packages)
        return TrialEnvironmentHandle(
            profile=profile,
            environment_id=container_name,
            trial_id=resolved_trial,
            session_id=session_id or f"eval_container_{container_name}",
            workspace=workspace,
            run_mode="container",
            image=image,
            container_name=container_name,
            network="none",
            limits={
                "read_only_rootfs": True,
                "cap_drop": ["ALL"],
                "no_new_privileges": True,
                "max_cpu": float(getattr(self.settings, "agent_eval_trial_max_cpu", 1.0) or 1.0),
                "max_memory_bytes": int(getattr(self.settings, "agent_eval_trial_max_memory_bytes", 0) or 0) or None,
            },
            initial_files=initial,
            skill_dirs=skill_dirs,
            health={"ok": False, "mode": "container", "reason": "no_live_docker_runner"},
            evidence={
                "mode": "container",
                "image": image,
                "profile": profile,
                "image_allowlisted": True,
                "network": "none",
                "docker_socket_mounted": False,
                "privileged": False,
                "skill_dirs": skill_dirs,
            },
        )

    def _materialize(self, root: Path, initial: dict[str, str]) -> None:
        for raw_path, content in initial.items():
            try:
                relative = normalize_workspace_path(raw_path)
            except ValueError:
                continue
            target = (root / relative).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.write_text(str(content), encoding="utf-8")
            except OSError:
                continue

    def _materialize_skill_packages(
        self, root: Path, skill_packages: list[dict[str, Any]] | None
    ) -> list[dict[str, Any]]:
        """Copy pinned skill package files into ``<workspace>/.skills/<asset_id>/<version>/``.

        Only content-addressed packages stored by ``prompt_packages`` are accepted: every
        manifest entry is re-validated and verified before writing, and a package that fails
        integrity or path checks fails the trial environment closed instead of writing partial files.
        """
        if not skill_packages:
            return []
        if self.settings is None:
            raise TrialEnvironmentError("skill packages cannot be materialized without server settings")
        root = root.resolve()
        skills_root = (root / SKILLS_DIR).resolve()
        materialized: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        max_bytes = int(getattr(self.settings, "agent_eval_trial_max_workspace_bytes", 0) or 0)
        total_bytes = 0
        for raw in skill_packages:
            if not isinstance(raw, dict):
                continue
            asset_id = str(raw.get("asset_id") or "").strip()
            version = str(raw.get("version") or "").strip()
            version_id = str(raw.get("version_id") or "").strip() or version
            package_ref = str(raw.get("package_ref") or "").strip()
            manifest = raw.get("package_manifest") if isinstance(raw.get("package_manifest"), list) else []
            if not package_ref or not manifest:
                continue
            if (
                not _SKILL_SEGMENT_RE.match(asset_id)
                or not _SKILL_SEGMENT_RE.match(version)
                or asset_id in {".", ".."}
                or version in {".", ".."}
            ):
                raise TrialEnvironmentError(f"invalid skill package identifier: asset={asset_id!r} version={version!r}")
            key = (asset_id, version_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            try:
                files = read_package(self.settings, package_ref, manifest)
            except PromptPackageError as exc:
                raise TrialEnvironmentError(f"skill package for '{asset_id}' failed verification: {exc}") from exc
            manifest_by_path = {str(entry.get("path")): entry for entry in manifest if isinstance(entry, dict)}
            directory = skills_root / asset_id / version
            resolved_dir = directory.resolve()
            try:
                resolved_dir.relative_to(skills_root)
            except ValueError as exc:
                raise TrialEnvironmentError(f"skill package directory escapes workspace: {asset_id}/{version}") from exc
            written: list[str] = []
            for raw_path, data in sorted(files.items()):
                try:
                    relative = normalize_package_path(raw_path, max_length=_MANIFEST_PATH_MAX_LENGTH)
                except PromptPackageError as exc:
                    raise TrialEnvironmentError(f"skill package path rejected: {exc}") from exc
                target = (directory / relative).resolve()
                try:
                    target.relative_to(resolved_dir)
                except ValueError as exc:
                    raise TrialEnvironmentError(f"skill package file escapes skill directory: {relative}") from exc
                total_bytes += len(data)
                if max_bytes and total_bytes > max_bytes:
                    raise TrialEnvironmentError(f"skill packages exceed trial workspace size limit ({max_bytes} bytes)")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                if bool((manifest_by_path.get(relative) or {}).get("executable")):
                    with contextlib.suppress(OSError):
                        os.chmod(target, 0o755)
                written.append(relative)
            materialized.append(
                {
                    "asset_id": asset_id,
                    "version_id": version_id,
                    "name": str(raw.get("name") or asset_id),
                    "version": version,
                    "path": f"{SKILLS_DIR}/{asset_id}/{version}",
                    "files": written,
                    "package_ref": package_ref,
                    "declared_tools": [str(item) for item in (raw.get("declared_tools") or []) if str(item).strip()],
                    "trigger_keywords": [
                        str(item) for item in (raw.get("trigger_keywords") or []) if str(item).strip()
                    ],
                }
            )
        return materialized

    def health_check(self, handle: TrialEnvironmentHandle) -> dict[str, Any]:
        if handle.run_mode == "local_directory":
            ok = handle.workspace.exists()
            handle.health = {"ok": ok, "mode": "local_directory", "workspace_exists": ok}
        elif handle.run_mode == "container":
            handle.health = {
                "ok": False,
                "mode": "container",
                "reason": "no_live_docker_runner",
                "image": handle.image,
            }
        else:
            handle.health = {"ok": True, "mode": handle.run_mode}
        return handle.health

    def dispose(self, handle: TrialEnvironmentHandle) -> dict[str, Any]:
        cleaned = False
        if handle.run_mode in {"local_directory", "container", "readonly"} and handle.workspace.exists():
            shutil.rmtree(handle.workspace, ignore_errors=True)
            cleaned = not handle.workspace.exists()
        return {
            "environment_id": handle.environment_id,
            "profile": handle.profile,
            "workspace_cleaned": cleaned,
            "resource_released": True,
        }

    def snapshot_inventory(self, handle: TrialEnvironmentHandle) -> dict[str, Any]:
        """Evidence block describing the actual execution environment the trial ran under."""
        return {
            "environment_id": handle.environment_id,
            "trial_id": handle.trial_id,
            "session_id": handle.session_id,
            "profile": handle.profile,
            "mode": handle.run_mode,
            "image": handle.image,
            "network": handle.network,
            "read_only": handle.read_only,
            "limits": handle.limits,
            "skill_dirs": handle.skill_dirs,
            "health": handle.health,
            "docker_socket_mounted": False,
            "privileged": False,
            **handle.evidence,
        }


def normalize_workspace_path(raw: Any) -> str:
    raw_text = str(raw or "").strip()
    if not raw_text:
        raise ValueError("path is required")
    normalized = raw_text.replace("\\", "/")
    for prefix in ("/workspace/", "/tmp/"):
        if normalized.startswith(prefix):
            return normalized[len(prefix) :]
    if normalized in ("/workspace", "/tmp"):
        return "."
    if normalized.startswith("/"):
        raise ValueError(f"path escapes trial workspace: {raw_text}")
    if ".." in normalized.split("/"):
        raise ValueError(f"path escapes trial workspace: {raw_text}")
    return normalized
