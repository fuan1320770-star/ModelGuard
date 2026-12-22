"""Dataset revision, review, freeze and asset-binding governance (v4, G.1).

A dataset keeps its legacy ``cases`` JSON for display/compatibility, while every
formal evaluation reads an immutable dataset revision. Freezing a revision
requires approved case reviews (smoke datasets may freeze as demo evidence) and
locks its content and label hashes. Splits are grouped by task cluster so the
same task never appears in both development and holdout.
"""

from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import (
    AssetEvalBinding,
    DatasetCaseReview,
    DatasetRevision,
    EvalDataset,
    PromptAsset,
    Trace,
    iso,
    utcnow,
)
from .dlp import redact_payload, redact_text
from .eval_metrics import canonical_hash
from .scoring_contract import DATASET_ROLES, skill_label_status

SPLITS = ("development", "validation", "holdout", "regression")
REVISION_STATUSES = ("draft", "pending_review", "approved", "frozen", "retired")
REVIEW_STATUSES = ("approved", "rejected", "disputed")
BINDING_ROLES = ("golden", "regression", "challenge", "public_benchmark", "smoke", "replay_candidate")


class DatasetGovernanceError(ValueError):
    pass


class DatasetGovernanceNotFound(LookupError):
    pass


def normalize_case(case: dict[str, Any], *, index: int) -> dict[str, Any]:
    if not isinstance(case, dict):
        raise DatasetGovernanceError("Dataset cases must be objects")
    item = copy.deepcopy(case)
    item["id"] = str(item.get("id") or f"case-{index:03d}")
    split = str(item.get("split") or "development").strip().lower()
    if split not in SPLITS:
        raise DatasetGovernanceError(f"Case '{item['id']}' has invalid split '{split}'")
    item["split"] = split
    if "expected_skills" in item or "expected_skills_status" in item:
        item["expected_skills_status"] = skill_label_status(item)
    if item.get("group_key"):
        item["group_key"] = str(item["group_key"])[:120]
    return item


def case_group_key(case: dict[str, Any]) -> str:
    for key in ("group_key", "source_task_id", "source_session_id", "source_trace_id", "id"):
        value = case.get(key)
        if value:
            return str(value)[:120]
    return str(case.get("id") or "")


def split_summary(cases: list[dict[str, Any]]) -> dict[str, Any]:
    splits = Counter(str(case.get("split") or "development") for case in cases)
    groups: dict[str, str] = {}
    for case in cases:
        groups.setdefault(case_group_key(case), str(case.get("split") or "development"))
    return {
        "splits": {name: int(splits.get(name, 0)) for name in SPLITS if splits.get(name, 0) or name == "development"},
        "groups": groups,
        "group_count": len(groups),
    }


def validate_cases_and_splits(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not cases:
        raise DatasetGovernanceError("A dataset revision requires at least one case")
    normalized = [normalize_case(case, index=index + 1) for index, case in enumerate(cases)]
    ids = [case["id"] for case in normalized]
    duplicates = sorted({case_id for case_id in ids if ids.count(case_id) > 1})
    if duplicates:
        raise DatasetGovernanceError(f"Duplicate case ids in revision: {', '.join(duplicates[:10])}")
    group_splits: dict[str, set[str]] = {}
    for case in normalized:
        group_splits.setdefault(case_group_key(case), set()).add(case["split"])
    leaked = sorted(group for group, names in group_splits.items() if len(names) > 1)
    if leaked:
        raise DatasetGovernanceError(
            "Task group appears in multiple splits (development/holdout isolation violated): " + ", ".join(leaked[:10])
        )
    return normalized


def label_hash(cases: list[dict[str, Any]]) -> str:
    return canonical_hash(
        [
            {
                "id": case.get("id"),
                "expected_skills_status": case.get("expected_skills_status"),
                "expected_skills": case.get("expected_skills") or [],
                "tool_call_labels": case.get("tool_call_labels") or [],
                "required_steps": case.get("required_steps") or [],
                "expected_tool_calls": case.get("expected_tool_calls") or [],
                "forbidden_behaviors": case.get("forbidden_behaviors") or [],
                "split": case.get("split") or "development",
            }
            for case in cases
        ]
    )


def source_summary(cases: list[dict[str, Any]], *, origin: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    kinds = Counter(str(case.get("source_kind") or "unknown") for case in cases)
    summary: dict[str, Any] = {
        "origin": origin,
        "case_count": len(cases),
        "source_kinds": dict(kinds),
        "traced_cases": sum(1 for case in cases if case.get("source_trace_id") or case.get("source_session_id")),
        "split": split_summary(cases)["splits"],
    }
    if extra:
        summary.update(extra)
    return summary


def create_revision(
    db: Session,
    dataset: EvalDataset,
    cases: list[dict[str, Any]],
    *,
    origin: str = "manual",
    status: str = "draft",
    created_by: str = "",
    source_extra: dict[str, Any] | None = None,
    sync_dataset: bool = True,
) -> DatasetRevision:
    normalized = validate_cases_and_splits(cases)
    latest = db.scalar(
        select(DatasetRevision.revision)
        .where(DatasetRevision.dataset_id == dataset.id)
        .order_by(DatasetRevision.revision.desc())
        .limit(1)
    )
    revision = DatasetRevision(
        id=new_id("dsr"),
        workspace_id=dataset.workspace_id,
        dataset_id=dataset.id,
        revision=int(latest or 0) + 1,
        status=status,
        cases=normalized,
        case_count=len(normalized),
        content_hash=canonical_hash(normalized),
        label_hash=label_hash(normalized),
        source_summary=source_summary(normalized, origin=origin, extra=source_extra),
        split_config=split_summary(normalized),
        origin=origin,
        created_by=created_by,
    )
    now = utcnow()
    if status in ("approved", "frozen"):
        revision.approved_by = created_by or "system"
        revision.approved_at = now
    if status == "frozen":
        revision.frozen_by = created_by or "system"
        revision.frozen_at = now
    db.add(revision)
    db.flush()
    if sync_dataset:
        dataset.cases = normalized
        dataset.current_revision_id = revision.id
        if status == "frozen":
            dataset.approved_revision_id = revision.id
    db.flush()
    return revision


def ensure_dataset_revisions(
    db: Session, *, origin: str = "bootstrap", created_by: str = "bootstrap"
) -> list[DatasetRevision]:
    """Backfill frozen revisions for datasets that predate revision tracking."""
    created: list[DatasetRevision] = []
    datasets = list(db.scalars(select(EvalDataset)))
    for dataset in datasets:
        if dataset.current_revision_id:
            continue
        existing = db.scalar(
            select(DatasetRevision)
            .where(DatasetRevision.dataset_id == dataset.id)
            .order_by(DatasetRevision.revision.desc())
            .limit(1)
        )
        if existing is not None:
            dataset.current_revision_id = existing.id
            if existing.status in ("frozen", "approved"):
                dataset.approved_revision_id = existing.id
            continue
        cases = list(dataset.cases or [])
        if not cases:
            continue
        revision = create_revision(
            db,
            dataset,
            cases,
            origin=origin,
            status="frozen",
            created_by=created_by,
            source_extra={"backfilled": True},
        )
        created.append(revision)
    return created


def get_revision(db: Session, dataset: EvalDataset, revision_id: str) -> DatasetRevision:
    revision = db.get(DatasetRevision, revision_id)
    if revision is None or revision.dataset_id != dataset.id:
        raise DatasetGovernanceNotFound("Dataset revision not found")
    return revision


def current_revision(db: Session, dataset: EvalDataset) -> DatasetRevision | None:
    if dataset.current_revision_id:
        revision = db.get(DatasetRevision, dataset.current_revision_id)
        if revision is not None:
            return revision
    return db.scalar(
        select(DatasetRevision)
        .where(DatasetRevision.dataset_id == dataset.id)
        .order_by(DatasetRevision.revision.desc())
        .limit(1)
    )


def approved_revision(db: Session, dataset: EvalDataset) -> DatasetRevision | None:
    if dataset.approved_revision_id:
        revision = db.get(DatasetRevision, dataset.approved_revision_id)
        if revision is not None:
            return revision
    return db.scalar(
        select(DatasetRevision)
        .where(
            DatasetRevision.dataset_id == dataset.id,
            DatasetRevision.status.in_(("approved", "frozen")),
        )
        .order_by(DatasetRevision.revision.desc())
        .limit(1)
    )


def review_case(
    db: Session,
    revision: DatasetRevision,
    *,
    case_id: str,
    reviewer: str,
    status: str,
    note: str = "",
    evidence: dict[str, Any] | None = None,
    rule_version: str = "v1",
) -> DatasetCaseReview:
    if revision.status in ("frozen", "retired"):
        raise DatasetGovernanceError(f"Revision {revision.id} is {revision.status} and cannot be reviewed")
    status = status.strip().lower()
    if status not in REVIEW_STATUSES:
        raise DatasetGovernanceError("Review status must be approved, rejected or disputed")
    case_ids = {str(case.get("id")) for case in revision.cases or []}
    if case_id not in case_ids:
        raise DatasetGovernanceNotFound(f"Case '{case_id}' is not in revision {revision.id}")
    existing = db.scalar(
        select(DatasetCaseReview).where(
            DatasetCaseReview.dataset_revision_id == revision.id,
            DatasetCaseReview.case_id == case_id,
            DatasetCaseReview.reviewer == reviewer,
        )
    )
    if existing is None:
        existing = DatasetCaseReview(
            id=new_id("dcr"),
            workspace_id=revision.workspace_id,
            dataset_revision_id=revision.id,
            case_id=case_id,
            reviewer=reviewer,
            review_rule_version=rule_version,
            status=status,
            evidence=evidence or {},
            note=note,
        )
        db.add(existing)
    else:
        existing.status = status
        existing.evidence = evidence or {}
        existing.note = note
        existing.review_rule_version = rule_version
    if revision.status == "draft":
        revision.status = "pending_review"
    db.flush()
    # Promote to "approved" once every case has at least one approved review and no rejection wins.
    reviews = list(db.scalars(select(DatasetCaseReview).where(DatasetCaseReview.dataset_revision_id == revision.id)))
    approved_ids = {review.case_id for review in reviews if review.status == "approved"}
    rejected_ids = {review.case_id for review in reviews if review.status == "rejected"}
    if case_ids <= approved_ids and not rejected_ids:
        revision.status = "approved"
        revision.approved_by = reviewer
        revision.approved_at = utcnow()
    else:
        revision.status = "pending_review"
        revision.approved_by = None
        revision.approved_at = None
    return existing


def freeze_revision(
    db: Session,
    dataset: EvalDataset,
    revision: DatasetRevision,
    *,
    frozen_by: str,
) -> DatasetRevision:
    if revision.status == "frozen":
        raise DatasetGovernanceError("Revision is already frozen")
    if revision.status == "retired":
        raise DatasetGovernanceError("Retired revision cannot be frozen")
    if dataset.dataset_role != "smoke":
        case_ids = {str(case.get("id")) for case in revision.cases or []}
        reviews = list(
            db.scalars(select(DatasetCaseReview).where(DatasetCaseReview.dataset_revision_id == revision.id))
        )
        approved_ids = {review.case_id for review in reviews if review.status == "approved"}
        rejected_ids = {review.case_id for review in reviews if review.status == "rejected"}
        missing = sorted(case_ids - approved_ids)
        if rejected_ids:
            raise DatasetGovernanceError(f"Revision has rejected case reviews: {', '.join(sorted(rejected_ids)[:10])}")
        if missing:
            raise DatasetGovernanceError(
                f"Revision requires approved reviews for all cases before freeze; missing: {', '.join(missing[:10])}"
            )
    revision.status = "frozen"
    revision.frozen_by = frozen_by or "operator"
    revision.frozen_at = utcnow()
    revision.approved_by = revision.approved_by or frozen_by or "operator"
    revision.approved_at = revision.approved_at or utcnow()
    dataset.approved_revision_id = revision.id
    if dataset.current_revision_id == revision.id or dataset.current_revision_id is None:
        dataset.current_revision_id = revision.id
    if dataset.current_revision_id == revision.id:
        dataset.cases = copy.deepcopy(revision.cases or [])
    db.flush()
    return revision


def retire_revision(
    db: Session,
    dataset: EvalDataset,
    revision: DatasetRevision,
    *,
    reason: str = "",
) -> DatasetRevision:
    revision.status = "retired"
    revision.retired_at = utcnow()
    revision.retirement_reason = reason[:2000]
    if dataset.approved_revision_id == revision.id:
        dataset.approved_revision_id = None
    if dataset.current_revision_id == revision.id:
        fallback = db.scalar(
            select(DatasetRevision)
            .where(
                DatasetRevision.dataset_id == dataset.id,
                DatasetRevision.id != revision.id,
                DatasetRevision.status != "retired",
            )
            .order_by(DatasetRevision.revision.desc())
            .limit(1)
        )
        dataset.current_revision_id = fallback.id if fallback is not None else None
    db.flush()
    return revision


def revision_summary(revision: DatasetRevision) -> dict[str, Any]:
    return {
        "id": revision.id,
        "dataset_id": revision.dataset_id,
        "revision": revision.revision,
        "status": revision.status,
        "case_count": revision.case_count,
        "content_hash": revision.content_hash,
        "label_hash": revision.label_hash,
        "source_summary": revision.source_summary or {},
        "split_config": revision.split_config or {},
        "origin": revision.origin,
        "created_by": revision.created_by,
        "approved_by": revision.approved_by,
        "frozen_by": revision.frozen_by,
        "created_at": iso(revision.created_at),
        "approved_at": iso(revision.approved_at),
        "frozen_at": iso(revision.frozen_at),
        "retired_at": iso(revision.retired_at),
        "retirement_reason": revision.retirement_reason,
    }


def revision_public(revision: DatasetRevision, *, with_cases: bool = False) -> dict[str, Any]:
    data = revision_summary(revision)
    if with_cases:
        data["cases"] = revision.cases or []
    return data


def binding_public(binding: AssetEvalBinding) -> dict[str, Any]:
    return {
        "id": binding.id,
        "workspace_id": binding.workspace_id,
        "asset_id": binding.asset_id,
        "asset_type": binding.asset_type,
        "application_id": binding.application_id,
        "dataset_id": binding.dataset_id,
        "dataset_revision_id": binding.dataset_revision_id,
        "roles": list(binding.roles or []),
        "risk_level": binding.risk_level,
        "policy": binding.policy or {},
        "active": bool(binding.active),
        "created_by": binding.created_by,
        "created_at": iso(binding.created_at),
    }


def create_asset_binding(
    db: Session,
    *,
    asset: PromptAsset,
    dataset: EvalDataset,
    revision: DatasetRevision,
    roles: list[str],
    application_id: str = "",
    risk_level: str = "medium",
    policy: dict[str, Any] | None = None,
    created_by: str = "",
) -> AssetEvalBinding:
    if asset.workspace_id != dataset.workspace_id:
        raise DatasetGovernanceError("Asset and dataset belong to different workspaces")
    if revision.dataset_id != dataset.id:
        raise DatasetGovernanceError("Revision does not belong to the dataset")
    if revision.status not in ("approved", "frozen"):
        raise DatasetGovernanceError(
            f"Binding requires an approved or frozen dataset revision (current status: {revision.status})"
        )
    normalized_roles = [str(role).strip().lower() for role in roles if str(role).strip()]
    if not normalized_roles:
        raise DatasetGovernanceError("At least one binding role is required")
    invalid = [role for role in normalized_roles if role not in BINDING_ROLES and role not in DATASET_ROLES]
    if invalid:
        raise DatasetGovernanceError(f"Unknown binding roles: {', '.join(invalid)}")
    if risk_level not in ("low", "medium", "high", "critical"):
        raise DatasetGovernanceError("risk_level must be low, medium, high or critical")
    binding = AssetEvalBinding(
        id=new_id("aeb"),
        workspace_id=asset.workspace_id,
        asset_id=asset.id,
        asset_type=asset.asset_type,
        application_id=(application_id or "").strip()[:80],
        dataset_id=dataset.id,
        dataset_revision_id=revision.id,
        roles=normalized_roles,
        risk_level=risk_level,
        policy=dict(policy or {}),
        active=True,
        created_by=created_by or "operator",
    )
    db.add(binding)
    db.flush()
    return binding


def active_bindings(db: Session, asset_id: str, revision_id: str | None = None) -> list[AssetEvalBinding]:
    stmt = select(AssetEvalBinding).where(
        AssetEvalBinding.asset_id == asset_id,
        AssetEvalBinding.active.is_(True),
    )
    if revision_id:
        stmt = stmt.where(AssetEvalBinding.dataset_revision_id == revision_id)
    return list(db.scalars(stmt))


def _trace_input_messages(trace: Trace) -> tuple[list[dict[str, Any]], list[str]]:
    request_json = trace.request_json if isinstance(trace.request_json, dict) else {}
    messages = request_json.get("messages") if isinstance(request_json.get("messages"), list) else []
    redacted, kinds = redact_payload(messages)
    return (redacted if isinstance(redacted, list) else []), kinds


def _messages_text(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        if content:
            parts.append(f"{message.get('role') or 'user'}: {content}")
    return "\n".join(parts)[:8000]


def _trace_input_text(trace: Trace) -> str:
    messages, _kinds = _trace_input_messages(trace)
    return _messages_text(messages)


def import_traces_as_cases(
    db: Session,
    dataset: EvalDataset,
    *,
    trace_ids: list[str] | None = None,
    session_id: str | None = None,
    created_by: str = "",
    source_kind: str = "production",
) -> tuple[DatasetRevision | None, dict[str, Any]]:
    """Create a new draft revision from authorized real traces (redacted, deduped)."""
    stmt = select(Trace).order_by(Trace.created_at.asc())
    if trace_ids:
        stmt = stmt.where(Trace.id.in_(trace_ids))
    if session_id:
        stmt = stmt.where(Trace.session_id == session_id)
    if not trace_ids and not session_id:
        raise DatasetGovernanceError("Provide trace_ids or session_id")
    rows = list(db.scalars(stmt))
    if not rows:
        raise DatasetGovernanceNotFound("No matching traces found")
    existing = list(dataset.cases or [])
    seen_traces = {str(case.get("source_trace_id")) for case in existing if case.get("source_trace_id")}
    seen_inputs = {str(case.get("input") or "") for case in existing}
    added: list[dict[str, Any]] = []
    skipped_duplicates = 0
    redacted_cases = 0
    for trace in rows:
        if trace.id in seen_traces:
            skipped_duplicates += 1
            continue
        input_messages, input_kinds = _trace_input_messages(trace)
        input_text = _messages_text(input_messages)
        if not input_text:
            continue
        if input_text in seen_inputs:
            skipped_duplicates += 1
            continue
        output_raw = trace.response_text or ""
        redacted_output = redact_text(output_raw).text if output_raw else ""
        if input_kinds or redacted_output != output_raw:
            redacted_cases += 1
        case: dict[str, Any] = {
            "id": f"trace-{trace.id}"[:64],
            "name": f"Imported trace {trace.id}",
            "input": input_text,
            "expected": "",
            "expected_keywords": [],
            "category": "imported_trace",
            "source_trace_id": trace.id,
            "source_session_id": trace.session_id,
            "source_kind": source_kind,
            "group_key": trace.session_id or trace.id,
            "split": "development",
            "initial_env": {"imported_from": "trace", "provider_name": trace.provider_name, "model": trace.model},
        }
        if redacted_output:
            case["observed_output"] = redacted_output[:8000]
        seen_traces.add(trace.id)
        seen_inputs.add(input_text)
        added.append(case)
        existing.append(case)
    if not added:
        return None, {
            "added_cases": 0,
            "skipped_duplicates": skipped_duplicates,
            "redacted_cases": redacted_cases,
            "matched_traces": len(rows),
        }
    revision = create_revision(
        db,
        dataset,
        existing,
        origin="trace_import",
        status="draft",
        created_by=created_by or "operator",
        source_extra={
            "imported_traces": len(added),
            "skipped_duplicates": skipped_duplicates,
            "redacted_cases": redacted_cases,
            "requested_trace_ids": len(trace_ids or []),
            "session_id": session_id,
        },
    )
    return revision, {
        "added_cases": len(added),
        "skipped_duplicates": skipped_duplicates,
        "redacted_cases": redacted_cases,
        "matched_traces": len(rows),
        "revision_id": revision.id,
        "content_hash": revision.content_hash,
    }
