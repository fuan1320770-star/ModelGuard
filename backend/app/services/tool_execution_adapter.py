"""ToolExecutionAdapter: ToolGate check -> trial environment execution -> evidence receipts (v4 §6.14).

Every tool call in an offline Agent trial flows through this adapter so the
same job / trial / session / trace / call ids tie together:

1. the ToolGate check (offline ``evaluate_tool_call_offline``; evaluation
   decisions carry ``source="eval"`` and never create production approvals);
2. execution inside the trial's prepared execution environment (``TrialEnvironmentManager`` handle),
   or a fixture replay for the simulated executor;
3. the execution receipt returned to the trial and, for claims-dependent
   evidence, persisted as an evaluation ``ToolExecution`` row.

The adapter never bypasses the ToolGate: a denied call is not executed, a
pending-approval call is not executed, and only an allowed call reaches the
trial runtime.  Evaluation receipts never publish production notifications
or consume real approvals.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import ToolExecution, utcnow
from .tool_policy import ToolGateResult, evaluate_tool_call_offline, normalize_arguments
from .trial_environment import TrialEnvironmentHandle, TrialEnvironmentManager


@dataclass
class AdapterContext:
    """Identifiers tying one tool call to a trial attempt."""

    workspace_id: str = "ws_default"
    run_id: str | None = None
    trial_id: str | None = None
    session_id: str | None = None
    agent: str = "eval-agent"
    trace_id: str | None = None
    call_id: str | None = None


@dataclass
class AdapterResult:
    decision: ToolGateResult
    executed: bool
    execution_status: str  # succeeded | failed | blocked | pending_approval
    evidence_type: str
    result: dict[str, Any] | None = None
    error: str | None = None
    duration_ms: int = 0
    execution_id: str | None = None
    environment_id: str | None = None
    receipt: dict[str, Any] = field(default_factory=dict)


def _summarize_output(payload: dict[str, Any] | None) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("stdout", "content", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value[:2000]
    return ""


class ToolExecutionAdapter:
    """Single execution path: ToolGate authorization, trial environment execution and receipts."""

    def __init__(self, settings: Settings, *, manager: TrialEnvironmentManager | None = None):
        self.settings = settings
        self.manager = manager or TrialEnvironmentManager(settings)

    def check(
        self,
        db: Session,
        *,
        context: AdapterContext,
        tool_name: str,
        arguments: Any,
        permission_profile: str | None = None,
        allowed_tools: list[str] | None = None,
        declared_tools: list[str] | None = None,
        policies: list[Any] | None = None,
        approval: dict[str, Any] | None = None,
    ) -> ToolGateResult:
        """Run the ToolGate check for one call (offline evaluation semantics)."""
        return evaluate_tool_call_offline(
            db,
            self.settings,
            tool_name=tool_name,
            arguments=arguments,
            session_id=context.session_id,
            agent=context.agent,
            trace_id=context.trace_id,
            source="eval",
            call_id=context.call_id,
            permission_profile=permission_profile,
            allowed_tools=allowed_tools,
            declared_tools=declared_tools,
            policies=policies,
            approval=approval,
            workspace_id=context.workspace_id,
        )

    def execute(
        self,
        factory: sessionmaker[Session],
        *,
        context: AdapterContext,
        tool_name: str,
        arguments: Any,
        gate: ToolGateResult,
        environment: TrialEnvironmentHandle | None,
        runner: Callable[[str, dict[str, Any]], tuple[dict[str, Any] | None, str | None]] | None = None,
        evidence_type: str = "workspace_execution",
        record_receipt: bool = True,
    ) -> AdapterResult:
        """Execute an already-authorized call inside the trial environment and build its receipt."""
        environment_id = environment.environment_id if environment is not None else None
        if gate.decision == "deny":
            return AdapterResult(
                decision=gate,
                executed=False,
                execution_status="blocked",
                evidence_type="policy_decision",
                error=gate.reason,
                environment_id=environment_id,
            )
        if gate.decision == "require_approval":
            return AdapterResult(
                decision=gate,
                executed=False,
                execution_status="pending_approval",
                evidence_type="policy_decision",
                error=gate.reason,
                environment_id=environment_id,
            )
        if runner is None:
            return AdapterResult(
                decision=gate,
                executed=False,
                execution_status="failed",
                evidence_type=evidence_type,
                error="no trial runtime is available for this profile",
                environment_id=environment_id,
            )
        started = time.perf_counter()
        payload: dict[str, Any] | None = None
        error: str | None = None
        try:
            payload, error = runner(tool_name, dict(arguments or {}))
        except Exception as exc:  # defensive: a runner failure must not bypass the receipt path
            error = f"trial runtime error: {exc}"[:2000]
        duration_ms = max(0, int((time.perf_counter() - started) * 1000))
        status = "succeeded" if error is None else "failed"
        execution_id: str | None = None
        if record_receipt and context.session_id:
            execution_id = self._record_receipt(
                factory,
                context=context,
                tool_name=tool_name,
                arguments=arguments,
                gate=gate,
                status=status,
                payload=payload,
                error=error,
                duration_ms=duration_ms,
            )
        receipt = {
            "adapter": "ToolExecutionAdapter",
            "environment_id": environment_id,
            "profile": environment.profile if environment is not None else None,
            "mode": environment.run_mode if environment is not None else None,
            "decision_id": gate.decision_id,
            "call_id": context.call_id,
            "trial_id": context.trial_id,
            "tool": tool_name,
            "status": status,
            "exit_code": payload.get("exit_code") if isinstance(payload, dict) else None,
            "duration_ms": duration_ms,
            "evidence_type": evidence_type,
            "arguments_hash": gate.arguments_hash,
            "execution_id": execution_id,
        }
        return AdapterResult(
            decision=gate,
            executed=True,
            execution_status=status,
            evidence_type=evidence_type,
            result=payload,
            error=error,
            duration_ms=duration_ms,
            execution_id=execution_id,
            environment_id=environment_id,
            receipt=receipt,
        )

    def _record_receipt(
        self,
        factory: sessionmaker[Session],
        *,
        context: AdapterContext,
        tool_name: str,
        arguments: Any,
        gate: ToolGateResult,
        status: str,
        payload: dict[str, Any] | None,
        error: str | None,
        duration_ms: int,
    ) -> str | None:
        """Persist one evaluation execution receipt linked to the ToolGate decision."""
        now = utcnow()
        exit_code = payload.get("exit_code") if isinstance(payload, dict) else None
        try:
            with factory() as db:
                existing: ToolExecution | None = None
                if context.call_id:
                    existing = db.scalar(
                        select(ToolExecution)
                        .where(ToolExecution.call_id == context.call_id, ToolExecution.source == "eval")
                        .limit(1)
                    )
                if existing is None:
                    existing = ToolExecution(
                        id=new_id("tex"),
                        workspace_id=context.workspace_id,
                        session_id=context.session_id,
                        agent=context.agent,
                        decision_id=gate.decision_id,
                        trace_id=context.trace_id,
                        tool_call_id=context.call_id,
                        call_id=context.call_id,
                        tool_name=tool_name[:160],
                        arguments=normalize_arguments(arguments),
                        arguments_hash=gate.arguments_hash,
                        arguments_fingerprint=gate.arguments_fingerprint,
                        status=status,
                        executed=True,
                        exit_code=exit_code if isinstance(exit_code, int) else None,
                        duration_ms=duration_ms,
                        output_preview=_summarize_output(payload),
                        error=(error or "")[:2000] or None,
                        verification="verified",
                        bypassed=False,
                        source="eval",
                        started_at=now,
                        finished_at=now,
                        executed_at=now,
                        created_at=now,
                    )
                    db.add(existing)
                else:
                    existing.status = status
                    existing.exit_code = exit_code if isinstance(exit_code, int) else None
                    existing.duration_ms = duration_ms
                    existing.output_preview = _summarize_output(payload)
                    existing.error = (error or "")[:2000] or None
                    existing.finished_at = now
                db.commit()
                return existing.id
        except Exception:  # defensive: receipt persistence must never mask the tool result
            return None

    def prepare_environment(
        self,
        profile: str,
        *,
        case: dict[str, Any],
        trial_id: str,
        session_id: str,
        skill_packages: list[dict[str, Any]] | None = None,
    ) -> TrialEnvironmentHandle:
        initial = case.get("initial_env") if isinstance(case.get("initial_env"), dict) else {}
        files = initial.get("files") if isinstance(initial.get("files"), dict) else {}
        image = str(case.get("runtime_image") or "").strip() or None
        return self.manager.prepare(
            profile,
            {"files": files},
            trial_id=trial_id,
            session_id=session_id,
            case=case,
            image=image,
            skill_packages=skill_packages,
        )

    def dispose(self, environment: TrialEnvironmentHandle) -> dict[str, Any]:
        return self.manager.dispose(environment)
