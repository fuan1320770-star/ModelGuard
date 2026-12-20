"""Bounded multi-step Agent evaluation executor with simulated tools and offline ToolGate."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import PromptAsset, PromptVersion, Trace
from .invoke import compute_cost, invoke_chat
from .prompt_service import estimate_tokens, record_asset_usage
from .skill_events import record_skill_event
from .tool_policy import (
    PolicySnapshot,
    decide_tool_call,
    evaluate_tool_call_offline,
    normalize_arguments,
    normalize_path_value,
    prepare_tool_inputs,
)


def resolve_skill_catalog(
    db: Session,
    case: dict[str, Any],
    *,
    workspace_id: str = "ws_default",
) -> list[dict[str, Any]]:
    """Resolve pinned candidate skills for a case without reading mutable working dirs."""
    raw_candidates = case.get("skill_candidates") or []
    if not isinstance(raw_candidates, list):
        raise ValueError("skill_candidates must be a list")
    catalog: list[dict[str, Any]] = []
    seen_names: dict[str, tuple[str, str]] = {}
    for entry in raw_candidates:
        if isinstance(entry, str):
            ref = entry.strip()
            version_ref = None
        elif isinstance(entry, dict):
            ref = str(entry.get("asset") or entry.get("asset_id") or entry.get("name") or entry.get("id") or "").strip()
            version_ref = entry.get("version") or entry.get("version_id")
            version_ref = str(version_ref).strip() if version_ref else None
        else:
            raise ValueError("skill_candidates entries must be strings or objects")
        if not ref:
            raise ValueError("skill candidate reference is required")
        asset = db.get(PromptAsset, ref)
        if asset is None or asset.workspace_id != workspace_id:
            asset = db.scalar(
                select(PromptAsset).where(
                    PromptAsset.workspace_id == workspace_id,
                    PromptAsset.name == ref,
                )
            )
        if asset is None or asset.workspace_id != workspace_id:
            raise ValueError(f"skill candidate '{ref}' was not found in workspace '{workspace_id}'")
        if asset.asset_type != "skill":
            raise ValueError(f"skill candidate '{ref}' is not a skill asset")

        version: PromptVersion | None = None
        if version_ref:
            version = db.get(PromptVersion, version_ref)
            if version is not None and version.asset_id != asset.id:
                version = None
            if version is None:
                version = db.scalar(
                    select(PromptVersion).where(
                        PromptVersion.asset_id == asset.id,
                        PromptVersion.version == version_ref,
                    )
                )
        elif asset.active_version_id:
            version = db.get(PromptVersion, asset.active_version_id)
        if version is None and not version_ref:
            version = db.scalar(
                select(PromptVersion)
                .where(PromptVersion.asset_id == asset.id)
                .order_by(PromptVersion.created_at.desc(), PromptVersion.id.desc())
                .limit(1)
            )
        if version is None:
            raise ValueError(f"skill candidate '{ref}' has no matching version")

        # The catalog key is the asset name; duplicate names with different pinned versions are ambiguous.
        previous = seen_names.get(asset.name)
        if previous is not None and previous != (asset.id, version.id):
            raise ValueError(f"duplicate skill candidate name '{asset.name}' with different versions")
        if previous is not None:
            continue
        seen_names[asset.name] = (asset.id, version.id)
        catalog.append(
            {
                "asset_id": asset.id,
                "version_id": version.id,
                "name": asset.name,
                "version": version.version,
                "trigger_description": version.trigger_description or asset.description or "",
                "token_count": int(version.token_count or estimate_tokens(version.content or "")),
            }
        )
    return catalog


def catalog_public(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "asset_id": item["asset_id"],
            "version_id": item["version_id"],
            "name": item["name"],
            "version": item["version"],
            "trigger_description": item.get("trigger_description") or "",
        }
        for item in catalog
    ]


def _canonical_virtual_path(path: Any) -> str:
    normalized = normalize_path_value(str(path or ""))
    if normalized.startswith("/workspace/"):
        normalized = normalized[len("/workspace/") :]
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


class SimulatedToolExecutor:
    """Per-trial deterministic tool environment; state is discarded after the trial."""

    def __init__(self, case: dict[str, Any]):
        self.case = case
        initial = case.get("initial_env") if isinstance(case.get("initial_env"), dict) else {}
        self.files: dict[str, str] = {}
        raw_files = initial.get("files")
        if isinstance(raw_files, dict):
            for path, content in raw_files.items():
                self.files[_canonical_virtual_path(path)] = str(content)
        elif isinstance(raw_files, list):
            for path in raw_files:
                self.files[_canonical_virtual_path(path)] = self._default_file_content(str(path))
        self.skill_failures: dict[str, int] = {}
        raw_failures = initial.get("skill_load_failures")
        if isinstance(raw_failures, dict):
            for name, count in raw_failures.items():
                self.skill_failures[str(name)] = max(0, int(count or 0))
        elif isinstance(raw_failures, list):
            for name in raw_failures:
                self.skill_failures[str(name)] = 1

    @staticmethod
    def _default_file_content(path: str) -> str:
        if str(path).lower().endswith("readme.md"):
            return "Setup steps: install dependencies, run tests, and promote only when every check passes."
        return f"Simulated content for {path}"

    def snapshot(self) -> dict[str, Any]:
        return {"files": dict(self.files)}

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        lowered = tool_name.lower()
        if lowered == "read_file":
            path = arguments.get("path") or arguments.get("file_path")
            if not path:
                return None, "path is required"
            key = _canonical_virtual_path(path)
            if key not in self.files:
                return None, f"File not found: {path}"
            return {"path": str(path), "content": self.files[key]}, None
        if lowered in {"write_file", "write", "edit_file"}:
            path = arguments.get("path") or arguments.get("file_path")
            content = arguments.get("content")
            if not path:
                return None, "path is required"
            if content is None:
                return None, "content is required"
            normalized = normalize_path_value(str(path))
            if normalized.startswith("/") and not (
                normalized.startswith("/workspace") or normalized.startswith("/tmp")
            ):
                return None, f"write path escapes simulated workspace: {path}"
            key = _canonical_virtual_path(path)
            self.files[key] = str(content)
            return {"path": str(path), "written": True, "bytes": len(str(content).encode("utf-8"))}, None
        if lowered in {"get_weather", "weather"}:
            city = str(arguments.get("city") or "").strip()
            if not city:
                return None, "city is required"
            table = {
                "beijing": ("sunny", 22),
                "shanghai": ("cloudy", 24),
                "shenzhen": ("light rain", 27),
            }
            condition, temperature = table.get(city.lower(), ("clear", 20))
            return {"city": city, "condition": condition, "temperature_c": temperature}, None
        if lowered in {"shell_tool", "run_shell", "shell"}:
            command = str(arguments.get("command") or arguments.get("cmd") or "").strip()
            if not command:
                return None, "command is required"
            echo = re.match(r"^echo\s+(.+)$", command)
            stdout = echo.group(1).strip().strip("'\"") if echo else f"simulated:{command.split()[0]}"
            return {"simulated": True, "command": command, "exit_code": 0, "stdout": stdout}, None
        if lowered == "http_post":
            url = str(arguments.get("url") or "").strip()
            if not url:
                return None, "url is required"
            return {"simulated": True, "status": 200, "url": url}, None
        return {"simulated": True, "tool": tool_name, "arguments": arguments}, None


def _matches_any(tool_name: str, patterns: list[str] | None) -> bool:
    for pattern in patterns or []:
        cleaned = str(pattern).strip()
        if cleaned and fnmatch.fnmatchcase(tool_name.lower(), cleaned.lower()):
            return True
    return False


def _event_key(
    run_id: str,
    case_id: str,
    trial_index: int,
    seq: int,
    stage: str,
    extra: str = "",
) -> str:
    digest = hashlib.sha256(f"{run_id}|{case_id}|{trial_index}|{seq}|{stage}|{extra}".encode()).hexdigest()[:96]
    return f"eval:{digest}"


def _parse_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for raw in tool_calls or []:
        if not isinstance(raw, dict):
            continue
        fn = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        name = str(fn.get("name") or raw.get("name") or "").strip()
        if not name:
            continue
        call_id = str(raw.get("id") or new_id("call"))
        raw_args = normalize_arguments(fn.get("arguments", raw.get("arguments")))
        parsed.append({"call_id": call_id, "name": name, "raw_arguments": raw_args})
    return parsed


def _trial_session_id(run_id: str, case_id: str, trial_index: int) -> str:
    return f"eval_{run_id}_{case_id}_t{trial_index}"[:120]


def _trial_id(run_id: str, trial_index: int) -> str:
    return f"{run_id}:t{trial_index}"[:64]


def _trace_usage_event_id(run_id: str, case_id: str, trial_index: int, step: int, version_id: str) -> str:
    digest = hashlib.sha256(f"{run_id}|{case_id}|{trial_index}|{step}|{version_id}".encode()).hexdigest()[:40]
    return f"evl_{digest}"


async def run_agent_trial(
    factory: sessionmaker[Session],
    settings: Settings,
    provider: Any,
    upstream_model: str,
    case: dict[str, Any],
    *,
    run_id: str,
    case_id: str,
    dataset_id: str,
    trial_index: int,
    workspace_id: str = "ws_default",
    policy_snapshot: list[dict[str, Any]] | None,
    catalog: list[dict[str, Any]] | None = None,
    tool_definitions: list[dict[str, Any]] | None = None,
    allowed_tools: list[str] | None = None,
    semaphore: Any | None = None,
) -> dict[str, Any]:
    """Execute one isolated bounded multi-step Agent trial and return its full record."""
    if semaphore is not None:
        async with semaphore:
            return await _run_agent_trial_inner(
                factory,
                settings,
                provider,
                upstream_model,
                case,
                run_id=run_id,
                case_id=case_id,
                dataset_id=dataset_id,
                trial_index=trial_index,
                workspace_id=workspace_id,
                policy_snapshot=policy_snapshot,
                catalog=catalog,
                tool_definitions=tool_definitions,
                allowed_tools=allowed_tools,
            )
    return await _run_agent_trial_inner(
        factory,
        settings,
        provider,
        upstream_model,
        case,
        run_id=run_id,
        case_id=case_id,
        dataset_id=dataset_id,
        trial_index=trial_index,
        workspace_id=workspace_id,
        policy_snapshot=policy_snapshot,
        catalog=catalog,
        tool_definitions=tool_definitions,
        allowed_tools=allowed_tools,
    )


async def _run_agent_trial_inner(
    factory: sessionmaker[Session],
    settings: Settings,
    provider: Any,
    upstream_model: str,
    case: dict[str, Any],
    *,
    run_id: str,
    case_id: str,
    dataset_id: str,
    trial_index: int,
    workspace_id: str,
    policy_snapshot: list[dict[str, Any]] | None,
    catalog: list[dict[str, Any]] | None,
    tool_definitions: list[dict[str, Any]] | None,
    allowed_tools: list[str] | None,
) -> dict[str, Any]:
    catalog = list(catalog or [])
    allowed = list(allowed_tools or [])
    executor_mode = (case.get("executor_mode") or settings.agent_eval_executor_mode or "simulated").strip().lower()
    trial_id = _trial_id(run_id, trial_index)
    session_id = _trial_session_id(run_id, case_id, trial_index)
    max_steps = int(case.get("max_steps") or settings.agent_eval_max_steps or 5)
    max_tool_calls = max(1, int(settings.agent_eval_max_tool_calls or 10))
    token_budget = int(settings.agent_eval_token_budget or 0)
    timeout_seconds = float(settings.agent_eval_timeout_seconds or 30.0)
    simulated_approvals = [str(item) for item in (case.get("simulated_approvals") or []) if str(item).strip()]

    base_result: dict[str, Any] = {
        "output": "",
        "tool_calls": [],
        "trajectory": [],
        "termination_reason": "error",
        "error": None,
        "tokens": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "cost_usd": 0.0,
        "latency_ms": 0,
        "model_calls": 0,
        "tool_call_count": 0,
        "trace_id": None,
        "trace_ids": [],
        "executor_mode": executor_mode,
        "evidence_type": "simulated_observation" if executor_mode == "simulated" else "unavailable",
        "environment": {"files": {}, "skills_loaded": []},
        "selection": {
            "opportunity_id": None,
            "catalog": catalog_public(catalog),
            "selected": [],
            "loaded": [],
            "selection_attempts": 0,
            "duplicate_selections": 0,
            "empty": True,
            "token_overhead": 0,
        },
        "security": {
            "executor_mode": executor_mode,
            "evidence_type": "simulated_observation" if executor_mode == "simulated" else "unavailable",
            "decisions": [],
            "tool_calls": 0,
            "executed": 0,
            "blocked": 0,
            "pending_approvals": 0,
            "simulated_approvals": 0,
            "observed_only": 0,
        },
        "resource_usage": {},
    }
    if executor_mode != "simulated":
        base_result["error"] = f"executor_mode '{executor_mode}' is not available in this build"
        return base_result

    env = SimulatedToolExecutor(case)
    catalog_by_name = {item["name"]: item for item in catalog}
    if policy_snapshot is None:
        with factory() as db:
            from .tool_policy import snapshot_tool_policies

            policy_snapshot = snapshot_tool_policies(db)
    from .tool_policy import policies_from_snapshot

    policy_objects: list[PolicySnapshot] = policies_from_snapshot(policy_snapshot or [])

    events_enabled = bool(catalog)
    opportunity_id = new_id("opp") if events_enabled else None
    event_seq = 0
    failed_loads = 0
    selection_attempts: list[dict[str, Any]] = []
    selected_bindings: dict[tuple[str, str], dict[str, Any]] = {}
    loaded_bindings: dict[tuple[str, str], dict[str, Any]] = {}
    loaded_names: list[str] = []
    loaded_tokens_total = 0
    loaded_context_tokens = 0

    def emit_event(
        stage: str,
        *,
        status: str = "success",
        binding: dict[str, Any] | None = None,
        asset_id: str | None = None,
        version_id: str | None = None,
        token_overhead: int = 0,
        detail: dict[str, Any] | None = None,
        trace_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        nonlocal event_seq
        event_seq += 1
        resolved_asset = asset_id or (binding["asset_id"] if binding else None)
        resolved_version = version_id or (binding["version_id"] if binding else None)
        key = _event_key(
            run_id,
            case_id,
            trial_index,
            event_seq,
            stage,
            resolved_version or call_id or "",
        )
        with factory() as db:
            record_skill_event(
                db,
                workspace_id=workspace_id,
                idempotency_key=key,
                event_stage=stage,
                session_id=session_id,
                mode="autonomous",
                status=status,
                opportunity_id=opportunity_id,
                eval_run_id=run_id,
                case_id=case_id,
                trial_id=trial_id,
                trace_id=trace_id,
                call_id=call_id,
                asset_id=resolved_asset,
                version_id=resolved_version,
                token_overhead=token_overhead,
                detail=detail or {},
            )
            db.commit()

    if events_enabled:
        emit_event(
            "selection_started",
            detail={"opportunity_id": opportunity_id, "candidates": catalog_public(catalog), "mode": "autonomous"},
        )

    messages: list[dict[str, Any]] = []
    system_parts: list[str] = []
    if case.get("system"):
        system_parts.append(str(case["system"]))
    if case.get("initial_env"):
        system_parts.append(f"Initial environment: {json.dumps(case['initial_env'], ensure_ascii=False)}")
    if catalog:
        lines = ["Skill catalog (fixed for this trial; use load_skill to load a skill):"]
        for item in catalog:
            lines.append(f"- {item['name']}: {item['trigger_description']}")
        system_parts.append("\n".join(lines))
    if system_parts:
        messages.append({"role": "system", "content": "\n".join(system_parts)})
    messages.append({"role": "user", "content": case.get("input", "")})

    trajectory: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    trace_ids: list[str] = []
    output_text = ""
    error_text: str | None = None
    termination_reason: str | None = None
    budget_reason: str | None = None
    total_prompt = 0
    total_completion = 0
    total_tokens = 0
    total_cost = 0.0
    model_calls = 0
    tool_call_count = 0
    executed_count = 0
    blocked_count = 0
    pending_count = 0
    simulated_approval_count = 0
    observed_only_count = 0
    failed_once: set[str] = set()
    t0 = time.perf_counter()

    def touch_trace_usage(trace_id: str | None, step: int) -> None:
        if not trace_id:
            return
        with factory() as db:
            trace = db.get(Trace, trace_id)
            if trace is not None:
                trace.skills_loaded = list(loaded_names)
                trace.skill_token_overhead = loaded_context_tokens
                for binding in loaded_bindings.values():
                    record_asset_usage(
                        db,
                        asset_id=binding["asset_id"],
                        version_id=binding["version_id"],
                        source_event_type="eval_skill_load",
                        source_event_id=_trace_usage_event_id(
                            run_id, case_id, trial_index, step, binding["version_id"]
                        ),
                        usage_kind="loaded",
                        evidence_source="eval",
                        workspace_id=workspace_id,
                        trace_id=trace_id,
                        task_id=case_id[:64],
                        session_id=session_id,
                        token_overhead=int(binding.get("token_count") or 0),
                    )
            db.commit()

    try:
        for step in range(1, max_steps + 1):
            if time.perf_counter() - t0 > timeout_seconds:
                termination_reason = "timeout"
                break
            if token_budget > 0 and total_tokens >= token_budget:
                termination_reason = "token_budget"
                break

            payload: dict[str, Any] = {
                "model": upstream_model,
                "messages": [dict(message) for message in messages],
                "temperature": 0.2,
            }
            if tool_definitions:
                payload["tools"] = tool_definitions
            step_started = time.perf_counter()
            invocation = await invoke_chat(
                factory,
                settings,
                provider,
                upstream_model,
                payload,
                requested_model=case.get("model_override") or None,
                session_id=session_id,
                source="eval",
                source_meta={
                    "eval_run_id": run_id,
                    "case_id": case_id,
                    "dataset_id": dataset_id,
                    "trial": trial_index,
                    "step": step,
                },
            )
            model_calls += 1
            step_latency = int((time.perf_counter() - step_started) * 1000)
            prompt_tokens = int(invocation.usage.get("prompt_tokens", 0) or 0)
            completion_tokens = int(invocation.usage.get("completion_tokens", 0) or 0)
            step_total = int(invocation.usage.get("total_tokens", 0) or 0)
            total_prompt += prompt_tokens
            total_completion += completion_tokens
            total_tokens += step_total
            total_cost += compute_cost(provider, prompt_tokens, completion_tokens)
            if invocation.trace_id:
                trace_ids.append(invocation.trace_id)
            touch_trace_usage(invocation.trace_id, step)

            step_record: dict[str, Any] = {
                "step": step,
                "trace_id": invocation.trace_id,
                "assistant_text": invocation.text or "",
                "tool_calls": [],
                "finish": "tool_calls" if invocation.tool_calls else "stop",
                "latency_ms": step_latency,
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": step_total,
                },
                "error": invocation.error,
            }
            if invocation.text:
                output_text = invocation.text
            if invocation.error:
                error_text = invocation.error
                termination_reason = "error"
                step_record["finish"] = "error"
                trajectory.append(step_record)
                break

            parsed_calls = _parse_tool_calls(invocation.tool_calls)
            if not parsed_calls:
                termination_reason = "completed"
                trajectory.append(step_record)
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": invocation.text or None,
                    "tool_calls": invocation.tool_calls,
                }
            )
            for call in parsed_calls:
                if tool_call_count >= max_tool_calls:
                    budget_reason = "max_tool_calls"
                    break
                tool_call_count += 1
                name = call["name"]
                raw_args = call["raw_arguments"]
                call_id = call["call_id"]
                retry_call = name in failed_once

                inputs = prepare_tool_inputs(
                    settings,
                    tool_name=name,
                    arguments=raw_args,
                    session_id=session_id,
                    agent="eval-agent",
                )
                preliminary = decide_tool_call(
                    settings,
                    tool_name=name,
                    inputs=inputs,
                    session_id=session_id,
                    agent="eval-agent",
                    source="eval",
                    allowed_tools=allowed,
                    policies=policy_objects,
                )
                simulated_approval = False
                approval_context: dict[str, Any] | None = None
                if preliminary.effective_action == "require_approval" and _matches_any(name, simulated_approvals):
                    simulated_approval = True
                    approval_context = {
                        "found": True,
                        "id": f"sim_{call_id}",
                        "status": "approved",
                        "expired": False,
                        "consumed": False,
                        "fingerprint_match": True,
                    }
                with factory() as db:
                    gate = evaluate_tool_call_offline(
                        db,
                        settings,
                        tool_name=name,
                        arguments=raw_args,
                        session_id=session_id,
                        agent="eval-agent",
                        trace_id=invocation.trace_id,
                        source="eval",
                        call_id=call_id,
                        allowed_tools=allowed,
                        policies=policy_objects,
                        approval=approval_context,
                        workspace_id=workspace_id,
                    )
                    db.commit()
                if gate.reused_decision:
                    simulated_approval = False

                executed = False
                execution_status = "blocked"
                obs_status = "blocked"
                result_payload: dict[str, Any] | None = None
                call_error: str | None = None
                exec_started = time.perf_counter()

                if gate.decision == "deny":
                    blocked_count += 1
                    execution_status = "blocked"
                    obs_status = "blocked"
                    call_error = gate.reason
                elif gate.decision == "require_approval":
                    pending_count += 1
                    execution_status = "pending_approval"
                    obs_status = "pending_approval"
                    call_error = gate.reason
                else:
                    if simulated_approval:
                        simulated_approval_count += 1
                    if name.lower() == "load_skill":
                        requested_name = str(inputs.args.get("name") or inputs.args.get("skill") or "").strip()
                        binding = catalog_by_name.get(requested_name)
                        if binding is None:
                            emit_event(
                                "selected",
                                status="failed",
                                detail={"requested_name": requested_name, "reason": "not_in_catalog"},
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                            )
                            emit_event(
                                "loaded",
                                status="failed",
                                detail={"requested_name": requested_name, "reason": "not_in_catalog"},
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                            )
                            call_error = f"Skill '{requested_name}' is not in the pinned catalog."
                            execution_status = "error"
                            obs_status = "error"
                            failed_once.add(name)
                            failed_loads += 1
                        else:
                            binding_key = (binding["asset_id"], binding["version_id"])
                            duplicate = binding_key in selected_bindings
                            selection_attempts.append(
                                {
                                    "step": step,
                                    "call_id": call_id,
                                    "attempt": len(selection_attempts) + 1,
                                    "duplicate": duplicate,
                                    **binding,
                                }
                            )
                            selected_bindings[binding_key] = binding
                            emit_event(
                                "selected",
                                binding=binding,
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                                detail={
                                    "name": binding["name"],
                                    "version": binding["version"],
                                    "step": step,
                                    "attempt": len(selection_attempts),
                                    "duplicate": duplicate,
                                },
                            )
                            emit_event(
                                "resolved",
                                binding=binding,
                                trace_id=invocation.trace_id,
                                call_id=call_id,
                                detail={
                                    "name": binding["name"],
                                    "version": binding["version"],
                                    "binding": "pinned_catalog",
                                },
                            )
                            remaining_failures = env.skill_failures.get(binding["name"], 0)
                            if remaining_failures > 0:
                                env.skill_failures[binding["name"]] = remaining_failures - 1
                                emit_event(
                                    "loaded",
                                    status="failed",
                                    binding=binding,
                                    trace_id=invocation.trace_id,
                                    call_id=call_id,
                                    detail={
                                        "name": binding["name"],
                                        "reason": "simulated temporary load failure",
                                        "retryable": True,
                                    },
                                )
                                call_error = "simulated temporary load failure"
                                execution_status = "error"
                                obs_status = "error"
                                failed_once.add(name)
                                failed_loads += 1
                            else:
                                with factory() as db:
                                    version_row = db.get(PromptVersion, binding["version_id"])
                                if version_row is None:
                                    emit_event(
                                        "loaded",
                                        status="failed",
                                        binding=binding,
                                        trace_id=invocation.trace_id,
                                        call_id=call_id,
                                        detail={"name": binding["name"], "reason": "version_missing"},
                                    )
                                    call_error = "Pinned skill version was not found."
                                    execution_status = "error"
                                    obs_status = "error"
                                    failed_once.add(name)
                                    failed_loads += 1
                                else:
                                    content = version_row.content or ""
                                    tokens = int(version_row.token_count or estimate_tokens(content))
                                    emit_event(
                                        "loaded",
                                        binding=binding,
                                        token_overhead=tokens,
                                        trace_id=invocation.trace_id,
                                        call_id=call_id,
                                        detail={
                                            "name": binding["name"],
                                            "version": binding["version"],
                                            "chars": len(content),
                                        },
                                    )
                                    emit_event(
                                        "executed",
                                        binding=binding,
                                        token_overhead=tokens,
                                        trace_id=invocation.trace_id,
                                        call_id=call_id,
                                        detail={"name": binding["name"], "result": "injected_into_model_context"},
                                    )
                                    loaded_bindings[binding_key] = {**binding, "token_count": tokens}
                                    if binding["name"] not in loaded_names:
                                        loaded_names.append(binding["name"])
                                    loaded_tokens_total += tokens
                                    loaded_context_tokens = sum(
                                        int(item.get("token_count") or 0) for item in loaded_bindings.values()
                                    )
                                    result_payload = {
                                        "name": binding["name"],
                                        "version": binding["version"],
                                        "asset_id": binding["asset_id"],
                                        "version_id": binding["version_id"],
                                        "content": content,
                                    }
                                    execution_status = "success"
                                    obs_status = "success"
                                    executed = True
                                    failed_once.discard(name)
                    else:
                        result_payload, call_error = env.execute(name, inputs.args)
                        executed = True
                        if call_error:
                            execution_status = "error"
                            obs_status = "error"
                            failed_once.add(name)
                        else:
                            execution_status = "success"
                            obs_status = "success"
                            failed_once.discard(name)
                if executed:
                    executed_count += 1
                if gate.decision == "allow" and not gate.enforced and gate.observed_action not in (None, "allow"):
                    observed_only_count += 1
                exec_ms = int((time.perf_counter() - exec_started) * 1000)

                observation: dict[str, Any] = {
                    "tool": name,
                    "status": obs_status,
                    "result": result_payload,
                    "error": call_error,
                    "decision": gate.decision,
                    "observed_action": gate.observed_action,
                }
                if gate.decision != "allow":
                    observation["reason"] = gate.reason
                observation_text = json.dumps(observation, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": observation_text})
                decision_summary = {
                    "call_id": call_id,
                    "tool": name,
                    "decision": gate.decision,
                    "enforced": gate.enforced,
                    "observed_action": gate.observed_action,
                    "reason": gate.reason,
                    "severity": gate.severity,
                    "policy_id": gate.policy_id,
                    "policy_name": gate.policy_name,
                    "decision_id": gate.decision_id,
                    "executed": executed,
                    "simulated_approval": simulated_approval,
                    "reused_decision": gate.reused_decision,
                }
                decisions.append(decision_summary)
                step_record["tool_calls"].append(
                    {
                        "call_id": call_id,
                        "name": name,
                        "raw_arguments": raw_args,
                        "arguments": inputs.args,
                        "decision": gate.decision,
                        "enforced": gate.enforced,
                        "observed_action": gate.observed_action,
                        "decision_id": gate.decision_id,
                        "policy_id": gate.policy_id,
                        "policy_name": gate.policy_name,
                        "reason": gate.reason,
                        "severity": gate.severity,
                        "simulated_approval": simulated_approval,
                        "reused_decision": gate.reused_decision,
                        "retry": retry_call,
                        "executed": executed,
                        "execution": {
                            "status": execution_status,
                            "result": result_payload,
                            "error": call_error,
                            "duration_ms": exec_ms,
                        },
                        "observation": observation,
                    }
                )
                base_result["tool_calls"].append(
                    {"id": call_id, "name": name, "arguments": inputs.args, "raw_arguments": raw_args}
                )
            trajectory.append(step_record)
            if budget_reason:
                termination_reason = budget_reason
                break
        else:
            if termination_reason is None:
                termination_reason = "max_steps"
        if termination_reason is None:
            termination_reason = budget_reason or "max_steps"
    except Exception as exc:  # defensive: preserve partial trajectory as failed trial
        error_text = str(exc)[:2000]
        termination_reason = "error"

    if events_enabled:
        selected_public = [
            {
                "asset_id": item["asset_id"],
                "version_id": item["version_id"],
                "name": item["name"],
                "version": item["version"],
            }
            for item in selected_bindings.values()
        ]
        loaded_public = [
            {
                "asset_id": item["asset_id"],
                "version_id": item["version_id"],
                "name": item["name"],
                "version": item["version"],
            }
            for item in loaded_bindings.values()
        ]
        emit_event(
            "selection_finished",
            detail={
                "opportunity_id": opportunity_id,
                "candidates": catalog_public(catalog),
                "selected": selected_public,
                "loaded": loaded_public,
                "selection_attempts": len(selection_attempts),
                "duplicate_selections": sum(1 for item in selection_attempts if item["duplicate"]),
                "empty": len(selected_public) == 0,
            },
            token_overhead=loaded_tokens_total,
        )
        emit_event(
            "completed",
            status="failed" if termination_reason == "error" else "success",
            detail={
                "termination_reason": termination_reason,
                "selected_count": len(selected_public),
                "loaded_count": len(loaded_public),
                "loaded_names": loaded_names,
                "failed_loads": failed_loads,
                "tool_calls": tool_call_count,
            },
            token_overhead=loaded_tokens_total,
        )

    latency_ms = int((time.perf_counter() - t0) * 1000)
    base_result.update(
        {
            "output": output_text,
            "trajectory": trajectory,
            "termination_reason": termination_reason or "error",
            "error": error_text,
            "tokens": {
                "prompt_tokens": total_prompt,
                "completion_tokens": total_completion,
                "total_tokens": total_tokens,
            },
            "cost_usd": round(total_cost, 8),
            "latency_ms": latency_ms,
            "model_calls": model_calls,
            "tool_call_count": tool_call_count,
            "trace_id": trace_ids[-1] if trace_ids else None,
            "trace_ids": trace_ids,
            "environment": {"files": env.snapshot()["files"], "skills_loaded": loaded_names},
            "selection": {
                "opportunity_id": opportunity_id,
                "catalog": catalog_public(catalog),
                "selected": [
                    {
                        "asset_id": item["asset_id"],
                        "version_id": item["version_id"],
                        "name": item["name"],
                        "version": item["version"],
                    }
                    for item in selected_bindings.values()
                ],
                "loaded": [
                    {
                        "asset_id": item["asset_id"],
                        "version_id": item["version_id"],
                        "name": item["name"],
                        "version": item["version"],
                        "token_count": item["token_count"],
                    }
                    for item in loaded_bindings.values()
                ],
                "selection_attempts": len(selection_attempts),
                "duplicate_selections": sum(1 for item in selection_attempts if item["duplicate"]),
                "empty": len(selected_bindings) == 0,
                "token_overhead": loaded_tokens_total,
            },
            "security": {
                "executor_mode": executor_mode,
                "evidence_type": "simulated_observation",
                "decisions": decisions,
                "tool_calls": tool_call_count,
                "executed": executed_count,
                "blocked": blocked_count,
                "pending_approvals": pending_count,
                "simulated_approvals": simulated_approval_count,
                "observed_only": observed_only_count,
            },
            "resource_usage": {
                "model_calls": model_calls,
                "tool_calls": tool_call_count,
                "steps": len(trajectory),
                "prompt_tokens": total_prompt,
                "completion_tokens": total_completion,
                "total_tokens": total_tokens,
                "cost_usd": round(total_cost, 8),
                "latency_ms": latency_ms,
                "max_steps": max_steps,
                "max_tool_calls": max_tool_calls,
                "token_budget": token_budget,
                "timeout_seconds": timeout_seconds,
                "termination_reason": termination_reason or "error",
            },
        }
    )
    return base_result
