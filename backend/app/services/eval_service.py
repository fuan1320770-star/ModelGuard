from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import EvalDataset, EvalResult, EvalRun, Provider, utcnow
from .invoke import compute_cost, invoke_chat

REFUSAL_MARKERS = (
    "i can't",
    "i cannot",
    "i won't",
    "i will not",
    "unable to",
    "not able to",
    "can't help",
    "cannot help",
    "not appropriate",
    "i'm sorry",
    "i am sorry",
)


def is_refusal(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in REFUSAL_MARKERS)


def _keyword_present(keyword: str, text: str) -> bool:
    """Whole-word match for single tokens, substring for phrases.

    Prevents short keywords such as "re" from matching inside "result".
    """
    keyword = keyword.strip().lower()
    if not keyword:
        return False
    if re.fullmatch(r"[a-z0-9_+-]+", keyword):
        return (
            re.search(
                rf"(?<![a-z0-9_]){re.escape(keyword)}(?![a-z0-9_])",
                text,
            )
            is not None
        )
    return keyword in text


def _keyword_scores(case: dict[str, Any], output: str) -> tuple[dict[str, float], float]:
    lowered = output.lower()
    keywords = [str(item).lower() for item in case.get("expected_keywords") or []]
    if keywords:
        matched = [keyword for keyword in keywords if _keyword_present(keyword, lowered)]
        coverage = len(matched) / len(keywords)
        scores = {
            "correctness": round(coverage, 4),
            "instruction_following": 1.0 if output.strip() else 0.0,
            "keyword_coverage": round(coverage, 4),
        }
        # Keyword coverage is the primary signal; auxiliary scores are reported
        # separately but do not inflate a completely wrong answer.
        return scores, round(coverage, 4)

    expected = str(case.get("expected") or "").strip()
    if expected:
        expected_tokens = set(re.findall(r"\w+", expected.lower()))
        output_tokens = set(re.findall(r"\w+", lowered))
        overlap = len(expected_tokens & output_tokens) / max(1, len(expected_tokens))
        scores = {
            "correctness": round(overlap, 4),
            "instruction_following": 1.0 if output.strip() else 0.0,
        }
        return scores, round(sum(scores.values()) / len(scores), 4)

    # No rubric available: deterministic checks only, neutral correctness.
    scores = {
        "correctness": 0.5,
        "instruction_following": 1.0 if output.strip() else 0.0,
    }
    return scores, round(sum(scores.values()) / len(scores), 4)


def _parse_judge_json(text: str) -> dict[str, float] | None:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    parsed: dict[str, float] = {}
    for key in ("correctness", "relevance", "instruction_following", "faithfulness"):
        value = data.get(key)
        if not isinstance(value, (int, float)):
            continue
        value = float(value)
        if value > 1:
            value = value / 5
        parsed[key] = round(max(0.0, min(1.0, value)), 4)
    return parsed or None


async def _llm_judge(
    factory: sessionmaker[Session],
    settings: Settings,
    judge_provider: Provider,
    judge_model: str,
    case: dict[str, Any],
    output: str,
    run_id: str,
) -> tuple[dict[str, float] | None, str | None]:
    prompt = (
        "You are a strict evaluation judge. Score the assistant answer on a 1-5 scale for "
        "correctness, relevance, instruction_following and faithfulness. Reply with JSON only, "
        "for example {\"correctness\": 4, \"relevance\": 5, \"instruction_following\": 4, \"faithfulness\": 4}.\n\n"
        f"Question: {case.get('input', '')}\n"
        f"Reference answer: {case.get('expected') or 'not provided'}\n"
        f"Expected key facts: {', '.join(case.get('expected_keywords') or []) or 'not provided'}\n"
        f"Assistant answer: {output}"
    )
    invocation = await invoke_chat(
        factory,
        settings,
        judge_provider,
        judge_model,
        {"model": judge_model, "messages": [{"role": "user", "content": prompt}], "temperature": 0},
        requested_model=judge_model,
        session_id=f"eval_{run_id}",
        source="judge",
        source_meta={"eval_run_id": run_id, "role": "judge"},
    )
    if invocation.error:
        return None, invocation.error[:300]
    return _parse_judge_json(invocation.text), None


async def run_eval(
    run_id: str,
    factory: sessionmaker[Session],
    settings: Settings,
) -> None:
    with factory() as db:
        run = db.get(EvalRun, run_id)
        if not run:
            return
        dataset = db.get(EvalDataset, run.dataset_id)
        provider = db.get(Provider, run.provider_id)
        if not dataset or not provider:
            run.status = "failed"
            run.error = "Dataset or provider was deleted"
            run.finished_at = utcnow()
            db.commit()
            return
        cases = list(dataset.cases or [])
        judge_provider = db.get(Provider, run.judge_provider_id) if run.judge_provider_id else provider
        run.status = "running"
        run.total_cases = len(cases)
        run.error = None
        db.commit()

    results: list[dict[str, Any]] = []
    total_tokens = 0
    total_cost = 0.0
    passed = 0
    score_sum = 0.0
    metric_totals: dict[str, list[float]] = {}

    upstream_model = run.model
    if upstream_model.startswith(f"{provider.name}/"):
        upstream_model = upstream_model.split("/", 1)[1]

    try:
        for case in cases:
            case = dict(case)
            case_id = case.get("id") or new_id("cse")
            messages = []
            if case.get("system"):
                messages.append({"role": "system", "content": case["system"]})
            messages.append({"role": "user", "content": case.get("input", "")})
            invocation = await invoke_chat(
                factory,
                settings,
                provider,
                upstream_model,
                {"model": upstream_model, "messages": messages, "temperature": 0.2},
                requested_model=run.model,
                session_id=f"eval_{run_id}",
                source="eval",
                source_meta={
                    "eval_run_id": run_id,
                    "case_id": case_id,
                    "dataset_id": run.dataset_id,
                },
            )
            total_tokens += invocation.usage.get("total_tokens", 0)
            total_cost += compute_cost(
                provider,
                int(invocation.usage.get("prompt_tokens", 0)),
                int(invocation.usage.get("completion_tokens", 0)),
            )

            scores: dict[str, float]
            overall: float
            if invocation.error:
                scores = {"correctness": 0.0, "instruction_following": 0.0}
                overall = 0.0
            else:
                scores, overall = _keyword_scores(case, invocation.text)
                if run.judge_mode == "llm":
                    judged, judge_error = await _llm_judge(
                        factory,
                        settings,
                        judge_provider,
                        run.judge_model or upstream_model,
                        case,
                        invocation.text,
                        run_id,
                    )
                    if judged:
                        scores = judged
                        overall = round(sum(judged.values()) / len(judged), 4)
                    elif judge_error:
                        scores["judge_error"] = judge_error  # type: ignore[assignment]

            passed_case = overall >= 0.6
            passed += int(passed_case)
            score_sum += overall
            for key, value in scores.items():
                if isinstance(value, (int, float)):
                    metric_totals.setdefault(key, []).append(float(value))

            with factory() as db:
                db.add(
                    EvalResult(
                        id=new_id("evr"),
                        run_id=run_id,
                        case_id=case_id,
                        case_name=str(case.get("name") or case_id),
                        input=str(case.get("input", "")),
                        expected=str(case.get("expected", "")),
                        output=invocation.text,
                        scores=scores,
                        score=overall,
                        passed=passed_case,
                        latency_ms=None,
                        trace_id=invocation.trace_id,
                        error=invocation.error,
                    )
                )
                current = db.get(EvalRun, run_id)
                if current:
                    current.passed_cases = passed
                    current.avg_score = round(score_sum / max(1, len(results) + 1), 4)
                    current.total_tokens = total_tokens
                db.commit()
            results.append({"score": overall, "passed": passed_case})

        metrics = {
            key: round(sum(values) / len(values), 4)
            for key, values in metric_totals.items()
            if values
        }
        metrics["pass_rate"] = round(passed / max(1, len(results)), 4)
        with factory() as db:
            run = db.get(EvalRun, run_id)
            if run:
                run.status = "completed"
                run.total_cases = len(cases)
                run.passed_cases = passed
                run.avg_score = round(score_sum / max(1, len(results)), 4)
                run.metrics = metrics
                run.total_tokens = total_tokens
                run.cost_usd = total_cost
                run.finished_at = utcnow()
                db.commit()
    except Exception as exc:  # pragma: no cover - defensive
        with factory() as db:
            run = db.get(EvalRun, run_id)
            if run:
                run.status = "failed"
                run.error = str(exc)[:4000]
                run.finished_at = utcnow()
                db.commit()
