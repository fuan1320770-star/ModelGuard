"""DeepEval evaluation-result importer.

DeepEval is an open-source LLM evaluation framework: it runs metrics such as
Answer Relevancy, Faithfulness or G-Eval against test cases and returns an
``EvaluationResult`` with one ``test_results`` entry per case. This adapter
normalizes that JSON into a completed ModelGuard ``EvalRun`` (plus
``EvalResult`` rows and an ``EvalDataset``), so DeepEval runs appear in the
existing Evaluations console with score breakdowns, per-case results and the
run comparison view.

Mapping rules:

- one imported report -> one completed evaluation run with
  ``provider_id="deepeval"``;
- one test result -> one eval result case, keyed by its DeepEval ``name``
  (or ``id`` when present);
- each DeepEval metric becomes a normalized 0..1 score keyed by a slug of the
  metric name; the case score is the average of its metric scores;
- ``success`` is taken from the case when present, otherwise from the metric
  successes / thresholds, falling back to an average score of at least 0.6
  (the same pass threshold as the built-in evaluator);
- repeated imports with the same dataset name share one ``EvalDataset``, so
  runs can be compared against each other in the console.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import EvalDataset, EvalResult, EvalRun, iso, utcnow
from .dataset_governance import DatasetGovernanceError, create_revision
from .scoring_contract import SCORING_CONTRACT_VERSION

DEEPEVAL_SOURCE = "deepeval"
DEFAULT_DATASET_NAME = "DeepEval import"
DEFAULT_MODEL = "deepeval-import"
PASS_THRESHOLD = 0.6

# Wrapper objects: ``deepeval.json_report`` style payloads and hand-built
# exports around a list of test results.
LIST_KEYS = (
    "test_results",
    "testResults",
    "results",
    "cases",
    "evaluations",
    "entries",
    "records",
    "tests",
)
RESULT_MARKERS = ("input", "actual_output", "expected_output", "metrics_data", "metrics", "success", "passed")
METRIC_LIST_KEYS = ("metrics_data", "metrics", "metric_results", "metric_scores", "scores")
DATASET_NAME_KEYS = ("dataset_name", "evaluation_name", "test_run_name", "run_name", "name")
TIMESTAMP_START_KEYS = ("start_time", "started_at", "created_at")
TIMESTAMP_END_KEYS = ("end_time", "finished_at", "completed_at", "created_at")


@dataclass
class DeepEvalMetric:
    name: str
    key: str
    score: float | None
    threshold: float | None
    success: bool | None
    model: str | None
    cost: float


@dataclass
class DeepEvalCase:
    case_id: str
    name: str
    input: str
    expected: str
    output: str
    scores: dict[str, float]
    score: float
    passed: bool
    latency_ms: int | None
    error: str | None
    tokens: int
    cost: float
    metric_models: list[str] = field(default_factory=list)


@dataclass
class DeepEvalReport:
    cases: list[DeepEvalCase]
    model: str
    dataset_name: str
    judge_model: str | None
    judge_mode: str
    started_at: datetime
    finished_at: datetime
    skipped: int
    cost_usd: float
    deepeval_version: str | None


def _parse_ts(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _text_of(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("content", "text", "output", "message"):
            if key in value:
                return _text_of(value[key])
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list | tuple):
        return "\n".join(part for part in (_text_of(item) for item in value) if part)
    return str(value)


def _float_of(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _bool_of(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"pass", "passed", "success", "true"}:
            return True
        if lowered in {"fail", "failed", "failure", "false"}:
            return False
    return None


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return slug[:64] or "score"


def _normalize_score(value: float) -> float:
    return round(max(0.0, min(1.0, value)), 4)


def _error_text(value: Any) -> str | None:
    if not value:
        return None
    text = _text_of(value).strip()
    return text[:2000] or None


def _unwrap(raw: Any) -> tuple[list[Any], int, dict[str, Any]]:
    """Return (entries, skipped, wrapper metadata) from text / list / object."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("DeepEval report is empty")
        try:
            return _unwrap(json.loads(text))
        except ValueError:
            pass
        entries: list[Any] = []
        skipped = 0
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                skipped += 1
        if not entries:
            raise ValueError("No JSON test results could be parsed from the DeepEval report")
        return entries, skipped, {}

    if isinstance(raw, list):
        return raw, 0, {}

    if not isinstance(raw, dict):
        raise ValueError("DeepEval report must be JSON text, a JSON array or an object")

    meta = {key: raw.get(key) for key in (*DATASET_NAME_KEYS, "model", "target", "model_name", "judge_model")}
    meta.update({key: raw.get(key) for key in (*TIMESTAMP_START_KEYS, *TIMESTAMP_END_KEYS)})
    meta.update(
        {
            key: raw.get(key)
            for key in ("deepeval_version", "version", "cost_usd", "total_cost")
            if raw.get(key) is not None
        }
    )

    report = raw.get("report")
    if report is not None and not isinstance(report, list):
        entries, skipped, inner = _unwrap(report)
        merged = {key: value for key, value in inner.items() if value is not None}
        merged.update({key: value for key, value in meta.items() if value is not None})
        return entries, skipped, merged

    for key in LIST_KEYS:
        value = raw.get(key)
        if isinstance(value, list):
            return value, 0, {k: v for k, v in meta.items() if v is not None}

    if any(marker in raw for marker in RESULT_MARKERS):
        return [raw], 0, {}

    # A mapping of case name -> result object.
    if raw and all(isinstance(value, dict) for value in raw.values()):
        entries = []
        for name, value in raw.items():
            if any(marker in value for marker in RESULT_MARKERS):
                entries.append({"name": value.get("name") or name, **value})
        if entries:
            return entries, 0, {}

    raise ValueError(
        'No DeepEval test results were found: expected {"test_results": [...]}, '
        'a JSON array or an object with "input"/"actual_output"/"metrics_data"'
    )


def _metric_from_item(item: Any, fallback_name: str) -> DeepEvalMetric | None:
    if isinstance(item, dict):
        name = str(item.get("name") or item.get("metric") or item.get("metric_name") or fallback_name).strip()
        if not name:
            return None
        model = item.get("evaluation_model") or item.get("model") or item.get("model_name")
        return DeepEvalMetric(
            name=name[:120],
            key=_slug(name),
            score=(
                _normalize_score(score)
                if (score := _float_of(item.get("score", item.get("value", item.get("metric_score"))))) is not None
                else None
            ),
            threshold=_float_of(item.get("threshold")),
            success=_bool_of(item.get("success", item.get("passed", item.get("is_successful", item.get("status"))))),
            model=str(model)[:160] if model else None,
            cost=_float_of(item.get("evaluation_cost", item.get("cost"))) or 0.0,
        )
    score = _float_of(item)
    if score is not None:
        return DeepEvalMetric(
            name=fallback_name,
            key=_slug(fallback_name),
            score=_normalize_score(score),
            threshold=None,
            success=None,
            model=None,
            cost=0.0,
        )
    return None


def _metrics_for(entry: dict[str, Any]) -> list[DeepEvalMetric]:
    metrics: list[DeepEvalMetric] = []
    for key in METRIC_LIST_KEYS:
        value = entry.get(key)
        if isinstance(value, dict):
            for name, item in value.items():
                metric = _metric_from_item(item, str(name))
                if metric:
                    metrics.append(metric)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                name = ""
                if isinstance(item, dict):
                    name = str(item.get("name") or item.get("metric") or item.get("metric_name") or "")
                metric = _metric_from_item(item, name or f"metric_{index + 1}")
                if metric:
                    metrics.append(metric)
        elif value is not None:
            metric = _metric_from_item(value, key)
            if metric:
                metrics.append(metric)
    # Deduplicate metric keys so an entry never overwrites its own score chips.
    seen: dict[str, int] = {}
    for metric in metrics:
        count = seen.get(metric.key, 0) + 1
        seen[metric.key] = count
        if count > 1:
            metric.key = f"{metric.key}_{count}"
    return metrics


def _latency_ms(entry: dict[str, Any]) -> int | None:
    explicit = _float_of(entry.get("latency_ms"))
    if explicit is not None:
        return max(0, min(3_600_000, int(round(explicit))))
    duration = _float_of(entry.get("duration", entry.get("latency", entry.get("time"))))
    if duration is None:
        return None
    return max(0, min(3_600_000, int(round(duration * 1000))))


def _pass_verdict(
    success: bool | None,
    metrics: list[DeepEvalMetric],
    scores: dict[str, float],
    error: str | None,
    output: str,
) -> bool:
    if error:
        return False
    if success is not None:
        return success
    metric_successes = [metric.success for metric in metrics if metric.success is not None]
    if metric_successes:
        return all(metric_successes)
    thresholded = [
        metric.score >= metric.threshold
        for metric in metrics
        if metric.score is not None and metric.threshold is not None
    ]
    if thresholded:
        return all(thresholded)
    if scores:
        return sum(scores.values()) / len(scores) >= PASS_THRESHOLD
    return bool(output.strip())


def parse_deepeval_report(
    raw: Any,
    *,
    target: str | None = None,
    max_cases: int = 5000,
) -> DeepEvalReport:
    entries, skipped, meta = _unwrap(raw)
    cases: list[DeepEvalCase] = []
    seen_ids: set[str] = set()
    metric_models: list[str] = []
    total_cost = 0.0

    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            skipped += 1
            continue
        if not any(marker in entry for marker in RESULT_MARKERS):
            skipped += 1
            continue

        input_text = _text_of(entry.get("input"))
        output_text = _text_of(entry.get("actual_output") or entry.get("output") or entry.get("response"))
        expected_text = _text_of(entry.get("expected_output") or entry.get("expected"))
        name = str(entry.get("name") or entry.get("test_case_name") or "").strip() or f"Case {index + 1}"
        raw_id = str(entry.get("id") or entry.get("name") or f"deepeval-{index + 1:04d}")
        case_id = raw_id[:64]
        if case_id in seen_ids:
            case_id = f"{case_id}-{index + 1}"[:64]
        seen_ids.add(case_id)

        metrics = _metrics_for(entry)
        scores = {metric.key: metric.score for metric in metrics if metric.score is not None}
        success = _bool_of(entry.get("success", entry.get("passed", entry.get("is_successful"))))
        error = _error_text(entry.get("error"))
        passed = _pass_verdict(success, metrics, scores, error, output_text)

        case_score = _float_of(entry.get("score"))
        if scores:
            case_score = sum(scores.values()) / len(scores)
        elif case_score is not None:
            case_score = _normalize_score(case_score)
        else:
            case_score = 1.0 if passed else 0.0

        metric_models.extend(metric.model for metric in metrics if metric.model)
        cost = _float_of(entry.get("evaluation_cost", entry.get("cost"))) or 0.0
        cost += sum(metric.cost for metric in metrics)
        total_cost += cost
        tokens = int(_float_of(entry.get("token_count", entry.get("total_tokens", entry.get("tokens")))) or 0)

        cases.append(
            DeepEvalCase(
                case_id=case_id,
                name=name[:200],
                input=input_text,
                expected=expected_text,
                output=output_text,
                scores={key: _normalize_score(value) for key, value in scores.items()},
                score=round(case_score, 4),
                passed=passed,
                latency_ms=_latency_ms(entry),
                error=error,
                tokens=max(0, tokens),
                cost=cost,
                metric_models=[metric.model for metric in metrics if metric.model],
            )
        )
        if len(cases) > max_cases:
            raise ValueError(f"DeepEval report exceeds the {max_cases} test-case import limit")

    if not cases:
        raise ValueError("No DeepEval test results were found in the report")

    wrapper_model = next(
        (str(meta[key]).strip() for key in ("target", "model", "model_name") if meta.get(key)),
        None,
    )
    entry_model = next(
        (str(entry.get("model")) for entry in entries if isinstance(entry, dict) and entry.get("model")), None
    )
    judge_model = str(meta.get("judge_model") or "").strip() or next(iter(metric_models), None)
    model = target or wrapper_model or entry_model or judge_model or DEFAULT_MODEL

    dataset_name = next(
        (str(meta[key]).strip() for key in DATASET_NAME_KEYS if meta.get(key) and str(meta[key]).strip()), ""
    )
    dataset_name = dataset_name[:160] or DEFAULT_DATASET_NAME

    started_at = next((_parse_ts(meta.get(key)) for key in TIMESTAMP_START_KEYS if _parse_ts(meta.get(key))), None)
    finished_at = next((_parse_ts(meta.get(key)) for key in TIMESTAMP_END_KEYS if _parse_ts(meta.get(key))), None)
    if started_at and finished_at and finished_at < started_at:
        started_at, finished_at = finished_at, started_at
    finished_at = finished_at or started_at or utcnow()
    if started_at is None:
        total_latency = sum(case.latency_ms or 0 for case in cases)
        started_at = finished_at - timedelta(milliseconds=total_latency) if total_latency else finished_at

    version = meta.get("deepeval_version") or meta.get("version")
    return DeepEvalReport(
        cases=cases,
        model=str(model)[:160],
        dataset_name=dataset_name,
        judge_model=str(judge_model)[:160] if judge_model else None,
        judge_mode="llm" if judge_model else "heuristic",
        started_at=started_at,
        finished_at=finished_at,
        skipped=skipped,
        cost_usd=round(total_cost, 6),
        deepeval_version=str(version)[:40] if version else None,
    )


def _build_metrics(cases: list[DeepEvalCase], passed: int) -> dict[str, float]:
    totals: dict[str, list[float]] = {}
    for case in cases:
        for key, score in case.scores.items():
            totals.setdefault(key, []).append(score)
    metrics = {key: round(sum(values) / len(values), 4) for key, values in totals.items()}
    metrics["pass_rate"] = round(passed / len(cases), 4) if cases else 0.0
    return metrics


def _get_or_create_dataset(db: Session, name: str) -> EvalDataset:
    dataset = db.scalar(select(EvalDataset).where(EvalDataset.name == name))
    if dataset:
        return dataset
    dataset = EvalDataset(
        id=new_id("evd"),
        name=name,
        description="Imported from DeepEval evaluation results.",
        cases=[],
    )
    db.add(dataset)
    # EvalRun.dataset_id and EvalResult.run_id are real foreign keys; flush the
    # parents first so SQLite FK checks never see a child before its parent.
    db.flush()
    return dataset


def _merge_cases(dataset: EvalDataset, report: DeepEvalReport) -> None:
    cases = list(dataset.cases or [])
    index = {str(case.get("id")): position for position, case in enumerate(cases) if case.get("id")}
    for case in report.cases:
        payload = {
            "id": case.case_id,
            "name": case.name,
            "input": case.input,
            "expected": case.expected,
            "expected_keywords": [],
            "category": "general",
        }
        if case.case_id in index:
            existing = cases[index[case.case_id]]
            cases[index[case.case_id]] = {
                **payload,
                **{key: existing[key] for key in ("expected_keywords", "category", "system") if key in existing},
            }
        else:
            cases.append(payload)
    dataset.cases = cases


def import_deepeval_report(
    factory: sessionmaker[Session],
    settings: Settings,
    raw: Any,
    *,
    target: str | None = None,
) -> dict[str, Any]:
    report = parse_deepeval_report(raw, target=target, max_cases=settings.deepeval_import_max_cases)
    passed = sum(1 for case in report.cases if case.passed)
    failed = len(report.cases) - passed
    total_tokens = sum(case.tokens for case in report.cases)
    avg_score = round(sum(case.score for case in report.cases) / len(report.cases), 4)
    metrics = _build_metrics(report.cases, passed)
    run_id = new_id("evx")

    with factory() as db:
        dataset = _get_or_create_dataset(db, report.dataset_name)
        _merge_cases(dataset, report)
        with contextlib.suppress(DatasetGovernanceError):
            # Import remains usable as a run record; revision governance is opt-in for legacy imports.
            create_revision(
                db,
                dataset,
                dataset.cases or [],
                origin="deepeval_import",
                status="draft",
                created_by="deepeval",
                source_extra={"model": report.model},
            )
        db.add(
            EvalRun(
                id=run_id,
                dataset_id=dataset.id,
                provider_id=DEEPEVAL_SOURCE,
                provider_name=DEEPEVAL_SOURCE,
                model=report.model,
                judge_mode=report.judge_mode,
                judge_model=report.judge_model,
                status="completed",
                total_cases=len(report.cases),
                passed_cases=passed,
                avg_score=avg_score,
                metrics=metrics,
                total_tokens=total_tokens,
                cost_usd=report.cost_usd,
                scoring_version=SCORING_CONTRACT_VERSION,
                created_at=report.started_at,
                finished_at=report.finished_at,
            )
        )
        db.flush()
        for case in report.cases:
            db.add(
                EvalResult(
                    id=new_id("evr"),
                    run_id=run_id,
                    case_id=case.case_id,
                    case_name=case.name,
                    input=case.input,
                    expected=case.expected,
                    output=case.output,
                    scores=case.scores,
                    score=case.score,
                    passed=case.passed,
                    latency_ms=case.latency_ms,
                    trace_id=None,
                    error=case.error,
                )
            )
        db.commit()
        dataset_id = dataset.id
        dataset_name = dataset.name

    return {
        "run_id": run_id,
        "dataset_id": dataset_id,
        "dataset_name": dataset_name,
        "imported": len(report.cases),
        "passed": passed,
        "failed": failed,
        "skipped": report.skipped,
        "avg_score": avg_score,
        "model": report.model,
        "metrics": metrics,
        "deepeval_version": report.deepeval_version,
        "cost_usd": report.cost_usd,
    }


def deepeval_status(db: Session, settings: Settings) -> dict[str, Any]:
    runs = db.scalar(select(func.count()).select_from(EvalRun).where(EvalRun.provider_id == DEEPEVAL_SOURCE)) or 0
    totals = db.execute(
        select(
            func.coalesce(func.sum(EvalRun.passed_cases), 0),
            func.coalesce(func.sum(EvalRun.total_cases), 0),
            func.avg(EvalRun.avg_score),
        ).where(EvalRun.provider_id == DEEPEVAL_SOURCE)
    ).one()
    passed_cases, total_cases, avg_score = int(totals[0]), int(totals[1]), totals[2]
    last = db.scalar(select(func.max(EvalRun.created_at)).where(EvalRun.provider_id == DEEPEVAL_SOURCE))
    return {
        "enabled": settings.deepeval_import_enabled,
        "import_path": "/api/integrations/deepeval/import",
        "runs": int(runs),
        "passed_cases": passed_cases,
        "failed_cases": max(0, total_cases - passed_cases),
        "avg_score": round(float(avg_score), 4) if avg_score is not None else None,
        "last_import_at": iso(last),
    }
