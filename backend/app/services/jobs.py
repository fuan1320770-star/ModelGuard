"""Durable job queue and worker runtime helpers for background eval/probe runs.

Jobs live in the ``jobs`` table. Claims use ``SELECT ... FOR UPDATE SKIP LOCKED``
on PostgreSQL so API and worker processes never execute the same job twice; a
lease extended by periodic heartbeats lets another worker reclaim a job when a
worker crashes. Run handlers are idempotent per case, so a reclaimed job resumes
from the results already persisted.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import EvalRun, Job, ProbeRun, WorkerHeartbeat, iso, utcnow

logger = logging.getLogger("modelguard.jobs")

JOB_KINDS = ("eval_run", "probe_run")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")

StopReason = Callable[[], str | None]


def enqueue_job(
    db: Session,
    kind: str,
    payload: dict[str, Any],
    *,
    priority: int = 0,
    max_attempts: int = 3,
    available_at: datetime | None = None,
) -> Job:
    job = Job(
        id=new_id("job"),
        kind=kind,
        payload=dict(payload),
        status="pending",
        priority=priority,
        max_attempts=max(1, int(max_attempts)),
        available_at=available_at or utcnow(),
    )
    db.add(job)
    db.flush()
    return job


def _claim(db: Session, job: Job, worker_id: str, lease_seconds: float, now: datetime) -> None:
    job.status = "running"
    job.locked_by = worker_id
    job.attempts = int(job.attempts or 0) + 1
    job.execution_generation = int(job.execution_generation or 0) + 1
    job.started_at = job.started_at or now
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)


def claim_next_job(
    factory: sessionmaker[Session],
    worker_id: str,
    *,
    lease_seconds: float = 120.0,
    kinds: tuple[str, ...] | None = None,
) -> Job | None:
    now = utcnow()
    wanted = tuple(kinds or JOB_KINDS)
    with factory() as db:
        job = db.scalar(
            select(Job)
            .where(Job.status == "pending", Job.available_at <= now, Job.kind.in_(wanted))
            .order_by(Job.priority.desc(), Job.created_at, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        if job.cancel_requested:
            job.status = "cancelled"
            job.finished_at = now
            _mark_run_cancelled(db, job, now)
            db.commit()
            return None
        _claim(db, job, worker_id, lease_seconds, now)
        db.commit()
        return job


def claim_job_by_id(
    factory: sessionmaker[Session],
    job_id: str,
    worker_id: str,
    *,
    lease_seconds: float = 120.0,
) -> Job | None:
    """Claim one specific pending job (used by the embedded API executor)."""
    now = utcnow()
    with factory() as db:
        job = db.scalar(select(Job).where(Job.id == job_id).with_for_update(skip_locked=True))
        if job is None or job.status != "pending" or job.available_at > now:
            return None
        if job.cancel_requested:
            job.status = "cancelled"
            job.finished_at = now
            _mark_run_cancelled(db, job, now)
            db.commit()
            return None
        _claim(db, job, worker_id, lease_seconds, now)
        db.commit()
        return job


def _claim_conditions(job_id: str, worker_id: str, execution_generation: int | None) -> list[Any]:
    conditions: list[Any] = [Job.id == job_id, Job.status == "running", Job.locked_by == worker_id]
    if execution_generation is not None:
        conditions.append(Job.execution_generation == execution_generation)
    return conditions


def heartbeat_job(
    factory: sessionmaker[Session],
    job_id: str,
    worker_id: str,
    *,
    lease_seconds: float = 120.0,
    execution_generation: int | None = None,
) -> bool:
    now = utcnow()
    with factory() as db:
        result = db.execute(
            update(Job)
            .where(*_claim_conditions(job_id, worker_id, execution_generation))
            .values(lease_expires_at=now + timedelta(seconds=lease_seconds))
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return bool(result.rowcount)


def complete_job(
    factory: sessionmaker[Session],
    job_id: str,
    worker_id: str,
    *,
    status: str = "succeeded",
    result: dict[str, Any] | None = None,
    execution_generation: int | None = None,
) -> bool:
    now = utcnow()
    with factory() as db:
        conditions = _claim_conditions(job_id, worker_id, execution_generation)
        job = db.scalar(select(Job).where(*conditions))
        if job is None:
            return False
        updated = db.execute(
            update(Job)
            .where(*conditions)
            .values(status=status, result=result, finished_at=now, lease_expires_at=None)
            .execution_options(synchronize_session=False)
        )
        if not updated.rowcount:
            db.rollback()
            return False
        if status == "cancelled":
            _mark_run_cancelled(db, job, now)
        db.commit()
        return True


def fail_job(
    factory: sessionmaker[Session],
    job_id: str,
    worker_id: str,
    error: str,
    *,
    execution_generation: int | None = None,
) -> str:
    now = utcnow()
    with factory() as db:
        conditions = _claim_conditions(job_id, worker_id, execution_generation)
        job = db.scalar(select(Job).where(*conditions))
        if job is None:
            return "lost"
        values: dict[str, Any] = {"error": error[:4000]}
        if job.cancel_requested:
            outcome = "cancelled"
            values.update(status="cancelled", finished_at=now, lease_expires_at=None)
        elif int(job.attempts or 0) < int(job.max_attempts or 1):
            outcome = "retrying"
            values.update(
                status="pending",
                locked_by=None,
                lease_expires_at=None,
                available_at=now + timedelta(seconds=min(60.0, 2.0 ** max(0, int(job.attempts or 1) - 1))),
            )
        else:
            outcome = "failed"
            values.update(status="failed", finished_at=now, lease_expires_at=None)
        updated = db.execute(
            update(Job).where(*conditions).values(**values).execution_options(synchronize_session=False)
        )
        if not updated.rowcount:
            db.rollback()
            return "lost"
        if outcome == "cancelled":
            _mark_run_cancelled(db, job, now)
        elif outcome == "failed":
            _mark_run_failed(db, job, values["error"], now)
        db.commit()
        return outcome


def release_job(
    factory: sessionmaker[Session],
    job_id: str,
    worker_id: str,
    *,
    execution_generation: int | None = None,
) -> bool:
    """Hand a claimed job back without finalizing it (graceful shutdown / lease loss)."""
    now = utcnow()
    with factory() as db:
        conditions = _claim_conditions(job_id, worker_id, execution_generation)
        job = db.scalar(select(Job).where(*conditions))
        if job is None:
            return False
        values: dict[str, Any] = {"locked_by": None, "lease_expires_at": None}
        outcome = "requeued"
        if job.cancel_requested:
            outcome = "cancelled"
            values.update(status="cancelled", finished_at=now)
        elif int(job.attempts or 0) < int(job.max_attempts or 1):
            values.update(status="pending", available_at=now)
        else:
            outcome = "failed"
            values.update(status="failed", finished_at=now)
            values["error"] = job.error or "Job released after reaching max attempts"
        updated = db.execute(
            update(Job).where(*conditions).values(**values).execution_options(synchronize_session=False)
        )
        if not updated.rowcount:
            db.rollback()
            return False
        if outcome == "cancelled":
            _mark_run_cancelled(db, job, now)
        elif outcome == "failed":
            _mark_run_failed(db, job, values["error"], now)
        db.commit()
        return True


def recover_expired_leases(factory: sessionmaker[Session], *, now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    stats = {"requeued": 0, "failed": 0, "cancelled": 0}
    with factory() as db:
        expired = list(
            db.scalars(
                select(Job)
                .where(Job.status == "running", Job.lease_expires_at.is_not(None), Job.lease_expires_at < now)
                .with_for_update(skip_locked=True)
            )
        )
        for job in expired:
            job.locked_by = None
            job.lease_expires_at = None
            if job.cancel_requested:
                job.status = "cancelled"
                job.finished_at = now
                _mark_run_cancelled(db, job, now)
                stats["cancelled"] += 1
            elif int(job.attempts or 0) < int(job.max_attempts or 1):
                job.status = "pending"
                job.available_at = now
                stats["requeued"] += 1
            else:
                job.status = "failed"
                job.finished_at = now
                job.error = job.error or "Job lease expired after the final attempt"
                _mark_run_failed(db, job, job.error, now)
                stats["failed"] += 1
        db.commit()
    return stats


def is_cancel_requested(factory: sessionmaker[Session], job_id: str) -> bool:
    with factory() as db:
        row = db.execute(select(Job.cancel_requested, Job.status).where(Job.id == job_id)).first()
    if row is None:
        return True
    cancel_requested, status = row
    return bool(cancel_requested) or status == "cancelled"


def cancel_job(db: Session, job_id: str) -> Job | None:
    """Cancel a pending job immediately or flag a running job for cancellation."""
    job = db.get(Job, job_id)
    if job is None:
        return None
    now = utcnow()
    if job.status == "pending":
        job.status = "cancelled"
        job.finished_at = now
        _mark_run_cancelled(db, job, now)
        db.commit()
    elif job.status == "running":
        job.cancel_requested = True
        db.commit()
    return job


def _run_for_job(db: Session, job: Job) -> EvalRun | ProbeRun | None:
    run_id = (job.payload or {}).get("run_id")
    if not run_id:
        return None
    if job.kind == "eval_run":
        return db.get(EvalRun, str(run_id))
    if job.kind == "probe_run":
        return db.get(ProbeRun, str(run_id))
    return None


def _mark_run_cancelled(db: Session, job: Job, now: datetime) -> None:
    run = _run_for_job(db, job)
    if run is not None and run.status in ("pending", "running"):
        run.status = "cancelled"
        run.finished_at = now


def _mark_run_failed(db: Session, job: Job, error: str | None, now: datetime) -> None:
    run = _run_for_job(db, job)
    if run is None or run.status not in ("pending", "running"):
        return
    run.status = "failed"
    run.finished_at = now
    message = (error or "Job failed")[:4000]
    if isinstance(run, EvalRun):
        run.error = message
    else:
        summary = dict(run.summary or {})
        summary["error"] = message
        run.summary = summary


def upsert_worker_heartbeat(
    factory: sessionmaker[Session],
    *,
    worker_id: str,
    kind: str = "worker",
    current_job_id: str | None = None,
    info: dict[str, Any] | None = None,
) -> None:
    now = utcnow()
    host = socket.gethostname()
    pid = os.getpid()
    with factory() as db:
        row = db.get(WorkerHeartbeat, worker_id)
        if row is None:
            row = WorkerHeartbeat(
                worker_id=worker_id,
                kind=kind,
                pid=pid,
                host=host,
                current_job_id=current_job_id,
                started_at=now,
                last_heartbeat_at=now,
                info=dict(info or {}),
            )
            db.add(row)
        else:
            row.kind = kind
            row.pid = pid
            row.host = host
            row.current_job_id = current_job_id
            row.last_heartbeat_at = now
            if info is not None:
                row.info = dict(info)
        db.commit()


def queue_stats(db: Session, settings: Settings) -> dict[str, Any]:
    counts = {
        status: int(count) for status, count in db.execute(select(Job.status, func.count()).group_by(Job.status)).all()
    }
    now = utcnow()
    oldest = db.scalar(select(func.min(Job.created_at)).where(Job.status.in_(("pending", "running"))))
    stale_after = max(1.0, float(settings.worker_heartbeat_stale_seconds))
    workers = []
    for row in db.scalars(select(WorkerHeartbeat).order_by(WorkerHeartbeat.last_heartbeat_at.desc())):
        age = max(0.0, (now - row.last_heartbeat_at).total_seconds())
        workers.append(
            {
                "worker_id": row.worker_id,
                "kind": row.kind,
                "pid": row.pid,
                "host": row.host,
                "current_job_id": row.current_job_id,
                "started_at": iso(row.started_at),
                "last_heartbeat_at": iso(row.last_heartbeat_at),
                "age_seconds": round(age, 1),
                "stale": age > stale_after,
            }
        )
    return {
        "queue": {
            "pending": counts.get("pending", 0),
            "running": counts.get("running", 0),
            "succeeded": counts.get("succeeded", 0),
            "failed": counts.get("failed", 0),
            "cancelled": counts.get("cancelled", 0),
            "oldest_active_age_seconds": round((now - oldest).total_seconds(), 1) if oldest else 0.0,
        },
        "workers": workers,
        "worker_stale_seconds": stale_after,
        "updated_at": iso(now),
    }


async def _execute_eval_job(
    job: Job,
    factory: sessionmaker[Session],
    settings: Settings,
    stop_reason: StopReason,
) -> str:
    from .eval_service import run_eval

    run_id = str((job.payload or {}).get("run_id") or "")
    if not run_id:
        raise ValueError("eval_run job payload is missing run_id")
    return await run_eval(run_id, factory, settings, stop_reason=stop_reason)


async def _execute_probe_job(
    job: Job,
    factory: sessionmaker[Session],
    settings: Settings,
    stop_reason: StopReason,
) -> str:
    from .probe_service import run_probe

    run_id = str((job.payload or {}).get("run_id") or "")
    if not run_id:
        raise ValueError("probe_run job payload is missing run_id")
    return await run_probe(run_id, factory, settings, stop_reason=stop_reason)


JobHandler = Callable[[Job, sessionmaker[Session], Settings, StopReason], Awaitable[str]]

HANDLERS: dict[str, JobHandler] = {
    "eval_run": _execute_eval_job,
    "probe_run": _execute_probe_job,
}

_OUTCOME_STATUS = {
    "completed": "succeeded",
    "cancelled": "cancelled",
    "failed": "failed",
    "missing": "cancelled",
}


async def execute_claimed_job(
    job: Job,
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    worker_id: str,
    worker_kind: str = "worker",
    should_stop: Callable[[], bool] | None = None,
) -> str:
    """Run one claimed job with lease heartbeats, cancellation and crash-safe release."""
    lease_seconds = max(1.0, float(settings.worker_job_lease_seconds))
    claimed_generation = int(job.execution_generation or 0)
    heartbeat_interval = max(0.2, min(lease_seconds / 3.0, float(settings.worker_heartbeat_interval_seconds)))
    lease_lost = False
    stop_heartbeat = asyncio.Event()

    async def heartbeat_loop() -> None:
        nonlocal lease_lost
        while not stop_heartbeat.is_set():
            try:
                await asyncio.wait_for(stop_heartbeat.wait(), timeout=heartbeat_interval)
                return
            except TimeoutError:
                pass
            ok = await asyncio.to_thread(
                heartbeat_job,
                factory,
                job.id,
                worker_id,
                lease_seconds=lease_seconds,
                execution_generation=claimed_generation,
            )
            if not ok:
                lease_lost = True
                return
            with suppress(Exception):
                await asyncio.to_thread(
                    upsert_worker_heartbeat,
                    factory,
                    worker_id=worker_id,
                    kind=worker_kind,
                    current_job_id=job.id,
                )

    def stop_reason() -> str | None:
        if is_cancel_requested(factory, job.id):
            return "cancelled"
        if lease_lost:
            return "lease_lost"
        if should_stop is not None and should_stop():
            return "shutdown"
        return None

    handler = HANDLERS.get(job.kind)
    heartbeat_task = asyncio.create_task(heartbeat_loop(), name=f"job-heartbeat-{job.id}")
    try:
        if handler is None:
            raise ValueError(f"Unknown job kind: {job.kind}")
        outcome = await handler(job, factory, settings, stop_reason)
    except asyncio.CancelledError:
        with suppress(Exception):
            await asyncio.to_thread(release_job, factory, job.id, worker_id, execution_generation=claimed_generation)
        raise
    except Exception as exc:  # noqa: BLE001 - failed jobs are recorded and retried
        logger.exception("Job %s (%s) failed", job.id, job.kind)
        return await asyncio.to_thread(
            fail_job,
            factory,
            job.id,
            worker_id,
            f"{type(exc).__name__}: {exc}",
            execution_generation=claimed_generation,
        )
    else:
        status = _OUTCOME_STATUS.get(outcome)
        if status is not None:
            await asyncio.to_thread(
                complete_job,
                factory,
                job.id,
                worker_id,
                status=status,
                result={"outcome": outcome},
                execution_generation=claimed_generation,
            )
            return status
        # "aborted" / lease lost / shutdown: hand the job back without finalizing it
        await asyncio.to_thread(release_job, factory, job.id, worker_id, execution_generation=claimed_generation)
        return "released"
    finally:
        stop_heartbeat.set()
        if not heartbeat_task.done():
            heartbeat_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await heartbeat_task


def embedded_worker_id() -> str:
    return f"api-inline:{socket.gethostname()}:{os.getpid()}"


async def run_job_inline(job_id: str, factory: sessionmaker[Session], settings: Settings) -> str | None:
    """Execute a freshly enqueued job inside the API process (embedded mode)."""
    worker_id = embedded_worker_id()
    lease_seconds = max(1.0, float(settings.worker_job_lease_seconds))
    try:
        job = await asyncio.to_thread(claim_job_by_id, factory, job_id, worker_id, lease_seconds=lease_seconds)
        if job is None:
            return None
        await asyncio.to_thread(
            upsert_worker_heartbeat,
            factory,
            worker_id=worker_id,
            kind="api-inline",
            current_job_id=job.id,
        )
        try:
            return await execute_claimed_job(job, factory, settings, worker_id=worker_id, worker_kind="api-inline")
        finally:
            with suppress(Exception):
                await asyncio.to_thread(
                    upsert_worker_heartbeat,
                    factory,
                    worker_id=worker_id,
                    kind="api-inline",
                    current_job_id=None,
                )
    except asyncio.CancelledError:
        raise
    except Exception:  # pragma: no cover - background task must not crash the server
        logger.exception("Inline job execution failed for %s", job_id)
        return None


class WorkerRuntime:
    """Polls the job queue and executes claimed jobs until stopped."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        settings: Settings,
        *,
        worker_id: str | None = None,
        worker_kind: str = "worker",
        kinds: tuple[str, ...] | None = None,
    ):
        self.factory = factory
        self.settings = settings
        self.worker_kind = worker_kind
        self.worker_id = worker_id or f"{worker_kind}:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.kinds = tuple(kinds or JOB_KINDS)
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    async def _heartbeat(self, current_job_id: str | None = None) -> None:
        await asyncio.to_thread(
            upsert_worker_heartbeat,
            self.factory,
            worker_id=self.worker_id,
            kind=self.worker_kind,
            current_job_id=current_job_id,
        )

    async def run_once(self) -> dict[str, int]:
        """Recover expired leases, execute at most one due job and refresh the heartbeat."""
        lease_seconds = max(1.0, float(self.settings.worker_job_lease_seconds))
        recovered = await asyncio.to_thread(recover_expired_leases, self.factory)
        await self._heartbeat()
        job = await asyncio.to_thread(
            claim_next_job,
            self.factory,
            self.worker_id,
            lease_seconds=lease_seconds,
            kinds=self.kinds,
        )
        executed = 0
        if job is not None:
            executed = 1
            await self._heartbeat(job.id)
            try:
                await execute_claimed_job(
                    job,
                    self.factory,
                    self.settings,
                    worker_id=self.worker_id,
                    worker_kind=self.worker_kind,
                    should_stop=lambda: self.stopping,
                )
            finally:
                with suppress(Exception):
                    await self._heartbeat(None)
        return {"executed": executed, **recovered}

    async def run_forever(self) -> None:
        poll = max(0.1, float(self.settings.worker_poll_interval_seconds))
        heartbeat_interval = max(0.5, float(self.settings.worker_heartbeat_interval_seconds))
        lease_seconds = max(1.0, float(self.settings.worker_job_lease_seconds))
        loop = asyncio.get_running_loop()
        last_beat = 0.0
        last_recover = 0.0
        while not self._stop.is_set():
            now = loop.time()
            if not last_recover or now - last_recover >= max(5.0, heartbeat_interval):
                try:
                    await asyncio.to_thread(recover_expired_leases, self.factory)
                except Exception:  # pragma: no cover - transient DB errors must not kill the worker
                    logger.exception("Lease recovery failed")
                last_recover = now
            if not last_beat or now - last_beat >= heartbeat_interval:
                try:
                    await self._heartbeat()
                except Exception:  # pragma: no cover
                    logger.exception("Worker heartbeat failed")
                last_beat = now
            try:
                job = await asyncio.to_thread(
                    claim_next_job,
                    self.factory,
                    self.worker_id,
                    lease_seconds=lease_seconds,
                    kinds=self.kinds,
                )
            except Exception:  # pragma: no cover
                logger.exception("Job claim failed")
                job = None
            if job is not None:
                await self._heartbeat(job.id)
                try:
                    await execute_claimed_job(
                        job,
                        self.factory,
                        self.settings,
                        worker_id=self.worker_id,
                        worker_kind=self.worker_kind,
                        should_stop=lambda: self.stopping,
                    )
                finally:
                    with suppress(Exception):
                        await self._heartbeat(None)
                last_beat = 0.0
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=poll)
