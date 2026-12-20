from __future__ import annotations

import secrets

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import EvalRun, EvalTrialResult, PromptExperiment
from ..serializers import gate_report_public, prompt_experiment_public
from ..services.gate_service import (
    GateReportError,
    GateReportNotFound,
    GateReportNotReady,
    GateValidationError,
    get_or_create_gate_report,
)
from ..services.prompt_experiments import (
    ExperimentConflictError,
    ExperimentNotFoundError,
    retry_prompt_experiment,
    run_experiment,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/prompt-experiments", tags=["prompts"])


def _require_admin_key(request: Request, settings: Settings = Depends(get_runtime_settings)) -> None:
    expected = settings.prompt_admin_key.strip()
    if not expected:
        return
    provided = request.headers.get("x-modelguard-admin-key") or ""
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid or missing X-ModelGuard-Admin-Key")


def _arm_progress(db: Session, experiment: PromptExperiment) -> dict[str, dict[str, object]]:
    snapshot = experiment.experiment_snapshot if isinstance(experiment.experiment_snapshot, dict) else {}
    case_count = len((snapshot.get("dataset") or {}).get("cases") or [])
    trials = max(1, int(experiment.trials or 1))
    expected = case_count * trials
    progress: dict[str, dict[str, object]] = {}
    for key, info in (experiment.arm_runs or {}).items():
        run_id = info.get("run_id") if isinstance(info, dict) else None
        rows = list(db.scalars(select(EvalTrialResult).where(EvalTrialResult.run_id == run_id))) if run_id else []
        per_case: dict[str, int] = {}
        for row in rows:
            per_case[row.case_id] = per_case.get(row.case_id, 0) + 1
        completed_cases = sum(1 for count in per_case.values() if count >= trials)
        progress[key] = {
            "case_count": case_count,
            "trials": trials,
            "expected_trials": expected,
            "stored_trials": len(rows),
            "missing_trials": max(0, expected - len(rows)),
            "completed_cases": completed_cases,
            "status": info.get("status") if isinstance(info, dict) else None,
        }
    return progress


def _experiment_detail(
    db: Session,
    experiment: PromptExperiment,
    *,
    include_snapshot: bool,
) -> dict[str, object]:
    runs: dict[str, EvalRun] = {}
    for info in (experiment.arm_runs or {}).values():
        run_id = info.get("run_id") if isinstance(info, dict) else None
        if run_id:
            run = db.get(EvalRun, run_id)
            if run is not None:
                runs[run_id] = run
    return prompt_experiment_public(
        experiment,
        runs=runs,
        arm_progress=_arm_progress(db, experiment),
        include_snapshot=include_snapshot,
    )


@router.get("")
def list_experiments(
    asset_id: str | None = None,
    status: str | None = None,
    workspace_id: str = "ws_default",
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    stmt = select(PromptExperiment).where(PromptExperiment.workspace_id == workspace_id)
    if asset_id:
        stmt = stmt.where(PromptExperiment.asset_id == asset_id)
    if status:
        stmt = stmt.where(PromptExperiment.status == status)
    experiments = list(
        db.scalars(stmt.order_by(PromptExperiment.created_at.desc(), PromptExperiment.id.desc()).limit(limit))
    )
    return {
        "items": [_experiment_detail(db, experiment, include_snapshot=False) for experiment in experiments],
    }


@router.get("/{experiment_id}")
def get_experiment(experiment_id: str, db: Session = Depends(get_db)):
    experiment = db.get(PromptExperiment, experiment_id)
    if experiment is None:
        raise HTTPException(status_code=404, detail="Prompt experiment not found")
    return _experiment_detail(db, experiment, include_snapshot=True)


@router.get("/{experiment_id}/gate-report")
def get_gate_report(
    experiment_id: str,
    created_by: str = "",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    experiment = db.get(PromptExperiment, experiment_id)
    if experiment is None:
        raise HTTPException(status_code=404, detail="Prompt experiment not found")
    try:
        report = get_or_create_gate_report(
            db,
            experiment.id,
            settings=settings,
            workspace_id=experiment.workspace_id,
            created_by=created_by or experiment.created_by or "",
        )
    except GateReportNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (GateReportNotReady, GateValidationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GateReportError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    db.refresh(report)
    return gate_report_public(report)


@router.post("/{experiment_id}/retry", status_code=202)
def retry_experiment(
    experiment_id: str,
    background: BackgroundTasks,
    request: Request,
    workspace_id: str = "ws_default",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
    _: None = Depends(_require_admin_key),
):
    try:
        experiment = retry_prompt_experiment(db, experiment_id, workspace_id=workspace_id)
    except ExperimentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ExperimentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    db.refresh(experiment)
    background.add_task(run_experiment, experiment.id, request.app.state.session_factory, settings)
    return _experiment_detail(db, experiment, include_snapshot=False)
