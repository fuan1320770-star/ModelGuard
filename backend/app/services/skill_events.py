from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import PromptAsset, PromptVersion, SkillEvent, Trace, utcnow

EVENT_STAGES = (
    "selection_started",
    "selection_finished",
    "selected",
    "resolved",
    "loaded",
    "executed",
    "completed",
)
EVENT_STATUSES = ("success", "failed", "skipped")
EVENT_MODES = ("autonomous", "forced")


class SkillEventValidationError(ValueError):
    pass


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def validate_skill_event(db: Session, workspace_id: str, event: dict[str, Any]) -> dict[str, Any]:
    """Validate one skill event and resolve its asset/version/trace associations."""
    stage = _clean(event.get("event_stage"))
    if stage not in EVENT_STAGES:
        raise SkillEventValidationError(f"event_stage must be one of {', '.join(EVENT_STAGES)}")
    status = _clean(event.get("status")) or "success"
    if status not in EVENT_STATUSES:
        raise SkillEventValidationError(f"status must be one of {', '.join(EVENT_STATUSES)}")
    mode = _clean(event.get("mode")) or "autonomous"
    if mode not in EVENT_MODES:
        raise SkillEventValidationError(f"mode must be one of {', '.join(EVENT_MODES)}")

    idempotency_key = _clean(event.get("idempotency_key"))
    if not idempotency_key:
        raise SkillEventValidationError("idempotency_key is required")
    session_id = _clean(event.get("session_id"))
    if not session_id:
        raise SkillEventValidationError("session_id is required")

    token_overhead = int(event.get("token_overhead") or 0)
    if token_overhead < 0:
        raise SkillEventValidationError("token_overhead must be >= 0")
    detail = event.get("detail") or {}
    if not isinstance(detail, dict):
        raise SkillEventValidationError("detail must be a JSON object")

    trace_id = _clean(event.get("trace_id"))
    if trace_id:
        trace = db.get(Trace, trace_id)
        if not trace or trace.workspace_id != workspace_id:
            raise SkillEventValidationError(f"trace_id '{trace_id}' was not found in workspace '{workspace_id}'")

    asset_id = _clean(event.get("asset_id"))
    version_id = _clean(event.get("version_id"))
    if version_id:
        version = db.get(PromptVersion, version_id)
        if not version:
            raise SkillEventValidationError(f"version_id '{version_id}' was not found")
        asset = db.get(PromptAsset, version.asset_id)
        if not asset or asset.workspace_id != workspace_id:
            raise SkillEventValidationError(f"version_id '{version_id}' does not belong to workspace '{workspace_id}'")
        if asset.asset_type != "skill":
            raise SkillEventValidationError(f"version_id '{version_id}' is not a skill version")
        if asset_id and asset_id != asset.id:
            raise SkillEventValidationError(f"version_id '{version_id}' does not belong to asset '{asset_id}'")
        asset_id = asset.id
    elif asset_id:
        asset = db.get(PromptAsset, asset_id)
        if not asset or asset.workspace_id != workspace_id:
            raise SkillEventValidationError(f"asset_id '{asset_id}' was not found in workspace '{workspace_id}'")
        if asset.asset_type != "skill":
            raise SkillEventValidationError(f"asset_id '{asset_id}' is not a skill asset")

    if stage == "selection_finished":
        if not isinstance(detail.get("candidates"), list):
            raise SkillEventValidationError("selection_finished detail must include a candidates list")
        if not isinstance(detail.get("selected"), list):
            raise SkillEventValidationError("selection_finished detail must include a selected list")

    return {
        "workspace_id": workspace_id,
        "session_id": session_id,
        "task_id": _clean(event.get("task_id")),
        "opportunity_id": _clean(event.get("opportunity_id")),
        "eval_run_id": _clean(event.get("eval_run_id")),
        "case_id": _clean(event.get("case_id")),
        "trial_id": _clean(event.get("trial_id")),
        "trace_id": trace_id,
        "call_id": _clean(event.get("call_id")),
        "asset_id": asset_id,
        "version_id": version_id,
        "event_stage": stage,
        "status": status,
        "mode": mode,
        "token_overhead": token_overhead,
        "detail": detail,
        "idempotency_key": idempotency_key[:120],
    }


def _existing_by_key(db: Session, workspace_id: str, idempotency_key: str) -> SkillEvent | None:
    return db.scalar(
        select(SkillEvent).where(
            SkillEvent.workspace_id == workspace_id,
            SkillEvent.idempotency_key == idempotency_key,
        )
    )


def ingest_skill_events(
    db: Session,
    workspace_id: str,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate and idempotently persist a batch of externally reported skill events."""
    normalized = [validate_skill_event(db, workspace_id, event) for event in events]
    results: list[dict[str, Any]] = []
    batch_ids: dict[str, str] = {}
    ingested = 0
    duplicates = 0
    batch_time = utcnow()
    for offset, item in enumerate(normalized):
        key = item["idempotency_key"]
        existing = _existing_by_key(db, workspace_id, key)
        if existing is not None:
            duplicates += 1
            results.append({"id": existing.id, "idempotency_key": key, "duplicate": True})
            continue
        if key in batch_ids:
            duplicates += 1
            results.append({"id": batch_ids[key], "idempotency_key": key, "duplicate": True})
            continue
        event_id = new_id("ske")
        # Keep batch order stable even when the OS clock has coarse resolution:
        # created_at alone can collide, and random ids must not decide event order.
        row = SkillEvent(id=event_id, created_at=batch_time + timedelta(microseconds=offset), **item)
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            existing = _existing_by_key(db, workspace_id, key)
            duplicates += 1
            results.append({"id": existing.id if existing else None, "idempotency_key": key, "duplicate": True})
            continue
        batch_ids[key] = event_id
        ingested += 1
        results.append({"id": event_id, "idempotency_key": key, "duplicate": False})
    db.commit()
    return {
        "received": len(events),
        "ingested": ingested,
        "duplicates": duplicates,
        "events": results,
    }


def record_skill_event(
    db: Session,
    *,
    workspace_id: str = "ws_default",
    idempotency_key: str,
    event_stage: str,
    session_id: str,
    mode: str = "autonomous",
    status: str = "success",
    task_id: str | None = None,
    opportunity_id: str | None = None,
    eval_run_id: str | None = None,
    case_id: str | None = None,
    trial_id: str | None = None,
    trace_id: str | None = None,
    call_id: str | None = None,
    asset_id: str | None = None,
    version_id: str | None = None,
    token_overhead: int = 0,
    detail: dict[str, Any] | None = None,
) -> tuple[SkillEvent, bool]:
    """Internal idempotent event writer used by the evaluation executor."""
    existing = _existing_by_key(db, workspace_id, idempotency_key[:120])
    if existing is not None:
        return existing, False
    row = SkillEvent(
        id=new_id("ske"),
        workspace_id=workspace_id,
        session_id=session_id,
        task_id=task_id,
        opportunity_id=opportunity_id,
        eval_run_id=eval_run_id,
        case_id=case_id,
        trial_id=trial_id,
        trace_id=trace_id,
        call_id=call_id,
        asset_id=asset_id,
        version_id=version_id,
        event_stage=event_stage,
        status=status,
        mode=mode,
        token_overhead=max(0, int(token_overhead or 0)),
        detail=detail or {},
        idempotency_key=idempotency_key[:120],
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row, True


def list_skill_events(
    db: Session,
    *,
    workspace_id: str = "ws_default",
    eval_run_id: str | None = None,
    opportunity_id: str | None = None,
    asset_id: str | None = None,
    event_stage: str | None = None,
    session_id: str | None = None,
    limit: int = 200,
) -> list[SkillEvent]:
    query = select(SkillEvent).where(SkillEvent.workspace_id == workspace_id)
    if eval_run_id:
        query = query.where(SkillEvent.eval_run_id == eval_run_id)
    if opportunity_id:
        query = query.where(SkillEvent.opportunity_id == opportunity_id)
    if asset_id:
        query = query.where(SkillEvent.asset_id == asset_id)
    if event_stage:
        query = query.where(SkillEvent.event_stage == event_stage)
    if session_id:
        query = query.where(SkillEvent.session_id == session_id)
    query = query.order_by(SkillEvent.created_at.asc(), SkillEvent.id.asc()).limit(max(1, min(1000, limit)))
    return list(db.scalars(query))
