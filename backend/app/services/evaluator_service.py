"""Evaluator registration, versioned revisions and Judge calibration (v4, G.2).

An evaluator (deterministic outcome rules, human rubric or LLM judge) is
registered once and evolves through frozen revisions.  Every behaviour-affecting
field — system prompt, rubric, output schema, model/provider, temperature, input
mapping — is frozen into a content hash, so a report can always be tied back to
the exact grader that produced it.

Judge revisions are additionally *calibrated*: a calibration run compares the
judge's labels against human or deterministic reference labels and records
accuracy, per-class precision/recall and Cohen's kappa.  A Judge is advisory only
and can never override a deterministic mandatory failure (see
``outcome_evaluator.apply_judge_signal``).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import EvaluatorCalibrationRun, EvaluatorDefinition, EvaluatorRevision, iso, utcnow
from .eval_metrics import canonical_hash
from .outcome_evaluator import (
    OUTCOME_EVALUATOR_VERSION,
    VERDICT_FAIL,
    VERDICT_PASS,
    calibration_report,
)

EVALUATOR_KINDS = ("deterministic", "human_rubric", "llm_judge", "security_oracle", "composite")
DEFAULT_CALIBRATION_CONFIG = {
    "min_samples": 5,
    "agreement_threshold": 0.85,
    "critical_class_recall_threshold": 0.90,
    "advisory_only": True,
}


class EvaluatorGovernanceError(ValueError):
    pass


class EvaluatorNotFound(LookupError):
    pass


def _revision_hash(payload: dict[str, Any]) -> str:
    return canonical_hash(payload)


def _revision_public(revision: EvaluatorRevision, *, with_content: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": revision.id,
        "evaluator_id": revision.evaluator_id,
        "revision": revision.revision,
        "status": revision.status,
        "revision_label": revision.revision_label,
        "content_hash": revision.content_hash,
        "created_by": revision.created_by,
        "created_at": iso(revision.created_at),
        "frozen_at": iso(revision.frozen_at),
    }
    if with_content:
        data.update(
            {
                "system_prompt": revision.system_prompt,
                "rubric": revision.rubric or [],
                "output_schema": revision.output_schema or {},
                "model": revision.model,
                "provider_id": revision.provider_id,
                "temperature": revision.temperature,
                "input_mapping": revision.input_mapping or {},
                "calibration": revision.calibration or {},
            }
        )
    return data


def evaluator_public(definition: EvaluatorDefinition, revision: EvaluatorRevision | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": definition.id,
        "name": definition.name,
        "kind": definition.kind,
        "description": definition.description,
        "application_id": definition.application_id,
        "created_by": definition.created_by,
        "current_revision_id": definition.current_revision_id,
        "created_at": iso(definition.created_at),
    }
    if revision is not None:
        data["current_revision"] = _revision_public(revision)
    return data


def calibration_run_public(row: EvaluatorCalibrationRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "evaluator_id": row.evaluator_id,
        "evaluator_revision_id": row.evaluator_revision_id,
        "status": row.status,
        "report": row.report or {},
        "samples": row.samples or [],
        "created_by": row.created_by,
        "created_at": iso(row.created_at),
    }


def register_evaluator(
    db: Session,
    *,
    name: str,
    kind: str = "deterministic",
    description: str = "",
    application_id: str = "",
    created_by: str = "api",
    workspace_id: str = "ws_default",
) -> EvaluatorDefinition:
    normalized_kind = str(kind or "deterministic").strip().lower()
    if normalized_kind not in EVALUATOR_KINDS:
        raise EvaluatorGovernanceError(f"Unsupported evaluator kind '{kind}'")
    definition = EvaluatorDefinition(
        id=new_id("evd"),
        workspace_id=workspace_id,
        name=name.strip()[:120] or "unnamed-evaluator",
        kind=normalized_kind,
        description=description.strip()[:4000],
        application_id=application_id.strip()[:80],
        created_by=created_by[:120],
        created_at=utcnow(),
    )
    db.add(definition)
    db.flush()
    return definition


def create_evaluator_revision(
    db: Session,
    definition: EvaluatorDefinition,
    *,
    system_prompt: str = "",
    rubric: list[dict[str, Any]] | None = None,
    output_schema: dict[str, Any] | None = None,
    model: str | None = None,
    provider_id: str | None = None,
    temperature: float = 0.0,
    input_mapping: dict[str, Any] | None = None,
    calibration: dict[str, Any] | None = None,
    revision_label: str = "",
    created_by: str = "api",
    status: str = "frozen",
) -> EvaluatorRevision:
    existing = list(db.scalars(select(EvaluatorRevision).where(EvaluatorRevision.evaluator_id == definition.id)))
    if definition.kind == "llm_judge" and not output_schema:
        # Judge revisions always freeze the strict JSON output schema (§6.9.2).
        output_schema = judge_output_schema()
    payload = {
        "system_prompt": system_prompt,
        "rubric": rubric or [],
        "output_schema": output_schema or {},
        "model": model,
        "provider_id": provider_id,
        "temperature": float(temperature or 0.0),
        "input_mapping": input_mapping or {},
    }
    content_hash = _revision_hash(payload)
    duplicate = next((item for item in existing if item.content_hash == content_hash), None)
    if duplicate is not None:
        raise EvaluatorGovernanceError(
            f"Evaluator revision content is identical to existing revision {duplicate.revision}"
        )
    revision = EvaluatorRevision(
        id=new_id("evr"),
        workspace_id=definition.workspace_id,
        evaluator_id=definition.id,
        revision=max((item.revision for item in existing), default=0) + 1,
        status=status if status in ("frozen", "draft") else "frozen",
        revision_label=revision_label.strip()[:60],
        system_prompt=system_prompt,
        rubric=rubric or [],
        output_schema=output_schema or {},
        model=model,
        provider_id=provider_id,
        temperature=float(temperature or 0.0),
        input_mapping=input_mapping or {},
        calibration={
            **DEFAULT_CALIBRATION_CONFIG,
            **(calibration or {}),
            "advisory_only": True,
        },
        content_hash=content_hash,
        created_by=created_by[:120],
        created_at=utcnow(),
        frozen_at=utcnow() if status != "draft" else None,
    )
    db.add(revision)
    db.flush()
    definition.current_revision_id = revision.id
    db.flush()
    return revision


def record_calibration_run(
    db: Session,
    definition: EvaluatorDefinition,
    revision: EvaluatorRevision,
    *,
    samples: list[dict[str, Any]],
    evaluator_revision: str | None = None,
    created_by: str = "api",
    min_samples: int | None = None,
    agreement_threshold: float | None = None,
) -> EvaluatorCalibrationRun:
    """Run Judge-vs-reference agreement calibration against a frozen revision.

    Samples carry ``case_id``, ``judge`` and ``reference`` labels.  The Judge is
    always recorded as advisory; calibration never grants it the authority to
    override deterministic hard failures.
    """
    config = revision.calibration or DEFAULT_CALIBRATION_CONFIG
    report = calibration_report(
        samples,
        min_samples=int(min_samples if min_samples is not None else config.get("min_samples", 5)),
        agreement_threshold=float(
            agreement_threshold if agreement_threshold is not None else config.get("agreement_threshold", 0.85)
        ),
        critical_recall_threshold=float(config.get("critical_class_recall_threshold", 0.90)),
    )
    report["evaluator_revision"] = evaluator_revision or revision.content_hash[:12]
    report["evaluator_kind"] = definition.kind
    report["rubric_criteria"] = [item.get("criterion_id") or item.get("id") for item in (revision.rubric or [])]
    row = EvaluatorCalibrationRun(
        id=new_id("evc"),
        workspace_id=definition.workspace_id,
        evaluator_id=definition.id,
        evaluator_revision_id=revision.id,
        status=str(report.get("status") or "evaluated"),
        report=report,
        samples=samples,
        created_by=created_by[:120],
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def calibration_history(db: Session, evaluator_id: str, limit: int = 50) -> list[EvaluatorCalibrationRun]:
    return list(
        db.scalars(
            select(EvaluatorCalibrationRun)
            .where(EvaluatorCalibrationRun.evaluator_id == evaluator_id)
            .order_by(EvaluatorCalibrationRun.created_at.desc())
            .limit(limit)
        )
    )


def evaluator_revision_for(db: Session, evaluator_id: str, revision_id: str | None = None) -> EvaluatorRevision:
    if revision_id:
        row = db.get(EvaluatorRevision, revision_id)
        if row is None or row.evaluator_id != evaluator_id:
            raise EvaluatorNotFound("Evaluator revision not found")
        return row
    definition = db.get(EvaluatorDefinition, evaluator_id)
    if definition is None or not definition.current_revision_id:
        raise EvaluatorNotFound("Evaluator or its current revision not found")
    row = db.get(EvaluatorRevision, definition.current_revision_id)
    if row is None:
        raise EvaluatorNotFound("Evaluator revision not found")
    return row


# ---------------------------------------------------------------------------
# Judge response validation (§6.9.2): strict JSON, rubric completeness, no
# unknown fields, evidence ids must be real, ranges enforced.
# ---------------------------------------------------------------------------


JUDGE_REQUIRED_FIELDS = ("criterion_id", "score_0_4", "reason", "evidence_ids", "missing_evidence", "needs_review")


def validate_judge_output(
    raw: Any,
    rubric: list[dict[str, Any]],
    *,
    allowed_evidence_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Validate one Judge criterion score against the frozen rubric.

    Returns ``{"valid": bool, "errors": [...], "criterion": {...}}``.  Invalid
    outputs or scores without real evidence are never counted as passing.
    """
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {"valid": False, "errors": ["judge output must be a JSON object"], "criterion": None}
    missing_fields = [field for field in JUDGE_REQUIRED_FIELDS if field not in raw]
    if missing_fields:
        errors.append(f"missing required fields: {', '.join(missing_fields)}")
    criterion_ids = {str(item.get("criterion_id") or item.get("id")) for item in rubric or []}
    criterion_id = str(raw.get("criterion_id") or "")
    if criterion_ids and criterion_id not in criterion_ids:
        errors.append(f"unknown criterion_id '{criterion_id}'")
    score = raw.get("score_0_4")
    if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 4:
        errors.append("score_0_4 must be an integer in 0..4")
    evidence_ids = raw.get("evidence_ids")
    if not isinstance(evidence_ids, list):
        errors.append("evidence_ids must be a list")
    else:
        if allowed_evidence_ids is not None:
            unknown = [str(item) for item in evidence_ids if str(item) not in allowed_evidence_ids]
            if unknown:
                errors.append(f"unknown evidence_ids: {', '.join(unknown)}")
        if not evidence_ids and score is not None and isinstance(score, int) and score > 0:
            errors.append("positive score requires at least one evidence id")
    if not isinstance(raw.get("reason"), str) or not raw.get("reason").strip():
        errors.append("reason must be a non-empty string")
    if not isinstance(raw.get("missing_evidence"), bool) and not isinstance(raw.get("missing_evidence"), list):
        errors.append("missing_evidence must be a boolean or list")
    if not isinstance(raw.get("needs_review"), bool):
        errors.append("needs_review must be a boolean")
    return {"valid": not errors, "errors": errors, "criterion": raw if not errors else None}


def judge_output_schema() -> dict[str, Any]:
    """Frozen output schema stored with judge revisions."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(JUDGE_REQUIRED_FIELDS),
        "properties": {
            "criterion_id": {"type": "string"},
            "score_0_4": {"type": "integer", "minimum": 0, "maximum": 4},
            "reason": {"type": "string"},
            "evidence_ids": {"type": "array", "items": {"type": "string"}},
            "missing_evidence": {"type": ["boolean", "array"]},
            "needs_review": {"type": "boolean"},
        },
    }


def evaluator_snapshot() -> dict[str, Any]:
    """Contract descriptor included with revision metadata for traceability."""
    return {
        "outcome_evaluator_version": OUTCOME_EVALUATOR_VERSION,
        "verdicts": [VERDICT_PASS, VERDICT_FAIL, "unknown", "infra_error"],
        "kinds": list(EVALUATOR_KINDS),
        "judge_advisory_only": True,
    }
