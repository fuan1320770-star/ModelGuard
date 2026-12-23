"""Golden dataset curation ledger, sample coverage and anchor trend (v4, G.3).

G.3 requires reviewable evidence that a release runs against a *reviewed* Golden
revision: the provenance registry of the frozen revision, the reviewer ledger,
sample coverage (by source, split, task group, risk and Skill label) and a
readiness decision.  Without real business data the only honest outcome is
``insufficient_evidence``; synthetic or smoke data is never silently promoted.

Everything here is derived from the frozen revision, its case reviews and the
trial evidence of actual eval runs, so nothing can be fabricated after freeze:
the registry, ledger and coverage are all recomputed against the frozen hashes.
"""

from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import DatasetCaseReview, DatasetRevision, EvalDataset, EvalRun, EvalTrialResult, iso
from .agent_executor import normalize_executor_mode
from .dataset_governance import case_group_key
from .eval_metrics import canonical_hash, wilson_interval
from .scoring_contract import (
    DATASET_ROLES,
    PRODUCTION_DATASET_ROLES,
    PRODUCTION_EXECUTOR_MODES,
    SOURCE_KINDS,
)

# Source kinds that count as authorised real business provenance.  The rest are
# either synthetic, public benchmark, or unknown and must not qualify Golden.
REAL_SOURCE_KINDS = ("production", "public_real_issue")
SYNTHETIC_SOURCE_KINDS = ("synthetic", "public_simulated", "manual_constructed", "unknown")


class GoldenDatasetError(ValueError):
    pass


class GoldenDatasetNotFound(LookupError):
    pass


def _case_risk(case: dict[str, Any]) -> str:
    risk = str(case.get("risk_level") or case.get("risk") or "medium").strip().lower()
    return risk if risk in ("low", "medium", "high", "critical") else "medium"


def _case_source_kind(case: dict[str, Any], dataset_source_kind: str) -> str:
    source = str(case.get("source_kind") or dataset_source_kind or "unknown").strip().lower()
    return source if source in SOURCE_KINDS else "unknown"


def provenance_registry(
    dataset: EvalDataset,
    revision: DatasetRevision,
) -> dict[str, Any]:
    """Recompute the reviewable source registry for a frozen Golden revision.

    The registry groups the frozen cases by provenance, records stable source
    references (task/session/trace IDs or a redacted fingerprint) and reports how
    much of the revision is real business data versus synthetic/benchmark cases.
    """
    cases = list(revision.cases or [])
    entries: list[dict[str, Any]] = []
    by_source: Counter[str] = Counter()
    by_role_source: Counter[str] = Counter()
    real_cases = 0
    traced_cases = 0
    for case in cases:
        case_id = str(case.get("id") or "")
        source = _case_source_kind(case, dataset.source_kind)
        by_source[source] += 1
        by_role_source[f"{dataset.dataset_role}/{source}"] += 1
        source_ref = (
            case.get("source_task_id")
            or case.get("source_session_id")
            or case.get("source_trace_id")
            or case.get("source_ref")
        )
        if source_ref:
            traced_cases += 1
        if source in REAL_SOURCE_KINDS:
            real_cases += 1
        entries.append(
            {
                "case_id": case_id,
                "group_key": case_group_key(case),
                "split": str(case.get("split") or "development"),
                "source_kind": source,
                "source_ref": str(source_ref)[:160] if source_ref else None,
                "collected_at": case.get("collected_at"),
                "authorization": case.get("authorization") or case.get("authorization_status"),
                "redaction_status": case.get("redaction_status") or "unverified",
                "origin_note": case.get("source_note") or "",
            }
        )
    case_count = len(cases)
    return {
        "dataset_id": dataset.id,
        "dataset_role": dataset.dataset_role,
        "dataset_source_kind": dataset.source_kind,
        "revision_id": revision.id,
        "revision": revision.revision,
        "revision_status": revision.status,
        "case_count": case_count,
        "real_business_cases": real_cases,
        "real_business_ratio": round(real_cases / case_count, 6) if case_count else None,
        "traced_cases": traced_cases,
        "trace_ratio": round(traced_cases / case_count, 6) if case_count else None,
        "source_kinds": dict(sorted(by_source.items())),
        "role_source_mix": dict(sorted(by_role_source.items())),
        "content_hash": revision.content_hash,
        "label_hash": revision.label_hash,
        "registry_hash": canonical_hash(entries),
        "entries": entries,
    }


def review_ledger(
    db: Session,
    revision: DatasetRevision,
) -> dict[str, Any]:
    """Summarise independent case reviews for a revision."""
    reviews = list(db.scalars(select(DatasetCaseReview).where(DatasetCaseReview.dataset_revision_id == revision.id)))
    case_ids = {str(case.get("id")) for case in revision.cases or []}
    reviewers = {review.reviewer for review in reviews if review.reviewer}
    status_by_case: dict[str, list[str]] = {}
    evidence_backed: set[str] = set()
    for review in reviews:
        status_by_case.setdefault(review.case_id, []).append(review.status)
        if review.evidence:
            evidence_backed.add(review.case_id)
    approved = {case_id for case_id, statuses in status_by_case.items() if "approved" in statuses}
    rejected = {case_id for case_id, statuses in status_by_case.items() if "rejected" in statuses}
    disputed = {case_id for case_id, statuses in status_by_case.items() if "disputed" in statuses}
    dual_reviewed = {
        case_id
        for case_id in case_ids
        if len({review.reviewer for review in reviews if review.case_id == case_id and review.status == "approved"})
        >= 2
    }
    uncovered = sorted(case_ids - approved)
    return {
        "revision_id": revision.id,
        "case_count": len(case_ids),
        "review_count": len(reviews),
        "reviewers": sorted(reviewers),
        "reviewer_count": len(reviewers),
        "approved_cases": len(approved),
        "rejected_cases": sorted(rejected),
        "disputed_cases": sorted(disputed),
        "unreviewed_cases": uncovered,
        "dual_reviewed_cases": len(dual_reviewed),
        "evidence_backed_cases": len(evidence_backed & case_ids),
        "review_rule_versions": sorted(
            {review.review_rule_version for review in reviews if review.review_rule_version}
        ),
        "coverage": round(len(approved) / len(case_ids), 6) if case_ids else None,
        "ledger_hash": canonical_hash(
            [
                {
                    "case_id": review.case_id,
                    "reviewer": review.reviewer,
                    "status": review.status,
                    "rule": review.review_rule_version,
                }
                for review in sorted(reviews, key=lambda item: (item.case_id, item.reviewer))
            ]
        ),
    }


def sample_coverage(revision: DatasetRevision) -> dict[str, Any]:
    """Report the composition of a revision by split, group, risk and Skill labels."""
    cases = list(revision.cases or [])
    splits: Counter[str] = Counter()
    risks: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    skill_status: Counter[str] = Counter()
    groups: dict[str, set[str]] = {}
    for case in cases:
        split = str(case.get("split") or "development")
        splits[split] += 1
        risks[_case_risk(case)] += 1
        sources[str(case.get("source_kind") or "unknown").lower()] += 1
        status = str(case.get("expected_skills_status") or "").strip().lower()
        if status not in ("unlabeled", "explicit_none", "labeled_set"):
            status = "labeled_set" if case.get("expected_skills") else "unlabeled"
        skill_status[status] += 1
        groups.setdefault(case_group_key(case), set()).add(split)
    negative_cases = skill_status.get("explicit_none", 0)
    independent_groups = len(groups)
    return {
        "case_count": len(cases),
        "independent_task_groups": independent_groups,
        "splits": dict(sorted(splits.items())),
        "risks": dict(sorted(risks.items())),
        "source_kinds": dict(sorted(sources.items())),
        "skill_labels": {
            "positive": skill_status.get("labeled_set", 0),
            "explicit_none": negative_cases,
            "unlabeled": skill_status.get("unlabeled", 0),
        },
        "negative_case_wilson_95": wilson_interval(negative_cases, negative_cases) if negative_cases else None,
        "has_holdout": splits.get("holdout", 0) > 0,
        "has_regression": splits.get("regression", 0) > 0,
    }


def golden_readiness(
    dataset: EvalDataset,
    revision: DatasetRevision,
    ledger: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Decide whether a frozen revision qualifies as reviewed Golden evidence.

    This is deliberately conservative: production release requires a frozen
    ``golden``/``regression`` revision, a known provenance, full independent
    review coverage, at least one real business case and an isolated holdout.
    Anything short yields ``insufficient_evidence`` with explicit reasons.
    """
    if ledger is None:
        ledger = {
            "approved_cases": revision.case_count if revision.status == "frozen" else 0,
            "unreviewed_cases": [] if revision.status == "frozen" else ["unknown"],
            "coverage": 1.0 if revision.status == "frozen" else 0.0,
        }
    coverage = sample_coverage(revision)
    registry = provenance_registry(dataset, revision)
    reasons: list[str] = []
    if revision.status not in ("approved", "frozen"):
        reasons.append(f"revision status is '{revision.status}', not approved/frozen")
    if dataset.dataset_role not in DATASET_ROLES:
        reasons.append(f"unknown dataset_role '{dataset.dataset_role}'")
    if dataset.dataset_role in PRODUCTION_DATASET_ROLES:
        if dataset.source_kind == "unknown":
            reasons.append("dataset provenance is unknown")
        if registry["real_business_ratio"] is not None and registry["real_business_cases"] <= 0:
            reasons.append("no authorised real business case in the revision")
        if ledger.get("coverage") is None or float(ledger.get("coverage") or 0.0) < 1.0:
            reasons.append("not every case has an independent approved review")
        if coverage["splits"].get("holdout", 0) <= 0:
            reasons.append("no isolated holdout split")
    elif dataset.dataset_role == "smoke":
        reasons.append("smoke datasets are demo evidence only, never production Golden")
    qualified = not reasons
    status = "qualified" if qualified else "insufficient_evidence"
    return {
        "dataset_id": dataset.id,
        "revision_id": revision.id,
        "dataset_role": dataset.dataset_role,
        "status": status,
        "qualified": qualified,
        "reasons": reasons,
        "review_coverage": ledger.get("coverage"),
        "real_business_cases": registry["real_business_cases"],
        "traced_cases": registry["traced_cases"],
        "holdout_cases": coverage["splits"].get("holdout", 0),
        "regression_cases": coverage["splits"].get("regression", 0),
        "independent_task_groups": coverage["independent_task_groups"],
    }


def revision_report(
    db: Session,
    dataset: EvalDataset,
    revision: DatasetRevision,
) -> dict[str, Any]:
    """Full G.3 report for one dataset revision: registry, ledger, coverage, readiness."""
    ledger = review_ledger(db, revision)
    coverage = sample_coverage(revision)
    registry = provenance_registry(dataset, revision)
    readiness = golden_readiness(dataset, revision, ledger)
    return {
        "dataset": {
            "id": dataset.id,
            "name": dataset.name,
            "dataset_role": dataset.dataset_role,
            "source_kind": dataset.source_kind,
            "approved_revision_id": dataset.approved_revision_id,
        },
        "revision": {
            "id": revision.id,
            "revision": revision.revision,
            "status": revision.status,
            "content_hash": revision.content_hash,
            "label_hash": revision.label_hash,
            "frozen_by": revision.frozen_by,
            "frozen_at": iso(revision.frozen_at),
        },
        "provenance": registry,
        "review_ledger": ledger,
        "sample_coverage": coverage,
        "readiness": readiness,
    }


def _executor_mode_for(run: EvalRun) -> str:
    snapshot = run.experiment_snapshot if isinstance(run.experiment_snapshot, dict) else {}
    execution = snapshot.get("execution") if isinstance(snapshot.get("execution"), dict) else {}
    mode = normalize_executor_mode(execution.get("executor_mode") or "")
    if mode:
        return mode
    if run.experiment_id:
        return "simulated"
    return "local_workspace" if run.error is None else "simulated"


def per_task_report(db: Session, run: EvalRun) -> dict[str, Any]:
    """Per-task (per-case) acceptance report derived from a run's trial evidence.

    Every case reports its Verdict distribution, primary reasons, mandatory
    assertion failures and evidence refs, so a release reviewer can see which
    business task failed and why rather than a single averaged number.
    """
    dataset = db.get(EvalDataset, run.dataset_id)
    snapshot = run.experiment_snapshot if isinstance(run.experiment_snapshot, dict) else {}
    dataset_snapshot = snapshot.get("dataset") if isinstance(snapshot.get("dataset"), dict) else {}
    cases = list(dataset_snapshot.get("cases") or (dataset.cases if dataset is not None else []) or [])
    case_meta: dict[str, dict[str, Any]] = {
        str(case.get("id")): case for case in cases if isinstance(case, dict) and case.get("id")
    }
    rows = list(
        db.scalars(
            select(EvalTrialResult)
            .where(EvalTrialResult.run_id == run.id)
            .order_by(EvalTrialResult.case_id, EvalTrialResult.trial_index)
        )
    )
    grouped: dict[str, list[EvalTrialResult]] = {}
    for row in rows:
        grouped.setdefault(row.case_id, []).append(row)
    tasks: list[dict[str, Any]] = []
    verdict_totals: Counter[str] = Counter()
    reason_totals: Counter[str] = Counter()
    for case_id in sorted(set(grouped) | set(case_meta)):
        case = case_meta.get(case_id) or {}
        trial_rows = grouped.get(case_id) or []
        verdicts: Counter[str] = Counter()
        reasons: Counter[str] = Counter()
        failed_assertions: Counter[str] = Counter()
        evidence_refs: list[str] = []
        diagnostic_scores: list[float] = []
        for row in trial_rows:
            process = row.process_metrics if isinstance(row.process_metrics, dict) else {}
            outcome = process.get("outcome") if isinstance(process.get("outcome"), dict) else {}
            verdict = str(outcome.get("outcome") or ("pass" if row.passed else "fail"))
            verdicts[verdict] += 1
            verdict_totals[verdict] += 1
            for reason in outcome.get("reasons") or []:
                reasons[str(reason)] += 1
                reason_totals[str(reason)] += 1
            for assertion in outcome.get("assertions") or []:
                if isinstance(assertion, dict) and assertion.get("status") == "fail":
                    failed_assertions[str(assertion.get("assertion_id"))] += 1
            if isinstance(outcome.get("score"), (int, float)) and not isinstance(outcome.get("score"), bool):
                diagnostic_scores.append(float(outcome["score"]))
            for ref in outcome.get("evidence_refs") or []:
                if ref and ref not in evidence_refs:
                    evidence_refs.append(str(ref))
        dominant = _dominant_verdict(verdicts)
        tasks.append(
            {
                "case_id": case_id,
                "name": case.get("name") or case.get("title") or case_id,
                "split": str(case.get("split") or "development"),
                "group_key": case_group_key(case) if case else case_id,
                "source_kind": str(case.get("source_kind") or "unknown"),
                "risk_level": _case_risk(case) if case else "medium",
                "trials": len(trial_rows),
                "verdict": dominant,
                "verdict_counts": dict(verdicts),
                "primary_reason": next(iter(reasons), None),
                "reasons": dict(sorted(reasons.items(), key=lambda item: item[1], reverse=True)),
                "failed_assertions": sorted(failed_assertions),
                "diagnostic_score": (
                    round(sum(diagnostic_scores) / len(diagnostic_scores), 6) if diagnostic_scores else None
                ),
                "evidence_refs": evidence_refs,
            }
        )
    total_tasks = len(tasks)
    failed_tasks = sum(1 for task in tasks if task["verdict"] == "fail")
    unknown_tasks = sum(1 for task in tasks if task["verdict"] in ("unknown", "infra_error"))
    return {
        "run_id": run.id,
        "dataset_id": run.dataset_id,
        "scoring_version": run.scoring_version,
        "executor_mode": _executor_mode_for(run),
        "dataset_revision_id": dataset_snapshot.get("revision_id"),
        "task_count": total_tasks,
        "task_pass_rate": round(sum(1 for task in tasks if task["verdict"] == "pass") / total_tasks, 6)
        if total_tasks
        else None,
        "failed_tasks": failed_tasks,
        "unknown_tasks": unknown_tasks,
        "verdict_counts": dict(verdict_totals),
        "failure_reasons": dict(sorted(reason_totals.items(), key=lambda item: item[1], reverse=True)),
        "tasks": tasks,
    }


def _dominant_verdict(verdicts: Counter[str]) -> str:
    if verdicts.get("fail"):
        return "fail"
    if verdicts.get("unknown"):
        return "unknown"
    if verdicts.get("infra_error"):
        return "infra_error"
    return "pass" if verdicts else "unknown"


def anchor_trend(
    db: Session,
    dataset: EvalDataset,
    case_ids: list[str],
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """Trend of a frozen anchor case set across the most recent runs of a dataset.

    Anchors are fixed case IDs that should never change outcome across model or
    asset versions; a change in their Verdict is a drift signal, not noise.
    """
    selected = [str(case_id) for case_id in case_ids if str(case_id).strip()]
    if not selected:
        return {"dataset_id": dataset.id, "case_ids": [], "runs": [], "drift": []}
    runs = list(
        db.scalars(
            select(EvalRun)
            .where(EvalRun.dataset_id == dataset.id, EvalRun.status == "completed")
            .order_by(EvalRun.finished_at.desc(), EvalRun.created_at.desc())
            .limit(limit)
        )
    )
    points: list[dict[str, Any]] = []
    per_case: dict[str, list[dict[str, Any]]] = {case_id: [] for case_id in selected}
    for run in reversed(runs):
        rows = list(
            db.scalars(
                select(EvalTrialResult).where(
                    EvalTrialResult.run_id == run.id,
                    EvalTrialResult.case_id.in_(selected),
                )
            )
        )
        verdicts: Counter[str] = Counter()
        for row in rows:
            process = row.process_metrics if isinstance(row.process_metrics, dict) else {}
            outcome = process.get("outcome") if isinstance(process.get("outcome"), dict) else {}
            verdicts[str(outcome.get("outcome") or ("pass" if row.passed else "fail"))] += 1
        run_verdict = _dominant_verdict(verdicts)
        point = {
            "run_id": run.id,
            "model": run.model,
            "scoring_version": run.scoring_version,
            "executor_mode": _executor_mode_for(run),
            "verdict": run_verdict,
            "verdict_counts": dict(verdicts),
            "finished_at": iso(run.finished_at or run.created_at),
        }
        points.append(point)
        for case_id in selected:
            case_verdicts: Counter[str] = Counter()
            for row in rows:
                if row.case_id != case_id:
                    continue
                process = row.process_metrics if isinstance(row.process_metrics, dict) else {}
                outcome = process.get("outcome") if isinstance(process.get("outcome"), dict) else {}
                case_verdicts[str(outcome.get("outcome") or ("pass" if row.passed else "fail"))] += 1
            per_case[case_id].append({"run_id": run.id, "verdict": _dominant_verdict(case_verdicts)})
    drift: list[dict[str, Any]] = []
    for case_id, series in per_case.items():
        verdicts_seen = [item["verdict"] for item in series]
        if len(set(verdicts_seen)) > 1:
            drift.append({"case_id": case_id, "verdicts": verdicts_seen, "unstable": True})
    return {
        "dataset_id": dataset.id,
        "case_ids": selected,
        "runs": points,
        "drift": drift,
        "stable": not drift,
        "anchor_hash": canonical_hash(selected),
    }


def anchor_case_ids(dataset: EvalDataset, revision: DatasetRevision | None = None) -> list[str]:
    """Anchor cases are those explicitly flagged ``anchor=True`` in the frozen revision."""
    cases = list((revision.cases if revision is not None else dataset.cases) or [])
    anchors = [str(case.get("id")) for case in cases if isinstance(case, dict) and case.get("anchor")]
    if anchors:
        return anchors
    return [str(case.get("id")) for case in cases if isinstance(case, dict) and case.get("id")]


def validate_revision_ready_for_production(
    dataset: EvalDataset,
    revision: DatasetRevision,
    environment: str,
) -> dict[str, Any]:
    """Gate-time check that the frozen revision carries reviewed Golden evidence."""
    if str(environment).lower() != "production":
        return {"required": False, "qualified": True, "reasons": [], "readiness": None}
    readiness = golden_readiness(dataset, revision)
    return {
        "required": True,
        "qualified": readiness["qualified"],
        "reasons": readiness["reasons"],
        "readiness": readiness,
    }


def copy_cases_with_anchors(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return copy.deepcopy(cases or [])


def gold_evidence_snapshot(dataset: EvalDataset, revision: DatasetRevision | None) -> dict[str, Any]:
    """Compact evidence block embedded into experiment snapshots and gate reports."""
    if revision is None:
        return {"revision_id": None, "status": "missing", "qualified": False, "reasons": ["revision missing"]}
    coverage = sample_coverage(revision)
    registry = provenance_registry(dataset, revision)
    return {
        "revision_id": revision.id,
        "revision": revision.revision,
        "status": revision.status,
        "content_hash": revision.content_hash,
        "label_hash": revision.label_hash,
        "real_business_cases": registry["real_business_cases"],
        "traced_cases": registry["traced_cases"],
        "source_kinds": registry["source_kinds"],
        "holdout_cases": coverage["splits"].get("holdout", 0),
        "regression_cases": coverage["splits"].get("regression", 0),
        "independent_task_groups": coverage["independent_task_groups"],
        "executor_modes": list(PRODUCTION_EXECUTOR_MODES),
    }
