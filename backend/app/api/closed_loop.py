from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..models import BoundaryExperiment, KillSwitchAction
from ..schemas import BoundaryExperimentIn, SessionRevokeIn
from ..serializers import boundary_experiment_public, session_lock_public
from ..services.boundary_experiment import (
    create_boundary_experiment,
    create_simulated_experiment,
)
from ..services.closed_loop_service import (
    assess_session,
    closed_loop_overview,
    governance_metrics,
    session_timeline,
)
from ..services.session_control import (
    action_public,
    control_summary,
    kill_switch_overview,
    lock_session,
    release_session,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/closed-loop", tags=["closed-loop"])


def _authorize_if_present(request: Request, db: Session, settings: Settings) -> None:
    if (request.headers.get("authorization") or "").strip() or (request.headers.get("x-api-key") or "").strip():
        authorize_request(request, db, settings)


def _control_payload(db: Session, session_id: str) -> dict:
    summary = control_summary(db, session_id)
    return {
        "session_id": session_id,
        "active_lock": session_lock_public(summary["active_lock"]) if summary["active_lock"] else None,
        "locks": [session_lock_public(row) for row in summary["locks"]],
        "kill_switch_actions": [action_public(row) for row in summary["kill_switch_actions"]],
    }


@router.get("/overview")
def overview(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    data = closed_loop_overview(db)
    data["kill_switch"] = kill_switch_overview(db)
    data["settings"] = {
        "tool_gate_observe_mode": settings.tool_gate_observe_mode,
        "dlp_enabled": settings.dlp_enabled,
        "sandbox_admission_gate_enabled": settings.sandbox_admission_gate_enabled,
        "kill_switch_enabled": settings.kill_switch_enabled,
        "kill_switch_action": settings.kill_switch_action,
    }
    return data


@router.get("/metrics")
def metrics(db: Session = Depends(get_db)):
    return governance_metrics(db)


@router.get("/sessions/{session_id}/risk")
def session_risk(session_id: str, db: Session = Depends(get_db)):
    return assess_session(db, session_id)


@router.get("/sessions/{session_id}/timeline")
def session_timeline_view(session_id: str, db: Session = Depends(get_db)):
    return session_timeline(db, session_id)


@router.get("/sessions/{session_id}/control")
def session_control(session_id: str, db: Session = Depends(get_db)):
    return _control_payload(db, session_id)


@router.post("/sessions/{session_id}/revoke")
def revoke_session(session_id: str, payload: SessionRevokeIn, db: Session = Depends(get_db)):
    lock = lock_session(
        db,
        session_id,
        status=payload.status,
        source="manual",
        reason=payload.reason or "Session revoked from the console.",
    )
    db.commit()
    return _control_payload(db, session_id) | {"lock": session_lock_public(lock)}


@router.post("/sessions/{session_id}/release")
def release_session_view(session_id: str, db: Session = Depends(get_db)):
    released = release_session(db, session_id)
    db.commit()
    return _control_payload(db, session_id) | {"released": released}


@router.get("/kill-switch/actions")
def list_kill_switch_actions(
    session_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    query = select(KillSwitchAction).order_by(KillSwitchAction.created_at.desc()).limit(limit)
    if session_id:
        query = query.where(KillSwitchAction.session_id == session_id)
    rows = list(db.scalars(query))
    return {"items": [action_public(row) for row in rows], "summary": kill_switch_overview(db)}


@router.get("/experiments")
def list_experiments(
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    rows = list(db.scalars(select(BoundaryExperiment).order_by(BoundaryExperiment.created_at.desc()).limit(limit)))
    return {"items": [boundary_experiment_public(row) for row in rows]}


@router.get("/experiments/{experiment_id}")
def get_experiment(experiment_id: str, db: Session = Depends(get_db)):
    row = db.get(BoundaryExperiment, experiment_id)
    if not row:
        raise HTTPException(status_code=404, detail="Boundary experiment not found")
    return boundary_experiment_public(row)


@router.post("/experiments", status_code=201)
def create_experiment(
    payload: BoundaryExperimentIn,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorize_if_present(request, db, settings)
    try:
        row = create_boundary_experiment(
            db,
            name=payload.name,
            mode=payload.mode,
            baseline_label=payload.baseline_label,
            hardened_label=payload.hardened_label,
            probes=payload.probes,
            created_by=payload.created_by,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    db.refresh(row)
    return boundary_experiment_public(row)


@router.post("/experiments/simulate", status_code=201)
def simulate_experiment(
    name: str | None = None,
    db: Session = Depends(get_db),
):
    row = create_simulated_experiment(db, name=name or "", created_by="console")
    db.commit()
    db.refresh(row)
    return boundary_experiment_public(row)
