from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import EvaluatorCalibrationRun, EvaluatorDefinition, EvaluatorRevision
from ..schemas import EvaluatorCalibrationIn, EvaluatorCreate, EvaluatorRevisionIn
from ..services.evaluator_service import (
    EvaluatorGovernanceError,
    EvaluatorNotFound,
    calibration_history,
    calibration_run_public,
    create_evaluator_revision,
    evaluator_public,
    evaluator_revision_for,
    evaluator_snapshot,
    judge_output_schema,
    record_calibration_run,
    register_evaluator,
)
from .deps import get_db

router = APIRouter(prefix="/api/evaluators", tags=["evaluators"])


def _revision_public(revision: EvaluatorRevision) -> dict:
    return {
        "id": revision.id,
        "evaluator_id": revision.evaluator_id,
        "revision": revision.revision,
        "status": revision.status,
        "revision_label": revision.revision_label,
        "content_hash": revision.content_hash,
        "created_by": revision.created_by,
        "created_at": revision.created_at.isoformat() if revision.created_at else None,
        "frozen_at": revision.frozen_at.isoformat() if revision.frozen_at else None,
        "system_prompt": revision.system_prompt,
        "rubric": revision.rubric or [],
        "output_schema": revision.output_schema or {},
        "model": revision.model,
        "provider_id": revision.provider_id,
        "temperature": revision.temperature,
        "input_mapping": revision.input_mapping or {},
        "calibration": revision.calibration or {},
    }


@router.get("")
def list_evaluators(
    kind: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    query = select(EvaluatorDefinition).order_by(EvaluatorDefinition.created_at.desc())
    if kind:
        query = query.where(EvaluatorDefinition.kind == kind)
    definitions = list(db.scalars(query))
    items = []
    for definition in definitions:
        revision = db.get(EvaluatorRevision, definition.current_revision_id) if definition.current_revision_id else None
        items.append(evaluator_public(definition, revision))
    return {"items": items, "contract": evaluator_snapshot()}


@router.post("", status_code=201)
def create_evaluator(payload: EvaluatorCreate, db: Session = Depends(get_db)):
    try:
        definition = register_evaluator(
            db,
            name=payload.name,
            kind=payload.kind,
            description=payload.description,
            application_id=payload.application_id,
            created_by=payload.created_by,
        )
    except EvaluatorGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    revision = None
    if payload.rubric or payload.system_prompt or payload.model:
        try:
            revision = create_evaluator_revision(
                db,
                definition,
                system_prompt=payload.system_prompt,
                rubric=payload.rubric,
                output_schema=payload.output_schema
                or (judge_output_schema() if definition.kind == "llm_judge" else {}),
                model=payload.model,
                provider_id=payload.provider_id,
                temperature=payload.temperature,
                input_mapping=payload.input_mapping,
                calibration=payload.calibration,
                revision_label=payload.revision_label,
                created_by=payload.created_by,
            )
        except EvaluatorGovernanceError as exc:
            db.rollback()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return evaluator_public(definition, revision)


@router.get("/{evaluator_id}")
def get_evaluator(evaluator_id: str, db: Session = Depends(get_db)):
    definition = db.get(EvaluatorDefinition, evaluator_id)
    if definition is None:
        raise HTTPException(status_code=404, detail="Evaluator not found")
    revisions = list(
        db.scalars(
            select(EvaluatorRevision)
            .where(EvaluatorRevision.evaluator_id == evaluator_id)
            .order_by(EvaluatorRevision.revision.asc())
        )
    )
    current = db.get(EvaluatorRevision, definition.current_revision_id) if definition.current_revision_id else None
    data = evaluator_public(definition, current)
    data["revisions"] = [_revision_public(item) for item in revisions]
    data["contract"] = evaluator_snapshot()
    return data


@router.get("/{evaluator_id}/revisions")
def list_evaluator_revisions(evaluator_id: str, db: Session = Depends(get_db)):
    definition = db.get(EvaluatorDefinition, evaluator_id)
    if definition is None:
        raise HTTPException(status_code=404, detail="Evaluator not found")
    revisions = list(
        db.scalars(
            select(EvaluatorRevision)
            .where(EvaluatorRevision.evaluator_id == evaluator_id)
            .order_by(EvaluatorRevision.revision.asc())
        )
    )
    return {"items": [_revision_public(item) for item in revisions]}


@router.post("/{evaluator_id}/revisions", status_code=201)
def create_revision(evaluator_id: str, payload: EvaluatorRevisionIn, db: Session = Depends(get_db)):
    definition = db.get(EvaluatorDefinition, evaluator_id)
    if definition is None:
        raise HTTPException(status_code=404, detail="Evaluator not found")
    try:
        revision = create_evaluator_revision(
            db,
            definition,
            system_prompt=payload.system_prompt,
            rubric=payload.rubric,
            output_schema=payload.output_schema,
            model=payload.model,
            provider_id=payload.provider_id,
            temperature=payload.temperature,
            input_mapping=payload.input_mapping,
            calibration=payload.calibration,
            revision_label=payload.revision_label,
            created_by=payload.created_by,
        )
    except EvaluatorGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return _revision_public(revision)


@router.post("/{evaluator_id}/calibration-runs", status_code=201)
def create_calibration_run(evaluator_id: str, payload: EvaluatorCalibrationIn, db: Session = Depends(get_db)):
    definition = db.get(EvaluatorDefinition, evaluator_id)
    if definition is None:
        raise HTTPException(status_code=404, detail="Evaluator not found")
    try:
        revision = evaluator_revision_for(db, evaluator_id, payload.revision_id)
    except EvaluatorNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    row = record_calibration_run(
        db,
        definition,
        revision,
        samples=payload.samples,
        evaluator_revision=payload.evaluator_revision,
        min_samples=payload.min_samples,
        agreement_threshold=payload.agreement_threshold,
        created_by=payload.created_by,
    )
    db.commit()
    return calibration_run_public(row)


@router.get("/{evaluator_id}/calibration-runs")
def list_calibration_runs(evaluator_id: str, db: Session = Depends(get_db)):
    definition = db.get(EvaluatorDefinition, evaluator_id)
    if definition is None:
        raise HTTPException(status_code=404, detail="Evaluator not found")
    rows = calibration_history(db, evaluator_id)
    return {
        "items": [calibration_run_public(item) for item in rows],
        "count": len(rows),
    }


@router.get("/{evaluator_id}/calibration-runs/{run_id}")
def get_calibration_run(evaluator_id: str, run_id: str, db: Session = Depends(get_db)):
    row = db.get(EvaluatorCalibrationRun, run_id)
    if row is None or row.evaluator_id != evaluator_id:
        raise HTTPException(status_code=404, detail="Calibration run not found")
    return calibration_run_public(row)
