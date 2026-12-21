from __future__ import annotations

import sys

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import ApiKey, EvalRun, ProbeRun, Provider, RetentionRun, Trace, Workspace
from ..services.jobs import queue_stats
from ..services.rbac import request_context
from ..services.retention import retention_status, run_retention
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api", tags=["system"])


@router.get("/health")
def health(settings: Settings = Depends(get_runtime_settings)):
    return {"status": "ok", "app": settings.app_name, "version": settings.version}


@router.get("/health/workers")
def health_workers(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    """Queue depth and worker heartbeats (DB-backed; /api/health stays dependency-free)."""
    return {"status": "ok", **queue_stats(db, settings)}


@router.get("/system")
def system_info(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    counts = {
        "providers": db.scalar(select(func.count()).select_from(Provider)) or 0,
        "enabled_providers": db.scalar(select(func.count()).select_from(Provider).where(Provider.enabled.is_(True)))
        or 0,
        "traces": db.scalar(select(func.count()).select_from(Trace)) or 0,
        "eval_runs": db.scalar(select(func.count()).select_from(EvalRun)) or 0,
        "probe_runs": db.scalar(select(func.count()).select_from(ProbeRun)) or 0,
        "api_keys": db.scalar(select(func.count()).select_from(ApiKey).where(ApiKey.revoked.is_(False))) or 0,
    }
    context = request_context(request)
    workspace = db.get(Workspace, context.workspace_id)
    key_file = settings.data_dir / "gateway_key.txt"
    return {
        "app": settings.app_name,
        "version": settings.version,
        "python": sys.version.split()[0],
        "data_dir": str(settings.data_dir),
        "database_url": settings.resolved_database_url,
        "gateway_base_url": "http://127.0.0.1:8000/v1",
        "allow_anonymous": settings.allow_anonymous,
        "mock_fallback": settings.mock_fallback,
        "retention_days": settings.retention_days,
        "bootstrap_key_file": str(key_file) if key_file.exists() else None,
        "counts": counts,
        "workspace": workspace.name if workspace else None,
        "workspace_id": context.workspace_id,
        "rbac": {
            "enabled": settings.rbac_enabled,
            "authenticated": context.authenticated,
            "role": context.role,
            "user_email": context.user_email,
        },
        "retention": {
            "enabled": settings.retention_enabled,
            "days": settings.retention_days,
            "audit_days": settings.retention_audit_days,
            "job_days": settings.retention_job_days,
            "governance_days": settings.retention_governance_days,
        },
    }


@router.get("/workspaces")
def list_workspaces(request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    workspaces = list(db.scalars(select(Workspace).where(Workspace.id == context.workspace_id)))
    return {"items": [{"id": item.id, "name": item.name, "created_at": item.created_at} for item in workspaces]}


@router.get("/system/retention")
def get_retention(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    return retention_status(db, settings)


@router.get("/system/retention/runs")
def list_retention_runs(
    limit: int = 20,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    rows = list(
        db.scalars(select(RetentionRun).order_by(RetentionRun.started_at.desc()).limit(max(1, min(limit, 200))))
    )
    return {
        "items": [
            {
                "id": row.id,
                "trigger": row.trigger,
                "dry_run": row.dry_run,
                "status": row.status,
                "deleted": row.deleted,
                "error": row.error,
                "started_at": row.started_at,
                "finished_at": row.finished_at,
            }
            for row in rows
        ]
    }


@router.post("/system/retention/run")
def run_retention_now(
    request: Request,
    dry_run: bool = False,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    context = request_context(request)
    return run_retention(
        request.app.state.session_factory,
        settings,
        dry_run=dry_run,
        trigger="manual",
        created_by=context.user_email or context.key_name or "console",
    )
