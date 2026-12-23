from __future__ import annotations

import copy

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import AssetEvalBinding, DatasetCaseReview, DatasetRevision, EvalDataset, EvalRun
from ..schemas import (
    BenchmarkImportIn,
    DatasetCaseReviewIn,
    DatasetCreate,
    DatasetImportTracesIn,
    DatasetRevisionCreate,
    DatasetRevisionFreezeIn,
    DatasetRevisionRetireIn,
    FailureEvolveIn,
)
from ..serializers import dataset_public
from ..services.dataset_governance import (
    DatasetGovernanceError,
    DatasetGovernanceNotFound,
    approved_revision,
    create_revision,
    current_revision,
    freeze_revision,
    get_revision,
    import_traces_as_cases,
    retire_revision,
    review_case,
    revision_public,
)
from ..services.eval_service import evolve_dataset_from_failure, parse_benchmark_items
from ..services.golden_dataset import anchor_case_ids, anchor_trend, revision_report
from .deps import get_db

router = APIRouter(prefix="/api/datasets", tags=["datasets"])


@router.get("")
def list_datasets(db: Session = Depends(get_db)):
    datasets = list(db.scalars(select(EvalDataset).order_by(EvalDataset.created_at)))
    return {"items": [dataset_public(item, with_cases=False) for item in datasets]}


@router.post("", status_code=201)
def create_dataset(payload: DatasetCreate, db: Session = Depends(get_db)):
    normalized = []
    for index, case in enumerate(payload.cases):
        # Keep omitted keys omitted: a missing expected_skills label is "unlabeled", not a
        # negative example, and explicit [] is the only way to say "must not trigger".
        item = case.model_dump(exclude_unset=True)
        item["id"] = item.get("id") or f"case-{index + 1}"
        normalized.append(item)
    dataset = EvalDataset(
        id=new_id("evd"),
        name=payload.name,
        description=payload.description,
        version=payload.version,
        kind=payload.kind,
        dataset_role=payload.dataset_role,
        source_kind=payload.source_kind,
        cases=normalized,
    )
    db.add(dataset)
    db.flush()
    try:
        create_revision(
            db,
            dataset,
            normalized,
            origin="manual",
            status="draft",
            created_by="api",
        )
    except DatasetGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return dataset_public(dataset)


@router.post("/import-benchmark", status_code=201)
def import_benchmark(payload: BenchmarkImportIn, db: Session = Depends(get_db)):
    try:
        cases = parse_benchmark_items(payload.benchmark, payload.payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    dataset = EvalDataset(
        id=new_id("evd"),
        name=payload.name,
        description=payload.description or f"Imported {payload.benchmark} benchmark ({len(cases)} cases).",
        version="v1",
        kind="benchmark",
        dataset_role=payload.dataset_role,
        source_kind=payload.source_kind,
        cases=[],
    )
    db.add(dataset)
    db.flush()
    try:
        create_revision(
            db,
            dataset,
            cases,
            origin=f"benchmark:{payload.benchmark}",
            status="draft",
            created_by="api",
            source_extra={"benchmark": payload.benchmark},
        )
    except DatasetGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return dataset_public(dataset)


@router.post("/import-traces", status_code=201)
def import_traces(payload: DatasetImportTracesIn, db: Session = Depends(get_db)):
    if payload.dataset_id:
        dataset = db.get(EvalDataset, payload.dataset_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="Dataset not found")
    else:
        name = (payload.dataset_name or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail="dataset_id or dataset_name is required")
        dataset = EvalDataset(
            id=new_id("evd"),
            name=name[:160],
            description=payload.description or "Candidate cases imported from authorized traces.",
            version="v1",
            kind="agent",
            dataset_role="replay_candidate",
            source_kind=payload.source_kind,
            cases=[],
        )
        db.add(dataset)
        db.flush()
    try:
        revision, result = import_traces_as_cases(
            db,
            dataset,
            trace_ids=payload.trace_ids,
            session_id=payload.session_id,
            created_by=payload.created_by,
            source_kind=payload.source_kind,
        )
    except DatasetGovernanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {
        "dataset": dataset_public(dataset, with_cases=False),
        "revision": revision_public(revision, with_cases=False) if revision else None,
        "import": result,
    }


@router.post("/evolve-from-failure", status_code=201)
def evolve_from_failure(payload: FailureEvolveIn, db: Session = Depends(get_db)):
    try:
        dataset, case, duplicate = evolve_dataset_from_failure(
            db,
            dataset_id=payload.dataset_id,
            dataset_name=payload.dataset_name,
            trace_id=payload.trace_id,
            session_id=payload.session_id,
            case_name=payload.case_name,
            expected=payload.expected,
            extra_forbidden=payload.extra_forbidden,
            required_steps=payload.required_steps,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {
        "dataset": dataset_public(dataset),
        "case": case,
        "idempotent_replay": duplicate,
    }


@router.get("/{dataset_id}/revisions")
def list_revisions(dataset_id: str, db: Session = Depends(get_db)):
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    revisions = list(
        db.scalars(
            select(DatasetRevision)
            .where(DatasetRevision.dataset_id == dataset_id)
            .order_by(DatasetRevision.revision.desc())
        )
    )
    return {
        "items": [revision_public(revision) for revision in revisions],
        "current_revision_id": dataset.current_revision_id,
        "approved_revision_id": dataset.approved_revision_id,
    }


@router.post("/{dataset_id}/revisions", status_code=201)
def create_dataset_revision(dataset_id: str, payload: DatasetRevisionCreate, db: Session = Depends(get_db)):
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    if payload.cases is None:
        base = approved_revision(db, dataset) or current_revision(db, dataset)
        cases = copy.deepcopy((base.cases if base is not None else dataset.cases) or [])
    else:
        cases = payload.cases
    try:
        revision = create_revision(
            db,
            dataset,
            cases,
            origin=payload.origin,
            status="draft",
            created_by=payload.created_by or "api",
            source_extra=payload.source_summary,
        )
    except DatasetGovernanceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return revision_public(revision, with_cases=True)


@router.get("/{dataset_id}/revisions/{revision_id}")
def get_dataset_revision(dataset_id: str, revision_id: str, db: Session = Depends(get_db)):
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        revision = get_revision(db, dataset, revision_id)
    except DatasetGovernanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    reviews = list(
        db.scalars(
            select(DatasetCaseReview)
            .where(DatasetCaseReview.dataset_revision_id == revision.id)
            .order_by(DatasetCaseReview.case_id)
        )
    )
    body = revision_public(revision, with_cases=True)
    body["reviews"] = [
        {
            "id": review.id,
            "case_id": review.case_id,
            "reviewer": review.reviewer,
            "status": review.status,
            "note": review.note,
            "evidence": review.evidence or {},
            "review_rule_version": review.review_rule_version,
        }
        for review in reviews
    ]
    return body


@router.get("/{dataset_id}/revisions/{revision_id}/report")
def get_dataset_revision_report(dataset_id: str, revision_id: str, db: Session = Depends(get_db)):
    """G.3 audit report: provenance registry, review ledger, sample coverage and Golden readiness."""
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        revision = get_revision(db, dataset, revision_id)
    except DatasetGovernanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return revision_report(db, dataset, revision)


@router.get("/{dataset_id}/anchor-trend")
def get_dataset_anchor_trend(
    dataset_id: str,
    case_ids: str | None = None,
    limit: int = 20,
    db: Session = Depends(get_db),
):
    """Trend of fixed anchor cases across recent completed runs (drift signal)."""
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    if case_ids:
        selected = [item.strip() for item in case_ids.split(",") if item.strip()]
    else:
        revision = approved_revision(db, dataset) or current_revision(db, dataset)
        selected = anchor_case_ids(dataset, revision)
    return anchor_trend(db, dataset, selected, limit=max(1, min(int(limit), 100)))


@router.post("/{dataset_id}/revisions/{revision_id}/review", status_code=201)
def review_dataset_case(
    dataset_id: str,
    revision_id: str,
    payload: DatasetCaseReviewIn,
    db: Session = Depends(get_db),
):
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        revision = get_revision(db, dataset, revision_id)
        review = review_case(
            db,
            revision,
            case_id=payload.case_id,
            reviewer=payload.reviewer,
            status=payload.status,
            note=payload.note,
            evidence=payload.evidence,
            rule_version=payload.review_rule_version,
        )
    except DatasetGovernanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetGovernanceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    return {
        "review": {
            "id": review.id,
            "case_id": review.case_id,
            "reviewer": review.reviewer,
            "status": review.status,
        },
        "revision": revision_public(revision, with_cases=False),
    }


@router.post("/{dataset_id}/revisions/{revision_id}/freeze")
def freeze_dataset_revision(
    dataset_id: str,
    revision_id: str,
    payload: DatasetRevisionFreezeIn,
    db: Session = Depends(get_db),
):
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        revision = get_revision(db, dataset, revision_id)
        freeze_revision(db, dataset, revision, frozen_by=payload.frozen_by)
    except DatasetGovernanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DatasetGovernanceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    return {
        "revision": revision_public(revision, with_cases=False),
        "dataset": dataset_public(dataset, with_cases=False),
    }


@router.post("/{dataset_id}/revisions/{revision_id}/retire")
def retire_dataset_revision(
    dataset_id: str,
    revision_id: str,
    payload: DatasetRevisionRetireIn,
    db: Session = Depends(get_db),
):
    dataset = db.get(EvalDataset, dataset_id)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        revision = get_revision(db, dataset, revision_id)
        retire_revision(db, dataset, revision, reason=payload.reason)
    except DatasetGovernanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    db.commit()
    return {
        "revision": revision_public(revision, with_cases=False),
        "dataset": dataset_public(dataset, with_cases=False),
    }


@router.get("/{dataset_id}")
def get_dataset(dataset_id: str, db: Session = Depends(get_db)):
    dataset = db.get(EvalDataset, dataset_id)
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return dataset_public(dataset)


@router.delete("/{dataset_id}")
def delete_dataset(dataset_id: str, db: Session = Depends(get_db)):
    dataset = db.get(EvalDataset, dataset_id)
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    runs = db.scalar(select(func.count()).select_from(EvalRun).where(EvalRun.dataset_id == dataset_id))
    if runs:
        raise HTTPException(
            status_code=409,
            detail=f"Dataset is referenced by {runs} evaluation run(s) and cannot be deleted",
        )
    bindings = db.scalar(
        select(func.count()).select_from(AssetEvalBinding).where(AssetEvalBinding.dataset_id == dataset_id)
    )
    if bindings:
        raise HTTPException(
            status_code=409,
            detail=f"Dataset is referenced by {bindings} asset evaluation binding(s) and cannot be deleted",
        )
    db.delete(dataset)
    db.commit()
    return {"deleted": dataset_id}
