from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..ids import new_id
from ..models import ProbeRun, SandboxBaseline, SandboxSnapshot
from ..schemas import SandboxBaselineIn, SandboxBaselineUpdate
from ..serializers import probe_run_public, sandbox_snapshot_public
from ..services.sandbox_service import (
    baseline_from_row,
    default_baseline,
    ingest_snapshot,
    sandbox_overview,
    snapshot_linked_traces,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/sandbox", tags=["sandbox"])


def _authorize_if_present(request: Request, db: Session, settings: Settings) -> None:
    """Console uploads are localhost-only; CLI captures may authenticate with a gateway key."""
    if (request.headers.get("authorization") or "").strip() or (request.headers.get("x-api-key") or "").strip():
        authorize_request(request, db, settings)


@router.get("/overview")
def overview(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    return sandbox_overview(db, settings)


@router.get("/snapshots")
def list_snapshots(
    session_id: str | None = None,
    agent: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    query = select(SandboxSnapshot).order_by(SandboxSnapshot.captured_at.desc()).limit(limit)
    if session_id:
        query = query.where(SandboxSnapshot.session_id == session_id)
    if agent:
        query = query.where(SandboxSnapshot.agent == agent)
    rows = list(db.scalars(query))
    return {"items": [sandbox_snapshot_public(row, with_inventory=False) for row in rows]}


@router.get("/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: str, db: Session = Depends(get_db)):
    snapshot = db.get(SandboxSnapshot, snapshot_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Sandbox snapshot not found")
    data = sandbox_snapshot_public(snapshot, with_inventory=True)
    data["traces"] = snapshot_linked_traces(db, snapshot)
    return data


@router.post("/snapshots")
async def create_snapshot(
    request: Request,
    session_id: str | None = None,
    agent: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorize_if_present(request, db, settings)
    if not settings.sandbox_consistency_enabled:
        raise HTTPException(
            status_code=503,
            detail="Sandbox consistency checking is disabled (MODELGUARD_SANDBOX_CONSISTENCY_ENABLED=false)",
        )
    raw_bytes = await request.body()
    if len(raw_bytes) > 2_000_000:
        raise HTTPException(status_code=413, detail="Sandbox snapshot payload is too large")
    text = raw_bytes.decode("utf-8", "replace").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Sandbox snapshot body is empty")
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Sandbox snapshot must be JSON") from exc
    try:
        result = ingest_snapshot(
            request.app.state.session_factory,
            settings,
            payload,
            session_id=session_id,
            agent=agent,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    snapshot = db.get(SandboxSnapshot, result["snapshot_id"])
    return {**result, "snapshot": sandbox_snapshot_public(snapshot) if snapshot else None}


@router.get("/snapshots/{snapshot_id}/traces")
def snapshot_traces(snapshot_id: str, db: Session = Depends(get_db)):
    snapshot = db.get(SandboxSnapshot, snapshot_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Sandbox snapshot not found")
    return {"items": snapshot_linked_traces(db, snapshot)}


@router.get("/leak-probes")
def list_leak_probes(
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    runs = list(
        db.scalars(
            select(ProbeRun).where(ProbeRun.suite == "sandbox-leak").order_by(ProbeRun.created_at.desc()).limit(limit)
        )
    )
    return {"items": [probe_run_public(run) for run in runs]}


@router.get("/baselines")
def list_baselines(db: Session = Depends(get_db)):
    rows = list(db.scalars(select(SandboxBaseline).order_by(SandboxBaseline.created_at.asc())))
    return {"items": [baseline_from_row(row) for row in rows], "default": default_baseline()}


@router.post("/baselines", status_code=201)
def create_baseline(payload: SandboxBaselineIn, db: Session = Depends(get_db)):
    row = SandboxBaseline(id=new_id("sbl"), **payload.model_dump())
    db.add(row)
    db.commit()
    db.refresh(row)
    return baseline_from_row(row)


@router.put("/baselines/{baseline_id}")
def update_baseline(baseline_id: str, payload: SandboxBaselineUpdate, db: Session = Depends(get_db)):
    row = db.get(SandboxBaseline, baseline_id)
    if not row:
        raise HTTPException(status_code=404, detail="Sandbox baseline not found")
    for key, value in payload.model_dump(exclude_unset=True).items():
        if value is None:
            continue
        setattr(row, key, value)
    db.commit()
    db.refresh(row)
    return baseline_from_row(row)


@router.delete("/baselines/{baseline_id}")
def delete_baseline(baseline_id: str, db: Session = Depends(get_db)):
    row = db.get(SandboxBaseline, baseline_id)
    if not row:
        raise HTTPException(status_code=404, detail="Sandbox baseline not found")
    db.delete(row)
    db.commit()
    return {"deleted": baseline_id}
