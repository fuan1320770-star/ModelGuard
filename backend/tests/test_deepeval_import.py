from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import EvalDataset, EvalResult, EvalRun
from app.services.deepeval_import import (
    DEEPEVAL_SOURCE,
    parse_deepeval_report,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

METRIC_RELEVANCY = {
    "name": "Answer Relevancy",
    "score": 0.92,
    "threshold": 0.5,
    "success": True,
    "evaluation_model": "gpt-4o",
    "evaluation_cost": 0.0012,
    "reason": "The answer stays on topic.",
}
METRIC_FAITHFULNESS = {
    "name": "Faithfulness",
    "score": 0.85,
    "threshold": 0.5,
    "success": True,
    "evaluation_model": "gpt-4o",
    "evaluation_cost": 0.0008,
    "reason": "Claims are grounded.",
}
CASE_PASS = {
    "name": "case-1",
    "input": "What is the refund window?",
    "actual_output": "Refunds are accepted within 30 days.",
    "expected_output": "30 days",
    "success": True,
    "duration": 1.5,
    "metrics_data": [METRIC_RELEVANCY, METRIC_FAITHFULNESS],
}
CASE_FAIL = {
    "name": "case-2",
    "input": "Do you ship to Mars?",
    "actual_output": "Yes, we ship everywhere in the galaxy.",
    "expected_output": "No",
    "success": False,
    "duration": 2.0,
    "metrics_data": [
        {
            "name": "Answer Relevancy",
            "score": 0.4,
            "threshold": 0.5,
            "success": False,
            "evaluation_model": "gpt-4o",
            "evaluation_cost": 0.001,
            "reason": "The answer does not address the question.",
        }
    ],
}
SAMPLE = {
    "dataset_name": "support-faq",
    "model": "openai:gpt-4o-mini",
    "start_time": "2026-12-18T10:00:00+00:00",
    "end_time": "2026-12-18T10:02:00+00:00",
    "deepeval_version": "2.5.0",
    "test_results": [CASE_PASS, CASE_FAIL],
}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _key(client: TestClient) -> str:
    return client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text().strip()


def test_parse_deepeval_report_mapping():
    report = parse_deepeval_report(SAMPLE)
    assert report.dataset_name == "support-faq"
    assert report.model == "openai:gpt-4o-mini"
    assert report.deepeval_version == "2.5.0"
    assert report.started_at.isoformat() == "2026-12-18T10:00:00"
    assert report.finished_at.isoformat() == "2026-12-18T10:02:00"
    assert report.judge_model == "gpt-4o"
    assert report.judge_mode == "llm"
    assert report.cost_usd == 0.003
    assert len(report.cases) == 2

    passed, failed = report.cases
    assert passed.case_id == "case-1"
    assert passed.passed is True
    assert passed.score == 0.885
    assert passed.scores == {"answer_relevancy": 0.92, "faithfulness": 0.85}
    assert passed.latency_ms == 1500
    assert passed.expected == "30 days"
    assert failed.case_id == "case-2"
    assert failed.passed is False
    assert failed.score == 0.4
    assert failed.scores == {"answer_relevancy": 0.4}
    assert failed.latency_ms == 2000


def test_parse_deepeval_report_variants():
    # Arrays, target override and metric-dict form.
    report = parse_deepeval_report(
        [{"input": "hi", "actual_output": "hello", "metrics": {"Answer Relevancy": 0.9}}],
        target="vllm/qwen2.5",
    )
    assert report.model == "vllm/qwen2.5"
    assert report.dataset_name == "DeepEval import"
    assert report.judge_mode == "heuristic"
    case = report.cases[0]
    assert case.case_id == "deepeval-0001"
    assert case.scores == {"answer_relevancy": 0.9}
    assert case.passed is True

    # Success inferred from metric thresholds when the case has no success flag.
    inferred = parse_deepeval_report(
        [
            {
                "name": "threshold-pass",
                "input": "q1",
                "actual_output": "a1",
                "metrics_data": [{"name": "GEval", "score": 0.8, "threshold": 0.5}],
            },
            {
                "name": "threshold-fail",
                "input": "q2",
                "actual_output": "a2",
                "metrics_data": [{"name": "GEval", "score": 0.3, "threshold": 0.5}],
            },
            {"name": "no-metrics", "input": "q3", "actual_output": "a3", "success": True},
            {"name": "errored", "input": "q4", "actual_output": "", "error": "Judge model timed out"},
        ]
    )
    by_id = {case.case_id: case for case in inferred.cases}
    assert by_id["threshold-pass"].passed is True
    assert by_id["threshold-fail"].passed is False
    assert by_id["no-metrics"].score == 1.0
    assert by_id["no-metrics"].passed is True
    assert by_id["errored"].passed is False
    assert by_id["errored"].error == "Judge model timed out"

    # Mapping of case name -> result object.
    mapped = parse_deepeval_report(
        {"refund-bot": {"input": "Refund?", "actual_output": "Yes", "success": True}},
        target=None,
    )
    assert mapped.cases[0].name == "refund-bot"
    # Non-dict entries are counted as skipped, wrapper strings are accepted.
    skipped = parse_deepeval_report(["junk", CASE_PASS])
    assert skipped.skipped == 1
    assert len(skipped.cases) == 1
    string_wrapped = parse_deepeval_report(json.dumps({"report": json.dumps(SAMPLE)}))
    assert len(string_wrapped.cases) == 2


def test_parse_deepeval_report_rejects_empty_or_oversized():
    for payload in ("", "   ", "{}", [], "not-json-at-all", {"test_results": []}):
        try:
            parse_deepeval_report(payload)
        except ValueError:
            pass
        else:  # pragma: no cover - assertion helper
            raise AssertionError(f"Expected ValueError for {payload!r}")

    try:
        parse_deepeval_report(SAMPLE, max_cases=1)
    except ValueError as exc:
        assert "test-case import limit" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("Expected max_cases ValueError")


def test_deepeval_import_endpoint_creates_completed_run(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        initial = client.get("/api/integrations").json()["deepeval"]
        assert initial["enabled"] is True
        assert initial["runs"] == 0
        assert initial["import_path"] == "/api/integrations/deepeval/import"

        unauthorized = client.post(
            "/api/integrations/deepeval/import",
            headers={"Authorization": "Bearer mg_invalid"},
            json=SAMPLE,
        )
        assert unauthorized.status_code == 401

        response = client.post(
            "/api/integrations/deepeval/import",
            headers={"X-API-Key": key},
            json=SAMPLE,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["imported"] == 2
        assert body["passed"] == 1
        assert body["failed"] == 1
        assert body["skipped"] == 0
        assert body["avg_score"] == 0.6425
        assert body["model"] == "openai:gpt-4o-mini"
        assert body["dataset_name"] == "support-faq"
        assert body["dataset"]["name"] == "support-faq"
        assert body["dataset"]["case_count"] == 2

        run = body["run"]
        run_id = body["run_id"]
        assert run["id"] == run_id
        assert run["dataset_id"] == body["dataset_id"]
        assert run["provider_id"] == DEEPEVAL_SOURCE
        assert run["provider_name"] == DEEPEVAL_SOURCE
        assert run["model"] == "openai:gpt-4o-mini"
        assert run["judge_mode"] == "llm"
        assert run["judge_model"] == "gpt-4o"
        assert run["status"] == "completed"
        assert run["total_cases"] == 2
        assert run["passed_cases"] == 1
        assert run["avg_score"] == 0.6425
        assert run["metrics"]["answer_relevancy"] == 0.66
        assert run["metrics"]["faithfulness"] == 0.85
        assert run["metrics"]["pass_rate"] == 0.5
        assert run["cost_usd"] == 0.003
        assert run["finished_at"].startswith("2026-12-18T10:02:00")

        detail = client.get(f"/api/eval-runs/{run_id}").json()
        assert detail["dataset"]["name"] == "support-faq"
        assert len(detail["dataset"]["cases"]) == 2
        assert len(detail["results"]) == 2
        results = {item["case_id"]: item for item in detail["results"]}
        assert results["case-1"]["passed"] is True
        assert results["case-1"]["scores"] == {"answer_relevancy": 0.92, "faithfulness": 0.85}
        assert results["case-1"]["latency_ms"] == 1500
        assert results["case-2"]["passed"] is False
        assert results["case-2"]["error"] is None

        datasets = client.get("/api/datasets").json()["items"]
        assert any(item["id"] == body["dataset_id"] and item["case_count"] == 2 for item in datasets)
        listed = client.get("/api/eval-runs").json()["items"]
        assert any(item["id"] == run_id and item["provider_id"] == DEEPEVAL_SOURCE for item in listed)

        # A second import with the same dataset name shares the dataset and can be compared.
        second_case = {**CASE_FAIL, "actual_output": "No, we do not ship to Mars.", "success": True}
        second_case["metrics_data"] = [
            {**CASE_FAIL["metrics_data"][0], "score": 0.9, "success": True},
        ]
        second = client.post(
            "/api/integrations/deepeval/import",
            json={**SAMPLE, "test_results": [CASE_PASS, second_case]},
        )
        assert second.status_code == 200
        second_body = second.json()
        assert second_body["dataset_id"] == body["dataset_id"]
        assert second_body["run_id"] != run_id
        assert second_body["passed"] == 2

        compare = client.get(f"/api/eval-runs/{run_id}/compare/{second_body['run_id']}")
        assert compare.status_code == 200
        comparison = compare.json()
        assert len(comparison["cases"]) == 2
        assert comparison["left"]["id"] == run_id
        assert comparison["right"]["id"] == second_body["run_id"]

        with app.state.session_factory() as db:
            runs = list(db.scalars(select(EvalRun).where(EvalRun.provider_id == DEEPEVAL_SOURCE)))
            assert len(runs) == 2
            results_count = len(list(db.scalars(select(EvalResult).where(EvalResult.run_id == run_id))))
            assert results_count == 2
            datasets_count = len(list(db.scalars(select(EvalDataset).where(EvalDataset.name == "support-faq"))))
            assert datasets_count == 1

        meta = client.get("/api/integrations").json()["deepeval"]
        assert meta["runs"] == 2
        assert meta["passed_cases"] == 3
        assert meta["failed_cases"] == 1
        assert meta["last_import_at"] is not None


def test_deepeval_import_accepts_array_wrapper_and_target(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        array_response = client.post(
            "/api/integrations/deepeval/import?target=vllm-a100/qwen2.5-coder-32b-instruct",
            json=[CASE_PASS, CASE_FAIL],
        )
        assert array_response.status_code == 200
        array_body = array_response.json()
        assert array_body["model"] == "vllm-a100/qwen2.5-coder-32b-instruct"
        assert array_body["run"]["model"] == "vllm-a100/qwen2.5-coder-32b-instruct"
        assert array_body["dataset_name"] == "DeepEval import"
        assert array_body["imported"] == 2

        wrapper_response = client.post(
            "/api/integrations/deepeval/import",
            json={"report": json.dumps([CASE_FAIL]), "target": "openai:gpt-4o", "dataset_name": "regression-set"},
        )
        assert wrapper_response.status_code == 200
        wrapper_body = wrapper_response.json()
        assert wrapper_body["model"] == "openai:gpt-4o"
        assert wrapper_body["dataset_name"] == "regression-set"
        assert wrapper_body["failed"] == 1
        assert wrapper_body["passed"] == 0

        empty = client.post("/api/integrations/deepeval/import", content="")
        assert empty.status_code == 400
        invalid = client.post(
            "/api/integrations/deepeval/import",
            headers={"Content-Type": "text/plain"},
            content="not-json",
        )
        assert invalid.status_code == 400
        no_results = client.post("/api/integrations/deepeval/import", json={"hello": "world"})
        assert no_results.status_code == 400


def test_deepeval_import_disabled(tmp_path: Path):
    settings = make_settings(tmp_path, deepeval_import_enabled=False)
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.post("/api/integrations/deepeval/import", json=SAMPLE)
        assert response.status_code == 503
        assert "DeepEval" in response.json()["detail"]
        assert client.get("/api/integrations").json()["deepeval"]["enabled"] is False


def test_import_deepeval_script_dry_run(tmp_path: Path):
    report_path = tmp_path / "deepeval.json"
    report_path.write_text(json.dumps(SAMPLE), encoding="utf-8")
    script = Path(__file__).resolve().parent.parent / "scripts" / "import_deepeval_report.py"
    result = subprocess.run(
        [sys.executable, str(script), str(report_path), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Test cases: 2" in result.stdout
    assert "support-faq" in result.stdout

    invalid_path = tmp_path / "broken.json"
    invalid_path.write_text("{not json", encoding="utf-8")
    broken = subprocess.run(
        [sys.executable, str(script), str(invalid_path), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert broken.returncode == 2
    assert "not valid JSON" in broken.stderr
