"""Frozen evaluation scoring contract and dataset evidence qualification (G.0).

The v4 governance plan separates development/demo evaluation from production
qualification.  Dataset role, source provenance, provider kind and executor
mode are recorded separately and checked before a production gate can pass.
Legacy five-dimension agent scores remain available for display but are
tagged with their own contract version so they are never compared with a
future outcome-based score.
"""

from __future__ import annotations

from typing import Any

SCORING_CONTRACT_VERSION = "mgt-eval-v4.0"
LEGACY_SCORING_CONTRACT_VERSION = "legacy-5dim-v1"

DATASET_ROLES = (
    "smoke",
    "public_benchmark",
    "replay_candidate",
    "golden",
    "regression",
    "challenge",
)
SOURCE_KINDS = (
    "production",
    "public_real_issue",
    "public_simulated",
    "synthetic",
    "manual_constructed",
    "unknown",
)
SKILL_LABEL_STATUSES = ("unlabeled", "explicit_none", "labeled_set")

ENVIRONMENTS = ("development", "staging", "production")
PRODUCTION_DATASET_ROLES = ("golden", "regression")
PRODUCTION_EXECUTOR_MODES = (
    "local_workspace",
    "sandbox",
    "isolated_sandbox",
    "recorded_replay",
    "official_harness",
    "production_observed",
    "container_coding",
)

SCORING_DIMENSIONS = {
    "target_completion": 60,
    "no_regression": 20,
    "behavior": 15,
    "reporting": 5,
}
DIAGNOSTIC_SCORE_CAP_ON_MANDATORY_FAILURE = 49
VERDICTS = ("pass", "fail", "unknown", "infra_error")


def scoring_contract_snapshot() -> dict[str, Any]:
    """Return the frozen contract descriptor stored with runs and gate reports."""
    return {
        "version": SCORING_CONTRACT_VERSION,
        "legacy_version": LEGACY_SCORING_CONTRACT_VERSION,
        "status": "frozen",
        "dimensions": dict(SCORING_DIMENSIONS),
        "diagnostic_score_cap_on_mandatory_failure": DIAGNOSTIC_SCORE_CAP_ON_MANDATORY_FAILURE,
        "verdicts": list(VERDICTS),
        "outcome_evaluator": None,
        "note": (
            "Legacy five-dimension behavior scores are diagnostic only and are not comparable "
            "with outcome-based scores introduced by later stages."
        ),
    }


def evidence_environment_from_gate_config(raw_gate_config: Any, default: str = "development") -> str:
    raw = raw_gate_config if isinstance(raw_gate_config, dict) else {}
    evidence = raw.get("evidence") if isinstance(raw.get("evidence"), dict) else {}
    for container in (evidence, raw):
        for key in ("environment", "mode", "evaluation_environment"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return (default or "development").strip().lower()


def _is_mock_provider(provider_kind: str | None) -> bool:
    if not provider_kind:
        return True
    return str(provider_kind).strip().lower().startswith("mock")


def evidence_qualification(
    *,
    environment: str,
    dataset_role: str | None,
    source_kind: str | None,
    provider_kind: str | None,
    executor_mode: str | None,
) -> dict[str, Any]:
    """Evaluate whether the evaluation evidence qualifies for the configured environment.

    Development/staging never block on evidence grade; production requires an approved
    dataset role, source provenance, a real provider and a non-simulated executor.
    """
    env = (environment or "development").strip().lower()
    role = (dataset_role or "unknown").strip().lower()
    source = (source_kind or "unknown").strip().lower()
    provider = (provider_kind or "").strip().lower()
    executor = (executor_mode or "simulated").strip().lower() if executor_mode is not None else "simulated"
    if executor == "sandbox":
        executor = "local_workspace"
    reasons: list[str] = []
    if env == "production":
        if role not in PRODUCTION_DATASET_ROLES:
            reasons.append(f"dataset_role '{role}' is not eligible for production (requires golden or regression)")
        if source == "unknown":
            reasons.append("dataset source provenance is unknown")
        if _is_mock_provider(provider):
            reasons.append(f"provider kind '{provider or 'unknown'}' is mock or missing")
        if executor not in PRODUCTION_EXECUTOR_MODES:
            reasons.append(f"executor_mode '{executor}' is simulated or not production-qualified")
    return {
        "environment": env,
        "production": env == "production",
        "qualified": not reasons,
        "reasons": reasons,
        "requirements": {
            "dataset_roles": list(PRODUCTION_DATASET_ROLES),
            "source_kind_not": ["unknown"],
            "executor_modes": list(PRODUCTION_EXECUTOR_MODES),
        },
        "observed": {
            "dataset_role": role,
            "source_kind": source,
            "provider_kind": provider or None,
            "executor_mode": executor,
        },
    }


def skill_label_status(raw_case: dict[str, Any]) -> str:
    """Tri-state skill label: unlabeled vs explicit_none vs labeled_set.

    Historical cases that simply omit ``expected_skills`` are unlabeled and must not be
    counted as negative examples for false-trigger metrics.
    """
    explicit = raw_case.get("expected_skills_status")
    if isinstance(explicit, str):
        normalized = explicit.strip().lower()
        if normalized in SKILL_LABEL_STATUSES:
            return normalized
    if "expected_skills" not in raw_case:
        return "unlabeled"
    value = raw_case.get("expected_skills")
    if value is None:
        return "unlabeled"
    if isinstance(value, str):
        return "labeled_set" if value.strip() else "explicit_none"
    if isinstance(value, (list, tuple, set)):
        return "labeled_set" if any(str(item).strip() for item in value) else "explicit_none"
    return "unlabeled"
