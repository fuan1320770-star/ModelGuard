from __future__ import annotations

import sys

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import ApiKey, EvalRun, ProbeRun, Provider, Trace, Workspace
from ..services.jobs import queue_stats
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
        "workspace": db.get(Workspace, "ws_default").name if db.get(Workspace, "ws_default") else None,
    }


@router.get("/workspaces")
def list_workspaces(db: Session = Depends(get_db)):
    workspaces = list(db.scalars(select(Workspace)))
    return {"items": [{"id": item.id, "name": item.name, "created_at": item.created_at} for item in workspaces]}
