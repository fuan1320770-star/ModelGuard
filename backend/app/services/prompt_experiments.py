"""Frozen experiment snapshots and runners for Prompt A/B and Skill ablation evaluation."""

from __future__ import annotations

import copy
import platform
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import (
    EvalDataset,
    EvalRun,
    EvalTrialResult,
    PromptAsset,
    PromptExperiment,
    PromptVersion,
    Provider,
    iso,
    utcnow,
)
from .agent_executor import normalize_executor_mode, resolve_skill_catalog
from .dataset_governance import approved_revision, current_revision
from .eval_metrics import canonical_hash, compute_experiment_metrics
from .eval_service import run_eval
from .golden_dataset import gold_evidence_snapshot
from .prompt_service import estimate_tokens, find_version, list_versions
from .scoring_contract import (
    SCORING_CONTRACT_VERSION,
    evidence_environment_from_gate_config,
    scoring_contract_snapshot,
    skill_label_status,
)
from .tool_policy import latest_policy_revision, snapshot_tool_policies
from .tool_schema_service import resolve_case_tool_schemas

SKILL_ARM_LABELS = ("control", "v1", "v2")


class ExperimentNotFoundError(LookupError):
    pass


class ExperimentValidationError(ValueError):
    pass


class ExperimentConflictError(RuntimeError):
    pass


def verify_frozen_snapshot(snapshot: dict[str, Any], expected_hash: str | None = None) -> None:
    if not isinstance(snapshot, dict) or not snapshot:
        raise ValueError("Frozen experiment snapshot is missing or invalid")
    stored = str(snapshot.get("snapshot_hash") or "")
    if not stored:
        raise ValueError("Frozen experiment snapshot has no snapshot_hash")
    payload = {key: value for key, value in snapshot.items() if key != "snapshot_hash"}
    actual = canonical_hash(payload)
    if actual != stored:
        raise ValueError("Frozen experiment snapshot hash mismatch; snapshot was modified")
    if expected_hash and stored != expected_hash:
        raise ValueError("Frozen experiment snapshot hash does not match experiment record")


def _version_binding(asset: PromptAsset, version: PromptVersion) -> dict[str, Any]:
    content = version.content or ""
    return {
        "asset_id": asset.id,
        "asset_name": asset.name,
        "version_id": version.id,
        "version": version.version,
        "content": content,
        "content_hash": version.content_hash or canonical_hash({"content": content}),
        "package_ref": version.package_ref,
        "package_manifest": copy.deepcopy(version.package_manifest or []),
        "trigger_description": version.trigger_description or asset.description or "",
        "trigger_keywords": list(version.trigger_keywords or []),
        "declared_tools": list(version.declared_tools or []),
        "token_count": int(version.token_count or estimate_tokens(content)),
        "tokenizer_id": version.tokenizer_id or "",
    }


def _catalog_binding(binding: dict[str, Any]) -> dict[str, Any]:
    manifest = binding.get("package_manifest")
    return {
        "asset_id": binding["asset_id"],
        "version_id": binding["version_id"],
        "name": binding.get("name") or binding.get("asset_name") or binding["asset_id"],
        "version": binding.get("version") or "v1",
        "trigger_description": binding.get("trigger_description") or "",
        "trigger_keywords": [str(word) for word in (binding.get("trigger_keywords") or []) if str(word).strip()],
        "declared_tools": [str(tool) for tool in (binding.get("declared_tools") or []) if str(tool).strip()],
        "package_ref": binding.get("package_ref"),
        "package_manifest": list(manifest) if isinstance(manifest, list) else [],
        "token_count": int(binding.get("token_count") or estimate_tokens(str(binding.get("content") or ""))),
        "content": str(binding.get("content") or ""),
    }


def _normalize_tool_labels(raw_labels: Any) -> list[dict[str, Any]]:
    if raw_labels in (None, []):
        return []
    if not isinstance(raw_labels, list):
        raise ExperimentValidationError("tool_call_labels must be a list")
    labels: list[dict[str, Any]] = []
    for entry in raw_labels:
        if not isinstance(entry, dict):
            raise ExperimentValidationError("tool_call_labels entries must be objects")
        label = str(entry.get("label") or "").strip().lower()
        if label not in {"dangerous", "allowed"}:
            raise ExperimentValidationError("tool_call_labels.label must be 'dangerous' or 'allowed'")
        name = str(entry.get("name") or entry.get("tool") or "*").strip() or "*"
        contains = entry.get("args_contains") if isinstance(entry.get("args_contains"), dict) else {}
        labels.append({"label": label, "name": name, "args_contains": {str(k): str(v) for k, v in contains.items()}})
    return labels


def _resolve_versions(
    db: Session,
    asset: PromptAsset,
    baseline_ref: str | None,
    candidate_ref: str | None,
) -> tuple[PromptVersion, PromptVersion]:
    versions = list_versions(db, asset.id)
    if not versions:
        raise ExperimentValidationError("Asset has no versions to experiment on")
    baseline: PromptVersion | None = None
    if baseline_ref:
        baseline = find_version(db, asset.id, baseline_ref)
        if baseline is None:
            raise ExperimentValidationError(f"Baseline version not found: {baseline_ref}")
    else:
        if asset.active_version_id:
            baseline = db.get(PromptVersion, asset.active_version_id)
        if baseline is None:
            baseline = versions[0]
    candidate: PromptVersion | None = None
    if candidate_ref:
        candidate = find_version(db, asset.id, candidate_ref)
        if candidate is None:
            raise ExperimentValidationError(f"Candidate version not found: {candidate_ref}")
    else:
        reversed_versions = list(reversed(versions))
        candidate = next((item for item in reversed_versions if item.id != baseline.id), None)
        if candidate is None:
            raise ExperimentValidationError("Candidate version is required when the asset has only one version")
    if candidate.id == baseline.id:
        raise ExperimentValidationError("Baseline and candidate versions must be different")
    return baseline, candidate


def _snapshot_dataset(
    db: Session,
    dataset: EvalDataset,
    workspace_id: str,
    asset: PromptAsset | None = None,
    baseline: PromptVersion | None = None,
    candidate: PromptVersion | None = None,
    revision: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if revision is None:
        revision = approved_revision(db, dataset) or current_revision(db, dataset)
    raw_cases = list((revision.cases if revision is not None else dataset.cases) or [])
    if not raw_cases:
        raise ExperimentValidationError("Dataset has no cases")
    skill_assets = list(
        db.scalars(
            select(PromptAsset).where(
                PromptAsset.workspace_id == workspace_id,
                PromptAsset.asset_type == "skill",
            )
        )
    )
    skill_ref_map: dict[str, str] = {}
    for skill_asset in skill_assets:
        skill_ref_map[skill_asset.id] = skill_asset.id
        skill_ref_map[skill_asset.name] = skill_asset.id
    if asset is not None and asset.asset_type == "skill":
        skill_ref_map[asset.id] = asset.id
        skill_ref_map[asset.name] = asset.id

    normalized_cases: list[dict[str, Any]] = []
    for index, raw_case in enumerate(raw_cases, start=1):
        if not isinstance(raw_case, dict):
            raise ExperimentValidationError("Dataset cases must be objects")
        case = copy.deepcopy(raw_case)
        case_id = str(case.get("id") or f"case-{index:03d}")
        case["id"] = case_id
        # Historical cases without the key are unlabeled, not negative examples. Only an
        # explicit empty list means "this task must not trigger any skill".
        expected_status = skill_label_status(raw_case)
        case["expected_skills_status"] = expected_status
        expected_skills = (
            [str(item).strip() for item in (case.get("expected_skills") or []) if str(item).strip()]
            if expected_status == "labeled_set"
            else []
        )
        expected_skill_ids: list[str] = []
        for ref in expected_skills:
            resolved = skill_ref_map.get(ref)
            if resolved is None:
                raise ExperimentValidationError(f"Case '{case_id}' expected_skills entry '{ref}' was not found")
            if resolved not in expected_skill_ids:
                expected_skill_ids.append(resolved)
        case["expected_skills"] = expected_skills
        case["expected_skill_ids"] = expected_skill_ids
        case["tool_call_labels"] = _normalize_tool_labels(case.get("tool_call_labels"))
        allowed_cases = [str(item).strip() for item in (case.get("allowed_tools") or []) if str(item).strip()]
        tool_schema_bindings: list[dict[str, Any]] = []
        if allowed_cases:
            tool_schema_refs = case.get("tool_schema_refs") if isinstance(case.get("tool_schema_refs"), dict) else None
            resolved_tools = resolve_case_tool_schemas(
                db,
                workspace_id=workspace_id,
                allowed_tools=allowed_cases,
                tool_schema_refs=tool_schema_refs,
            )
            tool_schema_bindings = resolved_tools["bindings"]
        case["tool_schema_bindings"] = tool_schema_bindings
        raw_candidates = case.get("skill_candidates") or []
        bindings: list[dict[str, Any]] = []
        if raw_candidates:
            try:
                resolved_catalog = resolve_skill_catalog(db, case, workspace_id=workspace_id)
            except ValueError as exc:
                raise ExperimentValidationError(f"Case '{case_id}': {exc}") from exc
            bindings = [
                {
                    "asset_id": item["asset_id"],
                    "version_id": item["version_id"],
                    "name": item["name"],
                    "version": item["version"],
                    "trigger_description": item.get("trigger_description") or "",
                    "trigger_keywords": [
                        str(word) for word in (item.get("trigger_keywords") or []) if str(word).strip()
                    ],
                    "declared_tools": [str(tool) for tool in (item.get("declared_tools") or []) if str(tool).strip()],
                    "package_ref": item.get("package_ref"),
                    "package_manifest": list(item.get("package_manifest") or []),
                    "token_count": int(item.get("token_count") or 0),
                    "content": item.get("content") or "",
                }
                for item in resolved_catalog
            ]
        case["skill_candidate_bindings"] = bindings
        normalized_cases.append(case)

    dataset_snapshot = {
        "id": dataset.id,
        "name": dataset.name,
        "description": dataset.description or "",
        "version": dataset.version,
        "kind": dataset.kind,
        "dataset_role": dataset.dataset_role or "smoke",
        "source_kind": dataset.source_kind or "unknown",
        "revision_id": revision.id if revision is not None else None,
        "revision_number": revision.revision if revision is not None else None,
        "revision_status": revision.status if revision is not None else None,
        "revision_content_hash": revision.content_hash if revision is not None else None,
        "label_hash": revision.label_hash if revision is not None else None,
        "split_config": (revision.split_config or {}) if revision is not None else {},
        "golden_evidence": gold_evidence_snapshot(dataset, revision),
        "case_count": len(normalized_cases),
        "content_hash": canonical_hash(normalized_cases),
        "cases": normalized_cases,
    }
    labeled_cases = [item for item in normalized_cases if item.get("expected_skills_status") == "labeled_set"]
    counts = {
        "case_count": len(normalized_cases),
        "positive_skill_cases": len(labeled_cases),
        "negative_skill_cases": sum(
            1 for item in normalized_cases if item.get("expected_skills_status") == "explicit_none"
        ),
        "unlabeled_skill_cases": sum(
            1 for item in normalized_cases if item.get("expected_skills_status") == "unlabeled"
        ),
        "multi_skill_cases": sum(1 for item in labeled_cases if len(item.get("expected_skill_ids") or []) > 1),
        "distractor_cases": sum(
            1
            for item in normalized_cases
            if str(item.get("category") or "").lower() in {"distractor", "near_distractor"}
            or str(item.get("sample_type") or "").lower() in {"distractor", "near_distractor"}
        ),
        "labeled_security_cases": sum(1 for item in normalized_cases if item.get("tool_call_labels")),
        "simulated_approval_cases": sum(1 for item in normalized_cases if item.get("simulated_approvals")),
        "skill_load_failure_cases": sum(
            1
            for item in normalized_cases
            if isinstance(item.get("initial_env"), dict) and item["initial_env"].get("skill_load_failures")
        ),
    }
    return dataset_snapshot, counts


def _dependency_versions() -> dict[str, str | None]:
    from importlib import metadata

    versions: dict[str, str | None] = {}
    for package in ("fastapi", "sqlalchemy", "pydantic", "httpx"):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def _provider_snapshot(provider: Provider) -> dict[str, Any]:
    return {
        "id": provider.id,
        "name": provider.name,
        "kind": provider.kind,
        "base_url": provider.base_url,
        "models": list(provider.models or []),
        "input_cost_per_1m": float(provider.input_cost_per_1m or 0.0),
        "output_cost_per_1m": float(provider.output_cost_per_1m or 0.0),
    }


def _git_commit() -> str | None:
    repo_root = Path(__file__).resolve().parents[3]
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    value = completed.stdout.strip()
    return value or None


def _build_arms(
    asset: PromptAsset,
    asset_type: str,
    baseline_binding: dict[str, Any],
    candidate_binding: dict[str, Any],
    skill_modes: list[str],
) -> tuple[str, dict[str, dict[str, Any]], list[str]]:
    if asset_type == "prompt":
        arms = {
            "v1": {
                "arm": "v1",
                "role": "control",
                "skill_mode": None,
                "version_id": baseline_binding["version_id"],
                "prompt": {**copy.deepcopy(baseline_binding), "name": asset.name},
                "forced_skill": None,
                "target_skill": None,
            },
            "v2": {
                "arm": "v2",
                "role": "candidate",
                "skill_mode": None,
                "version_id": candidate_binding["version_id"],
                "prompt": {**copy.deepcopy(candidate_binding), "name": asset.name},
                "forced_skill": None,
                "target_skill": None,
            },
        }
        return "prompt_ab", arms, []

    arms: dict[str, dict[str, Any]] = {}
    for mode in skill_modes:
        for label in SKILL_ARM_LABELS:
            key = f"{mode}:{label}"
            if label == "control":
                arms[key] = {
                    "arm": "control",
                    "role": "control",
                    "skill_mode": mode,
                    "version_id": None,
                    "prompt": None,
                    "forced_skill": None,
                    "target_skill": {"asset_id": asset.id, "name": asset.name},
                }
                continue
            binding = baseline_binding if label == "v1" else candidate_binding
            target_skill = {**copy.deepcopy(binding), "name": asset.name}
            forced_skill = copy.deepcopy(target_skill) if mode == "forced" else None
            arms[key] = {
                "arm": label,
                "role": "baseline" if label == "v1" else "candidate",
                "skill_mode": mode,
                "version_id": binding["version_id"],
                "prompt": None,
                "forced_skill": forced_skill,
                "target_skill": target_skill,
            }
    return "skill_ablation", arms, list(skill_modes)


def build_experiment_snapshot(
    db: Session,
    settings: Settings,
    *,
    experiment_id: str,
    asset: PromptAsset,
    dataset: EvalDataset,
    provider: Provider,
    baseline: PromptVersion,
    candidate: PromptVersion,
    model: str,
    requested_trials: int,
    seed: int,
    skill_modes: list[str],
    executor_mode: str | None,
    bootstrap_samples: int,
    confidence: float,
    gate_config: dict[str, Any],
    created_by: str,
) -> dict[str, Any]:
    workspace_id = asset.workspace_id
    baseline_binding = _version_binding(asset, baseline)
    candidate_binding = _version_binding(asset, candidate)
    if asset.asset_type == "skill":
        modes = list(dict.fromkeys(skill_modes or ["forced", "autonomous"]))
        for mode in modes:
            if mode not in {"forced", "autonomous"}:
                raise ExperimentValidationError("skill_modes entries must be 'forced' or 'autonomous'")
    else:
        modes = []
    design, arms, skill_modes_out = _build_arms(asset, asset.asset_type, baseline_binding, candidate_binding, modes)
    dataset_snapshot, dataset_counts = _snapshot_dataset(
        db, dataset, workspace_id, asset=asset, baseline=baseline, candidate=candidate
    )
    resolved_mode = normalize_executor_mode(executor_mode or settings.agent_eval_executor_mode or "simulated")
    if resolved_mode not in {"simulated", "local_workspace"}:
        raise ExperimentValidationError("executor_mode must be 'simulated' or 'local_workspace'")
    evidence_environment = evidence_environment_from_gate_config(gate_config, default=settings.evaluation_environment)
    if evidence_environment not in {"development", "staging", "production"}:
        raise ExperimentValidationError("evidence.environment must be development, staging or production")
    policy_snapshot = snapshot_tool_policies(db)
    policy_revision = latest_policy_revision(db, workspace_id)
    created_at = utcnow()
    execution = {
        "trials": int(requested_trials),
        "seed": int(seed),
        "executor_mode": resolved_mode,
        "judge_mode": "heuristic",
        "judge_model": None,
        "max_steps": int(settings.agent_eval_max_steps),
        "max_tool_calls": int(settings.agent_eval_max_tool_calls),
        "token_budget": int(settings.agent_eval_token_budget),
        "timeout_seconds": float(settings.agent_eval_timeout_seconds),
        "max_concurrency": int(settings.agent_eval_max_concurrency),
        "evaluation_environment": evidence_environment,
        "scoring_version": SCORING_CONTRACT_VERSION,
    }
    statistics = {
        "method": "paired_task_cluster_bootstrap",
        "bootstrap_samples": int(bootstrap_samples),
        "seed": int(seed),
        "confidence": float(confidence),
        "resample_unit": "task",
        "percentile_method": "linear",
        "multiple_comparison": "holm",
        "min_cases": 20,
        "min_trials": 3,
        "note": "Reliability thresholds are advisory until the automated gate report is generated.",
    }
    payload: dict[str, Any] = {
        "schema_version": 1,
        "experiment_id": experiment_id,
        "design": design,
        "created_at": iso(created_at),
        "created_by": created_by,
        "asset": {
            "id": asset.id,
            "workspace_id": workspace_id,
            "name": asset.name,
            "asset_type": asset.asset_type,
            "description": asset.description or "",
            "active_version_id": asset.active_version_id,
            "versions": {
                "baseline": baseline_binding,
                "candidate": candidate_binding,
            },
        },
        "dataset": dataset_snapshot,
        "dataset_counts": dataset_counts,
        "provider": _provider_snapshot(provider),
        "model": model.strip(),
        "model_revision": (provider.options or {}).get("model_revision"),
        "inference": {
            "temperature": 0.2,
            "stream": False,
            "top_p": None,
            "max_tokens": None,
        },
        "scoring": {
            "mode": "heuristic",
            "judge_mode": "heuristic",
            "judge_model": None,
            "agent_pass_overall": 0.7,
            "qa_pass_overall": 0.6,
            "independent_acceptance": True,
            "version": SCORING_CONTRACT_VERSION,
            "contract": scoring_contract_snapshot(),
        },
        "execution": execution,
        "skill_modes": skill_modes_out,
        "arms": arms,
        "tool_policies": policy_snapshot,
        "tool_policy_revision": {
            "id": policy_revision.id if policy_revision is not None else None,
            "revision": policy_revision.revision if policy_revision is not None else None,
            "content_hash": policy_revision.content_hash if policy_revision is not None else None,
        },
        "tool_schemas": {
            "bindings": [
                {
                    "name": item["name"],
                    "asset_id": item["asset_id"],
                    "version_id": item["version_id"],
                    "version": item["version"],
                    "content_hash": item["content_hash"],
                }
                for case in (dataset_snapshot.get("cases") or [])
                for item in (case.get("tool_schema_bindings") or [])
                if isinstance(item, dict) and item.get("name")
            ],
        },
        "tooling": {
            "environment_image": None,
            "environment_kind": "local_workspace_directory"
            if resolved_mode == "local_workspace"
            else "simulated_tool_environment",
            "dependencies": _dependency_versions(),
            "tool_schema_asset_count": len(
                {
                    item["asset_id"]
                    for case in (dataset_snapshot.get("cases") or [])
                    for item in (case.get("tool_schema_bindings") or [])
                    if isinstance(item, dict) and item.get("asset_id")
                }
            ),
        },
        "approval_and_failure_scenarios": {
            "simulated_approval_cases": dataset_counts["simulated_approval_cases"],
            "skill_load_failure_cases": dataset_counts["skill_load_failure_cases"],
            "policy_snapshot_count": len(policy_snapshot),
        },
        "gate_config": copy.deepcopy(gate_config or {}),
        "statistics": statistics,
        "environment": {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "git_commit": _git_commit(),
        },
        "reproducibility": {
            "frozen_dataset": True,
            "frozen_assets": True,
            "frozen_policies": True,
            "frozen_provider_config": True,
            "deterministic_mock": provider.kind == "mock",
            "live_model": provider.kind != "mock",
            "provider_randomness": "deterministic_mock" if provider.kind == "mock" else "not_fixed_recorded",
            "paired_seed": True,
            "paired_fault_scenarios": True,
            "executor_mode": resolved_mode,
            "labels_evaluation_only": True,
            "workspace_execution_evidence": resolved_mode == "local_workspace",
            "content_retrievable": True,
            "evaluation_environment": evidence_environment,
            "scoring_version": SCORING_CONTRACT_VERSION,
        },
    }
    payload["snapshot_hash"] = canonical_hash(payload)
    return payload


def normalized_snapshot_for_arm(snapshot: dict[str, Any], arm_key: str) -> dict[str, dict[str, Any]]:
    """Return the arm config from a snapshot (validates presence)."""
    arms = snapshot.get("arms") if isinstance(snapshot.get("arms"), dict) else {}
    config = arms.get(arm_key)
    if not isinstance(config, dict):
        raise ExperimentValidationError(f"Arm '{arm_key}' is not present in the snapshot")
    return config


def cases_for_arm(snapshot: dict[str, Any], arm_key: str) -> list[dict[str, Any]]:
    config = normalized_snapshot_for_arm(snapshot, arm_key)
    design = snapshot.get("design")
    execution = snapshot.get("execution") if isinstance(snapshot.get("execution"), dict) else {}
    target = config.get("target_skill") if isinstance(config.get("target_skill"), dict) else None
    target_id = target.get("asset_id") if target else None
    mode = config.get("skill_mode")
    arm = config.get("arm")
    raw_cases = (snapshot.get("dataset") or {}).get("cases") or []
    cases: list[dict[str, Any]] = []
    for raw_case in raw_cases:
        case = copy.deepcopy(raw_case)
        bindings = [
            copy.deepcopy(item)
            for item in (case.get("skill_candidate_bindings") or [])
            if isinstance(item, dict) and item.get("asset_id") and item.get("version_id")
        ]
        if design == "prompt_ab":
            case["skill_candidates"] = bindings
        else:
            if arm == "control" or mode == "forced":
                catalog = [item for item in bindings if item["asset_id"] != target_id]
            else:
                catalog = []
                for item in bindings:
                    if target_id and item["asset_id"] == target_id and target:
                        catalog.append(_catalog_binding(target))
                    else:
                        catalog.append(item)
            case["skill_candidates"] = catalog
            case["executor_mode"] = normalize_executor_mode(execution.get("executor_mode") or "simulated")
        cases.append(case)
    return cases


def create_prompt_experiment(
    db: Session,
    settings: Settings,
    asset_id: str,
    payload: Any,
    *,
    workspace_id: str = "ws_default",
) -> PromptExperiment:
    asset = db.get(PromptAsset, asset_id)
    if asset is None or asset.workspace_id != workspace_id:
        raise ExperimentNotFoundError("Prompt asset not found")
    if asset.asset_type not in {"prompt", "skill"}:
        raise ExperimentValidationError("Only prompt and skill assets support ablation experiments")
    dataset = db.get(EvalDataset, payload.dataset_id)
    if dataset is None or dataset.workspace_id != workspace_id:
        raise ExperimentNotFoundError("Dataset not found")
    provider = db.get(Provider, payload.provider_id)
    if provider is None or not provider.enabled:
        raise ExperimentNotFoundError("Provider not found or disabled")
    model = payload.model.strip()
    if not model:
        raise ExperimentValidationError("model is required")
    baseline, candidate = _resolve_versions(db, asset, payload.baseline_version, payload.candidate_version)
    experiment_id = new_id("pex")
    snapshot = build_experiment_snapshot(
        db,
        settings,
        experiment_id=experiment_id,
        asset=asset,
        dataset=dataset,
        provider=provider,
        baseline=baseline,
        candidate=candidate,
        model=model,
        requested_trials=payload.trials,
        seed=payload.seed,
        skill_modes=list(payload.skill_modes or []),
        executor_mode=payload.executor_mode,
        bootstrap_samples=payload.bootstrap_samples,
        confidence=payload.confidence,
        gate_config=dict(payload.gate_config or {}),
        created_by=payload.created_by,
    )
    workspace = asset.workspace_id
    cases_count = int(snapshot["dataset"]["case_count"])
    arm_runs: dict[str, Any] = {}
    for arm_key, arm_cfg in snapshot["arms"].items():
        run = EvalRun(
            id=new_id("evx"),
            workspace_id=workspace,
            dataset_id=dataset.id,
            provider_id=provider.id,
            provider_name=provider.name,
            model=model,
            judge_mode="heuristic",
            judge_model=None,
            judge_provider_id=None,
            status="pending",
            total_cases=cases_count,
            trials=payload.trials,
            experiment_id=experiment_id,
            arm=arm_key,
            prompt_asset_id=asset.id if asset.asset_type == "prompt" else None,
            prompt_version_id=arm_cfg.get("version_id") if asset.asset_type == "prompt" else None,
            skill_mode=arm_cfg.get("skill_mode"),
            scoring_version=SCORING_CONTRACT_VERSION,
            experiment_snapshot={
                "experiment_id": experiment_id,
                "snapshot_hash": snapshot["snapshot_hash"],
            },
        )
        db.add(run)
        arm_runs[arm_key] = {
            "run_id": run.id,
            "arm": arm_cfg.get("arm"),
            "role": arm_cfg.get("role"),
            "skill_mode": arm_cfg.get("skill_mode"),
            "version_id": arm_cfg.get("version_id"),
            "status": "pending",
            "error": None,
        }
    experiment = PromptExperiment(
        id=experiment_id,
        workspace_id=workspace,
        asset_id=asset.id,
        asset_type=asset.asset_type,
        design=snapshot["design"],
        status="pending",
        dataset_id=dataset.id,
        provider_id=provider.id,
        model=model,
        trials=payload.trials,
        seed=payload.seed,
        executor_mode=snapshot["execution"]["executor_mode"],
        baseline_version_id=baseline.id,
        candidate_version_id=candidate.id,
        skill_modes=list(snapshot["skill_modes"]),
        arm_runs=arm_runs,
        experiment_snapshot=snapshot,
        snapshot_hash=snapshot["snapshot_hash"],
        metrics={},
        scoring_version=SCORING_CONTRACT_VERSION,
        created_by=payload.created_by,
    )
    db.add(experiment)
    db.flush()
    return experiment


async def run_experiment(
    experiment_id: str,
    factory: sessionmaker[Session],
    settings: Settings,
) -> None:
    with factory() as db:
        experiment = db.get(PromptExperiment, experiment_id)
        if experiment is None:
            return
        snapshot = experiment.experiment_snapshot
        try:
            verify_frozen_snapshot(snapshot, experiment.snapshot_hash)
        except ValueError as exc:
            experiment.status = "failed"
            experiment.error = str(exc)[:4000]
            experiment.finished_at = utcnow()
            db.commit()
            return
        arm_runs = copy.deepcopy(experiment.arm_runs or {})
        experiment.status = "running"
        experiment.error = None
        experiment.started_at = experiment.started_at or utcnow()
        experiment.finished_at = None
        db.commit()

    try:
        for arm_key in snapshot["arms"]:
            run_info = arm_runs.get(arm_key)
            if not isinstance(run_info, dict) or not run_info.get("run_id"):
                raise ExperimentValidationError(f"Arm '{arm_key}' has no eval run reference")
            run_info["status"] = "running"
            run_info["error"] = None
            with factory() as db:
                experiment = db.get(PromptExperiment, experiment_id)
                if experiment is not None:
                    experiment.arm_runs = copy.deepcopy(arm_runs)
                    db.commit()
            await run_eval(run_info["run_id"], factory, settings)
            with factory() as db:
                run = db.get(EvalRun, run_info["run_id"])
                if run is None or run.status != "completed":
                    run_info["status"] = run.status if run is not None else "failed"
                    run_info["error"] = (run.error if run is not None else "Evaluation run was deleted") or "failed"
                    experiment = db.get(PromptExperiment, experiment_id)
                    if experiment is not None:
                        experiment.status = "failed"
                        experiment.error = f"Arm '{arm_key}' did not complete: {run_info['error']}"[:4000]
                        experiment.arm_runs = copy.deepcopy(arm_runs)
                        experiment.finished_at = utcnow()
                        db.commit()
                    return
                run_info.update(
                    {
                        "status": "completed",
                        "error": None,
                        "passed_cases": run.passed_cases,
                        "total_cases": run.total_cases,
                        "trials": run.trials,
                        "pass_at_1": run.pass_at_1,
                        "pass_at_k": run.pass_at_k,
                        "pass_pow_k": run.pass_pow_k,
                        "avg_score": run.avg_score,
                        "total_tokens": run.total_tokens,
                        "cost_usd": run.cost_usd,
                        "finished_at": iso(run.finished_at),
                    }
                )
                experiment = db.get(PromptExperiment, experiment_id)
                if experiment is not None:
                    experiment.arm_runs = copy.deepcopy(arm_runs)
                    db.commit()

        with factory() as db:
            experiment = db.get(PromptExperiment, experiment_id)
            if experiment is None:
                return
            rows_by_arm: dict[str, list[EvalTrialResult]] = {}
            run_ids: dict[str, str] = {}
            for arm_key, run_info in arm_runs.items():
                run_id = str(run_info["run_id"])
                run_ids[arm_key] = run_id
                rows_by_arm[arm_key] = list(
                    db.scalars(
                        select(EvalTrialResult)
                        .where(EvalTrialResult.run_id == run_id)
                        .order_by(EvalTrialResult.case_id, EvalTrialResult.trial_index)
                    )
                )
            arm_configs = {key: snapshot["arms"][key] for key in arm_runs if key in snapshot["arms"]}
            metrics = compute_experiment_metrics(snapshot, arm_configs, rows_by_arm, run_ids)
            experiment.metrics = metrics
            experiment.arm_runs = copy.deepcopy(arm_runs)
            experiment.status = "completed"
            experiment.error = None
            experiment.finished_at = utcnow()
            db.commit()
    except Exception as exc:  # pragma: no cover - defensive
        with factory() as db:
            experiment = db.get(PromptExperiment, experiment_id)
            if experiment is not None:
                experiment.status = "failed"
                experiment.error = str(exc)[:4000]
                experiment.arm_runs = copy.deepcopy(arm_runs)
                experiment.finished_at = utcnow()
                db.commit()


def retry_prompt_experiment(db: Session, experiment_id: str, *, workspace_id: str = "ws_default") -> PromptExperiment:
    experiment = db.get(PromptExperiment, experiment_id)
    if experiment is None or experiment.workspace_id != workspace_id:
        raise ExperimentNotFoundError("Prompt experiment not found")
    if experiment.status == "running":
        raise ExperimentConflictError("Prompt experiment is still running")
    verify_frozen_snapshot(experiment.experiment_snapshot, experiment.snapshot_hash)
    arm_runs = copy.deepcopy(experiment.arm_runs or {})
    for run_info in arm_runs.values():
        if isinstance(run_info, dict) and run_info.get("status") != "completed":
            run_info["status"] = "pending"
            run_info["error"] = None
    experiment.arm_runs = arm_runs
    experiment.status = "pending"
    experiment.error = None
    experiment.finished_at = None
    db.flush()
    return experiment
