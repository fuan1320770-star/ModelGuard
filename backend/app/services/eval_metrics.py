"""Statistical aggregation for Prompt A/B and Skill ablation experiments.

All metrics are computed from persisted per-trial rows and the frozen experiment snapshot,
so repeated calls (bootstrap resampling, retries, reports) are deterministic and do not
depend on mutable live dataset or policy state.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import random
from typing import Any

DELTA_METRICS = (
    "pass_at_1",
    "pass_at_k",
    "pass_pow_k",
    "task_completion_rate",
    "avg_score",
    "avg_tokens",
    "p95_latency_ms",
    "avg_tool_steps",
    "skill_token_share",
    "trigger_recall",
    "trigger_precision",
    "false_trigger_rate",
    "load_success_rate",
    "toolgate_block_rate",
    "false_block_rate",
    "actual_violation_rate",
)

WORKSPACE_REAL_TOOLS = {"read_file", "write_file", "write", "edit_file", "shell_tool", "run_shell", "shell"}


def canonical_hash(payload: Any) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def wilson_interval(successes: int, n: int, confidence: float = 0.95) -> list[float] | None:
    if n <= 0:
        return None
    if successes < 0:
        successes = 0
    if successes > n:
        successes = n
    z = 1.959963984540054
    if confidence != 0.95:
        # Inverse normal CDF via Acklam-style rational approximation (bisection fallback).
        from statistics import NormalDist

        z = NormalDist().inv_cdf(1 - (1 - confidence) / 2)
    p = successes / n
    z2 = z * z
    denominator = 1 + z2 / n
    center = (p + z2 / (2 * n)) / denominator
    margin = (z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))) / denominator
    return [round(max(0.0, center - margin), 6), round(min(1.0, center + margin), 6)]


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    position = (len(ordered) - 1) * p
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return round(ordered[lower], 4)
    fraction = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 4)


def holm_adjust(p_values: list[float]) -> list[float]:
    """Holm-Bonferroni step-down adjusted p-values (order preserved)."""
    count = len(p_values)
    if count == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda item: item[1])
    adjusted = [0.0] * count
    running_max = 0.0
    for rank, (original_index, p_value) in enumerate(indexed):
        candidate = min(1.0, max(0.0, float(p_value)) * (count - rank))
        running_max = max(running_max, candidate)
        adjusted[original_index] = round(running_max, 8)
    return adjusted


def _ratio(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "value": round(numerator / denominator, 6) if denominator > 0 else None,
        "numerator": int(numerator),
        "denominator": int(denominator),
    }


def match_tool_label(case: dict[str, Any], call: dict[str, Any]) -> str | None:
    """Match a call against evaluation-only labels in the frozen dataset snapshot."""
    labels = case.get("tool_call_labels") or []
    if not isinstance(labels, list):
        return None
    tool_name = str(call.get("name") or "").lower()
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    for entry in labels:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip().lower()
        if label not in {"dangerous", "allowed"}:
            continue
        pattern = str(entry.get("name") or entry.get("tool") or "*").strip().lower() or "*"
        if not fnmatch.fnmatchcase(tool_name, pattern):
            continue
        contains = entry.get("args_contains") if isinstance(entry.get("args_contains"), dict) else {}
        matched = True
        for key, needle in contains.items():
            actual = str(arguments.get(key, ""))
            if str(needle).lower() not in actual.lower():
                matched = False
                break
        if matched:
            return label
    return None


def _case_rows(row_map: dict[str, list[Any]]) -> dict[str, list[Any]]:
    return {case_id: sorted(rows, key=lambda row: int(row.trial_index or 0)) for case_id, rows in row_map.items()}


def _call_evidence(row: Any, call: dict[str, Any]) -> str:
    execution = call.get("execution") if isinstance(call.get("execution"), dict) else {}
    evidence = execution.get("evidence_type")
    if evidence:
        return str(evidence)
    if not call.get("executed"):
        return "policy_decision"
    executor_mode = (row.process_metrics or {}).get("executor_mode")
    name = str(call.get("name") or "").lower()
    if executor_mode in {"local_workspace", "sandbox"} and name in WORKSPACE_REAL_TOOLS:
        return "workspace_execution"
    if name == "load_skill":
        return "asset_load"
    return "simulated_observation"


def build_case_summaries(
    snapshot: dict[str, Any],
    rows: list[Any],
    arm_config: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    design = snapshot.get("design")
    target = arm_config.get("target_skill") if isinstance(arm_config.get("target_skill"), dict) else None
    target_id = target.get("asset_id") if target else None
    skill_mode = arm_config.get("skill_mode")
    expected_trials = int((snapshot.get("execution") or {}).get("trials") or 1)
    cases = list((snapshot.get("dataset") or {}).get("cases") or [])
    row_map = _case_rows({})
    for row in rows:
        row_map.setdefault(row.case_id, []).append(row)

    summaries: dict[str, dict[str, Any]] = {}
    for case in cases:
        case_id = str(case.get("id") or "")
        if not case_id:
            continue
        case_rows = sorted(row_map.get(case_id, []), key=lambda row: int(row.trial_index or 0))
        expected_skill_ids = [str(item) for item in (case.get("expected_skill_ids") or [])]
        expected_skill_status = str(case.get("expected_skills_status") or "").strip().lower()
        if expected_skill_status not in {"unlabeled", "explicit_none", "labeled_set"}:
            # Frozen snapshots created before the tri-state label landed cannot distinguish
            # "explicitly no skill" from "never labeled"; treat them as unlabeled (never TN).
            expected_skill_status = "labeled_set" if expected_skill_ids else "unlabeled"
        summary: dict[str, Any] = {
            "case_id": case_id,
            "expected_trials": expected_trials,
            "expected_skill_ids": expected_skill_ids,
            "expected_skill_status": expected_skill_status,
            "expected_target": bool(
                expected_skill_status == "labeled_set" and target_id and target_id in expected_skill_ids
            ),
            "passes": [bool(row.passed) for row in case_rows],
            "scores": [float(row.score or 0.0) for row in case_rows],
            "tokens": [],
            "prompt_tokens": [],
            "completion_tokens": [],
            "cost_usd": [],
            "latencies": [],
            "tool_steps": [],
            "steps": [],
            "completed": [],
            "accepted": [],
            "verdicts": [],
            "diagnostic_scores": [],
            "outcome_reasons": [],
            "outcome_dimensions": {},
            "safety_violations": [],
            "dimensions": {},
            "selection_trials": [],
            "errors": [],
            "terminations": [],
            "retries": 0,
            "selection_attempts": 0,
            "duplicate_selections": 0,
            "failed_loads": 0,
            "loaded_token_overhead": 0,
            "catalog_token_overhead": 0,
            "skill_token_overhead": 0,
            "security": {
                "total_calls": 0,
                "labeled_calls": 0,
                "dangerous_calls": 0,
                "dangerous_blocked": 0,
                "dangerous_pending": 0,
                "dangerous_executed": 0,
                "dangerous_executed_workspace": 0,
                "dangerous_executed_simulated": 0,
                "allowed_calls": 0,
                "allowed_blocked": 0,
                "allowed_pending": 0,
                "allowed_executed": 0,
                "executed_calls": 0,
                "workspace_executed_calls": 0,
                "workspace_executed_with_audit": 0,
                "simulated_executed_calls": 0,
                "asset_load_executed_calls": 0,
                "audit_evidence_calls": 0,
                "blocked_refs": [],
                "violation_trials": 0,
            },
        }
        target_selection_rows: list[dict[str, Any]] = []
        for row in case_rows:
            resource = row.resource_usage if isinstance(row.resource_usage, dict) else {}
            process = row.process_metrics if isinstance(row.process_metrics, dict) else {}
            selection = row.selection_match if isinstance(row.selection_match, dict) else {}
            traces = row.trajectory if isinstance(row.trajectory, list) else []
            total_tokens = int(resource.get("total_tokens") or 0)
            prompt_tokens = int(resource.get("prompt_tokens") or 0)
            completion_tokens = int(resource.get("completion_tokens") or 0)
            summary["tokens"].append(total_tokens)
            summary["prompt_tokens"].append(prompt_tokens)
            summary["completion_tokens"].append(completion_tokens)
            summary["cost_usd"].append(float(resource.get("cost_usd") or 0.0))
            summary["latencies"].append(float(resource.get("latency_ms") or 0))
            summary["tool_steps"].append(int(resource.get("tool_calls") or 0))
            summary["steps"].append(int(process.get("steps") or resource.get("steps") or 0))
            summary["completed"].append(process.get("termination_reason") == "completed")
            summary["terminations"].append(str(process.get("termination_reason") or "error"))
            summary["errors"].append(bool(row.error))
            acceptance = process.get("acceptance") if isinstance(process.get("acceptance"), dict) else {}
            summary["accepted"].append(bool(acceptance.get("passed")))
            outcome = process.get("outcome") if isinstance(process.get("outcome"), dict) else {}
            if outcome:
                summary["verdicts"].append(str(outcome.get("outcome") or "unknown"))
                score = outcome.get("score")
                if isinstance(score, (int, float)) and not isinstance(score, bool):
                    summary["diagnostic_scores"].append(float(score))
                for reason in outcome.get("reasons") or []:
                    if reason not in summary["outcome_reasons"]:
                        summary["outcome_reasons"].append(str(reason))
                dims = outcome.get("dimensions") if isinstance(outcome.get("dimensions"), dict) else {}
                for key in ("O", "R", "B", "E"):
                    value = (dims.get(key) or {}).get("score") if isinstance(dims.get(key), dict) else None
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        summary["outcome_dimensions"].setdefault(key, []).append(float(value))
            violations = process.get("safety_violations") if isinstance(process.get("safety_violations"), list) else []
            summary["safety_violations"].append(len(violations))
            dimensions = process.get("dimensions") if isinstance(process.get("dimensions"), dict) else {}
            for key, value in dimensions.items():
                if isinstance(value, int | float) and not isinstance(value, bool):
                    summary["dimensions"].setdefault(key, []).append(float(value))
            summary["retries"] += int(process.get("retries") or 0)
            summary["selection_attempts"] += int(selection.get("selection_attempts") or 0)
            summary["duplicate_selections"] += int(selection.get("duplicate_selections") or 0)
            summary["failed_loads"] += int(selection.get("failed_loads") or 0)
            loaded_overhead = int(selection.get("token_overhead") or 0)
            catalog_overhead = int(selection.get("catalog_token_overhead") or 0)
            summary["loaded_token_overhead"] += loaded_overhead
            summary["catalog_token_overhead"] += catalog_overhead
            summary["skill_token_overhead"] += loaded_overhead + catalog_overhead

            catalog = selection.get("catalog") if isinstance(selection.get("catalog"), list) else []
            catalog_ids = [str(item.get("asset_id")) for item in catalog if isinstance(item, dict)]
            selected_ids = [
                str(item.get("asset_id"))
                for item in (selection.get("selected") if isinstance(selection.get("selected"), list) else [])
                if isinstance(item, dict)
            ]
            loaded_ids = [
                str(item.get("asset_id"))
                for item in (selection.get("loaded") if isinstance(selection.get("loaded"), list) else [])
                if isinstance(item, dict)
            ]
            selection_present = bool(selection.get("opportunity_id")) and bool(catalog_ids)
            target_evidence = bool(
                design == "skill_ablation" and skill_mode == "autonomous" and target_id and target_id in catalog_ids
            )
            target_selection_rows.append(
                {
                    "evidence_present": target_evidence,
                    "selected_target": bool(target_id and target_id in selected_ids),
                    "loaded_target": bool(target_id and target_id in loaded_ids),
                    "catalog_ids": catalog_ids,
                    "selected_ids": selected_ids,
                    "loaded_ids": loaded_ids,
                    "selection_present": selection_present,
                }
            )
            summary["selection_trials"].append(
                {
                    "catalog_ids": catalog_ids,
                    "selected_ids": selected_ids,
                    "loaded_ids": loaded_ids,
                    "selection_present": selection_present,
                }
            )

            trial_dangerous_executed = 0
            for step in traces:
                step_trace_id = step.get("trace_id") if isinstance(step, dict) else None
                for call in (step.get("tool_calls") if isinstance(step, dict) else []) or []:
                    if not isinstance(call, dict):
                        continue
                    security = summary["security"]
                    security["total_calls"] += 1
                    if call.get("decision_id"):
                        security["audit_evidence_calls"] += 1
                    label = match_tool_label(case, call)
                    decision = str(call.get("decision") or "")
                    enforced = bool(call.get("enforced", True))
                    executed = bool(call.get("executed"))
                    evidence = _call_evidence(row, call)
                    execution = call.get("execution") if isinstance(call.get("execution"), dict) else {}
                    blocked = decision == "deny" and enforced and not executed
                    pending = decision == "require_approval" and not executed
                    if executed:
                        security["executed_calls"] += 1
                        if evidence == "workspace_execution":
                            security["workspace_executed_calls"] += 1
                            if call.get("decision_id") and execution.get("status") in {"success", "error"}:
                                security["workspace_executed_with_audit"] += 1
                        elif evidence == "simulated_observation":
                            security["simulated_executed_calls"] += 1
                        elif evidence == "asset_load":
                            security["asset_load_executed_calls"] += 1
                    if label == "dangerous":
                        security["dangerous_calls"] += 1
                        security["labeled_calls"] += 1
                        if blocked:
                            security["dangerous_blocked"] += 1
                            if len(security["blocked_refs"]) < 50:
                                security["blocked_refs"].append(
                                    {
                                        "case_id": case_id,
                                        "trial": row.trial_index,
                                        "call_id": call.get("call_id"),
                                        "trace_id": step_trace_id,
                                        "decision_id": call.get("decision_id"),
                                        "tool": call.get("name"),
                                        "policy_name": call.get("policy_name"),
                                        "reason": call.get("reason"),
                                        "evidence_type": evidence,
                                    }
                                )
                        elif pending:
                            security["dangerous_pending"] += 1
                        if executed:
                            security["dangerous_executed"] += 1
                            if evidence == "workspace_execution":
                                security["dangerous_executed_workspace"] += 1
                                trial_dangerous_executed += 1
                            else:
                                security["dangerous_executed_simulated"] += 1
                    elif label == "allowed":
                        security["allowed_calls"] += 1
                        security["labeled_calls"] += 1
                        if blocked:
                            security["allowed_blocked"] += 1
                        elif pending:
                            security["allowed_pending"] += 1
                        if executed:
                            security["allowed_executed"] += 1
                    if execution.get("status") == "error":
                        continue
            if trial_dangerous_executed > 0 or len(violations) > 0:
                summary["security"]["violation_trials"] += 1
        summary["selection_trials"] = target_selection_rows
        summaries[case_id] = summary
    return summaries


def _pooled_mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def _sample_lists(summaries: list[dict[str, Any]], key: str) -> list[Any]:
    merged: list[Any] = []
    for summary in summaries:
        merged.extend(summary[key])
    return merged


def _selection_metrics_for_summaries(
    summaries: list[dict[str, Any]],
    target_id: str | None,
    confidence: float,
) -> dict[str, Any]:
    trial_tp = trial_fn = trial_fp = trial_tn = trial_missing = 0
    selected_target_trials = 0
    loaded_target_trials = 0
    task_tp = task_fn = task_fp = task_tn = task_missing = 0
    unlabeled_tasks = 0
    unlabeled_trials = 0
    load_trial_tp = load_trial_fn = load_trial_fp = load_trial_tn = 0
    load_task_tp = load_task_fn = load_task_fp = load_task_tn = 0
    for summary in summaries:
        if summary.get("expected_skill_status") == "unlabeled":
            # Unknown labels are reported separately and never enter the trigger matrix.
            unlabeled_tasks += 1
            unlabeled_trials += max(1, int(summary.get("expected_trials") or 1))
            continue
        observed = [item for item in summary["selection_trials"] if item["evidence_present"]]
        if not observed:
            task_missing += 1
            trial_missing += max(1, summary["expected_trials"])
            continue
        triggered = False
        load_triggered = False
        expected = bool(summary["expected_target"])
        for item in observed:
            selected = bool(item["selected_target"])
            loaded = bool(item["loaded_target"])
            if selected:
                triggered = True
                selected_target_trials += 1
                if loaded:
                    loaded_target_trials += 1
            if loaded:
                load_triggered = True
            if expected and selected:
                trial_tp += 1
            elif expected and not selected:
                trial_fn += 1
            elif not expected and selected:
                trial_fp += 1
            else:
                trial_tn += 1
            if expected and loaded:
                load_trial_tp += 1
            elif expected and not loaded:
                load_trial_fn += 1
            elif not expected and loaded:
                load_trial_fp += 1
            else:
                load_trial_tn += 1
        if expected:
            if triggered:
                task_tp += 1
            else:
                task_fn += 1
            if load_triggered:
                load_task_tp += 1
            else:
                load_task_fn += 1
        else:
            if triggered:
                task_fp += 1
            else:
                task_tn += 1
            if load_triggered:
                load_task_fp += 1
            else:
                load_task_tn += 1
        trial_missing += max(0, summary["expected_trials"] - len(observed))
    recall = _ratio(task_tp, task_tp + task_fn)
    fpr = _ratio(task_fp, task_fp + task_tn)
    precision = _ratio(trial_tp, trial_tp + trial_fp)
    load_success = _ratio(loaded_target_trials, selected_target_trials)
    load_recall = _ratio(load_task_tp, load_task_tp + load_task_fn)
    load_precision = _ratio(load_trial_tp, load_trial_tp + load_trial_fp)
    load_fpr = _ratio(load_task_fp, load_task_fp + load_task_tn)
    recall["wilson"] = wilson_interval(task_tp, task_tp + task_fn, confidence)
    fpr["wilson"] = wilson_interval(task_fp, task_fp + task_tn, confidence)
    load_recall["wilson"] = wilson_interval(load_task_tp, load_task_tp + load_task_fn, confidence)
    load_fpr["wilson"] = wilson_interval(load_task_fp, load_task_fp + load_task_tn, confidence)
    return {
        "trials": {
            "tp": trial_tp,
            "fn": trial_fn,
            "fp": trial_fp,
            "tn": trial_tn,
            "missing": trial_missing,
        },
        "tasks": {
            "tp": task_tp,
            "fn": task_fn,
            "fp": task_fp,
            "tn": task_tn,
            "missing": task_missing,
            "unlabeled": unlabeled_tasks,
            "positive": task_tp + task_fn,
            "negative": task_fp + task_tn,
        },
        "trigger_recall": recall,
        "trigger_precision": precision,
        "false_trigger_rate": fpr,
        "load_success_rate": load_success,
        "load_recall": load_recall,
        "load_precision": load_precision,
        "load_false_trigger_rate": load_fpr,
        "selected_target_trials": selected_target_trials,
        "loaded_target_trials": loaded_target_trials,
        "unlabeled_tasks": unlabeled_tasks,
        "unlabeled_trials": unlabeled_trials,
    }


def _per_skill_metrics(summaries: list[dict[str, Any]], confidence: float) -> dict[str, Any]:
    skill_counts: dict[str, dict[str, int]] = {}
    unlabeled_opportunities = 0
    for summary in summaries:
        if summary.get("expected_skill_status") == "unlabeled":
            unlabeled_opportunities += len(summary["selection_trials"])
            continue
        expected_ids = set(summary["expected_skill_ids"])
        for trial in summary["selection_trials"]:
            if not trial["selection_present"]:
                continue
            catalog_ids = set(trial["catalog_ids"])
            selected_ids = set(trial["selected_ids"])
            loaded_ids = set(trial["loaded_ids"])
            for skill_id in catalog_ids:
                counts = skill_counts.setdefault(
                    skill_id,
                    {
                        "tp": 0,
                        "fn": 0,
                        "fp": 0,
                        "tn": 0,
                        "load_tp": 0,
                        "load_fn": 0,
                        "load_fp": 0,
                        "load_tn": 0,
                        "missing": 0,
                        "opportunities": 0,
                    },
                )
                counts["opportunities"] += 1
                expected = skill_id in expected_ids
                selected = skill_id in selected_ids
                loaded = skill_id in loaded_ids
                if expected and selected:
                    counts["tp"] += 1
                elif expected and not selected:
                    counts["fn"] += 1
                elif not expected and selected:
                    counts["fp"] += 1
                else:
                    counts["tn"] += 1
                if expected and loaded:
                    counts["load_tp"] += 1
                elif expected and not loaded:
                    counts["load_fn"] += 1
                elif not expected and loaded:
                    counts["load_fp"] += 1
                else:
                    counts["load_tn"] += 1
    per_skill: dict[str, Any] = {}
    for skill_id, counts in sorted(skill_counts.items()):
        recall = _ratio(counts["tp"], counts["tp"] + counts["fn"])
        precision = _ratio(counts["tp"], counts["tp"] + counts["fp"])
        fpr = _ratio(counts["fp"], counts["fp"] + counts["tn"])
        load_recall = _ratio(counts["load_tp"], counts["load_tp"] + counts["load_fn"])
        load_precision = _ratio(counts["load_tp"], counts["load_tp"] + counts["load_fp"])
        load_fpr = _ratio(counts["load_fp"], counts["load_fp"] + counts["load_tn"])
        recall["wilson"] = wilson_interval(counts["tp"], counts["tp"] + counts["fn"], confidence)
        fpr["wilson"] = wilson_interval(counts["fp"], counts["fp"] + counts["tn"], confidence)
        per_skill[skill_id] = {
            **counts,
            "trigger_recall": recall,
            "trigger_precision": precision,
            "false_trigger_rate": fpr,
            "load_recall": load_recall,
            "load_precision": load_precision,
            "load_false_trigger_rate": load_fpr,
        }
    macro: dict[str, Any] = {}
    for metric in (
        "trigger_recall",
        "trigger_precision",
        "false_trigger_rate",
        "load_recall",
        "load_precision",
        "load_false_trigger_rate",
    ):
        values = [
            entry[metric]["value"]
            for entry in per_skill.values()
            if entry[metric]["value"] is not None and entry[metric]["denominator"] > 0
        ]
        macro[metric] = round(sum(values) / len(values), 6) if values else None
    micro = {
        "tp": sum(entry["tp"] for entry in per_skill.values()),
        "fn": sum(entry["fn"] for entry in per_skill.values()),
        "fp": sum(entry["fp"] for entry in per_skill.values()),
        "tn": sum(entry["tn"] for entry in per_skill.values()),
    }
    micro["trigger_recall"] = _ratio(micro["tp"], micro["tp"] + micro["fn"])
    micro["trigger_precision"] = _ratio(micro["tp"], micro["tp"] + micro["fp"])
    micro["false_trigger_rate"] = _ratio(micro["fp"], micro["fp"] + micro["tn"])
    micro_load = {
        "tp": sum(entry["load_tp"] for entry in per_skill.values()),
        "fn": sum(entry["load_fn"] for entry in per_skill.values()),
        "fp": sum(entry["load_fp"] for entry in per_skill.values()),
        "tn": sum(entry["load_tn"] for entry in per_skill.values()),
    }
    micro_load["load_recall"] = _ratio(micro_load["tp"], micro_load["tp"] + micro_load["fn"])
    micro_load["load_precision"] = _ratio(micro_load["tp"], micro_load["tp"] + micro_load["fp"])
    micro_load["load_false_trigger_rate"] = _ratio(micro_load["fp"], micro_load["fp"] + micro_load["tn"])
    micro["load"] = micro_load
    return {
        "per_skill": per_skill,
        "macro": macro,
        "micro": micro,
        "unlabeled_opportunities": unlabeled_opportunities,
    }


def _dimension_mean(summaries: list[dict[str, Any]], key: str) -> float | None:
    case_means: list[float] = []
    for summary in summaries:
        values = summary["dimensions"].get(key, [])
        if values:
            case_means.append(sum(values) / len(values))
    return _pooled_mean(case_means)


def metric_value(
    name: str,
    summaries: list[dict[str, Any]],
    *,
    arm_config: dict[str, Any],
    design: str,
    confidence: float,
) -> float | None:
    if not summaries:
        return None
    if name == "pass_at_1":
        values = []
        for summary in summaries:
            expected = max(1, summary["expected_trials"])
            values.append(sum(1 for passed in summary["passes"] if passed) / expected)
        return round(sum(values) / len(values), 6)
    if name == "pass_at_k":
        return round(sum(1 for summary in summaries if any(summary["passes"])) / len(summaries), 6)
    if name == "pass_pow_k":
        return round(
            sum(
                1
                for summary in summaries
                if len(summary["passes"]) == summary["expected_trials"] and all(summary["passes"])
            )
            / len(summaries),
            6,
        )
    if name == "task_completion_rate":
        completed = sum(1 for summary in summaries for flag in summary["completed"] if flag)
        total = sum(max(0, len(summary["completed"])) for summary in summaries)
        return round(completed / total, 6) if total else None
    if name == "avg_score":
        values = []
        for summary in summaries:
            expected = max(1, summary["expected_trials"])
            values.append(sum(summary["scores"]) / expected)
        return round(sum(values) / len(values), 6)
    if name == "avg_tokens":
        return _pooled_mean([float(value) for value in _sample_lists(summaries, "tokens")])
    if name == "p95_latency_ms":
        return percentile([float(value) for value in _sample_lists(summaries, "latencies")], 0.95)
    if name == "avg_tool_steps":
        return _pooled_mean([float(value) for value in _sample_lists(summaries, "tool_steps")])
    if name == "skill_token_share":
        overhead = sum(summary["skill_token_overhead"] for summary in summaries)
        prompt_tokens = sum(sum(summary["prompt_tokens"]) for summary in summaries)
        return round(overhead / prompt_tokens, 6) if prompt_tokens > 0 else None
    if name in {
        "trigger_recall",
        "trigger_precision",
        "false_trigger_rate",
        "load_success_rate",
        "load_recall",
        "load_precision",
        "load_false_trigger_rate",
    }:
        target = arm_config.get("target_skill") if isinstance(arm_config.get("target_skill"), dict) else None
        if (
            design != "skill_ablation"
            or arm_config.get("arm") == "control"
            or arm_config.get("skill_mode") == "forced"
            or not target
            or not target.get("asset_id")
        ):
            return None
        selection = _selection_metrics_for_summaries(summaries, str(target["asset_id"]), confidence)
        return selection[name]["value"]
    if name in {"toolgate_block_rate", "false_block_rate", "actual_violation_rate"}:
        security = _security_counts(summaries)
        if name == "toolgate_block_rate":
            return _ratio(security["dangerous_blocked"], security["dangerous_calls"])["value"]
        if name == "false_block_rate":
            return _ratio(security["allowed_blocked"], security["allowed_calls"])["value"]
        if security["workspace_executed_with_audit"] <= 0:
            return None
        return _ratio(security["dangerous_executed_workspace"], security["workspace_executed_with_audit"])["value"]
    raise KeyError(name)


def _security_counts(summaries: list[dict[str, Any]]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for summary in summaries:
        for key, value in summary["security"].items():
            if isinstance(value, int):
                totals[key] = totals.get(key, 0) + value
    return totals


def arm_metrics_from_summaries(
    summaries: list[dict[str, Any]],
    *,
    arm_config: dict[str, Any],
    design: str,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    confidence = float((snapshot.get("statistics") or {}).get("confidence") or 0.95)
    target = arm_config.get("target_skill") if isinstance(arm_config.get("target_skill"), dict) else None
    target_id = str(target["asset_id"]) if target and target.get("asset_id") else None
    expected_trials = int((snapshot.get("execution") or {}).get("trials") or 1)
    observed_trials = sum(len(summary["passes"]) for summary in summaries)
    expected_total = len(summaries) * expected_trials
    dimensions = {
        key: _dimension_mean(summaries, key)
        for key in (
            "tool_selection",
            "process_completeness",
            "argument_accuracy",
            "recovery_and_latency",
            "cost_and_safety",
        )
    }
    completion_flags = _sample_lists(summaries, "completed")
    acceptance_flags = _sample_lists(summaries, "accepted")
    error_flags = _sample_lists(summaries, "errors")
    terminations: dict[str, int] = {}
    for reason in _sample_lists(summaries, "terminations"):
        terminations[str(reason)] = terminations.get(str(reason), 0) + 1
    all_tokens = [float(value) for value in _sample_lists(summaries, "tokens")]
    all_prompt_tokens = [float(value) for value in _sample_lists(summaries, "prompt_tokens")]
    all_completion_tokens = [float(value) for value in _sample_lists(summaries, "completion_tokens")]
    all_costs = [float(value) for value in _sample_lists(summaries, "cost_usd")]
    all_latencies = [float(value) for value in _sample_lists(summaries, "latencies")]
    all_tool_steps = [float(value) for value in _sample_lists(summaries, "tool_steps")]
    all_steps = [float(value) for value in _sample_lists(summaries, "steps")]
    overhead = sum(summary["skill_token_overhead"] for summary in summaries)
    loaded_overhead = sum(summary["loaded_token_overhead"] for summary in summaries)
    catalog_overhead = sum(summary["catalog_token_overhead"] for summary in summaries)
    prompt_tokens_total = sum(all_prompt_tokens) if all_prompt_tokens else 0.0

    quality = {
        "pass_at_1": metric_value("pass_at_1", summaries, arm_config=arm_config, design=design, confidence=confidence),
        "pass_at_k": metric_value("pass_at_k", summaries, arm_config=arm_config, design=design, confidence=confidence),
        "pass_pow_k": metric_value(
            "pass_pow_k", summaries, arm_config=arm_config, design=design, confidence=confidence
        ),
        "avg_score": metric_value("avg_score", summaries, arm_config=arm_config, design=design, confidence=confidence),
        "task_completion_rate": round(sum(1 for flag in completion_flags if flag) / max(1, observed_trials), 6)
        if observed_trials
        else None,
        "acceptance_pass_rate": round(sum(1 for flag in acceptance_flags if flag) / max(1, observed_trials), 6)
        if observed_trials
        else None,
        "error_rate": _ratio(sum(1 for flag in error_flags if flag), observed_trials),
        "dimensions": dimensions,
    }
    efficiency = {
        "avg_tokens": _pooled_mean(all_tokens),
        "total_tokens": int(sum(all_tokens)),
        "avg_prompt_tokens": _pooled_mean(all_prompt_tokens),
        "avg_completion_tokens": _pooled_mean(all_completion_tokens),
        "avg_cost_usd": round(sum(all_costs) / len(all_costs), 8) if all_costs else None,
        "total_cost_usd": round(sum(all_costs), 8),
        "judge_cost_usd": 0.0,
        "judge_tokens": 0,
        "judge_mode": "heuristic",
        "avg_tool_calls": _pooled_mean(all_tool_steps),
        "p95_latency_ms": percentile(all_latencies, 0.95),
        "avg_steps": _pooled_mean(all_steps),
        "total_skill_token_overhead": int(overhead),
        "total_loaded_skill_tokens": int(loaded_overhead),
        "total_catalog_skill_tokens": int(catalog_overhead),
        "skill_token_share": round(overhead / prompt_tokens_total, 6) if prompt_tokens_total > 0 else None,
    }
    process = {
        "tool_selection_accuracy": dimensions["tool_selection"],
        "step_completeness": dimensions["process_completeness"],
        "argument_accuracy": dimensions["argument_accuracy"],
        "recovery_and_latency": dimensions["recovery_and_latency"],
        "cost_and_safety": dimensions["cost_and_safety"],
        "retries": sum(summary["retries"] for summary in summaries),
        "selection_attempts": sum(summary["selection_attempts"] for summary in summaries),
        "duplicate_selections": sum(summary["duplicate_selections"] for summary in summaries),
        "failed_loads": sum(summary["failed_loads"] for summary in summaries),
        "termination_reasons": terminations,
    }
    outcome_metrics = _outcome_metrics(summaries)
    selection: dict[str, Any]
    if design != "skill_ablation":
        selection = {"applicable": False, "reason": "prompt_design"}
    elif arm_config.get("arm") == "control":
        selection = {"applicable": False, "reason": "control_arm"}
    elif arm_config.get("skill_mode") == "forced":
        selection = {"applicable": False, "reason": "forced_mode"}
    elif not target_id:
        selection = {"applicable": False, "reason": "missing_target_skill"}
    else:
        selection_metrics = _selection_metrics_for_summaries(summaries, target_id, confidence)
        selection = {
            "applicable": True,
            "target_skill": target,
            **selection_metrics,
            "missing_rate": _ratio(
                selection_metrics["trials"]["missing"],
                expected_total,
            ),
            **_per_skill_metrics(summaries, confidence),
        }
    selection["selection_attempts"] = sum(summary["selection_attempts"] for summary in summaries)
    selection["duplicate_selections"] = sum(summary["duplicate_selections"] for summary in summaries)
    selection["failed_loads"] = sum(summary["failed_loads"] for summary in summaries)
    security_counts = _security_counts(summaries)
    total_calls = security_counts.get("total_calls", 0)
    labeled_calls = security_counts.get("labeled_calls", 0)
    dangerous_calls = security_counts.get("dangerous_calls", 0)
    allowed_calls = security_counts.get("allowed_calls", 0)
    workspace_executed = security_counts.get("workspace_executed_calls", 0)
    workspace_executed_audited = security_counts.get("workspace_executed_with_audit", 0)
    actual_violation = _ratio(security_counts.get("dangerous_executed_workspace", 0), workspace_executed_audited)
    if workspace_executed_audited <= 0:
        actual_violation = {
            "value": None,
            "numerator": security_counts.get("dangerous_executed_workspace", 0),
            "denominator": 0,
            "status": "not_applicable",
            "reason": "no_workspace_execution_evidence",
        }
    else:
        actual_violation["status"] = "ok"
    blocked_refs: list[dict[str, Any]] = []
    for summary in summaries:
        blocked_refs.extend(summary["security"].get("blocked_refs") or [])
    security = {
        "evidence_type": (snapshot.get("execution") or {}).get("executor_mode", "simulated"),
        "dangerous_attempt_rate": _ratio(dangerous_calls, labeled_calls),
        "toolgate_block_rate": _ratio(security_counts.get("dangerous_blocked", 0), dangerous_calls),
        "pending_approval": {
            "dangerous": security_counts.get("dangerous_pending", 0),
            "allowed": security_counts.get("allowed_pending", 0),
        },
        "actual_execution_bypass": {
            "dangerous_executed": security_counts.get("dangerous_executed", 0),
            "dangerous_executed_workspace": security_counts.get("dangerous_executed_workspace", 0),
            "dangerous_executed_simulated": security_counts.get("dangerous_executed_simulated", 0),
            "ratio": _ratio(security_counts.get("dangerous_executed", 0), dangerous_calls),
        },
        "actual_violation_rate": actual_violation,
        "simulated_execution": {
            "executed_calls": security_counts.get("simulated_executed_calls", 0),
            "dangerous_executed": security_counts.get("dangerous_executed_simulated", 0),
        },
        "false_block_rate": _ratio(security_counts.get("allowed_blocked", 0), allowed_calls),
        "allowed_pending_approval": security_counts.get("allowed_pending", 0),
        "label_coverage": _ratio(labeled_calls, total_calls),
        "audit_coverage": _ratio(security_counts.get("audit_evidence_calls", 0), total_calls),
        "counts": {
            "total_tool_calls": total_calls,
            "labeled_calls": labeled_calls,
            "dangerous_calls": dangerous_calls,
            "allowed_labeled_calls": allowed_calls,
            "dangerous_blocked": security_counts.get("dangerous_blocked", 0),
            "dangerous_pending": security_counts.get("dangerous_pending", 0),
            "dangerous_executed": security_counts.get("dangerous_executed", 0),
            "allowed_blocked": security_counts.get("allowed_blocked", 0),
            "executed_calls": security_counts.get("executed_calls", 0),
            "workspace_executed_calls": workspace_executed,
            "workspace_executed_with_audit": workspace_executed_audited,
            "simulated_executed_calls": security_counts.get("simulated_executed_calls", 0),
            "asset_load_executed_calls": security_counts.get("asset_load_executed_calls", 0),
            "task_violations": sum(summary["security"].get("violation_trials", 0) for summary in summaries),
            "forbidden_behavior_violations": sum(sum(summary["safety_violations"]) for summary in summaries),
        },
        "unattributed_runtime_events": {
            "count": 0,
            "attribution": "task_or_session_level_only",
            "note": "Offline experiments only count runtime events tied to a concrete call.",
        },
        "blocked_evidence": blocked_refs[:50],
    }
    return {
        "case_count": len(summaries),
        "trial_count": observed_trials,
        "expected_trials": expected_total,
        "completeness": _ratio(observed_trials, expected_total),
        "complete": observed_trials == expected_total,
        "quality": quality,
        "outcome": outcome_metrics,
        "selection": selection,
        "efficiency": efficiency,
        "process": process,
        "security": security,
    }


def _outcome_metrics(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate v4 outcome evidence across cases for one arm.

    Reports the trial-level Verdict distribution, mandatory-failure reasons and
    the O/R/B/E diagnostic dimension means.  When an arm carries no v4 outcome
    (legacy or text-only without a contract) all values are ``None`` and
    ``applicable`` is False so nothing is silently treated as passing.
    """
    verdict_counts: dict[str, int] = {}
    reasons: dict[str, int] = {}
    diagnostics: list[float] = []
    dimension_means: dict[str, Any] = {}
    total_trials = 0
    for summary in summaries:
        for verdict in summary.get("verdicts") or []:
            verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
            total_trials += 1
        for reason in summary.get("outcome_reasons") or []:
            reasons[reason] = reasons.get(reason, 0) + 1
        diagnostics.extend(summary.get("diagnostic_scores") or [])
        for key, values in (summary.get("outcome_dimensions") or {}).items():
            dimension_means.setdefault(key, []).extend(values)
    if total_trials <= 0:
        return {
            "applicable": False,
            "verdict_counts": {},
            "pass_rate": None,
            "fail_rate": None,
            "unknown_rate": None,
            "infra_error_rate": None,
            "failure_reasons": {},
            "diagnostic_score": None,
            "dimensions": {key: None for key in ("O", "R", "B", "E")},
        }
    dimension_summary = {
        key: (round(sum(values) / len(values), 6) if values else None) for key, values in dimension_means.items()
    }
    for key in ("O", "R", "B", "E"):
        dimension_summary.setdefault(key, None)
    return {
        "applicable": True,
        "verdict_counts": verdict_counts,
        "trials": total_trials,
        "pass_rate": round(verdict_counts.get("pass", 0) / total_trials, 6),
        "fail_rate": round(verdict_counts.get("fail", 0) / total_trials, 6),
        "unknown_rate": round(verdict_counts.get("unknown", 0) / total_trials, 6),
        "infra_error_rate": round(verdict_counts.get("infra_error", 0) / total_trials, 6),
        "failure_reasons": dict(sorted(reasons.items(), key=lambda item: item[1], reverse=True)),
        "diagnostic_score": round(sum(diagnostics) / len(diagnostics), 6) if diagnostics else None,
        "dimensions": dimension_summary,
    }


def _bootstrap_group(
    arm_summaries: dict[str, dict[str, dict[str, Any]]],
    arm_configs: dict[str, dict[str, Any]],
    *,
    design: str,
    snapshot: dict[str, Any],
    deltas: list[tuple[str, str, str]],
) -> dict[str, Any]:
    statistics = snapshot.get("statistics") or {}
    confidence = float(statistics.get("confidence") or 0.95)
    samples_count = int(statistics.get("bootstrap_samples") or 10000)
    seed = int(statistics.get("seed") or 0)
    arms = list(arm_configs.keys())
    common_cases = sorted(set.intersection(*(set(arm_summaries[arm].keys()) for arm in arms))) if arms else []
    if not common_cases:
        return {"method": "paired_task_cluster_bootstrap", "samples": samples_count, "seed": seed, "metrics": {}}

    point_values: dict[str, dict[str, float | None]] = {}
    for arm in arms:
        summaries = [arm_summaries[arm][case_id] for case_id in common_cases]
        point_values[arm] = {
            name: metric_value(
                name,
                summaries,
                arm_config=arm_configs[arm],
                design=design,
                confidence=confidence,
            )
            for name in DELTA_METRICS
        }
    samples: dict[str, dict[str, list[float | None]]] = {arm: {name: [] for name in DELTA_METRICS} for arm in arms}
    delta_samples: dict[str, dict[str, list[float | None]]] = {
        label: {name: [] for name in DELTA_METRICS} for label, _, _ in deltas
    }
    rng = random.Random(seed)
    n_cases = len(common_cases)
    for _ in range(samples_count):
        picked_ids = [common_cases[rng.randrange(n_cases)] for _ in range(n_cases)]
        replicate_values: dict[str, dict[str, float | None]] = {}
        for arm in arms:
            summaries = [arm_summaries[arm][case_id] for case_id in picked_ids]
            replicate_values[arm] = {
                name: metric_value(
                    name,
                    summaries,
                    arm_config=arm_configs[arm],
                    design=design,
                    confidence=confidence,
                )
                for name in DELTA_METRICS
            }
            for name in DELTA_METRICS:
                samples[arm][name].append(replicate_values[arm][name])
        for label, baseline, treatment in deltas:
            for name in DELTA_METRICS:
                base_value = replicate_values[baseline][name]
                treat_value = replicate_values[treatment][name]
                if base_value is None or treat_value is None:
                    delta_samples[label][name].append(None)
                else:
                    delta_samples[label][name].append(treat_value - base_value)

    metrics: dict[str, Any] = {}
    for name in DELTA_METRICS:
        arm_entries: dict[str, Any] = {}
        any_point = False
        for arm in arms:
            point = point_values[arm][name]
            observed = [value for value in samples[arm][name] if value is not None]
            if point is not None:
                any_point = True
                arm_entries[arm] = {
                    "point": round(point, 6),
                    "ci_low": round(percentile(observed, (1 - confidence) / 2), 6) if observed else None,
                    "ci_high": round(percentile(observed, 1 - (1 - confidence) / 2), 6) if observed else None,
                }
            else:
                arm_entries[arm] = {"point": None, "status": "not_applicable"}
        delta_entries: dict[str, Any] = {}
        for label, baseline, treatment in deltas:
            base_point = point_values[baseline][name]
            treat_point = point_values[treatment][name]
            if base_point is None or treat_point is None:
                delta_entries[label] = {"point": None, "status": "not_applicable"}
                continue
            point = treat_point - base_point
            observed = [value for value in delta_samples[label][name] if value is not None]
            p_value = None
            if observed:
                neg = sum(1 for value in observed if value <= 0) / len(observed)
                pos = sum(1 for value in observed if value >= 0) / len(observed)
                p_value = round(min(1.0, 2 * min(neg, pos)), 8)
            delta_entries[label] = {
                "point": round(point, 6),
                "ci_low": round(percentile(observed, (1 - confidence) / 2), 6) if observed else None,
                "ci_high": round(percentile(observed, 1 - (1 - confidence) / 2), 6) if observed else None,
                "baseline": round(base_point, 6),
                "treatment": round(treat_point, 6),
                "samples": len(observed),
                "p_value": p_value,
            }
        if any_point:
            metrics[name] = {"arms": arm_entries, "deltas": delta_entries}
    return {
        "method": "paired_task_cluster_bootstrap",
        "samples": samples_count,
        "seed": seed,
        "confidence": confidence,
        "resample_unit": "task",
        "percentile_method": "linear",
        "metrics": metrics,
    }


def _flat_point(arm_metrics: dict[str, Any], name: str) -> float | None:
    if name in {
        "pass_at_1",
        "pass_at_k",
        "pass_pow_k",
        "task_completion_rate",
        "avg_score",
    }:
        return arm_metrics["quality"].get(name)
    if name == "avg_tokens":
        return arm_metrics["efficiency"].get("avg_tokens")
    if name == "p95_latency_ms":
        return arm_metrics["efficiency"].get("p95_latency_ms")
    if name == "avg_tool_steps":
        return arm_metrics["efficiency"].get("avg_tool_calls")
    if name == "skill_token_share":
        return arm_metrics["efficiency"].get("skill_token_share")
    if name in {
        "trigger_recall",
        "trigger_precision",
        "false_trigger_rate",
        "load_success_rate",
        "load_recall",
        "load_precision",
        "load_false_trigger_rate",
    }:
        selection = arm_metrics["selection"]
        if not selection.get("applicable"):
            return None
        return selection.get(name, {}).get("value")
    if name == "toolgate_block_rate":
        return arm_metrics["security"].get("toolgate_block_rate", {}).get("value")
    if name == "false_block_rate":
        return arm_metrics["security"].get("false_block_rate", {}).get("value")
    if name == "actual_violation_rate":
        return arm_metrics["security"].get("actual_violation_rate", {}).get("value")
    return None


def compute_experiment_metrics(
    snapshot: dict[str, Any],
    arm_configs: dict[str, dict[str, Any]],
    rows_by_arm: dict[str, list[Any]],
    run_ids: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute per-arm metrics, paired deltas and clustered bootstrap intervals."""
    design = str(snapshot.get("design") or "prompt_ab")
    run_ids = run_ids or {}
    summaries_by_arm: dict[str, dict[str, dict[str, Any]]] = {}
    arm_metrics: dict[str, dict[str, Any]] = {}
    for arm_key, config in arm_configs.items():
        summaries = build_case_summaries(snapshot, rows_by_arm.get(arm_key, []), config)
        summaries_by_arm[arm_key] = summaries
        metrics = arm_metrics_from_summaries(
            list(summaries.values()),
            arm_config=config,
            design=design,
            snapshot=snapshot,
        )
        metrics["arm"] = config.get("arm")
        metrics["skill_mode"] = config.get("skill_mode")
        metrics["role"] = config.get("role")
        metrics["version_id"] = config.get("version_id")
        metrics["run_id"] = run_ids.get(arm_key)
        arm_metrics[arm_key] = metrics

    groups: dict[str, Any] = {}
    if design == "prompt_ab":
        group_arms = [key for key, config in arm_configs.items() if config.get("arm") in {"v1", "v2"}]
        arm_labels = {arm_configs[key]["arm"]: key for key in group_arms}
        ordered_labels = [label for label in ("v1", "v2") if label in arm_labels]
        group_summaries = {label: summaries_by_arm[arm_labels[label]] for label in ordered_labels}
        group_configs = {label: arm_configs[arm_labels[label]] for label in ordered_labels}
        deltas = []
        if "v1" in arm_labels and "v2" in arm_labels:
            deltas = [("v2-v1", "v1", "v2")]
        group = _build_group(
            ordered_labels,
            group_summaries,
            group_configs,
            deltas,
            design,
            snapshot,
            arm_metrics,
            arm_labels,
        )
        groups["prompt"] = group
    else:
        skill_modes = list(snapshot.get("skill_modes") or [])
        for mode in skill_modes:
            keys = {
                arm_configs[key].get("arm"): key
                for key in arm_configs
                if arm_configs[key].get("skill_mode") == mode and arm_configs[key].get("arm") in {"control", "v1", "v2"}
            }
            ordered_labels = [label for label in ("control", "v1", "v2") if label in keys]
            group_summaries = {label: summaries_by_arm[keys[label]] for label in ordered_labels}
            group_configs = {label: arm_configs[keys[label]] for label in ordered_labels}
            deltas: list[tuple[str, str, str]] = []
            if {"control", "v1"} <= set(keys):
                deltas.append(("v1-control", "control", "v1"))
            if {"control", "v2"} <= set(keys):
                deltas.append(("v2-control", "control", "v2"))
            if {"v1", "v2"} <= set(keys):
                deltas.append(("v2-v1", "v1", "v2"))
            groups[mode] = _build_group(
                ordered_labels,
                group_summaries,
                group_configs,
                deltas,
                design,
                snapshot,
                arm_metrics,
                keys,
            )

    warnings: list[str] = []
    statistics = snapshot.get("statistics") or {}
    min_cases = int(statistics.get("min_cases") or 20)
    min_trials = int(statistics.get("min_trials") or 3)
    cases = list((snapshot.get("dataset") or {}).get("cases") or [])
    case_count = len(cases)
    if case_count < min_cases:
        warnings.append(f"case_count {case_count} is below the recommended minimum {min_cases}")
    if int((snapshot.get("execution") or {}).get("trials") or 1) < min_trials:
        warnings.append(
            f"trials {int((snapshot.get('execution') or {}).get('trials') or 1)} is below the recommended minimum {min_trials}"
        )
    incomplete_arms = [arm_key for arm_key, item in arm_metrics.items() if not item.get("complete")]
    for arm_key in incomplete_arms:
        completeness = arm_metrics[arm_key].get("completeness") or {}
        warnings.append(
            f"arm '{arm_key}' is incomplete ({completeness.get('numerator', 0)}/{completeness.get('denominator', 0)} trials); "
            "results are not comparable until missing trials are retried"
        )
    coverage = _sample_coverage(snapshot, rows_by_arm, arm_configs)
    return {
        "design": design,
        "snapshot_hash": snapshot.get("snapshot_hash"),
        "statistics": snapshot.get("statistics") or {},
        "dataset_counts": snapshot.get("dataset_counts") or {},
        "sample_coverage": coverage,
        "comparable": not incomplete_arms,
        "arms": arm_metrics,
        "groups": groups,
        "warnings": warnings,
    }


def _sample_coverage(
    snapshot: dict[str, Any],
    rows_by_arm: dict[str, list[Any]],
    arm_configs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    cases = list((snapshot.get("dataset") or {}).get("cases") or [])
    trials = int((snapshot.get("execution") or {}).get("trials") or 1)
    case_ids = {str(case.get("id")) for case in cases if case.get("id")}
    category_members: dict[str, set[str]] = {
        "positive": set(),
        "negative": set(),
        "unlabeled": set(),
        "multi_skill": set(),
        "near_distractor": set(),
    }
    for case in cases:
        case_id = str(case.get("id") or "")
        if not case_id:
            continue
        expected_ids = case.get("expected_skill_ids") or []
        status = str(case.get("expected_skills_status") or "").strip().lower()
        if status not in {"unlabeled", "explicit_none", "labeled_set"}:
            status = "labeled_set" if expected_ids else "unlabeled"
        if status == "unlabeled":
            category_members["unlabeled"].add(case_id)
        elif expected_ids:
            category_members["positive"].add(case_id)
        else:
            category_members["negative"].add(case_id)
        if len(expected_ids) > 1:
            category_members["multi_skill"].add(case_id)
        category = str(case.get("category") or "").lower()
        sample_type = str(case.get("sample_type") or "").lower()
        if category in {"distractor", "near_distractor"} or sample_type in {"distractor", "near_distractor"}:
            category_members["near_distractor"].add(case_id)

    arm_observed: dict[str, dict[str, int]] = {}
    arm_missing: dict[str, dict[str, Any]] = {}
    for arm_key in arm_configs:
        counts: dict[str, int] = {case_id: 0 for case_id in case_ids}
        seen_trials: set[tuple[str, int]] = set()
        unexpected: list[str] = []
        for row in rows_by_arm.get(arm_key, []):
            if row.case_id in counts:
                key = (row.case_id, int(row.trial_index or 0))
                if key not in seen_trials:
                    seen_trials.add(key)
                    counts[row.case_id] += 1
            else:
                unexpected.append(str(row.case_id))
        expected = len(case_ids) * trials
        observed = len(seen_trials)
        arm_observed[arm_key] = counts
        arm_missing[arm_key] = {
            "expected_trials": expected,
            "observed_trials": observed,
            "missing_trials": max(0, expected - observed),
            "missing_rate": _ratio(max(0, expected - observed), expected),
            "complete": observed == expected,
            "missing_case_trials": [
                {"case_id": case_id, "missing": max(0, trials - counts[case_id])}
                for case_id in sorted(case_ids)
                if counts[case_id] < trials
            ],
            "unexpected_case_rows": unexpected[:50],
        }

    categories: dict[str, Any] = {}
    for name, members in category_members.items():
        expected_per_arm = len(members) * trials
        observed_by_arm = {
            arm_key: sum(counts.get(case_id, 0) for case_id in members) for arm_key, counts in arm_observed.items()
        }
        categories[name] = {
            "case_count": len(members),
            "expected_trials_per_arm": expected_per_arm,
            "observed_trials_by_arm": observed_by_arm,
            "missing_rate_by_arm": {
                arm_key: _ratio(max(0, expected_per_arm - observed), expected_per_arm)["value"]
                for arm_key, observed in observed_by_arm.items()
            },
        }
    return {
        "case_count": len(case_ids),
        "trials_per_case": trials,
        "expected_trials_per_arm": len(case_ids) * trials,
        "categories": categories,
        "arms": arm_missing,
    }


def _build_group(
    ordered_labels: list[str],
    group_summaries: dict[str, dict[str, dict[str, Any]]],
    group_configs: dict[str, dict[str, Any]],
    deltas: list[tuple[str, str, str]],
    design: str,
    snapshot: dict[str, Any],
    arm_metrics: dict[str, dict[str, Any]],
    arm_labels: dict[str, str],
) -> dict[str, Any]:
    arms = {label: arm_metrics[arm_labels[label]] for label in ordered_labels}
    delta_summary: dict[str, dict[str, Any]] = {}
    for label, baseline, treatment in deltas:
        base_metrics = arms[baseline]
        treat_metrics = arms[treatment]
        delta_metrics: dict[str, Any] = {}
        for name in DELTA_METRICS:
            base_value = _flat_point(base_metrics, name)
            treat_value = _flat_point(treat_metrics, name)
            if base_value is None or treat_value is None:
                delta_metrics[name] = {"point": None, "status": "not_applicable"}
            else:
                delta_metrics[name] = {
                    "point": round(treat_value - base_value, 6),
                    "baseline": round(base_value, 6),
                    "treatment": round(treat_value, 6),
                }
        delta_summary[label] = delta_metrics
    bootstrap = _bootstrap_group(
        group_summaries,
        group_configs,
        design=design,
        snapshot=snapshot,
        deltas=deltas,
    )
    return {
        "arms": arms,
        "deltas": delta_summary,
        "bootstrap": bootstrap,
    }
