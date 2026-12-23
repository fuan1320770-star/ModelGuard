from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import PromptAsset, PromptVersion, ReleasePolicy, ReleasePolicyRevision, ShadowExperiment, TaskFeedback
from ..schemas import (
    PromptShadowExperimentIn,
    ReleasePolicyCreate,
    ReleasePolicyRevisionCreate,
    TaskFeedbackIn,
    TaskOutcomeIn,
)
from ..services.rbac import request_context
from ..services.task_outcome import (
    SHADOW_STATUSES,
    TaskOutcomeError,
    canary_stage_gate,
    create_policy_revision,
    create_release_policy,
    create_shadow_experiment,
    feedback_public,
    outcome_public,
    policy_public,
    policy_revision_public,
    record_feedback,
    resolve_release_policy,
    run_shadow_experiment,
    shadow_public,
    task_outcome_stats,
    trust_for_actor,
    upsert_outcome,
)
from .deps import get_db

router = APIRouter(prefix="/api", tags=["task-quality"])


def _context(request: Request):
    return request_context(request)


@router.post("/task-outcomes", status_code=201)
def record_task_outcome(
    payload: TaskOutcomeIn,
    request: Request,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    """Ingest one verified business task outcome (task-level, deduplicated by task_id)."""
    context = _context(request)
    trust = payload.trust_level or trust_for_actor(
        context.user_id, authenticated=context.authenticated, source=payload.source
    )
    try:
        row, created = upsert_outcome(
            db,
            workspace_id=workspace_id,
            task_id=payload.task_id,
            label_status=payload.label_status,
            trust_level=trust,
            actor=payload.labeler or context.user_id or "",
            source=payload.source,
            session_id=payload.session_id,
            trace_ids=payload.trace_ids,
            evidence=payload.evidence,
            asset_id=payload.asset_id,
            version_id=payload.version_id,
            experiment_id=payload.experiment_id,
            variant=payload.variant,
            app=payload.app,
            user_id=payload.user_id,
            model=payload.model,
            occurred_at=payload.occurred_at,
        )
    except TaskOutcomeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {"outcome": outcome_public(row), "created": created}


@router.get("/task-outcomes")
def list_task_outcomes(
    asset_id: str | None = None,
    experiment_id: str | None = None,
    label_status: str | None = None,
    trust_level: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    from ..models import TaskOutcome

    query = select(TaskOutcome).where(TaskOutcome.workspace_id == workspace_id)
    if asset_id:
        query = query.where(TaskOutcome.asset_id == asset_id)
    if experiment_id:
        query = query.where(TaskOutcome.experiment_id == experiment_id)
    if label_status:
        query = query.where(TaskOutcome.label_status == label_status)
    if trust_level:
        query = query.where(TaskOutcome.trust_level == trust_level)
    rows = list(db.scalars(query.order_by(TaskOutcome.created_at.desc()).limit(limit)))
    return {"items": [outcome_public(row) for row in rows]}


@router.get("/task-outcomes/{outcome_id}")
def get_task_outcome(outcome_id: str, db: Session = Depends(get_db)):
    from ..models import TaskOutcome

    row = db.get(TaskOutcome, outcome_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Task outcome not found")
    return outcome_public(row)


@router.post("/task-feedback", status_code=201)
def ingest_task_feedback(
    payload: TaskFeedbackIn,
    request: Request,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    """Receive authorised explicit user feedback or business result events for a task."""
    context = _context(request)
    try:
        row, created = record_feedback(
            db,
            workspace_id=workspace_id,
            task_id=payload.task_id,
            feedback_type=payload.feedback_type,
            signal=payload.signal,
            authenticated_actor=context.user_id or payload.labeler,
            authenticated=context.authenticated,
            source=payload.source,
            label_status=payload.label_status,
            content=payload.content,
            evidence_refs=payload.evidence_refs,
            session_id=payload.session_id,
            asset_id=payload.asset_id,
            version_id=payload.version_id,
            app=payload.app,
            user_id=payload.user_id,
            idempotency_key=payload.idempotency_key,
            occurred_at=payload.occurred_at,
        )
    except TaskOutcomeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {"feedback": feedback_public(row), "created": created}


@router.get("/task-feedback")
def list_task_feedback(
    task_id: str | None = None,
    asset_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    query = select(TaskFeedback).where(TaskFeedback.workspace_id == workspace_id)
    if task_id:
        query = query.where(TaskFeedback.task_id == task_id)
    if asset_id:
        query = query.where(TaskFeedback.asset_id == asset_id)
    rows = list(db.scalars(query.order_by(TaskFeedback.created_at.desc()).limit(limit)))
    return {"items": [feedback_public(row) for row in rows]}


@router.get("/prompts/{asset_id}/task-quality")
def task_quality(
    asset_id: str,
    experiment_id: str | None = None,
    version_id: str | None = None,
    db: Session = Depends(get_db),
):
    asset = db.get(PromptAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Prompt asset not found")
    return task_outcome_stats(db, asset=asset, experiment_id=experiment_id, version_id=version_id)


@router.get("/prompts/{asset_id}/canary-stage")
def canary_stage(
    asset_id: str,
    requested_percent: int = Query(default=100, ge=1, le=100),
    policy_id: str | None = None,
    policy_name: str | None = None,
    db: Session = Depends(get_db),
):
    """Validate a canary expansion stage against a frozen release policy and task labels."""
    asset = db.get(PromptAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Prompt asset not found")
    revision = resolve_release_policy(db, workspace_id=asset.workspace_id, policy_id=policy_id, policy_name=policy_name)
    if revision is None:
        raise HTTPException(status_code=404, detail="Release policy not found")
    stats = task_outcome_stats(db, asset=asset, experiment_id=asset.current_experiment_id)
    policy = policy_revision_public(revision)
    return canary_stage_gate(stats, policy, requested_percent=requested_percent)


@router.post("/release-policies", status_code=201)
def create_policy(
    payload: ReleasePolicyCreate,
    request: Request,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
):
    context = _context(request)
    try:
        policy = create_release_policy(
            db,
            workspace_id=workspace_id,
            name=payload.name,
            description=payload.description,
            created_by=payload.created_by or context.user_id or "api",
        )
        revision = None
        if payload.auto_revision:
            revision = create_policy_revision(
                db,
                policy,
                environment=payload.environment,
                application_id=payload.application_id,
                dataset_roles=payload.dataset_roles,
                min_independent_tasks=payload.min_independent_tasks,
                min_pass_rate=payload.min_pass_rate,
                min_quality_samples=payload.min_quality_samples,
                observation_minutes=payload.observation_minutes,
                canary_stages=payload.canary_stages,
                stage_min_samples=payload.stage_min_samples,
                config=payload.config,
                created_by=payload.created_by or context.user_id or "api",
                frozen_by=payload.frozen_by or context.user_id or "",
                freeze=payload.freeze,
            )
    except TaskOutcomeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return policy_public(policy, revision)


@router.get("/release-policies")
def list_policies(workspace_id: str = "ws_default", db: Session = Depends(get_db)):
    policies = list(db.scalars(select(ReleasePolicy).where(ReleasePolicy.workspace_id == workspace_id)))
    items = []
    for policy in policies:
        revision = db.get(ReleasePolicyRevision, policy.current_revision_id) if policy.current_revision_id else None
        items.append(policy_public(policy, revision))
    return {"items": items}


@router.get("/release-policies/{policy_id}")
def get_policy(policy_id: str, db: Session = Depends(get_db)):
    policy = db.get(ReleasePolicy, policy_id)
    if policy is None:
        raise HTTPException(status_code=404, detail="Release policy not found")
    revision = db.get(ReleasePolicyRevision, policy.current_revision_id) if policy.current_revision_id else None
    return policy_public(policy, revision)


@router.post("/release-policies/{policy_id}/revisions", status_code=201)
def create_policy_revision_endpoint(
    policy_id: str,
    payload: ReleasePolicyRevisionCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    context = _context(request)
    policy = db.get(ReleasePolicy, policy_id)
    if policy is None:
        raise HTTPException(status_code=404, detail="Release policy not found")
    try:
        revision = create_policy_revision(
            db,
            policy,
            environment=payload.environment,
            application_id=payload.application_id,
            dataset_roles=payload.dataset_roles,
            min_independent_tasks=payload.min_independent_tasks,
            min_pass_rate=payload.min_pass_rate,
            min_quality_samples=payload.min_quality_samples,
            observation_minutes=payload.observation_minutes,
            canary_stages=payload.canary_stages,
            stage_min_samples=payload.stage_min_samples,
            config=payload.config,
            created_by=payload.created_by or context.user_id or "api",
            frozen_by=payload.frozen_by or context.user_id or "",
            freeze=payload.freeze,
        )
    except TaskOutcomeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return policy_revision_public(revision)


@router.get("/release-policies/{policy_id}/revisions")
def list_policy_revisions(policy_id: str, db: Session = Depends(get_db)):
    policy = db.get(ReleasePolicy, policy_id)
    if policy is None:
        raise HTTPException(status_code=404, detail="Release policy not found")
    revisions = list(
        db.scalars(
            select(ReleasePolicyRevision)
            .where(ReleasePolicyRevision.policy_id == policy_id)
            .order_by(ReleasePolicyRevision.revision.desc())
        )
    )
    return {"items": [policy_revision_public(revision) for revision in revisions]}


@router.post("/prompts/{asset_id}/shadow-experiments", status_code=201)
def create_shadow(
    asset_id: str,
    payload: PromptShadowExperimentIn,
    request: Request,
    db: Session = Depends(get_db),
):
    context = _context(request)
    asset = db.get(PromptAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Prompt asset not found")
    candidate = db.get(PromptVersion, payload.candidate_version_id)
    if candidate is None or candidate.asset_id != asset.id:
        raise HTTPException(status_code=404, detail="Candidate version not found for this asset")
    dataset = None
    if payload.dataset_id:
        from ..models import EvalDataset

        dataset = db.get(EvalDataset, payload.dataset_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        shadow = create_shadow_experiment(
            db,
            asset=asset,
            candidate_version=candidate,
            dataset=dataset,
            provider_id=payload.provider_id,
            model=payload.model,
            sampling=payload.sampling,
            config=payload.config,
            created_by=payload.created_by or context.user_id or "api",
            name=payload.name,
        )
    except TaskOutcomeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return shadow_public(shadow)


@router.get("/prompts/{asset_id}/shadow-experiments")
def list_shadow(asset_id: str, db: Session = Depends(get_db)):
    rows = list(
        db.scalars(
            select(ShadowExperiment)
            .where(ShadowExperiment.asset_id == asset_id)
            .order_by(ShadowExperiment.created_at.desc())
        )
    )
    return {"items": [shadow_public(row) for row in rows]}


@router.get("/prompt-shadow-experiments/{shadow_id}")
def get_shadow(shadow_id: str, db: Session = Depends(get_db)):
    shadow = db.get(ShadowExperiment, shadow_id)
    if shadow is None:
        raise HTTPException(status_code=404, detail="Shadow experiment not found")
    return shadow_public(shadow)


@router.post("/prompt-shadow-experiments/{shadow_id}/run", status_code=202)
def run_shadow(
    shadow_id: str,
    db: Session = Depends(get_db),
):
    shadow = db.get(ShadowExperiment, shadow_id)
    if shadow is None:
        raise HTTPException(status_code=404, detail="Shadow experiment not found")
    if shadow.status not in ("draft", *SHADOW_STATUSES):
        raise HTTPException(status_code=409, detail=f"Shadow experiment status {shadow.status} cannot be run")
    try:
        run_shadow_experiment(db, shadow, trials=int((shadow.sampling or {}).get("trials") or 1))
    except TaskOutcomeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return shadow_public(shadow)


@router.post("/prompt-shadow-experiments/{shadow_id}/reject", status_code=200)
def reject_shadow(shadow_id: str, reason: str = "", db: Session = Depends(get_db)):
    shadow = db.get(ShadowExperiment, shadow_id)
    if shadow is None:
        raise HTTPException(status_code=404, detail="Shadow experiment not found")
    shadow.status = "rejected"
    shadow.error = reason[:4000] or shadow.error
    shadow.finished_at = shadow.finished_at or None
    db.commit()
    return shadow_public(shadow)


__all__ = ["router"]
