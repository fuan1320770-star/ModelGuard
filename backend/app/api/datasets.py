from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import EvalDataset, EvalRun
from ..schemas import DatasetCreate
from ..serializers import dataset_public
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
        item = case.model_dump()
        item["id"] = item.get("id") or f"case-{index + 1}"
        normalized.append(item)
    dataset = EvalDataset(
        id=new_id("evd"),
        name=payload.name,
        description=payload.description,
        cases=normalized,
    )
    db.add(dataset)
    db.commit()
    return dataset_public(dataset)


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
