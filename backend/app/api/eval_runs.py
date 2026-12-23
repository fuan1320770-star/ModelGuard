from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..ids import new_id
from ..models import EvalDataset, EvalResult, EvalRun, EvalTrialResult, Job, Provider, utcnow
from ..schemas import EvalHumanReviewIn, EvalRunCreate
from ..serializers import dataset_public, eval_result_public, eval_run_public, eval_trial_result_public
from ..services.eval_service import review_eval_result
from ..services.golden_dataset import per_task_report
from ..services.jobs import cancel_job, enqueue_job, run_job_inline
from ..services.scoring_contract import SCORING_CONTRACT_VERSION
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/eval-runs", tags=["evaluations"])


@router.get("")
def list_runs(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    runs = list(db.scalars(select(EvalRun).order_by(EvalRun.created_at.desc()).limit(limit)))
    datasets = {dataset.id: dataset.name for dataset in db.scalars(select(EvalDataset))}
    return {"items": [eval_run_public(run, dataset_name=datasets.get(run.dataset_id)) for run in runs]}


@router.post("", status_code=202)
def create_run(
    payload: EvalRunCreate,
    background: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    dataset = db.get(EvalDataset, payload.dataset_id)
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    provider = db.get(Provider, payload.provider_id)
    if not provider or not provider.enabled:
        raise HTTPException(status_code=404, detail="Provider not found or disabled")
    if not payload.model.strip():
        raise HTTPException(status_code=422, detail="model is required")

    judge_provider_id = payload.judge_provider_id
    if payload.judge_mode in ("llm", "hybrid") and judge_provider_id:
        judge_provider = db.get(Provider, judge_provider_id)
        if not judge_provider or not judge_provider.enabled:
            raise HTTPException(status_code=404, detail="Judge provider not found or disabled")

    run = EvalRun(
        id=new_id("evx"),
        dataset_id=dataset.id,
        provider_id=provider.id,
        provider_name=provider.name,
        model=payload.model.strip(),
        judge_mode=payload.judge_mode,
        judge_model=(payload.judge_model or payload.model).strip() if payload.judge_mode in ("llm", "hybrid") else None,
        judge_provider_id=judge_provider_id if payload.judge_mode in ("llm", "hybrid") else None,
        status="pending",
        total_cases=len(dataset.cases or []),
        trials=payload.trials,
        scoring_version=SCORING_CONTRACT_VERSION,
    )
    db.add(run)
    job = enqueue_job(db, "eval_run", {"run_id": run.id}, max_attempts=settings.worker_job_max_attempts)
    run.job_id = job.id
    db.commit()

    if settings.embedded_worker_enabled:
        background.add_task(run_job_inline, job.id, request.app.state.session_factory, settings)
    return eval_run_public(run, dataset_name=dataset.name)


@router.get("/{run_id}")
def get_run(run_id: str, db: Session = Depends(get_db)):
    run = db.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Evaluation run not found")
    dataset = db.get(EvalDataset, run.dataset_id)
    results = list(db.scalars(select(EvalResult).where(EvalResult.run_id == run_id).order_by(EvalResult.case_id)))
    trial_rows = list(
        db.scalars(
            select(EvalTrialResult)
            .where(EvalTrialResult.run_id == run_id)
            .order_by(EvalTrialResult.case_id, EvalTrialResult.trial_index)
        )
    )
    data = eval_run_public(run, dataset_name=dataset.name if dataset else None)
    data["dataset"] = dataset_public(dataset) if dataset else None
    data["results"] = [eval_result_public(result) for result in results]
    data["trial_details"] = [eval_trial_result_public(row) for row in trial_rows]
    return data


@router.get("/{run_id}/task-report")
def get_run_task_report(run_id: str, db: Session = Depends(get_db)):
    """G.3 per-task acceptance report: Verdict, reasons, failed assertions and evidence per case."""
    run = db.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Evaluation run not found")
    return per_task_report(db, run)


@router.get("/{run_id}/compare/{other_id}")
def compare_runs(run_id: str, other_id: str, db: Session = Depends(get_db)):
    left = db.get(EvalRun, run_id)
    right = db.get(EvalRun, other_id)
    if not left or not right:
        raise HTTPException(status_code=404, detail="Evaluation run not found")
    if left.dataset_id != right.dataset_id:
        raise HTTPException(status_code=400, detail="Runs must use the same dataset to compare")
    dataset = db.get(EvalDataset, left.dataset_id)
    left_results = {item.case_id: item for item in db.scalars(select(EvalResult).where(EvalResult.run_id == run_id))}
    right_results = {item.case_id: item for item in db.scalars(select(EvalResult).where(EvalResult.run_id == other_id))}
    cases = []
    for case_id in sorted(set(left_results) | set(right_results)):
        a = left_results.get(case_id)
        b = right_results.get(case_id)
        a_score = a.score if a else 0.0
        b_score = b.score if b else 0.0
        winner = "tie"
        if a_score > b_score + 0.001:
            winner = "left"
        elif b_score > a_score + 0.001:
            winner = "right"
        cases.append(
            {
                "case_id": case_id,
                "name": (a.case_name if a else b.case_name if b else case_id),
                "input": (a.input if a else b.input if b else ""),
                "expected": (a.expected if a else b.expected if b else ""),
                "left": {
                    "output": a.output if a else "",
                    "score": a_score,
                    "passed": a.passed if a else False,
                    "scores": a.scores if a else {},
                    "trace_id": a.trace_id if a else None,
                },
                "right": {
                    "output": b.output if b else "",
                    "score": b_score,
                    "passed": b.passed if b else False,
                    "scores": b.scores if b else {},
                    "trace_id": b.trace_id if b else None,
                },
                "winner": winner,
            }
        )
    left_wins = sum(1 for case in cases if case["winner"] == "left")
    right_wins = sum(1 for case in cases if case["winner"] == "right")
    return {
        "left": eval_run_public(left),
        "right": eval_run_public(right),
        "dataset": dataset_public(dataset) if dataset else None,
        "left_wins": left_wins,
        "right_wins": right_wins,
        "ties": len(cases) - left_wins - right_wins,
        "cases": cases,
    }


@router.post("/{run_id}/results/{result_id}/review")
def human_review_result(
    run_id: str,
    result_id: str,
    payload: EvalHumanReviewIn,
    db: Session = Depends(get_db),
):
    try:
        result = review_eval_result(db, run_id, result_id, verdict=payload.verdict, note=payload.note)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return eval_result_public(result)


@router.post("/{run_id}/cancel")
def cancel_run(run_id: str, db: Session = Depends(get_db)):
    run = db.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Evaluation run not found")
    if not run.job_id:
        raise HTTPException(status_code=400, detail="Evaluation run is not backed by a job")
    job = db.get(Job, run.job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in ("succeeded", "failed"):
        raise HTTPException(status_code=409, detail=f"Evaluation run already finished ({run.status})")
    cancel_job(db, job.id)
    db.refresh(run)
    dataset = db.get(EvalDataset, run.dataset_id)
    return eval_run_public(run, dataset_name=dataset.name if dataset else None)


@router.delete("/{run_id}")
def delete_run(run_id: str, db: Session = Depends(get_db)):
    run = db.get(EvalRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Evaluation run not found")
    if run.job_id:
        job = db.get(Job, run.job_id)
        if job is not None and job.status == "running":
            raise HTTPException(status_code=409, detail="Evaluation run is executing; cancel it first")
        if job is not None and job.status == "pending":
            job.status = "cancelled"
            job.finished_at = utcnow()
    for row in db.scalars(select(EvalTrialResult).where(EvalTrialResult.run_id == run_id)):
        db.delete(row)
    for result in db.scalars(select(EvalResult).where(EvalResult.run_id == run_id)):
        db.delete(result)
    db.delete(run)
    db.commit()
    return {"deleted": run_id}
