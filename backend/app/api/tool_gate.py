from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..gateway import authorize_request
from ..ids import new_id
from ..models import ToolApproval, ToolDecision, ToolExecution, ToolPolicy, ToolPolicyRevision
from ..schemas import (
    PolicyRevisionRestoreIn,
    ToolApprovalActionIn,
    ToolApprovalClaimIn,
    ToolCheckIn,
    ToolExecutionIn,
    ToolPolicyIn,
    ToolPolicyUpdate,
)
from ..serializers import (
    tool_approval_public,
    tool_decision_public,
    tool_execution_public,
    tool_policy_public,
    tool_policy_revision_public,
)
from ..services.notifications import kick_dispatchers
from ..services.tool_execution import ApprovalNotApproved, claim_approval_token, report_tool_execution
from ..services.tool_policy import (
    ApprovalConflict,
    ApprovalNotFound,
    _workspace_id_for,
    apply_tool_profile,
    decide_tool_approval,
    evaluate_tool_call,
    expire_overdue_approvals,
    list_policy_revisions,
    list_tool_profiles,
    record_policy_revision,
    restore_policy_revision,
    tool_gate_overview,
    validate_conditions,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/tool-gate", tags=["tool-gate"])
approvals_router = APIRouter(prefix="/api/tool-approvals", tags=["tool-approvals"])


def _authorize_if_present(request: Request, db: Session, settings: Settings) -> None:
    """Console checks are localhost-only; agent / CLI checks authenticate with a gateway key."""
    if (request.headers.get("authorization") or "").strip() or (request.headers.get("x-api-key") or "").strip():
        authorize_request(request, db, settings)


def _approval_status_map(db: Session, rows: list[ToolDecision]) -> dict[str, str]:
    ids = {row.approval_id for row in rows if row.approval_id}
    if not ids:
        return {}
    return {
        approval.id: approval.status for approval in db.scalars(select(ToolApproval).where(ToolApproval.id.in_(ids)))
    }


@router.get("/policies")
def list_policies(db: Session = Depends(get_db)):
    rows = list(db.scalars(select(ToolPolicy).order_by(ToolPolicy.priority.desc(), ToolPolicy.created_at.asc())))
    return {"items": [tool_policy_public(policy) for policy in rows]}


@router.post("/policies", status_code=201)
def create_policy(payload: ToolPolicyIn, db: Session = Depends(get_db)):
    data = payload.model_dump()
    try:
        validate_conditions(data["conditions"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    policy = ToolPolicy(id=new_id("tpl"), **data)
    db.add(policy)
    db.flush()
    record_policy_revision(
        db,
        action="create",
        policy_id=policy.id,
        change_note=f"created policy {policy.name}",
        workspace_id=policy.workspace_id,
    )
    db.commit()
    db.refresh(policy)
    return tool_policy_public(policy)


@router.put("/policies/{policy_id}")
def update_policy(policy_id: str, payload: ToolPolicyUpdate, db: Session = Depends(get_db)):
    policy = db.get(ToolPolicy, policy_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Tool policy not found")
    data = payload.model_dump(exclude_unset=True)
    if data.get("conditions") is not None:
        try:
            validate_conditions(data["conditions"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    for key, value in data.items():
        if value is None:
            continue
        setattr(policy, key, value)
    db.flush()
    record_policy_revision(
        db,
        action="update",
        policy_id=policy.id,
        change_note=f"updated policy {policy.name}",
        workspace_id=policy.workspace_id,
    )
    db.commit()
    db.refresh(policy)
    return tool_policy_public(policy)


@router.delete("/policies/{policy_id}")
def delete_policy(policy_id: str, db: Session = Depends(get_db)):
    policy = db.get(ToolPolicy, policy_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Tool policy not found")
    workspace = policy.workspace_id
    name = policy.name
    db.delete(policy)
    db.flush()
    record_policy_revision(
        db,
        action="delete",
        policy_id=policy_id,
        change_note=f"deleted policy {name}",
        workspace_id=workspace,
    )
    db.commit()
    return {"deleted": policy_id}


@router.get("/policy-revisions")
def get_policy_revisions(
    workspace_id: str = "ws_default",
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    rows = list_policy_revisions(db, workspace_id=workspace_id, limit=limit)
    return {"items": [tool_policy_revision_public(row) for row in rows]}


@router.get("/policy-revisions/{revision_id}")
def get_policy_revision(revision_id: str, db: Session = Depends(get_db)):
    row = db.get(ToolPolicyRevision, revision_id)
    if not row:
        raise HTTPException(status_code=404, detail="Tool policy revision not found")
    return tool_policy_revision_public(row, with_policies=True)


@router.post("/policy-revisions/{revision_id}/restore")
def restore_policy(revision_id: str, payload: PolicyRevisionRestoreIn | None = None, db: Session = Depends(get_db)):
    payload = payload or PolicyRevisionRestoreIn()
    try:
        restored, removed_ids, revision = restore_policy_revision(
            db, revision_id, operator=payload.operator, note=payload.note
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    db.commit()
    return {
        "policies": [tool_policy_public(policy) for policy in restored],
        "removed_policy_ids": removed_ids,
        "revision": tool_policy_revision_public(revision),
    }


@router.post("/check")
def check_tool_call(
    payload: ToolCheckIn,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorize_if_present(request, db, settings)
    tool_name = payload.tool.strip()
    if not tool_name:
        raise HTTPException(status_code=422, detail="Field 'tool' must not be blank")
    idem_key = payload.idempotency_key or (request.headers.get("idempotency-key") or "").strip() or None
    result = evaluate_tool_call(
        request.app.state.session_factory,
        db,
        settings,
        tool_name=tool_name,
        arguments=payload.arguments,
        session_id=payload.session_id,
        agent=payload.agent,
        trace_id=payload.trace_id,
        source="check",
        call_id=payload.call_id,
        idempotency_key=idem_key,
        permission_profile=payload.permission_profile,
        allowed_tools=payload.allowed_tools,
        declared_tools=payload.declared_tools,
        approval_id=payload.approval_id,
        execution_token=payload.execution_token,
    )
    db.commit()
    if result.event_published:
        kick_dispatchers()
    approval = db.get(ToolApproval, result.approval_id) if result.approval_id else None
    return {
        "decision_id": result.decision_id,
        "decision": result.decision,
        "allowed": result.decision == "allow",
        "requires_approval": result.decision == "require_approval",
        "reason": result.reason,
        "severity": result.severity,
        "idempotent_replay": result.idempotent_replay,
        "arguments_fingerprint": result.arguments_fingerprint,
        "permission_profile": result.permission_profile,
        "policy": {"id": result.policy_id, "name": result.policy_name} if result.policy_id else None,
        "approval": tool_approval_public(approval) if approval else None,
        "arguments_hash": result.arguments_hash,
        "enforced": result.enforced,
        "observed": not result.enforced,
        "observed_action": result.observed_action,
        "session_locked": result.session_locked,
    }


@router.get("/profiles")
def list_profiles():
    return {"items": list_tool_profiles()}


@router.post("/profiles/{profile_id}/apply", status_code=201)
def apply_profile(profile_id: str, db: Session = Depends(get_db)):
    try:
        policies = apply_tool_profile(db, profile_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown tool profile: {profile_id}") from exc
    workspace = policies[0].workspace_id if policies else _workspace_id_for(db)
    revision = record_policy_revision(
        db,
        action="profile",
        profile_id=profile_id,
        change_note=f"applied tool profile {profile_id}",
        workspace_id=workspace,
    )
    db.commit()
    return {
        "profile_id": profile_id,
        "policies": [tool_policy_public(policy) for policy in policies],
        "revision": tool_policy_revision_public(revision),
    }


@router.get("/executions")
def list_executions(
    session_id: str | None = None,
    tool: str | None = None,
    status: str | None = None,
    verification: str | None = None,
    bypassed: bool | None = None,
    call_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    query = select(ToolExecution).order_by(ToolExecution.created_at.desc()).limit(limit)
    if session_id:
        query = query.where(ToolExecution.session_id == session_id)
    if tool:
        query = query.where(ToolExecution.tool_name == tool)
    if status:
        query = query.where(ToolExecution.status == status)
    if verification:
        query = query.where(ToolExecution.verification == verification)
    if bypassed is not None:
        query = query.where(ToolExecution.bypassed.is_(bypassed))
    if call_id:
        query = query.where(or_(ToolExecution.tool_call_id == call_id, ToolExecution.call_id == call_id))
    rows = list(db.scalars(query))
    return {"items": [tool_execution_public(row) for row in rows]}


@router.get("/executions/{execution_id}")
def get_execution(execution_id: str, db: Session = Depends(get_db)):
    row = db.get(ToolExecution, execution_id)
    if not row:
        raise HTTPException(status_code=404, detail="Tool execution not found")
    return tool_execution_public(row)


@router.post("/executions")
def create_execution(
    payload: ToolExecutionIn,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    _authorize_if_present(request, db, settings)
    tool_name = payload.tool.strip()
    if not tool_name:
        raise HTTPException(status_code=422, detail="Field 'tool' must not be blank")
    idem_key = payload.idempotency_key or (request.headers.get("idempotency-key") or "").strip() or None
    result = report_tool_execution(
        request.app.state.session_factory,
        db,
        settings,
        tool_name=tool_name,
        arguments=payload.arguments,
        session_id=payload.session_id,
        agent=payload.agent,
        trace_id=payload.trace_id,
        call_id=payload.call_id,
        decision_id=payload.decision_id,
        approval_id=payload.approval_id,
        execution_token=payload.execution_token,
        idempotency_key=idem_key,
        status=payload.status,
        exit_code=payload.exit_code,
        duration_ms=payload.duration_ms,
        result_summary=payload.result_summary,
        output=payload.output,
        error=payload.error,
        started_at=payload.started_at,
        finished_at=payload.finished_at,
        source=payload.source,
        phase=payload.phase,
    )
    db.commit()
    if result["policy_bypassed"] or result["anomalies"]:
        kick_dispatchers()
    return result


@router.get("/decisions")
def list_decisions(
    decision: str | None = None,
    session_id: str | None = None,
    tool: str | None = None,
    source: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    if expire_overdue_approvals(db):
        db.commit()
    query = select(ToolDecision).order_by(ToolDecision.created_at.desc()).limit(limit)
    if decision:
        query = query.where(ToolDecision.decision == decision)
    if session_id:
        query = query.where(ToolDecision.session_id == session_id)
    if tool:
        query = query.where(ToolDecision.tool_name == tool)
    if source:
        query = query.where(ToolDecision.source == source)
    rows = list(db.scalars(query))
    status_map = _approval_status_map(db, rows)
    return {"items": [tool_decision_public(row, approval_status=status_map.get(row.approval_id)) for row in rows]}


@router.get("/overview")
def overview(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    stats = tool_gate_overview(db, settings)
    recent = list(db.scalars(select(ToolDecision).order_by(ToolDecision.created_at.desc()).limit(10)))
    status_map = _approval_status_map(db, recent)
    pending = list(
        db.scalars(
            select(ToolApproval)
            .where(ToolApproval.status == "pending")
            .order_by(ToolApproval.requested_at.desc())
            .limit(10)
        )
    )
    return {
        **stats,
        "recent_decisions": [
            tool_decision_public(row, approval_status=status_map.get(row.approval_id)) for row in recent
        ],
        "pending_approvals": [tool_approval_public(row) for row in pending],
    }


@approvals_router.get("")
def list_approvals(
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    if expire_overdue_approvals(db):
        db.commit()
    query = select(ToolApproval).order_by(ToolApproval.requested_at.desc()).limit(limit)
    if status:
        query = query.where(ToolApproval.status == status)
    rows = list(db.scalars(query))
    return {"items": [tool_approval_public(row) for row in rows]}


@approvals_router.get("/{approval_id}")
def get_approval(approval_id: str, db: Session = Depends(get_db)):
    if expire_overdue_approvals(db):
        db.commit()
    approval = db.get(ToolApproval, approval_id)
    if not approval:
        raise HTTPException(status_code=404, detail="Tool approval not found")
    return tool_approval_public(approval)


def _decide(
    approval_id: str,
    payload: ToolApprovalActionIn | None,
    *,
    approve: bool,
    db: Session,
) -> dict[str, Any]:
    try:
        approval = decide_tool_approval(
            db,
            approval_id,
            approve=approve,
            decided_by=payload.decided_by if payload else None,
            note=payload.note if payload else None,
        )
    except ApprovalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ApprovalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return tool_approval_public(approval)


@approvals_router.post("/{approval_id}/approve")
def approve_tool_call(
    approval_id: str,
    payload: ToolApprovalActionIn | None = None,
    db: Session = Depends(get_db),
):
    return _decide(approval_id, payload, approve=True, db=db)


@approvals_router.post("/{approval_id}/deny")
def deny_tool_call(
    approval_id: str,
    payload: ToolApprovalActionIn | None = None,
    db: Session = Depends(get_db),
):
    return _decide(approval_id, payload, approve=False, db=db)


@approvals_router.post("/{approval_id}/claim")
def claim_tool_approval(
    approval_id: str,
    payload: ToolApprovalClaimIn,
    db: Session = Depends(get_db),
):
    try:
        token = claim_approval_token(
            db,
            approval_id,
            tool_name=payload.tool,
            arguments=payload.arguments,
            session_id=payload.session_id,
            agent=payload.agent,
        )
    except ApprovalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ApprovalNotApproved as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ApprovalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    return token
