from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from app.config import Settings
from app.main import create_app
from app.models import EvalResult, EvalRun, Job, ProbeResult, Trace, utcnow
from app.services.eval_service import _upsert_eval_result, run_eval
from app.services.jobs import (
    WorkerRuntime,
    claim_next_job,
    complete_job,
    enqueue_job,
    fail_job,
    heartbeat_job,
    recover_expired_leases,
    release_job,
)
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _provider(client: TestClient, name: str = "mock-lab") -> tuple[str, str]:
    items = client.get("/api/providers").json()["items"]
    provider = next(item for item in items if item["name"] == name)
    return provider["id"], provider["models"][0]


def _first_dataset(client: TestClient) -> dict[str, Any]:
    return client.get("/api/datasets").json()["items"][0]


def _eval_payload(client: TestClient) -> dict[str, Any]:
    provider_id, model = _provider(client)
    return {
        "dataset_id": _first_dataset(client)["id"],
        "provider_id": provider_id,
        "model": model,
        "judge_mode": "heuristic",
    }


def _probe_payload(client: TestClient) -> dict[str, Any]:
    provider_id, model = _provider(client, "mock-lab-mini")
    return {"suite": "core", "provider_id": provider_id, "model": model}


def test_embedded_mode_runs_eval_through_job_queue(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        response = client.post("/api/eval-runs", json=_eval_payload(client))
        assert response.status_code == 202
        created = response.json()
        assert created["job_id"]

        run = client.get(f"/api/eval-runs/{created['id']}").json()
        assert run["status"] == "completed"
        assert len(run["results"]) == run["total_cases"]

        job = client.get(f"/api/jobs/{created['job_id']}").json()
        assert job["status"] == "succeeded"
        assert job["kind"] == "eval_run"
        assert job["attempts"] == 1
        assert job["result"] == {"outcome": "completed"}
        assert job["locked_by"].startswith("api-inline:")

        listing = client.get("/api/jobs", params={"kind": "eval_run"}).json()["items"]
        assert any(item["id"] == job["id"] for item in listing)

        health = client.get("/api/health/workers").json()
        assert health["status"] == "ok"
        assert health["queue"]["succeeded"] >= 1
        assert any(worker["kind"] == "api-inline" for worker in health["workers"])


def test_standalone_worker_runtime_executes_queued_runs(tmp_path: Path):
    settings = make_settings(tmp_path, embedded_worker_enabled=False)
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app) as client:
        eval_response = client.post("/api/eval-runs", json=_eval_payload(client))
        probe_response = client.post("/api/probe-runs", json=_probe_payload(client))
        assert eval_response.status_code == 202
        assert probe_response.status_code == 202
        eval_run = eval_response.json()
        probe_run = probe_response.json()
        assert eval_run["status"] == "pending" and eval_run["job_id"]
        assert probe_run["status"] == "pending" and probe_run["job_id"]

        health = client.get("/api/health/workers").json()
        assert health["queue"]["pending"] == 2
        assert health["workers"] == []

        runtime = WorkerRuntime(factory, settings, worker_id="test-worker", worker_kind="worker")
        assert asyncio.run(runtime.run_once())["executed"] == 1
        assert asyncio.run(runtime.run_once())["executed"] == 1
        assert asyncio.run(runtime.run_once())["executed"] == 0

        eval_detail = client.get(f"/api/eval-runs/{eval_run['id']}").json()
        assert eval_detail["status"] == "completed"
        assert len(eval_detail["results"]) == eval_detail["total_cases"]
        probe_detail = client.get(f"/api/probe-runs/{probe_run['id']}").json()
        assert probe_detail["status"] == "completed"
        assert len(probe_detail["results"]) == probe_detail["total_cases"]

        for job_id in (eval_run["job_id"], probe_run["job_id"]):
            job = client.get(f"/api/jobs/{job_id}").json()
            assert job["status"] == "succeeded"
            assert job["locked_by"] == "test-worker"

        health = client.get("/api/health/workers").json()
        assert health["queue"]["pending"] == 0
        assert health["queue"]["succeeded"] == 2
        worker = next(item for item in health["workers"] if item["worker_id"] == "test-worker")
        assert worker["kind"] == "worker"
        assert worker["stale"] is False
        assert worker["current_job_id"] is None


def test_cancel_pending_job_marks_run_cancelled(tmp_path: Path):
    settings = make_settings(tmp_path, embedded_worker_enabled=False)
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = client.post("/api/eval-runs", json=_eval_payload(client)).json()
        cancel = client.post(f"/api/eval-runs/{run['id']}/cancel")
        assert cancel.status_code == 200
        assert cancel.json()["status"] == "cancelled"

        job = client.get(f"/api/jobs/{run['job_id']}").json()
        assert job["status"] == "cancelled"
        assert job["cancel_requested"] is False

        runtime = WorkerRuntime(factory, settings, worker_id="cancelled-worker")
        stats = asyncio.run(runtime.run_once())
        assert stats["executed"] == 0
        assert client.get(f"/api/eval-runs/{run['id']}").json()["status"] == "cancelled"

        again = client.post(f"/api/jobs/{run['job_id']}/cancel")
        assert again.status_code == 409


def test_cancel_running_eval_stops_and_resumes_per_case(tmp_path: Path):
    settings = make_settings(tmp_path, embedded_worker_enabled=False, eval_case_concurrency=1)
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app) as client:
        payload = _eval_payload(client)
        total_cases = _first_dataset(client)["case_count"]
        run = client.post("/api/eval-runs", json=payload).json()
        run_id = run["id"]

    def stop_after_one_case() -> str | None:
        with factory() as db:
            completed = db.scalar(select(func.count()).select_from(EvalResult).where(EvalResult.run_id == run_id))
        return "cancelled" if completed else None

    outcome = asyncio.run(run_eval(run_id, factory, settings, stop_reason=stop_after_one_case))
    assert outcome == "cancelled"
    with factory() as db:
        assert db.get(EvalRun, run_id).status == "cancelled"
        assert db.scalar(select(func.count()).select_from(EvalResult).where(EvalResult.run_id == run_id)) == 1
        assert db.scalar(select(func.count()).select_from(Trace).where(Trace.source == "eval")) == 1

    # The original job would be finalized as cancelled by the worker; a fresh job on the same
    # run then resumes from the persisted case instead of restarting.
    with factory() as db:
        original_job = db.get(Job, run["job_id"])
        assert original_job is not None
        original_job.status = "cancelled"
        original_job.finished_at = utcnow()
        run_row = db.get(EvalRun, run_id)
        assert run_row is not None
        job = enqueue_job(db, "eval_run", {"run_id": run_id}, max_attempts=3)
        run_row.job_id = job.id
        db.commit()
        job_id = job.id

    runtime = WorkerRuntime(factory, settings, worker_id="resume-worker")
    assert asyncio.run(runtime.run_once())["executed"] == 1

    with TestClient(app) as client:
        detail = client.get(f"/api/eval-runs/{run_id}").json()
        assert detail["status"] == "completed"
        assert detail["total_cases"] == total_cases
        assert len(detail["results"]) == total_cases
        case_ids = [item["case_id"] for item in detail["results"]]
        assert len(case_ids) == len(set(case_ids))
        job_public = client.get(f"/api/jobs/{job_id}").json()
        assert job_public["status"] == "succeeded"
        assert job_public["attempts"] == 1
    with factory() as db:
        # Each case was invoked exactly once across the cancelled attempt and the resume.
        assert db.scalar(select(func.count()).select_from(Trace).where(Trace.source == "eval")) == total_cases
        assert db.scalar(select(func.count()).select_from(EvalResult).where(EvalResult.run_id == run_id)) == total_cases


def test_expired_lease_is_requeued_and_taken_over(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        embedded_worker_enabled=False,
        worker_job_lease_seconds=30.0,
        worker_job_max_attempts=2,
    )
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = client.post("/api/eval-runs", json=_eval_payload(client)).json()

    claimed = claim_next_job(factory, "dead-worker", lease_seconds=30.0)
    assert claimed is not None and claimed.id == run["job_id"]
    with factory() as db:
        row = db.get(Job, run["job_id"])
        assert row is not None and row.status == "running" and row.attempts == 1
        row.lease_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

    stats = recover_expired_leases(factory)
    assert stats == {"requeued": 1, "failed": 0, "cancelled": 0}
    with factory() as db:
        row = db.get(Job, run["job_id"])
        assert row is not None
        assert row.status == "pending"
        assert row.attempts == 1
        assert row.locked_by is None

    runtime = WorkerRuntime(factory, settings, worker_id="takeover-worker")
    assert asyncio.run(runtime.run_once())["executed"] == 1
    with factory() as db:
        row = db.get(Job, run["job_id"])
        assert row is not None
        assert row.status == "succeeded"
        assert row.attempts == 2
        assert row.locked_by == "takeover-worker"
        run_row = db.get(EvalRun, run["id"])
        assert run_row is not None and run_row.status == "completed"


def test_expired_lease_after_max_attempts_fails_job_and_run(tmp_path: Path):
    settings = make_settings(tmp_path, embedded_worker_enabled=False, worker_job_max_attempts=1)
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = client.post("/api/eval-runs", json=_eval_payload(client)).json()

    claimed = claim_next_job(factory, "dead-worker", lease_seconds=30.0)
    assert claimed is not None
    with factory() as db:
        row = db.get(Job, run["job_id"])
        assert row is not None
        row.lease_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

    stats = recover_expired_leases(factory)
    assert stats == {"requeued": 0, "failed": 1, "cancelled": 0}
    with TestClient(app) as client:
        job = client.get(f"/api/jobs/{run['job_id']}").json()
        assert job["status"] == "failed"
        assert job["error"]
        detail = client.get(f"/api/eval-runs/{run['id']}").json()
        assert detail["status"] == "failed"
        assert detail["error"]


def test_unknown_job_kind_retries_then_fails(tmp_path: Path):
    settings = make_settings(tmp_path, embedded_worker_enabled=False, worker_job_max_attempts=2)
    app = create_app(settings)
    factory = app.state.session_factory
    with factory() as db:
        job = enqueue_job(db, "bogus_kind", {}, max_attempts=2)
        db.commit()
        job_id = job.id

    runtime = WorkerRuntime(factory, settings, worker_id="retry-worker", kinds=("bogus_kind",))
    assert asyncio.run(runtime.run_once())["executed"] == 1
    with factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "pending"
        assert row.attempts == 1
        assert "Unknown job kind" in (row.error or "")
    time.sleep(1.1)
    assert asyncio.run(runtime.run_once())["executed"] == 1
    with factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "failed"
        assert row.attempts == 2
        assert row.finished_at is not None


def test_worker_heartbeat_reports_stale_worker(tmp_path: Path):
    settings = make_settings(tmp_path, embedded_worker_enabled=False, worker_heartbeat_stale_seconds=5.0)
    app = create_app(settings)
    factory = app.state.session_factory
    runtime = WorkerRuntime(factory, settings, worker_id="stale-worker")
    asyncio.run(runtime.run_once())
    with factory() as db:
        from app.models import WorkerHeartbeat

        row = db.get(WorkerHeartbeat, "stale-worker")
        assert row is not None
        row.last_heartbeat_at = utcnow() - timedelta(seconds=30)
        db.commit()
    with TestClient(app) as client:
        health = client.get("/api/health/workers").json()
        worker = next(item for item in health["workers"] if item["worker_id"] == "stale-worker")
        assert worker["stale"] is True
        assert worker["age_seconds"] >= 30
        assert health["worker_stale_seconds"] == 5.0


def test_stale_execution_generation_writes_are_rejected(tmp_path: Path):
    settings = make_settings(tmp_path, embedded_worker_enabled=False)
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app), factory() as db:
        job = enqueue_job(db, "bogus_kind", {}, max_attempts=2)
        db.commit()
        job_id = job.id

    first = claim_next_job(factory, "worker-a", lease_seconds=30.0, kinds=("bogus_kind",))
    assert first is not None
    assert first.id == job_id
    assert first.execution_generation == 1
    with factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        row.lease_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

    assert recover_expired_leases(factory)["requeued"] == 1
    second = claim_next_job(factory, "worker-b", lease_seconds=30.0, kinds=("bogus_kind",))
    assert second is not None
    assert second.id == job_id
    assert second.execution_generation == 2

    # The previous worker still holding generation 1 cannot touch the reclaimed job.
    assert heartbeat_job(factory, job_id, "worker-a", execution_generation=1) is False
    assert complete_job(factory, job_id, "worker-a", status="succeeded", execution_generation=1) is False
    assert fail_job(factory, job_id, "worker-a", "late failure", execution_generation=1) == "lost"
    assert release_job(factory, job_id, "worker-a", execution_generation=1) is False
    # Even the current lock owner is rejected when it presents a stale generation.
    assert complete_job(factory, job_id, "worker-b", status="succeeded", execution_generation=1) is False
    assert fail_job(factory, job_id, "worker-b", "stale failure", execution_generation=1) == "lost"
    assert release_job(factory, job_id, "worker-b", execution_generation=1) is False

    with factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "running"
        assert row.locked_by == "worker-b"
        assert row.execution_generation == 2
        assert row.result is None
        assert row.error is None

    assert heartbeat_job(factory, job_id, "worker-b", execution_generation=2) is True
    assert (
        complete_job(
            factory,
            job_id,
            "worker-b",
            status="succeeded",
            result={"outcome": "completed"},
            execution_generation=2,
        )
        is True
    )
    with factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "succeeded"
        assert row.result == {"outcome": "completed"}


def test_eval_and_probe_results_are_unique_per_case(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        eval_created = client.post("/api/eval-runs", json=_eval_payload(client)).json()
        probe_created = client.post("/api/probe-runs", json=_probe_payload(client)).json()
        eval_detail = client.get(f"/api/eval-runs/{eval_created['id']}").json()
        probe_detail = client.get(f"/api/probe-runs/{probe_created['id']}").json()
    assert eval_detail["status"] == "completed"
    assert probe_detail["status"] == "completed"
    first_eval = eval_detail["results"][0]
    first_probe = probe_detail["results"][0]
    factory = app.state.session_factory

    with factory() as db:
        db.add(
            EvalResult(
                id="evr_duplicate",
                run_id=eval_created["id"],
                case_id=first_eval["case_id"],
                case_name="duplicate",
                input="duplicate",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(
            ProbeResult(
                id="prs_duplicate",
                run_id=probe_created["id"],
                case_id=first_probe["case_id"],
                name="duplicate",
                category="duplicate",
                prompt="duplicate",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        assert (
            db.scalar(
                select(func.count())
                .select_from(EvalResult)
                .where(
                    EvalResult.run_id == eval_created["id"],
                    EvalResult.case_id == first_eval["case_id"],
                )
            )
            == 1
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(ProbeResult)
                .where(
                    ProbeResult.run_id == probe_created["id"],
                    ProbeResult.case_id == first_probe["case_id"],
                )
            )
            == 1
        )

    # The SAVEPOINT upsert helper is idempotent for a repeated (run_id, case_id) write.
    result_values = {
        "id": "evr_upsert_1",
        "run_id": eval_created["id"],
        "case_id": "case-upsert",
        "case_name": "Upsert case",
        "input": "input",
        "expected": "",
        "output": "first",
        "scores": {"tool_selection": 1.0},
        "process_metrics": {},
        "trial_results": [],
        "score": 1.0,
        "passed": True,
        "latency_ms": 1,
        "trace_id": None,
        "error": None,
    }
    with factory() as db:
        first = _upsert_eval_result(db, result_values=result_values, trial_rows=[])
        db.commit()
        second = _upsert_eval_result(
            db,
            result_values={**result_values, "id": "evr_upsert_2", "output": "second"},
            trial_rows=[],
        )
        db.commit()
        assert second.id == first.id == "evr_upsert_1"
        assert second.output == "second"
        assert (
            db.scalar(
                select(func.count())
                .select_from(EvalResult)
                .where(EvalResult.run_id == eval_created["id"], EvalResult.case_id == "case-upsert")
            )
            == 1
        )


def test_sqlite_bootstrap_backfills_unique_constraints_and_generation(tmp_path: Path):
    from app.bootstrap import ensure_schema_columns, ensure_schema_indexes

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE eval_results (id VARCHAR(32) PRIMARY KEY, run_id VARCHAR(32), "
                    "case_id VARCHAR(64), case_name VARCHAR(200), input TEXT, expected TEXT, "
                    "output TEXT, scores JSON, process_metrics JSON, trial_results JSON, "
                    "score FLOAT, passed BOOLEAN, human_verdict VARCHAR(20), human_note TEXT, "
                    "latency_ms INTEGER, trace_id VARCHAR(32), error TEXT)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO eval_results (id, run_id, case_id, case_name, input, expected, output, "
                    "scores, process_metrics, trial_results, score, passed) VALUES "
                    "('old_1', 'run_1', 'case_1', 'a', 'i', '', '', '{}', '{}', '[]', 0.1, 0), "
                    "('old_2', 'run_1', 'case_1', 'b', 'i', '', '', '{}', '{}', '[]', 0.9, 1), "
                    "('old_3', 'run_1', 'case_2', 'c', 'i', '', '', '{}', '{}', '[]', 0.5, 0)"
                )
            )
            conn.execute(text("CREATE TABLE jobs (id VARCHAR(32) PRIMARY KEY)"))
            conn.execute(text("INSERT INTO jobs (id) VALUES ('job_legacy')"))

        added_columns = ensure_schema_columns(engine)
        assert "jobs.execution_generation" in added_columns
        created = ensure_schema_indexes(engine)
        assert "eval_results.uq_eval_result_run_case" in created
        assert ensure_schema_indexes(engine) == []

        inspector = inspect(engine)
        assert "execution_generation" in {column["name"] for column in inspector.get_columns("jobs")}
        index_names = {row["name"] for row in inspector.get_indexes("eval_results")}
        assert "uq_eval_result_run_case" in index_names
        with engine.connect() as conn:
            rows = (
                conn.execute(text("SELECT id FROM eval_results WHERE run_id = 'run_1' AND case_id = 'case_1'"))
                .scalars()
                .all()
            )
            assert rows == ["old_1"]
            generation = conn.execute(text("SELECT execution_generation FROM jobs WHERE id = 'job_legacy'")).scalar()
            assert generation == 0
        with engine.begin() as conn, pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO eval_results (id, run_id, case_id, case_name, input, expected, output, "
                    "scores, process_metrics, trial_results, score, passed) VALUES "
                    "('dup', 'run_1', 'case_1', 'dup', 'i', '', '', '{}', '{}', '[]', 0.0, 0)"
                )
            )
    finally:
        engine.dispose()
