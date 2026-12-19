"""Tool execution reporting, approval tokens and policy-bypass detection.

Executors and the Pre/PostToolUse hook report real tool executions through
``POST /api/tool-gate/executions``. Each report is verified against the
ToolGate decision:

- arguments must hash-match the decision (and approved request) after path
  normalization, so TOCTOU edits between check and execution are detected;
- approval-gated calls require a claimed, single-use execution token issued by
  ``POST /api/tool-approvals/{id}/claim`` (or the approval token returned when an
  approval is granted) and consumed exactly once;
- sessions revoked by the admission gate or kill switch cannot execute;
- executions without a decision, after a deny, with tampered arguments or with
  an invalid/reused token are recorded as ``policy_bypassed`` findings.

Phases: ``authorize`` verifies before execution and returns ``authorized``;
``report`` (default) records the final status/result.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import ToolApproval, ToolDecision, ToolExecution, utcnow
from ..serializers import tool_execution_public
from .dlp import redact_text
from .notifications import publish_event
from .session_control import active_session_lock
from .tool_policy import (
    ApprovalConflict,
    ApprovalNotFound,
    approval_fingerprint,
    canonical_arguments_hash,
    expire_overdue_approvals,
    normalize_arguments,
    normalize_tool_arguments,
)

EXECUTION_STATUSES = {"started", "succeeded", "failed", "rejected", "blocked", "cancelled", "timeout"}
RELIABLE_EXECUTED_STATUSES = {"succeeded", "failed", "timeout"}
BYPASS_VERIFICATIONS = {
    "unapproved",
    "mismatch",
    "denied",
    "token_missing",
    "token_invalid",
    "token_reused",
    "approval_pending",
    "approval_denied",
    "approval_expired",
    "session_revoked",
}
REJECT_VERIFICATIONS = {
    "mismatch",
    "unapproved",
    "token_missing",
    "token_invalid",
    "token_reused",
    "approval_pending",
    "approval_denied",
    "approval_expired",
    "session_revoked",
    "denied",
}
VIOLATION_TO_ANOMALY = {
    "execution_without_decision": "policy_bypassed:missing_decision",
    "denied_policy_executed": "policy_bypassed:executed_after_deny",
    "approval_missing": "policy_bypassed:unapproved_execution",
    "approval_not_approved": "policy_bypassed:unapproved_execution",
    "approval_arguments_mismatch": "argument_mismatch:tampered_after_approval",
    "decision_approval_mismatch": "argument_mismatch:tampered_after_approval",
    "arguments_changed_after_check": "argument_mismatch:tampered_after_decision",
    "arguments_changed_after_authorize": "argument_mismatch:tampered_after_decision",
    "execution_token_reused": "approval_replay:already_consumed",
    "duplicate_execution": "duplicate_execution:same_call_id",
}


class ApprovalNotApproved(ApprovalConflict):
    pass


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed
    return None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def claim_approval_token(
    db: Session,
    approval_id: str,
    *,
    tool_name: str,
    arguments: Any,
    session_id: str | None = None,
    agent: str | None = None,
) -> dict[str, Any]:
    """Issue the single-use execution token for an approved tool call."""
    expire_overdue_approvals(db)
    approval = db.get(ToolApproval, approval_id)
    if not approval:
        raise ApprovalNotFound("Tool approval not found")
    if approval.status != "approved":
        raise ApprovalNotApproved(f"Approval is not approved (status={approval.status})")
    if approval.execution_token_used_at is not None or approval.consumed_at is not None:
        raise ApprovalConflict("Execution token has already been used")
    if approval.execution_token_hash:
        raise ApprovalConflict("Execution token has already been claimed")

    raw_args = normalize_arguments(arguments)
    normalized = normalize_tool_arguments(raw_args)
    args_hash = canonical_arguments_hash(tool_name.strip(), normalized)
    expected_hash = approval.arguments_hash or canonical_arguments_hash(approval.tool_name, approval.arguments or {})
    if approval.tool_name != tool_name.strip():
        raise ApprovalConflict("Tool name does not match the approved request")
    if args_hash != expected_hash:
        raise ApprovalConflict("Execution arguments do not match the approved request hash")
    lock_session_id = approval.session_id or session_id
    lock = active_session_lock(db, lock_session_id)
    if lock is not None:
        raise ApprovalConflict(f"Session is {lock.status} by {lock.source}; approval token cannot be claimed")

    token = f"mgt_{secrets.token_urlsafe(24)}"
    now = utcnow()
    approval.execution_token_hash = token_hash(token)
    approval.execution_token_issued_at = now
    return {
        "approval_id": approval.id,
        "decision_id": approval.decision_id,
        "session_id": approval.session_id,
        "tool_name": approval.tool_name,
        "arguments_hash": expected_hash,
        "execution_token": token,
        "issued_at": now.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z"),
    }


def _resolve_decision(
    db: Session,
    *,
    decision_id: str | None,
    approval_id: str | None,
    approval: ToolApproval | None,
    call_id: str | None,
    tool_name: str,
    session_id: str | None,
) -> ToolDecision | None:
    if decision_id:
        return db.get(ToolDecision, decision_id)
    if approval is not None and approval.decision_id:
        return db.get(ToolDecision, approval.decision_id)
    if call_id:
        query = (
            select(ToolDecision)
            .where(ToolDecision.call_id == call_id, ToolDecision.tool_name == tool_name[:160])
            .order_by(ToolDecision.created_at.desc())
            .limit(1)
        )
        if session_id:
            query = query.where(ToolDecision.session_id == session_id)
        return db.scalar(query)
    if session_id:
        match = db.scalar(
            select(ToolDecision)
            .where(
                ToolDecision.session_id == session_id,
                ToolDecision.tool_name == tool_name[:160],
            )
            .order_by(ToolDecision.created_at.desc())
            .limit(1)
        )
        if match is not None:
            return match
    return None


def _find_started_execution(
    db: Session,
    *,
    call_id: str | None,
    decision_id: str | None,
    approval_id: str | None,
    tool_name: str,
    session_id: str | None,
) -> ToolExecution | None:
    if call_id:
        query = (
            select(ToolExecution)
            .where(
                ToolExecution.tool_call_id == call_id,
                ToolExecution.tool_name == tool_name[:160],
                ToolExecution.status == "started",
                ToolExecution.executed.is_(True),
            )
            .order_by(ToolExecution.created_at.desc())
            .limit(1)
        )
        if session_id:
            query = query.where(ToolExecution.session_id == session_id)
        row = db.scalar(query)
        if row is not None:
            return row
    if decision_id or approval_id:
        query = select(ToolExecution).where(ToolExecution.status == "started")
        if decision_id:
            query = query.where(ToolExecution.decision_id == decision_id)
        if approval_id:
            query = query.where(ToolExecution.approval_id == approval_id)
        return db.scalar(query.order_by(ToolExecution.created_at.desc()).limit(1))
    return None


def _token_matches(approval: ToolApproval, execution_token: str) -> bool:
    if approval.execution_token_hash:
        return hmac.compare_digest(approval.execution_token_hash, token_hash(execution_token))
    if approval.execution_token:
        return hmac.compare_digest(approval.execution_token, execution_token)
    return False


def _verify(
    db: Session,
    *,
    tool_name: str,
    args_hash: str,
    session_id: str | None,
    agent: str | None,
    decision: ToolDecision | None,
    approval: ToolApproval | None,
    execution_token: str | None,
    call_id: str | None,
    executed: bool,
    existing: ToolExecution | None = None,
) -> dict[str, Any]:
    violations: list[dict[str, Any]] = []
    verification = "verified"
    token_to_consume = False
    resolved_session = session_id or (decision.session_id if decision else None)

    def add(code: str, title: str, description: str, severity: str = "high") -> None:
        violations.append({"code": code, "title": title, "description": description, "severity": severity})

    lock = active_session_lock(db, resolved_session)
    if lock is not None:
        verification = "session_revoked"
        add(
            "session_revoked",
            "Execution in a revoked session",
            f"Session {resolved_session} is {lock.status} by {lock.source}; execution must not run.",
            "critical",
        )
        return {
            "verification": verification,
            "violations": violations,
            "decision": decision,
            "approval": approval,
            "token_valid": False,
            "token_to_consume": False,
        }

    if decision is None:
        verification = "unapproved"
        add(
            "execution_without_decision",
            "Execution without a ToolGate decision",
            f"Tool '{tool_name}' was reported without a matching decision (call_id={call_id}).",
            "critical",
        )
    elif decision.decision == "deny":
        if decision.enforced is False:
            verification = "observed"
        elif executed:
            verification = "denied"
            add(
                "denied_policy_executed",
                "Denied tool call was executed",
                f"Tool '{tool_name}' was denied by policy '{decision.policy_name or 'default deny'}' "
                f"but was reported as executed.",
                "critical",
            )
        else:
            verification = "denied_blocked"
    elif decision.decision == "require_approval":
        if approval is None and decision.approval_id:
            approval = db.get(ToolApproval, decision.approval_id)
        if approval is None:
            verification = "unapproved"
            add(
                "approval_missing",
                "Approval record missing",
                f"Tool '{tool_name}' required approval but no approval record exists.",
                "critical",
            )
        elif approval.status != "approved":
            verification = f"approval_{approval.status}" if approval.status != "pending" else "approval_pending"
            add(
                "approval_not_approved",
                "Approval was not granted",
                f"Approval {approval.id} is {approval.status}; execution is not authorized.",
                "critical",
            )
        else:
            expected_hash = approval.arguments_hash or canonical_arguments_hash(
                approval.tool_name, approval.arguments or {}
            )
            if (decision.arguments_hash and decision.arguments_hash != args_hash) or args_hash != expected_hash:
                verification = "mismatch"
                add(
                    "approval_arguments_mismatch",
                    "Execution arguments differ from the approved request",
                    f"Actual arguments hash {args_hash[:12]}… does not match approved hash {expected_hash[:12]}….",
                    "critical",
                )
            elif existing is not None and existing.arguments_hash == args_hash:
                # Token was already consumed when the execution was authorized.
                token_to_consume = False
                if decision.enforced is False:
                    verification = "observed"
            elif approval.execution_token_used_at is not None:
                verification = "token_reused"
                add(
                    "execution_token_reused",
                    "One-time execution token was reused",
                    f"Approval {approval.id} token was already consumed at {approval.execution_token_used_at}.",
                    "critical",
                )
            elif not execution_token:
                verification = "token_missing"
                add(
                    "execution_token_missing",
                    "Execution token missing",
                    f"Approval {approval.id} requires a single-use execution token.",
                    "high",
                )
            elif not _token_matches(approval, execution_token):
                verification = "token_invalid"
                add(
                    "execution_token_invalid",
                    "Execution token invalid",
                    f"The supplied token does not match approval {approval.id}.",
                    "critical",
                )
            elif (
                approval.arguments_hash
                and decision.arguments_hash
                and decision.arguments_hash != approval.arguments_hash
            ):
                verification = "mismatch"
                add(
                    "decision_approval_mismatch",
                    "Decision and approval argument hashes differ",
                    "The approval hash does not match the original ToolGate decision hash.",
                    "critical",
                )
            else:
                token_to_consume = True
    elif decision.decision == "allow":
        if decision.enforced is False:
            verification = "observed"
        elif decision.arguments_hash and decision.arguments_hash != args_hash:
            verification = "mismatch"
            add(
                "arguments_changed_after_check",
                "Execution arguments changed after policy check",
                f"Actual arguments hash {args_hash[:12]}… differs from decision hash {decision.arguments_hash[:12]}….",
                "critical",
            )

    if call_id:
        prior = list(
            db.scalars(
                select(ToolExecution).where(
                    ToolExecution.tool_call_id == call_id,
                    ToolExecution.executed.is_(True),
                    ToolExecution.status.in_(["started", "succeeded", "failed", "timeout"]),
                )
            )
        )
        prior = [row for row in prior if existing is None or row.id != existing.id]
        if prior:
            add(
                "duplicate_execution",
                "Multiple executions for one tool_call_id",
                f"tool_call_id {call_id} already has {len(prior)} execution record(s) (e.g. {prior[0].id}).",
                "medium",
            )

    return {
        "verification": verification,
        "violations": violations,
        "decision": decision,
        "approval": approval,
        "token_valid": token_to_consume,
        "token_to_consume": token_to_consume,
    }


def _anomaly_codes(violations: list[dict[str, Any]]) -> list[str]:
    codes: list[str] = []
    for item in violations:
        mapped = VIOLATION_TO_ANOMALY.get(str(item.get("code") or ""))
        if mapped and mapped not in codes:
            codes.append(mapped)
    return codes


def _response_for_row(
    row: ToolExecution,
    *,
    phase: str,
    idempotent_replay: bool,
) -> dict[str, Any]:
    verified = row.verification in {"verified", "observed"} and not row.bypassed
    return {
        "execution_id": row.id,
        "execution": tool_execution_public(row),
        "authorized": row.executed and not row.bypassed,
        "verified": verified,
        "policy_bypassed": row.bypassed,
        "verification": row.verification,
        "violations": row.violations or [],
        "anomalies": [],
        "idempotent_replay": idempotent_replay,
        "decision_id": row.decision_id,
        "approval_id": row.approval_id,
        "session_id": row.session_id,
        "redactions": row.redacted_count,
        "redaction_kinds": [],
        "phase": phase,
    }


def report_tool_execution(
    factory: sessionmaker[Session],
    db: Session,
    settings: Settings,
    *,
    tool_name: str,
    arguments: Any = None,
    session_id: str | None = None,
    agent: str | None = None,
    trace_id: str | None = None,
    call_id: str | None = None,
    decision_id: str | None = None,
    approval_id: str | None = None,
    execution_token: str | None = None,
    idempotency_key: str | None = None,
    status: str = "succeeded",
    exit_code: int | None = None,
    duration_ms: int | None = None,
    result_summary: str = "",
    output: str | None = None,
    error: str | None = None,
    started_at: Any = None,
    finished_at: Any = None,
    source: str = "hook",
    phase: str = "report",
    notify: bool = True,
) -> dict[str, Any]:
    tool_name = tool_name.strip()
    clean_idem = (idempotency_key or "").strip()[:160] or None
    if clean_idem:
        existing_idem = db.scalar(select(ToolExecution).where(ToolExecution.idempotency_key == clean_idem).limit(1))
        if existing_idem is not None:
            return _response_for_row(existing_idem, phase=phase, idempotent_replay=True)

    raw_args = normalize_arguments(arguments)
    normalized = normalize_tool_arguments(raw_args, enabled=settings.tool_gate_path_normalization)
    args_hash = canonical_arguments_hash(tool_name, normalized)
    clean_status = (status or "succeeded").strip().lower()
    if clean_status in {"completed", "executed", "success"}:
        clean_status = "succeeded"
    if clean_status not in EXECUTION_STATUSES:
        clean_status = "succeeded"
    if phase == "authorize":
        clean_status = "started"

    now = utcnow()
    expire_overdue_approvals(db, now)
    approval: ToolApproval | None = db.get(ToolApproval, approval_id) if approval_id else None
    existing = None
    if phase == "report":
        existing = _find_started_execution(
            db,
            call_id=call_id,
            decision_id=decision_id,
            approval_id=approval_id,
            tool_name=tool_name,
            session_id=session_id,
        )
    if existing is not None and approval is None and existing.approval_id:
        approval = db.get(ToolApproval, existing.approval_id)

    executed = clean_status not in {"rejected", "blocked", "cancelled"}
    if existing is None:
        decision = _resolve_decision(
            db,
            decision_id=decision_id,
            approval_id=approval_id,
            approval=approval,
            call_id=call_id,
            tool_name=tool_name,
            session_id=session_id,
        )
        if approval is None and decision is not None and decision.approval_id:
            approval = db.get(ToolApproval, decision.approval_id)
        verification = _verify(
            db,
            tool_name=tool_name,
            args_hash=args_hash,
            session_id=session_id,
            agent=agent,
            decision=decision,
            approval=approval,
            execution_token=execution_token,
            call_id=call_id,
            executed=executed,
        )
    else:
        decision = db.get(ToolDecision, existing.decision_id) if existing.decision_id else None
        verification = _verify(
            db,
            tool_name=tool_name,
            args_hash=args_hash,
            session_id=session_id,
            agent=agent,
            decision=decision,
            approval=approval,
            execution_token=execution_token,
            call_id=call_id,
            executed=executed,
            existing=existing,
        )
        if existing.arguments_hash and existing.arguments_hash != args_hash:
            verification["verification"] = "mismatch"
            verification["violations"].append(
                {
                    "code": "arguments_changed_after_authorize",
                    "title": "Arguments changed between authorize and report",
                    "description": f"Actual arguments hash {args_hash[:12]}… differs from authorized hash.",
                    "severity": "critical",
                }
            )
            verification["token_to_consume"] = False
        elif decision is not None and decision.enforced is False:
            verification["verification"] = "observed"

    used_existing = existing is not None and phase == "report"

    resolved_verification = verification["verification"]
    violations = verification["violations"]
    bypassed = resolved_verification in BYPASS_VERIFICATIONS and (resolved_verification != "denied" or executed)
    if resolved_verification == "denied_blocked":
        bypassed = False
    approved_row = verification["approval"] or approval
    decision_row = verification["decision"] or (
        db.get(ToolDecision, existing.decision_id) if existing is not None and existing.decision_id else None
    )
    resolved_session = (
        session_id
        or (decision_row.session_id if decision_row else None)
        or (approved_row.session_id if approved_row else None)
    )
    resolved_agent = (
        agent or (decision_row.agent if decision_row else None) or (approved_row.agent if approved_row else None)
    )
    resolved_call_id = call_id
    fingerprint = approval_fingerprint(
        tool_name,
        normalized,
        session_id=resolved_session,
        agent=resolved_agent,
    )

    summary_result = redact_text(result_summary or "")
    output_result = redact_text((output or "")[:4000])
    error_result = redact_text(error or "")
    redacted_summary = summary_result.text
    redacted_output = output_result.text
    redacted_error = error_result.text
    summary_kinds = summary_result.kinds
    output_kinds = output_result.kinds
    error_kinds = error_result.kinds
    redaction_kinds = sorted(set(summary_kinds + output_kinds + error_kinds))
    redaction_count = len(summary_kinds + output_kinds + error_kinds)

    if used_existing and existing is not None:
        row = existing
        row.status = clean_status
        row.executed = executed
        row.exit_code = exit_code
        row.duration_ms = duration_ms
        row.result_summary = redacted_summary[:2000]
        row.output_preview = redacted_output[:2000]
        row.redacted_count = redaction_count
        row.error = redacted_error[:2000] or None
        row.verification = resolved_verification
        row.bypassed = bypassed
        row.violations = violations
        row.finished_at = _parse_ts(finished_at) or now
        row.arguments_hash = args_hash
        row.arguments_fingerprint = fingerprint
        if violations:
            row.tool_call_id = resolved_call_id or row.tool_call_id
            row.call_id = resolved_call_id or row.call_id
    else:
        row = ToolExecution(
            id=new_id("tex"),
            session_id=resolved_session,
            agent=resolved_agent,
            decision_id=decision_row.id if decision_row else None,
            approval_id=(approved_row.id if approved_row else None)
            or (decision_row.approval_id if decision_row else None),
            trace_id=trace_id or (decision_row.trace_id if decision_row else None),
            tool_call_id=call_id,
            call_id=call_id,
            idempotency_key=clean_idem,
            tool_name=tool_name[:160],
            arguments=normalized,
            raw_arguments=raw_args,
            arguments_hash=args_hash,
            arguments_fingerprint=fingerprint,
            status=clean_status
            if phase != "authorize" or verification["verification"] in {"verified", "observed"}
            else "rejected",
            executed=executed
            if phase != "authorize" or verification["verification"] in {"verified", "observed"}
            else False,
            exit_code=exit_code,
            duration_ms=duration_ms,
            result_summary=redacted_summary[:2000],
            output_preview=redacted_output[:2000],
            redacted_count=redaction_count,
            error=redacted_error[:2000] or None,
            verification=resolved_verification,
            bypassed=bypassed,
            violations=violations,
            source=(source or "hook")[:30],
            started_at=_parse_ts(started_at) or now,
            finished_at=_parse_ts(finished_at) or (now if phase != "authorize" else None),
            executed_at=now,
            created_at=now,
        )
        db.add(row)
        db.flush()

    if phase == "authorize" and row.status == "rejected":
        row.executed = False
    if verification.get("token_to_consume") and approved_row is not None:
        approved_row.execution_token_used_at = now
        approved_row.consumed_at = approved_row.consumed_at or now
        if approved_row.consumed_by_execution_id is None:
            approved_row.consumed_by_execution_id = row.id
    db.flush()

    anomalies = _anomaly_codes(violations)
    if (
        approved_row is not None
        and approved_row.consumed_by_execution_id not in (None, row.id)
        and "approval_replay:already_consumed" not in anomalies
    ):
        anomalies.append("approval_replay:already_consumed")

    if bypassed and resolved_session:
        event_payload = {
            "execution_id": row.id,
            "session_id": resolved_session,
            "agent": resolved_agent,
            "tool": tool_name,
            "verification": resolved_verification,
            "violations": violations,
            "decision_id": row.decision_id,
            "approval_id": row.approval_id,
            "arguments_hash": args_hash,
            "source_system": "tool_execution",
            "recommendation": "阻断该执行链并审查 Agent 工具调用路径；核对审批参数哈希与一次性令牌，禁止绕过 ToolGate 直接执行工具。",
        }
        publish_event(
            factory,
            settings,
            event_type="tool.policy.bypassed",
            severity="critical",
            title=f"工具策略绕过：{tool_name}（{resolved_session}）",
            summary=(
                f"工具 {tool_name} 执行校验失败（{resolved_verification}）："
                f"{'; '.join(item['title'] for item in violations) or 'policy bypass detected'}。"
            ),
            source="tool_gate",
            session_id=resolved_session,
            trace_id=row.trace_id,
            dedupe_key=f"tool-bypass:{row.id}",
            notify=notify,
            payload=event_payload,
            db=db,
        )

    if anomalies and resolved_session:
        from .audit_service import ingest_event

        ingest_event(
            db,
            session_id=resolved_session,
            event_type="tool.governance_anomaly",
            ts=now,
            source="tool_gate",
            actor=resolved_agent or "agent",
            target=tool_name,
            detail={
                "execution_id": row.id,
                "decision_id": row.decision_id,
                "approval_id": row.approval_id,
                "call_id": row.call_id,
                "anomalies": anomalies,
                "status": row.status,
                "exit_code": exit_code,
            },
            severity="critical"
            if any(a.startswith(("policy_bypassed", "argument_mismatch")) for a in anomalies)
            else "high",
            agent=resolved_agent,
            settings=settings,
            factory=factory,
            notify=notify,
        )

    authorized = phase != "authorize" or (resolved_verification in {"verified", "observed"} and not bypassed)
    verified = resolved_verification in {"verified", "observed"} and not bypassed
    return {
        "execution_id": row.id,
        "execution": tool_execution_public(row),
        "authorized": authorized if phase == "authorize" else executed and not bypassed,
        "verified": verified,
        "policy_bypassed": bypassed,
        "verification": resolved_verification,
        "violations": violations,
        "anomalies": anomalies,
        "idempotent_replay": False,
        "decision_id": row.decision_id,
        "approval_id": row.approval_id,
        "session_id": row.session_id,
        "redactions": redaction_count,
        "redaction_kinds": redaction_kinds,
        "phase": phase,
    }
