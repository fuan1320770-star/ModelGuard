from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..schemas import SkillEventsIn
from ..serializers import skill_event_public
from ..services.skill_events import (
    SkillEventValidationError,
    ingest_skill_events,
    list_skill_events,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/skill-events", tags=["skill-events"])


@router.post("", status_code=201)
def create_skill_events(
    payload: SkillEventsIn,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    key = authorize_request(request, db, settings)
    workspace_id = key.workspace_id if key is not None else (payload.workspace_id or "ws_default")
    events = [event.model_dump() for event in payload.events]
    try:
        result = ingest_skill_events(db, workspace_id, events)
    except SkillEventValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result["workspace_id"] = workspace_id
    return result


@router.get("")
def get_skill_events(
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
    eval_run_id: str | None = None,
    opportunity_id: str | None = None,
    asset_id: str | None = None,
    event_stage: str | None = None,
    session_id: str | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    key = authorize_request(request, db, settings)
    workspace_id = key.workspace_id if key is not None else "ws_default"
    events = list_skill_events(
        db,
        workspace_id=workspace_id,
        eval_run_id=eval_run_id,
        opportunity_id=opportunity_id,
        asset_id=asset_id,
        event_stage=event_stage,
        session_id=session_id,
        limit=limit,
    )
    return {"items": [skill_event_public(event) for event in events], "total": len(events)}
