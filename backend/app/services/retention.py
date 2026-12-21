"""Scheduled data-retention sweeps.

Operational telemetry (traces, exports, integration records, OTLP metrics, audit and
notification rows) is deleted after its configured horizon; evaluation/probe runs and
skill/asset evidence use the longer governance horizon. Deletion is batched so large
tables do not hold a write transaction for the whole sweep, and every run is recorded
in ``retention_runs`` for auditability.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, exists, func, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import (
    AssetUsage,
    AuditEvent,
    AuditFinding,
    AuditSession,
    EvalResult,
    EvalRun,
    EvalTrialResult,
    FeishuBitableSync,
    IntegrationRecord,
    Job,
    NotificationDelivery,
    NotificationEvent,
    OtlpMetricPoint,
    ProbeResult,
    ProbeRun,
    RetentionRun,
    SkillEvent,
    Trace,
    TraceExport,
    utcnow,
)
from .leader import LeaderLock, engine_from_factory

logger = logging.getLogger("modelguard.retention")

_TERMINAL_JOB_STATUSES = ("succeeded", "failed", "cancelled")
_TERMINAL_EXPORT_STATUSES = ("sent", "failed")


def build_policy(settings: Settings) -> dict[str, int]:
    return {
        "traces": max(0, settings.retention_days),
        "audit_events": max(0, settings.retention_audit_days),
        "trace_exports": max(0, settings.retention_days),
        "integration_records": max(0, settings.retention_days),
        "otlp_metric_points": max(0, settings.retention_days),
        "notification_events": max(0, settings.retention_days),
        "notification_deliveries": max(0, settings.retention_days),
        "asset_usage": max(0, settings.retention_governance_days),
        "skill_events": max(0, settings.retention_governance_days),
        "jobs": max(0, settings.retention_job_days),
        "eval_runs": max(0, settings.retention_governance_days),
        "probe_runs": max(0, settings.retention_governance_days),
    }


def _cutoff(now: datetime, days: int) -> datetime | None:
    return now - timedelta(days=days) if days > 0 else None


def _cutoffs(policy: dict[str, int], now: datetime) -> dict[str, str | None]:
    return {
        table: (_cutoff(now, days).isoformat() + "Z" if _cutoff(now, days) else None) for table, days in policy.items()
    }


def _count(db: Session, model, *conditions) -> int:
    return int(db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0)


def _delete_ids(
    db: Session,
    model,
    *conditions,
    batch_size: int,
    key: str | None = None,
) -> int:
    column = getattr(model, key or "id")
    total = 0
    while True:
        ids = list(db.scalars(select(column).where(*conditions).limit(batch_size)))
        if not ids:
            break
        db.execute(delete(model).where(column.in_(ids)))
        db.commit()
        total += len(ids)
        if len(ids) < batch_size:
            break
    return total


def _delete_dependent(db: Session, model, column, ids: list[str], batch_size: int) -> int:
    total = 0
    for start in range(0, len(ids), batch_size):
        chunk = ids[start : start + batch_size]
        result = db.execute(delete(model).where(column.in_(chunk)))
        total += int(result.rowcount or 0)
        db.commit()
    return total


def _sweep_traces(db: Session, cutoff: datetime, batch_size: int, dry_run: bool) -> int:
    if dry_run:
        return _count(db, Trace, Trace.created_at < cutoff)
    total = 0
    while True:
        ids = list(db.scalars(select(Trace.id).where(Trace.created_at < cutoff).limit(batch_size)))
        if not ids:
            break
        _delete_dependent(db, TraceExport, TraceExport.trace_id, ids, batch_size)
        _delete_dependent(db, IntegrationRecord, IntegrationRecord.trace_id, ids, batch_size)
        _delete_dependent(db, AssetUsage, AssetUsage.trace_id, ids, batch_size)
        db.execute(delete(Trace).where(Trace.id.in_(ids)))
        db.commit()
        total += len(ids)
        if len(ids) < batch_size:
            break
    return total


def _sweep_audit(db: Session, cutoff: datetime, batch_size: int, dry_run: bool) -> int:
    if dry_run:
        return _count(db, AuditEvent, AuditEvent.ts < cutoff)
    total = 0
    while True:
        ids = list(db.scalars(select(AuditEvent.id).where(AuditEvent.ts < cutoff).limit(batch_size)))
        if not ids:
            break
        _delete_dependent(db, AuditFinding, AuditFinding.event_id, ids, batch_size)
        _delete_dependent(db, AssetUsage, AssetUsage.audit_event_id, ids, batch_size)
        db.execute(delete(AuditEvent).where(AuditEvent.id.in_(ids)))
        db.commit()
        total += len(ids)
        if len(ids) < batch_size:
            break
    # Sessions with no remaining events and an old last_event_at.
    sessions = list(
        db.scalars(
            select(AuditSession.id)
            .where(
                AuditSession.last_event_at < cutoff,
                ~exists().where(AuditEvent.session_id == AuditSession.id),
            )
            .limit(batch_size)
        )
    )
    if sessions:
        db.execute(delete(AuditSession).where(AuditSession.id.in_(sessions)))
        db.commit()
    return total


def _sweep_notifications(db: Session, cutoff: datetime, batch_size: int, dry_run: bool) -> int:
    if dry_run:
        return _count(db, NotificationEvent, NotificationEvent.created_at < cutoff)
    total = 0
    while True:
        ids = list(
            db.scalars(select(NotificationEvent.id).where(NotificationEvent.created_at < cutoff).limit(batch_size))
        )
        if not ids:
            break
        _delete_dependent(db, NotificationDelivery, NotificationDelivery.event_id, ids, batch_size)
        _delete_dependent(db, FeishuBitableSync, FeishuBitableSync.event_id, ids, batch_size)
        db.execute(delete(NotificationEvent).where(NotificationEvent.id.in_(ids)))
        db.commit()
        total += len(ids)
        if len(ids) < batch_size:
            break
    return total


def _sweep_runs(
    db: Session,
    model,
    result_models: tuple[type[Any], ...],
    cutoff: datetime,
    batch_size: int,
    dry_run: bool,
) -> int:
    if dry_run:
        return _count(db, model, model.created_at < cutoff)
    total = 0
    while True:
        ids = list(db.scalars(select(model.id).where(model.created_at < cutoff).limit(batch_size)))
        if not ids:
            break
        for result_model in result_models:
            _delete_dependent(db, result_model, result_model.run_id, ids, batch_size)
        db.execute(delete(model).where(model.id.in_(ids)))
        db.commit()
        total += len(ids)
        if len(ids) < batch_size:
            break
    return total


def run_retention(
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    dry_run: bool = False,
    trigger: str = "manual",
    created_by: str = "",
    now: datetime | None = None,
    batch_size: int | None = None,
) -> dict[str, Any]:
    now = now or utcnow()
    policy = build_policy(settings)
    batch = max(1, int(batch_size or settings.retention_batch_size))
    deleted: dict[str, int] = {}
    run_id = new_id("ret")
    with factory() as db:
        run = RetentionRun(
            id=run_id,
            trigger=trigger,
            dry_run=dry_run,
            status="running",
            deleted={},
            cutoffs=_cutoffs(policy, now),
            created_by=created_by,
            started_at=now,
        )
        db.add(run)
        db.commit()
        try:
            if (cutoff := _cutoff(now, policy["traces"])) is not None:
                deleted["traces"] = _sweep_traces(db, cutoff, batch, dry_run)
            if (cutoff := _cutoff(now, policy["audit_events"])) is not None:
                deleted["audit_events"] = _sweep_audit(db, cutoff, batch, dry_run)
            if (cutoff := _cutoff(now, policy["notification_events"])) is not None:
                deleted["notification_events"] = _sweep_notifications(db, cutoff, batch, dry_run)
            if (cutoff := _cutoff(now, policy["eval_runs"])) is not None:
                deleted["eval_runs"] = _sweep_runs(db, EvalRun, (EvalResult, EvalTrialResult), cutoff, batch, dry_run)
            if (cutoff := _cutoff(now, policy["probe_runs"])) is not None:
                deleted["probe_runs"] = _sweep_runs(db, ProbeRun, (ProbeResult,), cutoff, batch, dry_run)
            for table, model, column in (
                ("trace_exports", TraceExport, TraceExport.created_at),
                ("integration_records", IntegrationRecord, IntegrationRecord.created_at),
                ("otlp_metric_points", OtlpMetricPoint, OtlpMetricPoint.created_at),
                ("notification_deliveries", NotificationDelivery, NotificationDelivery.created_at),
                ("asset_usage", AssetUsage, AssetUsage.created_at),
                ("skill_events", SkillEvent, SkillEvent.created_at),
            ):
                cutoff = _cutoff(now, policy[table])
                if cutoff is None:
                    continue
                conditions = [column < cutoff]
                if model is TraceExport:
                    conditions.append(TraceExport.status.in_(_TERMINAL_EXPORT_STATUSES))
                deleted[table] = (
                    _count(db, model, *conditions) if dry_run else _delete_ids(db, model, *conditions, batch_size=batch)
                )
            cutoff = _cutoff(now, policy["jobs"])
            if cutoff is not None:
                conditions = [Job.created_at < cutoff, Job.status.in_(_TERMINAL_JOB_STATUSES)]
                deleted["jobs"] = (
                    _count(db, Job, *conditions) if dry_run else _delete_ids(db, Job, *conditions, batch_size=batch)
                )
            run.status = "succeeded"
            run.deleted = deleted
            run.finished_at = utcnow()
            if not dry_run and any(deleted.values()):
                db.add(
                    AuditEvent(
                        id=new_id("evt"),
                        session_id="system-retention",
                        ts=utcnow(),
                        source="system",
                        type="system.retention",
                        actor=created_by or trigger,
                        target="retention",
                        detail={"run_id": run_id, "deleted": deleted, "trigger": trigger},
                        severity="info",
                    )
                )
            db.commit()
        except Exception as exc:  # noqa: BLE001 - record and re-raise for the caller/log
            db.rollback()
            failed = db.get(RetentionRun, run_id)
            if failed is not None:
                failed.status = "failed"
                failed.error = str(exc)[:2000]
                failed.finished_at = utcnow()
                db.commit()
            raise
    return {
        "id": run_id,
        "trigger": trigger,
        "dry_run": dry_run,
        "status": "succeeded",
        "deleted": deleted,
        "cutoffs": _cutoffs(policy, now),
        "started_at": now.replace(tzinfo=None).isoformat() + "Z",
        "finished_at": utcnow().isoformat() + "Z",
    }


def retention_status(db: Session, settings: Settings) -> dict[str, Any]:
    last = db.scalar(select(RetentionRun).order_by(RetentionRun.started_at.desc()))
    return {
        "enabled": settings.retention_enabled,
        "interval_seconds": settings.retention_interval_seconds,
        "batch_size": settings.retention_batch_size,
        "policy_days": build_policy(settings),
        "last_run": (
            {
                "id": last.id,
                "trigger": last.trigger,
                "dry_run": last.dry_run,
                "status": last.status,
                "deleted": last.deleted,
                "error": last.error,
                "started_at": last.started_at.replace(tzinfo=None).isoformat() + "Z",
                "finished_at": (last.finished_at.replace(tzinfo=None).isoformat() + "Z" if last.finished_at else None),
            }
            if last
            else None
        ),
    }


class RetentionWorker:
    """Single background loop; PostgreSQL advisory lock keeps one instance active."""

    def __init__(self, factory: sessionmaker[Session], settings: Settings):
        self.factory = factory
        self.settings = settings
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if not self.settings.retention_enabled:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="modelguard-retention")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        interval = max(60.0, float(self.settings.retention_interval_seconds))
        leader = LeaderLock(engine_from_factory(self.factory), "retention")
        try:
            while True:
                if leader.held or await asyncio.to_thread(leader.try_acquire):
                    try:
                        await asyncio.to_thread(run_retention, self.factory, self.settings, trigger="schedule")
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # pragma: no cover - the next tick retries
                        logger.exception("Retention sweep failed")
                await asyncio.sleep(interval)
        finally:
            leader.release()
