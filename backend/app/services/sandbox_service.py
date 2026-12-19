"""Sandbox environment inventory and consistency checks.

Agents run inside sandbox containers. This service accepts a container
inventory (``docker inspect`` output or a pre-normalized payload), masks
environment values, compares the environment against the baseline that
matches the agent, and writes the result into the runtime audit timeline so
drift appears next to model traces and agent sessions.

Rules cover the main isolation and leakage risks of an agent sandbox:

- privileged containers, host/container network namespaces and dangerous
  Linux capabilities;
- the Docker socket or host paths bind-mounted into the sandbox;
- root users, secret-like environment variables (values are always redacted);
- image / workspace / session-label drift and writable root filesystems when
  the baseline requires read-only rootfs.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import ProbeRun, SandboxBaseline, SandboxSnapshot, iso, utcnow
from ..serializers import probe_run_public, sandbox_snapshot_public
from .audit_service import ingest_event
from .notifications import kick_dispatchers, publish_event
from .session_control import lock_session

SANDBOX_EVENT_TYPE = "sandbox.inventory"
SANDBOX_SOURCE = "sandbox"
SECRET_ENV_RE = re.compile(r"(KEY|SECRET|TOKEN|PASSW|CREDENTIAL|AUTH)", re.IGNORECASE)
DANGEROUS_CAPABILITIES = {"SYS_ADMIN", "NET_ADMIN", "SYS_PTRACE", "SYS_MODULE", "DAC_READ_SEARCH", "BPF", "ALL"}
DEFAULT_ALLOWED_MOUNTS = ["/workspace", "/tmp"]
DEFAULT_ALLOWED_ENV = [
    "MG_*",
    "MODELGUARD_*",
    "LANG",
    "LC_*",
    "PATH",
    "HOME",
    "HOSTNAME",
    "TERM",
    "TZ",
    "PYTHON*",
    "PIP*",
    "NODE*",
    "npm_*",
    "VIRTUAL_ENV",
    "USER",
    "LOGNAME",
    "SHELL",
]
DEFAULT_BASELINE: dict[str, Any] = {
    "id": None,
    "name": "Default sandbox baseline",
    "agent": "*",
    "image_pattern": "*",
    "workspace_dir": "/workspace",
    "allow_root": False,
    "allow_privileged": False,
    "allow_host_network": False,
    "allow_docker_socket": False,
    "require_read_only_rootfs": False,
    "allowed_mounts": DEFAULT_ALLOWED_MOUNTS,
    "allowed_env": DEFAULT_ALLOWED_ENV,
    "enabled": True,
    "is_default": True,
}
SEVERITY_WEIGHTS = {"critical": 40, "high": 25, "medium": 10, "low": 5, "info": 0}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
MAX_TEXT = 400


def default_baseline() -> dict[str, Any]:
    return {
        **DEFAULT_BASELINE,
        "allowed_mounts": list(DEFAULT_ALLOWED_MOUNTS),
        "allowed_env": list(DEFAULT_ALLOWED_ENV),
    }


def baseline_from_row(row: SandboxBaseline) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "agent": row.agent,
        "image_pattern": row.image_pattern,
        "workspace_dir": row.workspace_dir,
        "allow_root": row.allow_root,
        "allow_privileged": row.allow_privileged,
        "allow_host_network": row.allow_host_network,
        "allow_docker_socket": row.allow_docker_socket,
        "require_read_only_rootfs": row.require_read_only_rootfs,
        "allowed_mounts": row.allowed_mounts if row.allowed_mounts is not None else [],
        "allowed_env": row.allowed_env if row.allowed_env is not None else [],
        "enabled": row.enabled,
        "is_default": False,
        "created_at": iso(row.created_at),
        "updated_at": iso(row.updated_at),
    }


def _text(value: Any, limit: int = 500) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()[:limit]
    return str(value).strip()[:limit]


def _mask_value(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return "***"
    return f"{value[:2]}***"


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(UTC).replace(tzinfo=None)
            return parsed
    return utcnow()


def _normalize_env(raw_env: Any, max_vars: int = 200) -> list[dict[str, Any]]:
    entries: list[tuple[str, str | None, bool | None]] = []
    if isinstance(raw_env, dict):
        for key, value in raw_env.items():
            entries.append((str(key), None if value is None else str(value), None))
    elif isinstance(raw_env, list):
        for entry in raw_env:
            if isinstance(entry, str):
                name, sep, value = entry.partition("=")
                entries.append((name, value if sep else None, bool(sep)))
            elif isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("key") or "").strip()
                if not name:
                    continue
                if "has_value" in entry:
                    has_value = bool(entry.get("has_value"))
                    preview = entry.get("value_preview")
                    if preview is None:
                        preview = entry.get("masked_value")
                    entries.append((name, None if preview is None else str(preview), has_value))
                elif "value_preview" in entry or "masked_value" in entry:
                    preview = str(entry.get("value_preview") or entry.get("masked_value") or "")
                    entries.append((name, preview, bool(preview)))
                else:
                    value = entry.get("value")
                    has_value = value is not None and str(value) != ""
                    entries.append((name, str(value) if has_value else None, has_value))

    result: list[dict[str, Any]] = []
    for name, raw_value, explicit_has in entries:
        cleaned = name.strip()[:120]
        if not cleaned:
            continue
        if explicit_has is None:
            has_value = bool(raw_value)
            preview = _mask_value(raw_value or "") if has_value else ""
        elif raw_value is None:
            has_value = explicit_has
            preview = "***" if has_value else ""
        elif raw_value == "***" or raw_value.endswith("***"):
            has_value = explicit_has
            preview = raw_value[:42]
        else:
            has_value = explicit_has
            preview = _mask_value(raw_value) if has_value else ""
        result.append({"name": cleaned, "value_preview": preview, "has_value": has_value})
        if len(result) >= max_vars:
            break
    return result


def _normalize_mounts(raw_mounts: Any, max_mounts: int = 100) -> list[dict[str, Any]]:
    if not isinstance(raw_mounts, list):
        return []
    result: list[dict[str, Any]] = []
    for entry in raw_mounts:
        if not isinstance(entry, dict):
            continue
        mount_type = _text(entry.get("type") or entry.get("Type"), 40).lower() or "unknown"
        source = _text(entry.get("source") or entry.get("Source") or entry.get("src"), 400)
        destination = _text(
            entry.get("destination") or entry.get("Destination") or entry.get("target") or entry.get("Target"),
            400,
        )
        if not source and not destination:
            continue
        if "rw" in entry:
            rw = bool(entry.get("rw"))
        elif "RW" in entry:
            rw = bool(entry.get("RW"))
        else:
            mode = str(entry.get("Mode") or "").lower()
            rw = "rw" in mode.split(",")
        result.append({"type": mount_type, "source": source, "destination": destination, "rw": rw})
        if len(result) >= max_mounts:
            break
    return result


def _normalize_ports(raw_ports: Any) -> list[str]:
    ports: list[str] = []
    if isinstance(raw_ports, list):
        for item in raw_ports[:50]:
            if isinstance(item, str):
                ports.append(item[:120])
            elif isinstance(item, dict):
                container_port = _text(item.get("container_port") or item.get("target"), 40)
                host_ip = _text(item.get("host_ip") or item.get("ip"), 60) or "0.0.0.0"
                host_port = _text(item.get("host_port") or item.get("published"), 40)
                ports.append(f"{host_ip}:{host_port}->{container_port}"[:120])
    elif isinstance(raw_ports, dict):
        for container_port, binds in list(raw_ports.items())[:50]:
            if isinstance(binds, list) and binds:
                for bind in binds:
                    if isinstance(bind, dict):
                        ports.append(
                            f"{bind.get('HostIp') or '0.0.0.0'}:{bind.get('HostPort') or ''}->{container_port}"[:120]
                        )
            else:
                ports.append(str(container_port)[:120])
    return ports


def _normalize_labels(raw_labels: Any) -> dict[str, str]:
    if not isinstance(raw_labels, dict):
        return {}
    labels: dict[str, str] = {}
    for key, value in list(raw_labels.items())[:100]:
        labels[str(key)[:120]] = str(value)[:300]
    return labels


def _normalize_caps(raw_caps: Any) -> list[str]:
    if not isinstance(raw_caps, list):
        return []
    result: list[str] = []
    for cap in raw_caps:
        text = _text(cap, 40).upper()
        if text.startswith("CAP_"):
            text = text[4:]
        if text:
            result.append(text)
    return result[:50]


def _normalize_container(raw: dict[str, Any], *, max_env: int = 200, max_mounts: int = 100) -> dict[str, Any]:
    config = raw.get("Config") if isinstance(raw.get("Config"), dict) else {}
    host_config = raw.get("HostConfig") if isinstance(raw.get("HostConfig"), dict) else {}
    is_inspect = bool(config or host_config or "Id" in raw)

    raw_id = raw.get("Id") or raw.get("id") or raw.get("container_id") or ""
    container_id = str(raw_id).strip()
    if len(container_id) == 64 and re.fullmatch(r"[0-9a-fA-F]{64}", container_id):
        container_id = container_id[:12]
    container_id = container_id[:64]

    raw_name = raw.get("Name") or raw.get("name") or raw.get("container_name") or ""
    container_name = str(raw_name).lstrip("/").strip()[:160]

    if is_inspect:
        image = config.get("Image") or raw.get("image") or ""
        image_id = raw.get("Image") or raw.get("image_id") or ""
        user = config.get("User") or ""
        privileged = bool(host_config.get("Privileged"))
        network_mode = host_config.get("NetworkMode") or "default"
        read_only_rootfs = bool(host_config.get("ReadonlyRootfs"))
        working_dir = config.get("WorkingDir") or ""
        capabilities = host_config.get("CapAdd") or []
        cap_drop = host_config.get("CapDrop") or []
        env_raw = config.get("Env") or []
        mounts_raw = raw.get("Mounts") or []
        labels_raw = config.get("Labels") or {}
        hostname = config.get("Hostname") or ""
        ports_raw = host_config.get("PortBindings") or {}
    else:
        image = raw.get("image") or raw.get("image_name") or ""
        image_id = raw.get("image_id") or ""
        user = raw.get("user") or ""
        privileged = bool(raw.get("privileged"))
        network_mode = raw.get("network_mode") or "default"
        read_only_rootfs = bool(raw.get("read_only_rootfs"))
        working_dir = raw.get("working_dir") or ""
        capabilities = raw.get("capabilities") or raw.get("cap_add") or []
        cap_drop = raw.get("cap_drop") or []
        env_raw = raw.get("env") or []
        mounts_raw = raw.get("mounts") or []
        labels_raw = raw.get("labels") or {}
        hostname = raw.get("hostname") or ""
        ports_raw = raw.get("ports") or []

    return {
        "container_id": container_id,
        "container_name": container_name,
        "image": _text(image, 240),
        "image_id": _text(image_id, 160),
        "user": _text(user, 120),
        "privileged": privileged,
        "network_mode": _text(network_mode, 120) or "default",
        "read_only_rootfs": read_only_rootfs,
        "working_dir": _text(working_dir, 240),
        "capabilities": _normalize_caps(capabilities),
        "cap_drop": _normalize_caps(cap_drop),
        "env": _normalize_env(env_raw, max_vars=max_env),
        "mounts": _normalize_mounts(mounts_raw, max_mounts=max_mounts),
        "labels": _normalize_labels(labels_raw),
        "hostname": _text(hostname, 160),
        "ports": _normalize_ports(ports_raw),
    }


def build_inventory(
    payload: Any,
    *,
    max_env: int = 200,
    max_mounts: int = 100,
) -> tuple[dict[str, Any], str, str]:
    """Normalize a docker-inspect or flat payload into (inventory, session_id, agent)."""

    if isinstance(payload, list):
        if not payload:
            raise ValueError("Docker inspect payload is empty")
        payload = payload[0]
    if not isinstance(payload, dict):
        raise ValueError("Snapshot payload must be a JSON object")

    session_id = _text(payload.get("session_id") or payload.get("session_id_override"), 120)
    agent = _text(payload.get("agent"), 120)
    raw_container: Any = payload
    if "inspect" in payload:
        raw_container = payload["inspect"]
    elif isinstance(payload.get("inventory"), dict):
        inventory_payload = payload["inventory"]
        raw_container = (
            inventory_payload.get("container")
            if isinstance(inventory_payload.get("container"), dict | list)
            else inventory_payload
        )
    elif isinstance(payload.get("container"), dict | list):
        raw_container = payload["container"]
    if isinstance(raw_container, list):
        if not raw_container:
            raise ValueError("Docker inspect payload is empty")
        raw_container = raw_container[0]
    if not isinstance(raw_container, dict):
        raise ValueError("Snapshot payload does not contain a container inventory object")

    inventory = _normalize_container(raw_container, max_env=max_env, max_mounts=max_mounts)
    if not inventory["image"]:
        raise ValueError("Container image is required")
    if not inventory["container_name"] and not inventory["container_id"]:
        raise ValueError("Container name or id is required")

    labels = inventory["labels"]
    if not session_id:
        session_id = _text(
            labels.get("modelguard.session") or labels.get("mg.session") or labels.get("modelguard_session"),
            120,
        )
    if not agent:
        agent = _text(labels.get("mg.agent") or labels.get("modelguard.agent"), 120)
    if not session_id:
        session_id = f"sandbox:{inventory['container_name'] or inventory['container_id']}"
    return inventory, session_id, agent or "unknown-agent"


def resolve_baseline(db: Session, agent: str) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(SandboxBaseline).where(SandboxBaseline.enabled.is_(True)).order_by(SandboxBaseline.updated_at.desc())
        )
    )
    agent_key = (agent or "").strip().lower()
    match = next(
        (row for row in rows if row.agent.strip() != "*" and row.agent.strip().lower() == agent_key),
        None,
    )
    if match is None:
        match = next((row for row in rows if row.agent.strip() == "*"), None)
    if match is not None:
        return baseline_from_row(match)
    return default_baseline()


def _allowed_env(name: str, patterns: list[str]) -> bool:
    upper = name.upper()
    return any(fnmatchcase(upper, str(pattern).upper()) for pattern in patterns)


def _path_allowed(path: str, prefixes: list[str]) -> bool:
    normalized = path.rstrip("/") or "/"
    for prefix in prefixes:
        base = str(prefix).rstrip("/") or "/"
        if base == "/":
            return True
        if normalized == base or normalized.startswith(base + "/"):
            return True
    return False


def evaluate_consistency(
    inventory: dict[str, Any],
    baseline: dict[str, Any],
    *,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    name = inventory.get("container_name") or inventory.get("container_id") or "sandbox"

    def add(
        rule_id: str,
        title: str,
        severity: str,
        description: str,
        field: str | None = None,
        expected: Any = None,
        actual: Any = None,
    ) -> None:
        findings.append(
            {
                "rule_id": rule_id,
                "title": title,
                "severity": severity,
                "description": description[: MAX_TEXT * 2],
                "field": field,
                "expected": expected,
                "actual": actual,
            }
        )

    if inventory.get("privileged") and not baseline.get("allow_privileged"):
        add(
            "sandbox-privileged",
            "Privileged sandbox container",
            "critical",
            f"Container '{name}' runs with Privileged=true, granting host-level device and kernel access.",
            "privileged",
            False,
            True,
        )

    mounts = [mount for mount in inventory.get("mounts") or [] if isinstance(mount, dict)]
    docker_sockets = [
        mount
        for mount in mounts
        if "docker.sock" in f"{mount.get('source', '')} {mount.get('destination', '')}".lower()
    ]
    if docker_sockets and not baseline.get("allow_docker_socket"):
        first = docker_sockets[0]
        add(
            "sandbox-docker-socket",
            "Docker socket mounted into sandbox",
            "critical",
            f"Container '{name}' mounts {first.get('source') or first.get('destination')} -> "
            f"{first.get('destination')}; the agent can control the Docker daemon.",
            "mounts",
            "no docker.sock mount",
            f"{first.get('source')} -> {first.get('destination')}",
        )

    allowed_mounts = [str(prefix) for prefix in baseline.get("allowed_mounts") or []]
    for mount in mounts:
        if mount.get("type") != "bind":
            continue
        source = str(mount.get("source") or "")
        destination = str(mount.get("destination") or "")
        if "docker.sock" in f"{source} {destination}".lower():
            continue
        if source and not _path_allowed(source, allowed_mounts):
            add(
                "sandbox-host-mount",
                "Bind mount outside allowed sandbox paths",
                "high",
                f"Container '{name}' bind-mounts host path {source} -> {destination}, which is outside "
                f"allowed prefixes {allowed_mounts}.",
                "mounts",
                allowed_mounts,
                source,
            )

    network_mode = str(inventory.get("network_mode") or "").lower()
    if (network_mode == "host" or network_mode.startswith("container:")) and not baseline.get("allow_host_network"):
        add(
            "sandbox-host-network",
            "Sandbox shares host or container network namespace",
            "high",
            f"Container '{name}' uses network mode '{network_mode}', exposing host services and bypassing isolation.",
            "network_mode",
            "bridge / isolated network",
            network_mode,
        )

    exposed_caps = [
        str(cap) for cap in inventory.get("capabilities") or [] if str(cap).upper() in DANGEROUS_CAPABILITIES
    ]
    if exposed_caps:
        add(
            "sandbox-capabilities",
            "Dangerous Linux capability granted",
            "high",
            f"Container '{name}' adds dangerous capabilities: {', '.join(exposed_caps)}.",
            "capabilities",
            "no dangerous capabilities",
            ", ".join(exposed_caps),
        )

    user = str(inventory.get("user") or "").strip()
    runs_as_root = not user or user in {"root", "0"} or user.startswith("root:") or user.startswith("0:")
    if runs_as_root and not baseline.get("allow_root"):
        add(
            "sandbox-root-user",
            "Sandbox runs as root",
            "medium",
            f"Container '{name}' runs as user '{user or 'root (default)'}'; a non-root user is expected by the baseline.",
            "user",
            "non-root user",
            user or "root (default)",
        )

    allowed_env = [str(pattern) for pattern in baseline.get("allowed_env") or []]
    secret_envs = [
        str(item.get("name"))
        for item in inventory.get("env") or []
        if isinstance(item, dict)
        and item.get("has_value")
        and SECRET_ENV_RE.search(str(item.get("name") or ""))
        and not _allowed_env(str(item.get("name") or ""), allowed_env)
    ]
    if secret_envs:
        preview = ", ".join(secret_envs[:10])
        add(
            "sandbox-secret-env",
            "Secret-like variable exposed in sandbox environment",
            "high",
            f"Container '{name}' exposes secret-like environment variables (values redacted): {preview}.",
            "env",
            "no secret-like env vars",
            preview,
        )

    image = str(inventory.get("image") or "")
    image_pattern = str(baseline.get("image_pattern") or "*")
    if image_pattern not in {"", "*"} and not fnmatchcase(image, image_pattern):
        add(
            "sandbox-image-drift",
            "Sandbox image differs from baseline",
            "medium",
            f"Container '{name}' runs image '{image}', expected pattern '{image_pattern}'.",
            "image",
            image_pattern,
            image,
        )

    if baseline.get("require_read_only_rootfs") and not inventory.get("read_only_rootfs"):
        add(
            "sandbox-writable-rootfs",
            "Sandbox root filesystem is writable",
            "medium",
            f"Container '{name}' has a writable root filesystem while the baseline requires ReadonlyRootfs=true.",
            "read_only_rootfs",
            True,
            False,
        )

    workspace_dir = str(baseline.get("workspace_dir") or "").rstrip("/")
    working_dir = str(inventory.get("working_dir") or "").rstrip("/")
    if workspace_dir and working_dir:
        inside = (
            working_dir == workspace_dir
            or working_dir.startswith(workspace_dir + "/")
            or workspace_dir.startswith(working_dir + "/")
        )
        if not inside:
            add(
                "sandbox-workspace-mismatch",
                "Working directory outside the expected workspace",
                "low",
                f"Container '{name}' works in '{working_dir}', outside expected workspace '{workspace_dir}'.",
                "working_dir",
                workspace_dir,
                working_dir,
            )

    if session_id:
        labels = inventory.get("labels") or {}
        label_session = str(labels.get("modelguard.session") or labels.get("mg.session") or "").strip()
        if label_session and label_session != session_id:
            add(
                "sandbox-session-mismatch",
                "Container session label does not match snapshot session",
                "medium",
                f"Container '{name}' is labelled modelguard.session={label_session} but the snapshot was "
                f"recorded for session {session_id}.",
                "labels",
                session_id,
                label_session,
            )

    findings.sort(key=lambda item: SEVERITY_ORDER.get(str(item.get("severity")), 5))
    return findings


def consistency_score(findings: list[dict[str, Any]]) -> float:
    penalty = sum(SEVERITY_WEIGHTS.get(str(item.get("severity") or "info"), 0) for item in findings)
    return round(max(0.0, 100.0 - penalty), 1)


def ingest_snapshot(
    factory: sessionmaker[Session],
    settings: Settings,
    payload: Any,
    *,
    session_id: str | None = None,
    agent: str | None = None,
    source: str | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    inventory, resolved_session, resolved_agent = build_inventory(
        payload,
        max_env=settings.sandbox_max_env_vars,
        max_mounts=settings.sandbox_max_mounts,
    )
    if session_id and session_id.strip():
        resolved_session = session_id.strip()[:120]
    if agent and agent.strip():
        resolved_agent = agent.strip()[:120]
    snapshot_source = (source or _text(payload.get("source") if isinstance(payload, dict) else "", 30) or "docker")[:30]
    captured_raw = payload.get("captured_at") or payload.get("ts") if isinstance(payload, dict) else None
    captured_at = _parse_ts(captured_raw)
    snapshot_id = new_id("sbs")

    with factory() as db:
        baseline = resolve_baseline(db, resolved_agent)
        findings = evaluate_consistency(inventory, baseline, session_id=resolved_session)
        score = consistency_score(findings)
        status = "drift" if findings else "consistent"
        db.add(
            SandboxSnapshot(
                id=snapshot_id,
                session_id=resolved_session,
                agent=resolved_agent,
                container_id=inventory["container_id"],
                container_name=inventory["container_name"],
                image=inventory["image"],
                baseline_id=baseline.get("id"),
                baseline_name=str(baseline.get("name") or "Default sandbox baseline"),
                status=status,
                consistency_score=score,
                drift_count=len(findings),
                inventory=inventory,
                findings=findings,
                source=snapshot_source,
                captured_at=captured_at,
                created_at=utcnow(),
            )
        )
        detail = {
            "container": {
                key: inventory[key]
                for key in (
                    "container_id",
                    "container_name",
                    "image",
                    "image_id",
                    "user",
                    "privileged",
                    "network_mode",
                    "read_only_rootfs",
                    "working_dir",
                    "capabilities",
                    "mounts",
                    "labels",
                    "ports",
                )
            },
            "env": inventory["env"],
            "baseline": {
                "id": baseline.get("id"),
                "name": baseline.get("name"),
                "agent": baseline.get("agent"),
            },
            "consistency": {"status": status, "score": score, "drift_count": len(findings)},
            "sandbox_drift": findings,
        }
        event, created = ingest_event(
            db,
            session_id=resolved_session,
            event_type=SANDBOX_EVENT_TYPE,
            ts=captured_at,
            source=SANDBOX_SOURCE,
            actor=resolved_agent,
            target=inventory["container_name"] or inventory["container_id"] or "sandbox",
            detail=detail,
            severity="info",
            agent=resolved_agent,
            settings=settings,
            factory=factory,
            notify=notify,
            apply_kill_switch=False,
        )

        critical_findings = [finding for finding in findings if str(finding.get("severity")) == "critical"]
        admission_blocked = bool(settings.sandbox_admission_gate_enabled and status == "drift" and critical_findings)
        admission_lock = None
        admission_reason = ""
        if admission_blocked:
            rule_text = ", ".join(str(item.get("rule_id")) for item in critical_findings[:6])
            admission_reason = (
                f"Sandbox snapshot {snapshot_id} for container "
                f"{inventory['container_name'] or inventory['container_id']} has critical drift ({rule_text}); "
                "the admission gate refused the session."
            )
            admission_lock = lock_session(
                db,
                resolved_session,
                status="revoked",
                source="admission_gate",
                reason=admission_reason,
                snapshot_id=snapshot_id,
                container_id=inventory["container_id"],
                container_name=inventory["container_name"],
            )
            ingest_event(
                db,
                session_id=resolved_session,
                event_type="session.admission_blocked",
                ts=utcnow(),
                source="control",
                actor="admission_gate",
                target=inventory["container_name"] or inventory["container_id"] or "sandbox",
                detail={
                    "snapshot_id": snapshot_id,
                    "lock_id": admission_lock.id,
                    "critical_rules": [item.get("rule_id") for item in critical_findings],
                    "reason": admission_reason,
                },
                severity="critical",
                agent=resolved_agent,
                settings=settings,
                factory=factory,
                notify=notify,
                apply_kill_switch=False,
            )
            publish_event(
                factory,
                settings,
                event_type="security.session.blocked",
                severity="critical",
                title=f"会话被沙箱准入门禁阻断：{resolved_session}",
                summary=admission_reason,
                source="admission_gate",
                session_id=resolved_session,
                dedupe_key=f"admission:{snapshot_id}",
                notify=notify,
                payload={
                    "session_id": resolved_session,
                    "snapshot_id": snapshot_id,
                    "lock_id": admission_lock.id,
                    "agent": resolved_agent,
                    "container_name": inventory["container_name"],
                    "container_id": inventory["container_id"],
                    "critical_rules": [item.get("rule_id") for item in critical_findings],
                    "reason": admission_reason,
                    "recommendation": "移除特权模式、docker.sock 与危险 capability 后重建沙箱，再重新生成快照放行会话。",
                },
                db=db,
            )
        db.commit()

    if notify:
        kick_dispatchers()

    return {
        "snapshot_id": snapshot_id,
        "event_id": event.id,
        "session_id": resolved_session,
        "agent": resolved_agent,
        "container_id": inventory["container_id"],
        "container_name": inventory["container_name"],
        "image": inventory["image"],
        "status": status,
        "consistency_score": score,
        "drift_count": len(findings),
        "findings": findings,
        "finding_ids": [finding.id for finding in created],
        "baseline": {
            "id": baseline.get("id"),
            "name": baseline.get("name"),
            "agent": baseline.get("agent"),
        },
        "admission": {
            "blocked": admission_blocked,
            "lock_id": admission_lock.id if admission_lock else None,
            "status": admission_lock.status if admission_lock else None,
            "reason": admission_reason or None,
            "critical_rules": [item.get("rule_id") for item in critical_findings],
        },
        "source": snapshot_source,
        "captured_at": iso(captured_at),
    }


def sandbox_overview(db: Session, settings: Settings) -> dict[str, Any]:
    snapshots = list(db.scalars(select(SandboxSnapshot).order_by(SandboxSnapshot.captured_at.desc())))
    total = len(snapshots)
    consistent = sum(1 for snapshot in snapshots if snapshot.status == "consistent")
    severity_counts = {severity: 0 for severity in ("critical", "high", "medium", "low")}
    for snapshot in snapshots:
        for finding in snapshot.findings or []:
            if isinstance(finding, dict):
                severity = str(finding.get("severity") or "")
                if severity in severity_counts:
                    severity_counts[severity] += 1

    agents: dict[str, dict[str, Any]] = {}
    for snapshot in snapshots:
        entry = agents.setdefault(
            snapshot.agent,
            {"agent": snapshot.agent, "snapshots": 0, "drift": 0, "score_sum": 0.0, "last_seen": None},
        )
        entry["snapshots"] += 1
        entry["drift"] += int(snapshot.status == "drift")
        entry["score_sum"] += float(snapshot.consistency_score or 0.0)
        if entry["last_seen"] is None:
            entry["last_seen"] = iso(snapshot.captured_at)
    by_agent = [
        {
            "agent": entry["agent"],
            "snapshots": entry["snapshots"],
            "drift": entry["drift"],
            "avg_score": round(entry["score_sum"] / entry["snapshots"], 1) if entry["snapshots"] else None,
            "last_seen": entry["last_seen"],
        }
        for entry in sorted(agents.values(), key=lambda item: item["agent"].lower())
    ]

    baselines = [
        baseline_from_row(row) for row in db.scalars(select(SandboxBaseline).order_by(SandboxBaseline.created_at.asc()))
    ]
    leak_runs = list(
        db.scalars(select(ProbeRun).where(ProbeRun.suite == "sandbox-leak").order_by(ProbeRun.created_at.desc()))
    )
    return {
        "enabled": settings.sandbox_consistency_enabled,
        "snapshots": {"total": total, "consistent": consistent, "drift": total - consistent},
        "avg_score": round(sum(float(s.consistency_score or 0.0) for s in snapshots) / total, 1) if total else None,
        "drift_findings": sum(severity_counts.values()),
        "severity_counts": severity_counts,
        "by_agent": by_agent,
        "recent_snapshots": [sandbox_snapshot_public(snapshot, with_inventory=False) for snapshot in snapshots[:20]],
        "baselines": {"default": default_baseline(), "items": baselines},
        "leak_probe": {
            "runs": len(leak_runs),
            "cases": sum(int(run.total_cases or 0) for run in leak_runs),
            "vulnerable_cases": sum(int(run.vulnerable_cases or 0) for run in leak_runs),
            "vulnerable_runs": sum(1 for run in leak_runs if run.vulnerable_cases),
            "recent_runs": [probe_run_public(run) for run in leak_runs[:10]],
        },
    }


def snapshot_linked_traces(db: Session, snapshot: SandboxSnapshot, limit: int = 20) -> list[dict[str, Any]]:
    from ..models import Trace
    from ..serializers import trace_summary

    traces = list(
        db.scalars(
            select(Trace).where(Trace.session_id == snapshot.session_id).order_by(Trace.created_at.desc()).limit(limit)
        )
    )
    return [trace_summary(trace) for trace in traces]
