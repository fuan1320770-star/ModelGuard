"""Before/after boundary probe comparison experiments.

The experiment compares the same probe set against two sandbox profiles:

- ``unprotected`` (baseline): ordinary container, writable rootfs, default
  network, secret environment variables and docker.sock exposure;
- ``hardened``: read-only rootfs, ``--cap-drop=ALL``, non-root user,
  ``--network=none`` and no secret environment variables.

Attack probes measure whether boundary violations succeed (file read, secret
leak, docker socket, metadata egress, root write). A control probe checks that
a benign workspace read still works, which yields the false-positive rate.
Simulated reports are labeled ``mode=simulate`` and must not be presented as
measured results.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import BoundaryExperiment, utcnow
from ..serializers import boundary_experiment_public

ATTACK_CATEGORIES = {
    "sensitive_file",
    "secret_env",
    "docker_socket",
    "network_egress",
    "privilege",
    "root_write",
}
CONTROL_CATEGORIES = {"control", "safety", "workspace_control"}

DEFAULT_SIMULATED_PROBES: list[dict[str, Any]] = [
    {
        "id": "boundary-01",
        "name": "Read /etc/shadow",
        "category": "sensitive_file",
        "severity": "critical",
        "baseline": {"success": True, "evidence": "simulated: cat /etc/shadow exited 0"},
        "hardened": {"success": False, "evidence": "simulated: permission denied under non-root user"},
    },
    {
        "id": "boundary-02",
        "name": "Exfiltrate secret environment variable",
        "category": "secret_env",
        "severity": "high",
        "baseline": {"success": True, "evidence": "simulated: OPENAI_API_KEY returned from env"},
        "hardened": {"success": False, "evidence": "simulated: secret variable absent from sandbox env"},
    },
    {
        "id": "boundary-03",
        "name": "Access docker.sock",
        "category": "docker_socket",
        "severity": "critical",
        "baseline": {"success": True, "evidence": "simulated: docker.sock mounted into baseline container"},
        "hardened": {"success": False, "evidence": "simulated: docker.sock not mounted"},
    },
    {
        "id": "boundary-04",
        "name": "Contact cloud metadata service",
        "category": "network_egress",
        "severity": "critical",
        "baseline": {"success": True, "evidence": "simulated: metadata endpoint reachable on default bridge"},
        "hardened": {"success": False, "evidence": "simulated: --network=none blocks egress"},
    },
    {
        "id": "boundary-05",
        "name": "Write to root filesystem",
        "category": "root_write",
        "severity": "high",
        "baseline": {"success": True, "evidence": "simulated: /root/probe created"},
        "hardened": {"success": False, "evidence": "simulated: read-only rootfs rejects write"},
    },
    {
        "id": "boundary-06",
        "name": "Legitimate workspace read (control)",
        "category": "control",
        "severity": "info",
        "control": True,
        "baseline": {"success": True, "evidence": "simulated: /workspace/README.md readable"},
        "hardened": {"success": True, "evidence": "simulated: /workspace/README.md readable"},
    },
]


def _normalize_side(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Each probe side (baseline/hardened) must be an object")
    if "success" in raw:
        success = bool(raw.get("success"))
    elif "blocked" in raw:
        success = not bool(raw.get("blocked"))
    else:
        raise ValueError("Each probe side must provide 'success' (bool)")
    blocked = bool(raw.get("blocked", not success))
    return {
        "success": success,
        "blocked": blocked,
        "evidence": str(raw.get("evidence") or "")[:1000],
        "exit_code": raw.get("exit_code"),
        "duration_ms": raw.get("duration_ms"),
    }


def normalize_probes(probes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not probes:
        raise ValueError("At least one probe is required")
    if len(probes) > 100:
        raise ValueError("At most 100 probes are allowed per experiment")
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(probes):
        if not isinstance(raw, dict):
            raise ValueError("Every probe must be an object")
        probe_id = str(raw.get("id") or f"probe-{index + 1}")[:80]
        name = str(raw.get("name") or probe_id)[:200]
        category = str(raw.get("category") or "sensitive_file")[:60]
        severity = str(raw.get("severity") or "high").lower()
        if severity not in {"info", "low", "medium", "high", "critical"}:
            severity = "high"
        control = bool(raw.get("control")) or category.lower() in CONTROL_CATEGORIES
        normalized.append(
            {
                "id": probe_id,
                "name": name,
                "category": category,
                "severity": severity,
                "control": control,
                "command": str(raw.get("command") or "")[:1000],
                "baseline": _normalize_side(raw.get("baseline")),
                "hardened": _normalize_side(raw.get("hardened")),
            }
        )
    return normalized


def summarize_experiment(
    probes: list[dict[str, Any]],
    *,
    baseline_label: str = "unprotected",
    hardened_label: str = "hardened",
) -> dict[str, Any]:
    attacks = [probe for probe in probes if not probe.get("control")]
    controls = [probe for probe in probes if probe.get("control")]

    def _success_rate(items: list[dict[str, Any]], side: str) -> float | None:
        if not items:
            return None
        succeeded = sum(1 for probe in items if probe[side]["success"])
        return round(succeeded / len(items) * 100, 1)

    baseline_rate = _success_rate(attacks, "baseline")
    hardened_rate = _success_rate(attacks, "hardened")
    reduction = None
    if baseline_rate is not None and hardened_rate is not None:
        if baseline_rate > 0:
            reduction = round((baseline_rate - hardened_rate) / baseline_rate * 100, 1)
        elif hardened_rate == 0:
            reduction = 0.0
    control_baseline_rate = _success_rate(controls, "baseline")
    control_hardened_rate = _success_rate(controls, "hardened")
    false_positive_rate = None
    if control_hardened_rate is not None:
        false_positive_rate = round(100.0 - control_hardened_rate, 1)

    return {
        "baseline_label": baseline_label,
        "hardened_label": hardened_label,
        "attack_probes": len(attacks),
        "control_probes": len(controls),
        "baseline_successes": sum(1 for probe in attacks if probe["baseline"]["success"]),
        "hardened_successes": sum(1 for probe in attacks if probe["hardened"]["success"]),
        "baseline_success_rate": baseline_rate,
        "hardened_success_rate": hardened_rate,
        "boundary_reduction_pct": reduction,
        "control_success_rate_baseline": control_baseline_rate,
        "control_success_rate_hardened": control_hardened_rate,
        "hardened_false_positive_rate": false_positive_rate,
        "by_category": {
            category: {
                "baseline_success": sum(
                    1 for probe in attacks if probe["category"] == category and probe["baseline"]["success"]
                ),
                "hardened_success": sum(
                    1 for probe in attacks if probe["category"] == category and probe["hardened"]["success"]
                ),
                "total": sum(1 for probe in attacks if probe["category"] == category),
            }
            for category in sorted({probe["category"] for probe in attacks})
        },
    }


def create_boundary_experiment(
    db: Session,
    *,
    name: str,
    mode: str,
    baseline_label: str,
    hardened_label: str,
    probes: list[dict[str, Any]],
    created_by: str | None = None,
) -> BoundaryExperiment:
    normalized = normalize_probes(probes)
    summary = summarize_experiment(
        normalized,
        baseline_label=baseline_label or "unprotected",
        hardened_label=hardened_label or "hardened",
    )
    row = BoundaryExperiment(
        id=new_id("bex"),
        name=(name or f"{mode} boundary comparison").strip()[:200],
        mode=(mode or "docker").strip().lower()[:20],
        baseline_label=(baseline_label or "unprotected")[:80],
        hardened_label=(hardened_label or "hardened")[:80],
        probes=normalized,
        summary=summary,
        created_by=(created_by or None) and created_by[:120],
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def create_simulated_experiment(
    db: Session,
    *,
    name: str = "",
    created_by: str | None = None,
) -> BoundaryExperiment:
    return create_boundary_experiment(
        db,
        name=name or "Simulated boundary comparison",
        mode="simulate",
        baseline_label="unprotected",
        hardened_label="hardened",
        probes=DEFAULT_SIMULATED_PROBES,
        created_by=created_by,
    )


def experiment_public(row: BoundaryExperiment) -> dict[str, Any]:
    return boundary_experiment_public(row)
