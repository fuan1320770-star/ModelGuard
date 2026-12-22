from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import EvalDataset, EvalRun
from ..schemas import BenchmarkImportIn, DatasetCreate, FailureEvolveIn
from ..serializers import dataset_public
from ..services.eval_service import evolve_dataset_from_failure, parse_benchmark_items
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
        cases=cases,
    )
    db.add(dataset)
    db.commit()
    return dataset_public(dataset)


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
    db.delete(dataset)
    db.commit()
    return {"deleted": dataset_id}
