from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "real_model_eval.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("real_model_eval", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_load_cases_default_and_custom_file(tmp_path: Path):
    module = _load_module()
    cases = module.load_cases(None)
    assert len(cases) == 10
    assert {case["id"] for case in cases} >= {"k01", "k05", "k10"}
    assert all(case["input"] and case["expected"] for case in cases)

    custom = tmp_path / "cases.json"
    custom.write_text(
        json.dumps({"cases": [{"input": "1+1=?", "expected": "2"}]}),
        encoding="utf-8",
    )
    loaded = module.load_cases(custom)
    assert loaded == [{"input": "1+1=?", "expected": "2", "id": "case-1", "name": "case-1"}]

    custom.write_text(json.dumps({"cases": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty"):
        module.load_cases(custom)

    custom.write_text(json.dumps([{"name": "missing input"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="input"):
        module.load_cases(custom)


def test_build_payloads_and_summarize_run():
    module = _load_module()
    cases = module.load_cases(None)[:2]
    dataset_payload = module.build_dataset_payload("real-model-eval", cases)
    assert dataset_payload["name"] == "real-model-eval"
    assert dataset_payload["kind"] == "qa"
    assert dataset_payload["cases"] == cases

    run_payload = module.build_run_payload(
        "evd_1", "prov_1", "glm-5", "360-deepseek-v3.1", judge_mode="hybrid", trials=2
    )
    assert run_payload == {
        "dataset_id": "evd_1",
        "provider_id": "prov_1",
        "model": "glm-5",
        "judge_mode": "hybrid",
        "judge_provider_id": "prov_1",
        "judge_model": "360-deepseek-v3.1",
        "trials": 2,
    }

    summary = module.summarize_run(
        {
            "model": "glm-5",
            "status": "completed",
            "avg_score": 0.9,
            "judge_mode": "hybrid",
            "judge_model": "360-deepseek-v3.1",
            "cost_usd": 0.0,
            "metrics": {
                "pass_rate": 0.5,
                "correctness": 0.75,
                "keyword_coverage": 0.5,
                "llm_correctness": 1.0,
            },
            "results": [
                {"case_id": "k01", "passed": True, "score": 1.0},
                {"case_id": "k02", "passed": False, "score": 0.2, "error": "judge timeout"},
            ],
        }
    )
    assert summary["passed_cases"] == 1
    assert summary["total_cases"] == 2
    assert summary["pass_rate"] == 0.5
    assert summary["failed_cases"] == [{"case_id": "k02", "score": 0.2, "error": "judge timeout"}]
    assert "glm-5\tcompleted\t1\t0.7500\t1.0000\t0.5000\t1/2" in module.format_table([summary])
