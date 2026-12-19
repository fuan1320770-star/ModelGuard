"""Session admission gate, revocations and the runtime kill switch.

The baseline admission gate blocks sessions whose sandbox snapshot carries a
``critical`` drift. The kill switch reacts to ``critical`` runtime findings
(Falco or audit events) by freezing/terminating the sandbox container through
the Docker CLI and revoking the session so ToolGate / hooks reject further
execution. Every action is recorded for the session risk timeline and
governance metrics.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import KillSwitchAction, SessionLock, iso, utcnow
from .audit_rules import SEVERITY_RANK
from .notifications import publish_event

LOCK_STATUSES = ("revoked", "frozen")
KILL_SWITCH_RECOMMENDATION = "确认容器已冻结并审查越界证据；轮换可能暴露的凭据后重建加固沙箱再恢复会话。"


def active_session_lock(db: Session, session_id: str | None) -> SessionLock | None:
    if not session_id:
        return None
    return db.scalar(
        select(SessionLock)
        .where(
            SessionLock.session_id == session_id,
            SessionLock.released_at.is_(None),
            SessionLock.status.in_(LOCK_STATUSES),
        )
        .order_by(SessionLock.created_at.desc())
        .limit(1)
    )


def lock_session(
    db: Session,
    session_id: str,
    *,
    status: str = "revoked",
    source: str = "kill_switch",
    reason: str = "",
    event_id: str | None = None,
    snapshot_id: str | None = None,
    action_id: str | None = None,
    container_id: str | None = None,
    container_name: str | None = None,
) -> SessionLock:
    existing = active_session_lock(db, session_id)
    if existing is not None:
        return existing
    row = SessionLock(
        id=new_id("slk"),
        session_id=session_id[:120],
        status=status if status in LOCK_STATUSES else "revoked",
        source=(source or "kill_switch")[:30],
        reason=(reason or "")[:2000],
        event_id=event_id,
        snapshot_id=snapshot_id,
        action_id=action_id,
        container_id=(container_id or None) and container_id[:64],
        container_name=(container_name or None) and container_name[:160],
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def release_session(db: Session, session_id: str) -> int:
    now = utcnow()
    rows = list(
        db.scalars(
            select(SessionLock).where(
                SessionLock.session_id == session_id,
                SessionLock.released_at.is_(None),
            )
        )
    )
    for row in rows:
        row.released_at = now
    return len(rows)


def extract_container(
    detail: dict[str, Any] | None, *, fallback_name: str | None = None
) -> tuple[str | None, str | None]:
    """Best-effort extraction of (container_id, container_name) from event detail."""
    data = detail or {}
    container_id = data.get("container_id") or data.get("containerId") or data.get("id")
    container_name = data.get("container_name") or data.get("containerName") or data.get("container")
    if isinstance(container_name, dict):
        container_id = container_id or container_name.get("id") or container_name.get("container_id")
        container_name = container_name.get("name") or container_name.get("container_name")
    falco = data.get("falco") if isinstance(data.get("falco"), dict) else {}
    fields = falco.get("output_fields") if isinstance(falco.get("output_fields"), dict) else {}
    if not container_name:
        container_name = fields.get("container.name") or fields.get("k8s.pod.name")
    if not container_id:
        container_id = fields.get("container.id")
    if not container_name and fallback_name and str(fallback_name).strip():
        candidate = str(fallback_name).strip()
        if "/" not in candidate and " " not in candidate and len(candidate) <= 160:
            container_name = candidate
    return (
        str(container_id).strip()[:64] if container_id else None,
        str(container_name).strip()[:160] if container_name else None,
    )


def run_docker_command(args: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    """Execute a Docker CLI command. Separated out so tests can monkeypatch it."""
    if shutil.which("docker") is None:
        return 127, "", "docker CLI is not available on PATH"
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.5, timeout),
            check=False,
        )
        return completed.returncode, completed.stdout[:1000], completed.stderr[:1000]
    except subprocess.TimeoutExpired as exc:
        return 124, "", f"docker command timed out after {timeout}s: {exc}"
    except OSError as exc:
        return 126, "", f"docker command failed to start: {exc}"


def maybe_trigger_kill_switch(
    db: Session,
    factory: sessionmaker[Session] | None,
    settings: Settings,
    *,
    session_id: str,
    event: Any | None = None,
    findings: list[Any] | None = None,
    detail: dict[str, Any] | None = None,
    source: str = "audit",
    notify: bool = True,
) -> KillSwitchAction | None:
    """Run the kill switch when the event/findings reach ``critical`` severity."""
    if not settings or not settings.kill_switch_enabled or not session_id:
        return None
    severities = [str(item.severity or "info") for item in (findings or [])]
    if event is not None:
        severities.append(str(getattr(event, "severity", "info") or "info"))
    highest = max(severities or ["info"], key=lambda item: SEVERITY_RANK.get(item, 0))
    if highest != "critical":
        return None

    event_id = getattr(event, "id", None)
    if event_id:
        existing = db.scalar(select(KillSwitchAction).where(KillSwitchAction.event_id == event_id).limit(1))
        if existing is not None:
            return existing

    merged_detail = detail if detail is not None else (getattr(event, "detail", None) or {})
    target = getattr(event, "target", None) if event is not None else None
    container_id, container_name = extract_container(merged_detail, fallback_name=target)
    configured_action = (settings.kill_switch_action or "pause").strip().lower()
    if configured_action not in {"pause", "kill"}:
        configured_action = "pause"

    started = time.perf_counter()
    action_id = new_id("ksa")
    action_name = configured_action
    status = "skipped"
    docker_command: str | None = None
    outcome_detail: dict[str, Any] = {}
    finding_ids = [getattr(item, "id", None) for item in (findings or []) if getattr(item, "id", None)]
    ordered_findings = sorted(
        (findings or []),
        key=lambda item: SEVERITY_RANK.get(str(getattr(item, "severity", "info")), 0),
        reverse=True,
    )
    primary_finding_id = getattr(ordered_findings[0], "id", None) if ordered_findings else None
    trigger_rule = getattr(ordered_findings[0], "rule_id", None) if ordered_findings else None
    trigger = f"{source}.{trigger_rule or getattr(event, 'type', 'critical')}"

    if settings.kill_switch_docker_enabled and (container_id or container_name):
        target_ref = container_id or container_name or ""
        docker_command = f"docker {action_name} {target_ref}"
        returncode, stdout, stderr = run_docker_command(
            ["docker", action_name, target_ref],
            timeout=settings.kill_switch_docker_timeout_seconds,
        )
        outcome_detail = {"returncode": returncode, "stdout": stdout.strip(), "stderr": stderr.strip()}
        status = "executed" if returncode == 0 else "failed"
    else:
        if not container_id and not container_name:
            action_name = "revoke_only"
            outcome_detail["reason"] = "No container identified in the runtime event."
        else:
            action_name = "revoke_only"
            outcome_detail["reason"] = "Docker control is disabled by configuration."
        status = "skipped"

    latency_ms = int((time.perf_counter() - started) * 1000)
    row = KillSwitchAction(
        id=action_id,
        session_id=session_id[:120],
        event_id=event_id,
        finding_id=primary_finding_id,
        trigger=trigger[:60],
        severity="critical",
        container_id=container_id,
        container_name=container_name,
        action=action_name,
        status=status,
        docker_command=docker_command,
        detail=outcome_detail,
        latency_ms=latency_ms,
        session_revoked=True,
        reason=(
            f"Critical runtime finding ({trigger_rule or 'critical'}) for session {session_id}; "
            f"container action={action_name} status={status}, session revoked."
        ),
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()

    lock_session(
        db,
        session_id,
        status="revoked",
        source="kill_switch",
        reason=row.reason,
        event_id=event_id,
        action_id=action_id,
        container_id=container_id,
        container_name=container_name,
    )

    if factory is not None and notify:
        publish_event(
            factory,
            settings,
            event_type="security.killswitch.triggered",
            severity="critical",
            title=f"运行期熔断已触发：会话 {session_id}",
            summary=(
                f"检测到 critical 越界事件（{trigger_rule or 'runtime'}），容器动作 {action_name} 状态 {status}，"
                f"已吊销会话执行权限（耗时 {latency_ms}ms）。"
            ),
            source="kill_switch",
            session_id=session_id,
            dedupe_key=f"killswitch:{action_id}",
            notify=True,
            payload={
                "action_id": action_id,
                "session_id": session_id,
                "event_id": event_id,
                "finding_ids": finding_ids,
                "trigger": trigger,
                "action": action_name,
                "status": status,
                "container_id": container_id,
                "container_name": container_name,
                "latency_ms": latency_ms,
                "session_revoked": True,
                "recommendation": KILL_SWITCH_RECOMMENDATION,
            },
            db=db,
        )
    return row


def control_summary(db: Session, session_id: str) -> dict[str, Any]:
    """Return the lock state plus recent control actions for one session."""
    active = active_session_lock(db, session_id)
    locks = list(
        db.scalars(
            select(SessionLock)
            .where(SessionLock.session_id == session_id)
            .order_by(SessionLock.created_at.desc())
            .limit(20)
        )
    )
    actions = list(
        db.scalars(
            select(KillSwitchAction)
            .where(KillSwitchAction.session_id == session_id)
            .order_by(KillSwitchAction.created_at.desc())
            .limit(20)
        )
    )
    return {"active_lock": active, "locks": locks, "kill_switch_actions": actions}


def kill_switch_overview(db: Session) -> dict[str, Any]:
    total = db.scalar(select(func.count()).select_from(KillSwitchAction)) or 0
    executed = (
        db.scalar(select(func.count()).select_from(KillSwitchAction).where(KillSwitchAction.status == "executed")) or 0
    )
    active_locks = (
        db.scalar(
            select(func.count())
            .select_from(SessionLock)
            .where(SessionLock.released_at.is_(None), SessionLock.status.in_(LOCK_STATUSES))
        )
        or 0
    )
    latencies = [
        row
        for row in db.scalars(select(KillSwitchAction.latency_ms).where(KillSwitchAction.latency_ms.is_not(None)))
        if row is not None
    ]
    return {
        "actions": int(total),
        "executed": int(executed),
        "active_locks": int(active_locks),
        "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
    }


def action_public(action: KillSwitchAction) -> dict[str, Any]:
    return {
        "id": action.id,
        "session_id": action.session_id,
        "event_id": action.event_id,
        "finding_id": action.finding_id,
        "trigger": action.trigger,
        "severity": action.severity,
        "container_id": action.container_id,
        "container_name": action.container_name,
        "action": action.action,
        "status": action.status,
        "docker_command": action.docker_command,
        "detail": action.detail or {},
        "latency_ms": action.latency_ms,
        "session_revoked": action.session_revoked,
        "reason": action.reason,
        "created_at": iso(action.created_at),
    }


def lock_public(lock: SessionLock) -> dict[str, Any]:
    return {
        "id": lock.id,
        "session_id": lock.session_id,
        "status": lock.status,
        "source": lock.source,
        "reason": lock.reason,
        "event_id": lock.event_id,
        "snapshot_id": lock.snapshot_id,
        "action_id": lock.action_id,
        "container_id": lock.container_id,
        "container_name": lock.container_name,
        "created_at": iso(lock.created_at),
        "released_at": iso(lock.released_at),
    }
