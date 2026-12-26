#!/usr/bin/env python3
"""Reproducible high-concurrency HTTP & distributed Worker benchmark for ModelGuard.

Runs against PostgreSQL + multi-worker uvicorn + standalone asyncio worker processes:
1. HTTP concurrency suite (up to 300 concurrent gateway/tool/audit/mixed/SSE requests)
   using an async aiohttp load generator (no client-side thread bottleneck).
2. Distributed P2 Worker suite: 4 independent `python -m app.worker` processes draining
   concurrent eval jobs with a mid-flight worker SIGKILL crash, verifying automatic lease
   reclaim, Fencing Token (execution_generation) protection, and zero duplicate results.

Example:
    python backend/scripts/high_concurrency_benchmark.py \
        --database-url postgresql+psycopg://modelguard:modelguard@127.0.0.1:55439/modelguard \
        --workers 4 --json-out bench_hc.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
import psutil
from sqlalchemy import create_engine, text

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 1)


def _git_commit() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=BACKEND_DIR.parent,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _process_tree(root_pid: int) -> list[psutil.Process]:
    try:
        root = psutil.Process(root_pid)
        procs = [root, *root.children(recursive=True)]
        return [p for p in procs if p.is_running()]
    except psutil.Error:
        return []


def _snapshot_cpu_and_rss(root_pid: int) -> tuple[float, float]:
    cpu_time = 0.0
    rss_bytes = 0
    for proc in _process_tree(root_pid):
        try:
            times = proc.cpu_times()
            cpu_time += float(times.user) + float(times.system)
            rss_bytes += int(proc.memory_info().rss)
        except psutil.Error:
            continue
    return cpu_time, rss_bytes / (1024 * 1024)


async def _wait_for_health(base_url: str, timeout: float = 45.0) -> None:
    deadline = time.perf_counter() + timeout
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3.0)) as session:
        while time.perf_counter() < deadline:
            try:
                async with session.get(f"{base_url}/api/health") as resp:
                    if resp.status == 200:
                        return
            except Exception:
                pass
            await asyncio.sleep(0.3)
    raise RuntimeError(f"Server at {base_url} did not become healthy within {timeout}s")


async def _run_scenario(
    session: aiohttp.ClientSession,
    *,
    name: str,
    concurrency: int,
    duration_s: float,
    request_factory,
    server_pid: int,
    stream: bool = False,
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    ok_count = 0
    error_count = 0
    status_counts: dict[str, int] = {}
    stop_at = time.perf_counter() + duration_s
    counter = 0

    cpu_start, _ = _snapshot_cpu_and_rss(server_pid)
    wall_start = time.perf_counter()

    async def worker_loop(worker_idx: int) -> None:
        nonlocal ok_count, error_count, counter
        local_i = 0
        while time.perf_counter() < stop_at:
            counter += 1
            local_i += 1
            method, url, headers, payload = request_factory(worker_idx, local_i)
            t0 = time.perf_counter()
            try:
                if method == "GET":
                    async with session.get(url, headers=headers) as resp:
                        await resp.read()
                        code = resp.status
                else:
                    async with session.post(url, headers=headers, json=payload) as resp:
                        if stream:
                            async for _chunk in resp.content.iter_any():
                                pass
                        else:
                            await resp.read()
                        code = resp.status
                dt_ms = (time.perf_counter() - t0) * 1000.0
                status_counts[str(code)] = status_counts.get(str(code), 0) + 1
                if 200 <= code < 300:
                    ok_count += 1
                    latencies_ms.append(dt_ms)
                else:
                    error_count += 1
            except Exception as exc:
                error_count += 1
                key = type(exc).__name__
                status_counts[key] = status_counts.get(key, 0) + 1

    await asyncio.gather(*(worker_loop(i) for i in range(concurrency)))
    wall_elapsed = time.perf_counter() - wall_start
    cpu_end, rss_mb = _snapshot_cpu_and_rss(server_pid)
    server_cpu_pct = round(max(0.0, (cpu_end - cpu_start) / max(wall_elapsed, 1e-6)) * 100.0, 1)

    return {
        "scenario": name,
        "concurrency": concurrency,
        "duration_s": round(wall_elapsed, 2),
        "ok": ok_count,
        "errors": error_count,
        "error_rate_pct": round((error_count / max(ok_count + error_count, 1)) * 100.0, 3),
        "rps": round(ok_count / max(wall_elapsed, 1e-6), 1),
        "p50_ms": _percentile(latencies_ms, 50),
        "p90_ms": _percentile(latencies_ms, 90),
        "p95_ms": _percentile(latencies_ms, 95),
        "p99_ms": _percentile(latencies_ms, 99),
        "max_ms": round(max(latencies_ms), 1) if latencies_ms else 0.0,
        "server_cpu_pct": server_cpu_pct,
        "server_rss_mb": round(rss_mb, 1),
        "statuses": status_counts,
    }


async def _run_mixed_scenario(
    session: aiohttp.ClientSession,
    *,
    base_url: str,
    api_key: str,
    per_kind_concurrency: int,
    duration_s: float,
    server_pid: int,
) -> dict[str, Any]:
    auth_headers = {"Authorization": f"Bearer {api_key}"}
    stop_at = time.perf_counter() + duration_s
    buckets: dict[str, dict[str, Any]] = {
        "chat": {"ok": 0, "errors": 0, "lat": []},
        "tool": {"ok": 0, "errors": 0, "lat": []},
        "audit": {"ok": 0, "errors": 0, "lat": []},
    }

    async def loop_kind(kind: str, worker_idx: int) -> None:
        i = 0
        while time.perf_counter() < stop_at:
            i += 1
            sid = f"ses_mix_{kind}_{worker_idx % 24}"
            t0 = time.perf_counter()
            try:
                if kind == "chat":
                    url = f"{base_url}/v1/chat/completions"
                    headers = {**auth_headers, "X-ModelGuard-Session": sid}
                    payload = {
                        "model": "mock-orion-small",
                        "messages": [{"role": "user", "content": "What is 2 + 2?"}],
                        "temperature": 0,
                    }
                elif kind == "tool":
                    url = f"{base_url}/api/tool-gate/check"
                    headers = auth_headers
                    payload = {
                        "tool": "read_file",
                        "arguments": {"path": "/workspace/README.md"},
                        "session_id": sid,
                        "agent": "bench-agent",
                    }
                else:
                    url = f"{base_url}/api/audit/events"
                    headers = auth_headers
                    payload = {
                        "events": [
                            {
                                "session_id": sid,
                                "type": "file.read",
                                "source": "agent",
                                "actor": "bench-agent",
                                "target": f"/workspace/file_{i % 10}.py",
                                "detail": {"bytes": 128},
                            }
                            for _ in range(3)
                        ]
                    }
                async with session.post(url, headers=headers, json=payload) as resp:
                    await resp.read()
                    code = resp.status
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if 200 <= code < 300:
                    buckets[kind]["ok"] += 1
                    buckets[kind]["lat"].append(dt_ms)
                else:
                    buckets[kind]["errors"] += 1
            except Exception:
                buckets[kind]["errors"] += 1

    cpu_start, _ = _snapshot_cpu_and_rss(server_pid)
    wall_start = time.perf_counter()
    tasks = []
    for kind in ("chat", "tool", "audit"):
        for w in range(per_kind_concurrency):
            tasks.append(loop_kind(kind, w))
    await asyncio.gather(*tasks)
    wall_elapsed = time.perf_counter() - wall_start
    cpu_end, rss_mb = _snapshot_cpu_and_rss(server_pid)

    total_ok = sum(b["ok"] for b in buckets.values())
    total_err = sum(b["errors"] for b in buckets.values())
    sub = {}
    for kind, b in buckets.items():
        sub[kind] = {
            "concurrency": per_kind_concurrency,
            "ok": b["ok"],
            "errors": b["errors"],
            "rps": round(b["ok"] / max(wall_elapsed, 1e-6), 1),
            "p50_ms": _percentile(b["lat"], 50),
            "p95_ms": _percentile(b["lat"], 95),
            "p99_ms": _percentile(b["lat"], 99),
            "max_ms": round(max(b["lat"]), 1) if b["lat"] else 0.0,
        }
    return {
        "scenario": f"mixed_c{per_kind_concurrency * 3}",
        "concurrency": per_kind_concurrency * 3,
        "duration_s": round(wall_elapsed, 2),
        "ok": total_ok,
        "errors": total_err,
        "error_rate_pct": round((total_err / max(total_ok + total_err, 1)) * 100.0, 3),
        "rps": round(total_ok / max(wall_elapsed, 1e-6), 1),
        "server_cpu_pct": round(max(0.0, (cpu_end - cpu_start) / max(wall_elapsed, 1e-6)) * 100.0, 1),
        "server_rss_mb": round(rss_mb, 1),
        "breakdown": sub,
    }


async def run_http_suite(
    *,
    base_url: str,
    api_key: str,
    server_pid: int,
    duration_s: float,
) -> list[dict[str, Any]]:
    auth_headers = {"Authorization": f"Bearer {api_key}"}
    connector = aiohttp.TCPConnector(limit=0, ttl_dns_cache=300, keepalive_timeout=30)
    timeout = aiohttp.ClientTimeout(total=30.0)
    results: list[dict[str, Any]] = []

    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        # Warmup
        await asyncio.gather(*(session.get(f"{base_url}/api/health") for _ in range(16)))
        await asyncio.gather(
            *(
                session.post(
                    f"{base_url}/v1/chat/completions",
                    headers=auth_headers,
                    json={
                        "model": "mock-orion-small",
                        "messages": [{"role": "user", "content": "warmup"}],
                        "temperature": 0,
                    },
                )
                for _ in range(8)
            )
        )

        # 1. Health control-plane ceiling
        r = await _run_scenario(
            session,
            name="health_c100",
            concurrency=100,
            duration_s=5.0,
            server_pid=server_pid,
            request_factory=lambda w, i: ("GET", f"{base_url}/api/health", {}, None),
        )
        print(f"[bench] {r['scenario']}: {r['rps']} RPS, p99={r['p99_ms']}ms, err={r['errors']}", flush=True)
        results.append(r)

        # 2. Gateway chat concurrency ramp: 40, 100, 200, 300
        for conc in (40, 100, 200, 300):
            r = await _run_scenario(
                session,
                name=f"gateway_chat_c{conc}",
                concurrency=conc,
                duration_s=duration_s,
                server_pid=server_pid,
                request_factory=lambda w, i, c=conc: (
                    "POST",
                    f"{base_url}/v1/chat/completions",
                    {**auth_headers, "X-ModelGuard-Session": f"ses_chat_{c}_{w % 32}"},
                    {
                        "model": "mock-orion-small",
                        "messages": [{"role": "user", "content": "What is 2 + 2?"}],
                        "temperature": 0,
                    },
                ),
            )
            print(f"[bench] {r['scenario']}: {r['rps']} RPS, p99={r['p99_ms']}ms, err={r['errors']} statuses={r['statuses']}", flush=True)
            results.append(r)

        # 3. SSE streaming at 100 concurrency
        r = await _run_scenario(
            session,
            name="gateway_stream_c100",
            concurrency=100,
            duration_s=duration_s,
            server_pid=server_pid,
            stream=True,
            request_factory=lambda w, i: (
                "POST",
                f"{base_url}/v1/chat/completions",
                {**auth_headers, "X-ModelGuard-Session": f"ses_stream_{w % 32}"},
                {
                    "model": "mock-orion-small",
                    "messages": [{"role": "user", "content": "Stream hello"}],
                    "temperature": 0,
                    "stream": True,
                },
            ),
        )
        print(f"[bench] {r['scenario']}: {r['rps']} RPS, p99={r['p99_ms']}ms, err={r['errors']}", flush=True)
        results.append(r)

        # 4. ToolGate check at 200 concurrency
        r = await _run_scenario(
            session,
            name="tool_check_c200",
            concurrency=200,
            duration_s=duration_s,
            server_pid=server_pid,
            request_factory=lambda w, i: (
                "POST",
                f"{base_url}/api/tool-gate/check",
                auth_headers,
                {
                    "tool": "read_file",
                    "arguments": {"path": "/workspace/README.md"},
                    "session_id": f"ses_tool_{w % 32}",
                    "agent": "bench-agent",
                },
            ),
        )
        print(f"[bench] {r['scenario']}: {r['rps']} RPS, p99={r['p99_ms']}ms, err={r['errors']}", flush=True)
        results.append(r)

        # 5. Audit ingest at 200 concurrency (3 events/req)
        r = await _run_scenario(
            session,
            name="audit_ingest_c200",
            concurrency=200,
            duration_s=duration_s,
            server_pid=server_pid,
            request_factory=lambda w, i: (
                "POST",
                f"{base_url}/api/audit/events",
                auth_headers,
                {
                    "events": [
                        {
                            "session_id": f"ses_audit_{w % 32}",
                            "type": "file.read",
                            "source": "agent",
                            "actor": "bench-agent",
                            "target": f"/workspace/mod_{i % 10}.py",
                            "detail": {"bytes": 256},
                        }
                        for _ in range(3)
                    ]
                },
            ),
        )
        print(f"[bench] {r['scenario']}: {r['rps']} RPS, p99={r['p99_ms']}ms, err={r['errors']}", flush=True)
        results.append(r)

        # 6. Mixed 240 concurrency (80 chat + 80 tool + 80 audit)
        r = await _run_mixed_scenario(
            session,
            base_url=base_url,
            api_key=api_key,
            per_kind_concurrency=80,
            duration_s=duration_s + 2.0,
            server_pid=server_pid,
        )
        print(f"[bench] {r['scenario']}: {r['rps']} RPS, err={r['errors']}", flush=True)
        results.append(r)

    return results


async def run_worker_failover_suite(
    *,
    base_url: str,
    api_key: str,
    database_url: str,
    env: dict[str, str],
    job_count: int = 40,
    worker_count: int = 4,
) -> dict[str, Any]:
    auth_headers = {"Authorization": f"Bearer {api_key}"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30.0)) as session:
        async with session.get(f"{base_url}/api/datasets", headers=auth_headers) as resp:
            datasets = (await resp.json())["items"]
        dataset = next((d for d in datasets if d["name"] == "core-quality"), datasets[0])
        async with session.get(f"{base_url}/api/providers", headers=auth_headers) as resp:
            providers = (await resp.json())["items"]
        provider = next((p for p in providers if p["name"] == "mock-lab-mini"), providers[0])
        model_name = (provider.get("models") or ["mock-orion-small"])[0]
        cases_per_job = int(dataset.get("case_count") or 6)

        # Enqueue all jobs while workers are stopped so all jobs enter pending queue cleanly
        enqueued_run_ids: list[str] = []
        enqueued_job_ids: list[str] = []

        async def submit_one(idx: int) -> None:
            async with session.post(
                f"{base_url}/api/eval-runs",
                headers=auth_headers,
                json={
                    "dataset_id": dataset["id"],
                    "provider_id": provider["id"],
                    "model": model_name,
                    "judge_mode": "heuristic",
                    "name": f"hc-worker-bench-{idx}",
                },
            ) as resp:
                assert resp.status == 202, f"Expected 202, got {resp.status}: {await resp.text()}"
                data = await resp.json()
                enqueued_run_ids.append(data["id"])
                if data.get("job_id"):
                    enqueued_job_ids.append(data["job_id"])

        await asyncio.gather(*(submit_one(i) for i in range(job_count)))

    worker_env = dict(env)
    worker_env.update(
        {
            "MODELGUARD_EMBEDDED_WORKER_ENABLED": "false",
            "MODELGUARD_WORKER_POLL_INTERVAL_SECONDS": "0.15",
            "MODELGUARD_WORKER_JOB_LEASE_SECONDS": "5.0",
            "MODELGUARD_WORKER_HEARTBEAT_INTERVAL_SECONDS": "1.5",
            "MODELGUARD_EVAL_CASE_CONCURRENCY": "2",
            "MODELGUARD_NOTIFICATION_WORKER_ENABLED": "false",
            "MODELGUARD_OTLP_WORKER_ENABLED": "false",
            "MODELGUARD_RETENTION_ENABLED": "false",
        }
    )

    engine = create_engine(database_url)
    workers: list[subprocess.Popen[Any]] = []
    started = time.perf_counter()
    killed_worker_pid: int | None = None
    kill_at: float | None = None
    killed_running_jobs = 0

    try:
        for _ in range(worker_count):
            proc = subprocess.Popen(
                [sys.executable, "-m", "app.worker"],
                cwd=str(BACKEND_DIR),
                env=worker_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            workers.append(proc)

        # Wait until workers actively claim jobs, then SIGKILL one active worker
        kill_deadline = time.perf_counter() + 15.0
        while time.perf_counter() < kill_deadline and killed_worker_pid is None:
            with engine.connect() as conn:
                rows = conn.execute(
                    text("SELECT locked_by, count(*) FROM jobs WHERE status='running' GROUP BY locked_by")
                ).fetchall()
            if rows:
                # Pick a worker currently executing a job by matching PID in locked_by
                for locked_by, cnt in rows:
                    if not locked_by:
                        continue
                    for proc in workers:
                        if proc.poll() is None and f":{proc.pid}:" in str(locked_by):
                            killed_worker_pid = proc.pid
                            killed_running_jobs = int(cnt)
                            proc.kill()
                            proc.wait(timeout=5)
                            kill_at = time.perf_counter()
                            break
                    if killed_worker_pid is not None:
                        break
            await asyncio.sleep(0.15)

        # Wait for all jobs to reach terminal state
        done_deadline = time.perf_counter() + 120.0
        while time.perf_counter() < done_deadline:
            with engine.connect() as conn:
                remaining = conn.execute(
                    text("SELECT count(*) FROM jobs WHERE status IN ('pending', 'running')")
                ).scalar_one()
            if remaining == 0:
                break
            await asyncio.sleep(0.25)

        total_elapsed = time.perf_counter() - started
        recovery_elapsed = (time.perf_counter() - kill_at) if kill_at else 0.0

        with engine.connect() as conn:
            succeeded = conn.execute(text("SELECT count(*) FROM jobs WHERE status='succeeded'")).scalar_one()
            failed = conn.execute(text("SELECT count(*) FROM jobs WHERE status='failed'")).scalar_one()
            reclaimed = conn.execute(
                text("SELECT count(*) FROM jobs WHERE execution_generation >= 2 OR attempts >= 2")
            ).scalar_one()
            max_gen = conn.execute(text("SELECT COALESCE(MAX(execution_generation), 0) FROM jobs")).scalar_one()
            total_results = conn.execute(
                text("SELECT count(*) FROM eval_results WHERE run_id = ANY(:rids)"),
                {"rids": enqueued_run_ids},
            ).scalar_one()
            distinct_results = conn.execute(
                text("SELECT count(*) FROM (SELECT DISTINCT run_id, case_id FROM eval_results WHERE run_id = ANY(:rids)) t"),
                {"rids": enqueued_run_ids},
            ).scalar_one()

        # Verify fencing token rejection on a real completed job (stale generation cannot mutate)
        sys.path.insert(0, str(BACKEND_DIR))
        from app.services.jobs import complete_job, heartbeat_job
        from sqlalchemy.orm import sessionmaker

        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        sample_job_id = enqueued_job_ids[0] if enqueued_job_ids else ""
        stale_hb_rejected = not heartbeat_job(factory, sample_job_id, "stale-worker", execution_generation=0)
        stale_complete_rejected = not complete_job(factory, sample_job_id, "stale-worker", execution_generation=0)

        return {
            "worker_count": worker_count,
            "surviving_workers": worker_count - (1 if killed_worker_pid else 0),
            "jobs_submitted": job_count,
            "cases_per_job": cases_per_job,
            "expected_cases": job_count * cases_per_job,
            "jobs_succeeded": int(succeeded),
            "jobs_failed": int(failed),
            "killed_worker_pid": killed_worker_pid,
            "killed_worker_active_jobs": killed_running_jobs,
            "jobs_reclaimed_after_kill": int(reclaimed),
            "max_execution_generation": int(max_gen),
            "total_eval_results": int(total_results),
            "distinct_eval_results": int(distinct_results),
            "duplicate_results": int(total_results) - int(distinct_results),
            "fencing_stale_write_rejected": bool(stale_hb_rejected and stale_complete_rejected),
            "total_duration_s": round(total_elapsed, 2),
            "post_kill_drain_s": round(recovery_elapsed, 2),
            "throughput_jobs_per_min": round((int(succeeded) / max(total_elapsed, 1e-6)) * 60.0, 1),
            "throughput_cases_per_sec": round((int(total_results) / max(total_elapsed, 1e-6)), 1),
        }
    finally:
        for proc in workers:
            if proc.poll() is None:
                proc.terminate()
        for proc in workers:
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        engine.dispose()


def _reset_database(database_url: str) -> None:
    engine = create_engine(database_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    finally:
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--port", type=int, default=8299)
    parser.add_argument("--duration", type=float, default=8.0)
    parser.add_argument("--pool-size", type=int, default=20)
    parser.add_argument("--max-overflow", type=int, default=30)
    parser.add_argument("--worker-jobs", type=int, default=40)
    parser.add_argument("--worker-procs", type=int, default=4)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args()

    _reset_database(args.database_url)

    with tempfile.TemporaryDirectory(prefix="mg_hc_bench_", ignore_cleanup_errors=True) as tmpdir:
        data_dir = Path(tmpdir)
        env = os.environ.copy()
        env.update(
            {
                "MODELGUARD_DATA_DIR": str(data_dir),
                "MODELGUARD_DATABASE_URL": args.database_url,
                "MODELGUARD_DB_AUTO_MIGRATE": "true",
                "MODELGUARD_DB_POOL_SIZE": str(args.pool_size),
                "MODELGUARD_DB_MAX_OVERFLOW": str(args.max_overflow),
                "MODELGUARD_DB_POOL_TIMEOUT_SECONDS": "5.0",
                "MODELGUARD_DB_POOL_PRE_PING": "false",
                "MODELGUARD_EMBEDDED_WORKER_ENABLED": "false",
                "MODELGUARD_NOTIFICATION_WORKER_ENABLED": "false",
                "MODELGUARD_OTLP_WORKER_ENABLED": "false",
                "MODELGUARD_OTLP_GRPC_ENABLED": "false",
                "MODELGUARD_RETENTION_ENABLED": "false",
            }
        )

        # Pre-bootstrap schema & seed once before spawning multi-worker uvicorn
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from app.config import get_settings; from app.db import make_engine, make_session_factory; "
                "from app.bootstrap import bootstrap; s=get_settings(); e=make_engine(s); "
                "f=make_session_factory(e, s); bootstrap(e, f, s); e.dispose()",
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            check=True,
        )
        print("[bench] PostgreSQL schema & seed ready", flush=True)

        base_url = f"http://127.0.0.1:{args.port}"
        log_path = data_dir / "uvicorn_bench.log"
        log_fp = log_path.open("w", encoding="utf-8")
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--workers",
                str(args.workers),
                "--backlog",
                "2048",
                "--no-access-log",
                "--log-level",
                "warning",
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
        )

        try:
            asyncio.run(_wait_for_health(base_url, timeout=45.0))
            print(f"[bench] Uvicorn ({args.workers} workers) healthy at {base_url}", flush=True)
            key_file = data_dir / "gateway_key.txt"
            api_key = key_file.read_text(encoding="utf-8").strip()

            http_results = asyncio.run(
                run_http_suite(
                    base_url=base_url,
                    api_key=api_key,
                    server_pid=server.pid,
                    duration_s=args.duration,
                )
            )

            print("[bench] Starting P2 distributed worker failover suite...", flush=True)
            worker_results = asyncio.run(
                run_worker_failover_suite(
                    base_url=base_url,
                    api_key=api_key,
                    database_url=args.database_url,
                    env=env,
                    job_count=args.worker_jobs,
                    worker_count=args.worker_procs,
                )
            )
            print(f"[bench] Worker suite done: {worker_results}", flush=True)
        finally:
            for proc in _process_tree(server.pid):
                try:
                    proc.terminate()
                except psutil.Error:
                    pass
            try:
                server.wait(timeout=8)
            except Exception:
                for proc in _process_tree(server.pid):
                    try:
                        proc.kill()
                    except psutil.Error:
                        pass
            time.sleep(0.5)
            log_fp.close()
            log_tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
            if log_tail.strip():
                print(f"[bench] uvicorn log tail:\n{log_tail}", file=sys.stderr, flush=True)

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "commit": _git_commit(),
        "cpu_logical_cores": os.cpu_count(),
        "uvicorn_workers": args.workers,
        "db_pool_per_worker": f"{args.pool_size}+{args.max_overflow}",
        "http_suite": http_results,
        "worker_failover_suite": worker_results,
    }
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
