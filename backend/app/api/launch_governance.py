from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import KnowledgeEntry, PilotObservation, PromptAsset
from ..schemas import (
    KnowledgeEntryIn,
    KnowledgeReviewIn,
    PilotObservationCreate,
    PilotObservationEvaluateIn,
)
from ..services.launch_governance import (
    LaunchGovernanceError,
    create_knowledge_entry,
    create_pilot_observation,
    evaluate_pilot_observation,
    failure_loop_report,
    knowledge_public,
    pilot_public,
    retire_knowledge_entry,
    review_knowledge_entry,
)
from ..services.rbac import request_context
from .deps import get_db

router = APIRouter(prefix="/api", tags=["launch-governance"])


@router.post("/knowledge-entries", status_code=201)
def create_knowledge(
    payload: KnowledgeEntryIn,
    request: Request,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    context = request_context(request)
    try:
        entry = create_knowledge_entry(
            db,
            workspace_id=workspace_id,
            entry_key=payload.entry_key,
            title=payload.title,
            content=payload.content,
            category=payload.category,
            application_id=payload.application_id,
            asset_id=payload.asset_id,
            tool=payload.tool,
            applicability=payload.applicability,
            source_refs=payload.source_refs,
            trust_level=payload.trust_level,
            created_by=payload.created_by or context.user_id or "api",
        )
    except LaunchGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return knowledge_public(entry)


@router.get("/knowledge-entries")
def list_knowledge(
    entry_key: str | None = None,
    status: str | None = None,
    application_id: str | None = None,
    asset_id: str | None = None,
    category: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    query = select(KnowledgeEntry).where(KnowledgeEntry.workspace_id == workspace_id)
    if entry_key:
        query = query.where(KnowledgeEntry.entry_key == entry_key)
    if status:
        query = query.where(KnowledgeEntry.status == status)
    if application_id:
        query = query.where(KnowledgeEntry.application_id == application_id)
    if asset_id:
        query = query.where(KnowledgeEntry.asset_id == asset_id)
    if category:
        query = query.where(KnowledgeEntry.category == category)
    rows = list(db.scalars(query.order_by(KnowledgeEntry.created_at.desc()).limit(limit)))
    return {"items": [knowledge_public(row) for row in rows]}


@router.get("/knowledge-entries/{entry_id}")
def get_knowledge(entry_id: str, db: Session = Depends(get_db)):
    entry = db.get(KnowledgeEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Knowledge entry not found")
    return knowledge_public(entry)


@router.post("/knowledge-entries/{entry_id}/review")
def review_knowledge(
    entry_id: str,
    payload: KnowledgeReviewIn,
    request: Request,
    db: Session = Depends(get_db),
):
    entry = db.get(KnowledgeEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Knowledge entry not found")
    context = request_context(request)
    try:
        updated = review_knowledge_entry(
            db,
            entry,
            reviewer=payload.reviewer or context.user_id or "",
            publish=payload.publish,
            note=payload.note,
        )
    except LaunchGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return knowledge_public(updated)


@router.post("/knowledge-entries/{entry_id}/retire")
def retire_knowledge(entry_id: str, payload: dict | None = None, db: Session = Depends(get_db)):
    entry = db.get(KnowledgeEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Knowledge entry not found")
    reason = str((payload or {}).get("reason") or "")
    retire_knowledge_entry(db, entry, reason=reason)
    db.commit()
    return knowledge_public(entry)


@router.post("/pilot-observations", status_code=201)
def create_pilot(
    payload: PilotObservationCreate,
    request: Request,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    context = request_context(request)
    try:
        observation = create_pilot_observation(
            db,
            workspace_id=workspace_id,
            application_id=payload.application_id,
            asset_id=payload.asset_id,
            experiment_id=payload.experiment_id,
            stage=payload.stage,
            slo=payload.slo,
            window_start=payload.window_start,
            window_end=payload.window_end,
            notes=payload.notes,
            created_by=payload.created_by or context.user_id or "api",
        )
    except LaunchGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return pilot_public(observation)


@router.get("/pilot-observations")
def list_pilots(
    application_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    query = select(PilotObservation).where(PilotObservation.workspace_id == workspace_id)
    if application_id:
        query = query.where(PilotObservation.application_id == application_id)
    rows = list(db.scalars(query.order_by(PilotObservation.created_at.desc()).limit(limit)))
    return {"items": [pilot_public(row) for row in rows]}


@router.get("/pilot-observations/{observation_id}")
def get_pilot(observation_id: str, db: Session = Depends(get_db)):
    observation = db.get(PilotObservation, observation_id)
    if observation is None:
        raise HTTPException(status_code=404, detail="Pilot observation not found")
    return pilot_public(observation)


@router.post("/pilot-observations/{observation_id}/evaluate")
def evaluate_pilot(
    observation_id: str,
    payload: PilotObservationEvaluateIn,
    db: Session = Depends(get_db),
):
    observation = db.get(PilotObservation, observation_id)
    if observation is None:
        raise HTTPException(status_code=404, detail="Pilot observation not found")
    updated = evaluate_pilot_observation(
        db,
        observation,
        min_pass_rate=payload.min_pass_rate,
        min_usable_tasks=payload.min_usable_tasks,
    )
    db.commit()
    return pilot_public(updated)


@router.get("/prompts/{asset_id}/failure-loop")
def failure_loop(
    asset_id: str,
    experiment_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Cluster failing trials by reason code into reviewable candidate actions."""
    asset = db.get(PromptAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Prompt asset not found")
    return failure_loop_report(db, asset=asset, experiment_id=experiment_id, limit=limit)
