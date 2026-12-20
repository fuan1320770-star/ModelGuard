from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from app.bootstrap import run_migrations
from app.config import Settings
from app.main import create_app
from app.models import ApiKey, Base, EvalDataset, Provider
from app.services.leader import LeaderLock
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.engine import make_url

POSTGRES_URL = os.environ.get("MODELGUARD_TEST_POSTGRES_URL", "").strip()
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="MODELGUARD_TEST_POSTGRES_URL is not set")

BACKEND_DIR = Path(__file__).resolve().parent.parent


@contextmanager
def fresh_database() -> Iterator[str]:
    """Create an empty throwaway database on the test PostgreSQL server."""
    parsed = make_url(POSTGRES_URL)
    admin_url = (
        parsed.set(drivername="postgresql")
        .set(database=parsed.database or "postgres")
        .render_as_string(hide_password=False)
    )
    name = f"mg_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield (
            make_url(POSTGRES_URL)
            .set(drivername="postgresql+psycopg")
            .set(database=name)
            .render_as_string(hide_password=False)
        )
    finally:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def make_settings(data_dir: Path, database_url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": data_dir,
        "database_url": database_url,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _key(data_dir: Path) -> str:
    return (data_dir / "gateway_key.txt").read_text(encoding="utf-8").strip()


def test_alembic_upgrade_head_matches_models_on_postgres():
    with fresh_database() as url:
        engine = create_engine(url)
        try:
            run_migrations(engine)
            inspector = inspect(engine)
            tables = set(inspector.get_table_names())
            assert set(Base.metadata.tables) <= tables
            for name, table in Base.metadata.tables.items():
                assert {column["name"] for column in inspector.get_columns(name)} == {
                    column.name for column in table.columns
                }
            # Running the upgrade again is a no-op.
            run_migrations(engine)
        finally:
            engine.dispose()


def test_concurrent_bootstrap_seeds_once(tmp_path: Path):
    with fresh_database() as url:
        apps: list[Any] = []
        errors: list[BaseException] = []
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def start(index: int) -> None:
            try:
                barrier.wait(timeout=10)
                app = create_app(make_settings(tmp_path / f"worker_{index}", url))
                with lock:
                    apps.append(app)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=start, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not errors, errors
        assert len(apps) == 4
        try:
            with apps[0].state.session_factory() as db:
                assert db.scalar(select(func.count()).select_from(ApiKey)) == 1
                assert db.scalar(select(func.count()).select_from(Provider)) == 2
                assert db.scalar(select(func.count()).select_from(EvalDataset)) == 2
        finally:
            for app in apps:
                app.state.engine.dispose()


def test_gateway_40_concurrent_requests_on_postgres(tmp_path: Path):
    with fresh_database() as url:
        app = create_app(make_settings(tmp_path, url, db_pool_size=10, db_max_overflow=20, db_pool_timeout_seconds=2.0))
        key = _key(tmp_path)
        headers = {"Authorization": f"Bearer {key}"}
        payload = {
            "model": "mock-orion-small",
            "messages": [{"role": "user", "content": "What is 2 + 2?"}],
            "temperature": 0,
        }

        async def scenario() -> tuple[list[int], list[float], list[float]]:
            transport = httpx.ASGITransport(app=app)
            health_latencies: list[float] = []
            chat_latencies: list[float] = []
            stop = asyncio.Event()
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as client:

                async def probe() -> None:
                    while not stop.is_set():
                        started = time.perf_counter()
                        response = await client.get("/api/health")
                        health_latencies.append(time.perf_counter() - started)
                        assert response.status_code == 200
                        await asyncio.sleep(0.05)

                async def chat() -> int:
                    started = time.perf_counter()
                    response = await client.post("/v1/chat/completions", headers=headers, json=payload)
                    chat_latencies.append(time.perf_counter() - started)
                    return response.status_code

                prober = asyncio.create_task(probe())
                try:
                    statuses = await asyncio.gather(*(chat() for _ in range(40)))
                finally:
                    stop.set()
                    await prober
            return list(statuses), health_latencies, chat_latencies

        try:
            statuses, health_latencies, chat_latencies = asyncio.run(asyncio.wait_for(scenario(), timeout=30))
            assert statuses == [200] * 40
            chat_latencies.sort()
            p99 = chat_latencies[min(len(chat_latencies) - 1, int(len(chat_latencies) * 0.99))]
            assert p99 < 2.0, f"p99={p99:.3f}s"
            assert max(health_latencies) < 2.5, f"max health={max(health_latencies):.3f}s"
        finally:
            app.state.engine.dispose()


def test_mixed_concurrent_writes_on_postgres(tmp_path: Path):
    with fresh_database() as url:
        app = create_app(make_settings(tmp_path, url, db_pool_size=10, db_max_overflow=20, db_pool_timeout_seconds=2.0))
        key = _key(tmp_path)
        auth = {"Authorization": f"Bearer {key}"}

        async def scenario() -> list[int]:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as client:

                async def chat(index: int) -> int:
                    response = await client.post(
                        "/v1/chat/completions",
                        headers={**auth, "X-ModelGuard-Session": f"pg_mix_{index}"},
                        json={
                            "model": "mock-orion-small",
                            "messages": [{"role": "user", "content": f"What is {index} + 2?"}],
                            "temperature": 0,
                        },
                    )
                    return response.status_code

                async def tool(index: int) -> int:
                    response = await client.post(
                        "/api/tool-gate/check",
                        headers=auth,
                        json={
                            "tool": "read_file",
                            "arguments": {"path": f"/workspace/src/file_{index}.py"},
                            "session_id": f"pg_tool_{index}",
                            "agent": "test-agent",
                            "call_id": f"call_pg_{index}",
                        },
                    )
                    return response.status_code

                async def audit(index: int) -> int:
                    response = await client.post(
                        "/api/audit/events",
                        headers=auth,
                        json={
                            "events": [
                                {
                                    "session_id": f"pg_audit_{index}",
                                    "type": "command.exec",
                                    "source": "agent",
                                    "actor": "test",
                                    "target": "/workspace/run.sh",
                                    "detail": {"exit_code": 0},
                                    "severity": "info",
                                }
                            ]
                        },
                    )
                    return response.status_code

                tasks = [chat(i) for i in range(20)] + [tool(i) for i in range(10)] + [audit(i) for i in range(10)]
                return list(await asyncio.gather(*tasks))

        try:
            statuses = asyncio.run(asyncio.wait_for(scenario(), timeout=30))
            assert all(200 <= status < 300 for status in statuses), statuses
        finally:
            app.state.engine.dispose()


def test_20_concurrent_streams_on_postgres(tmp_path: Path):
    with fresh_database() as url:
        app = create_app(make_settings(tmp_path, url))
        key = _key(tmp_path)
        headers = {"Authorization": f"Bearer {key}"}
        payload = {
            "model": "mock-orion-small",
            "stream": True,
            "messages": [{"role": "user", "content": "Count from 1 to 3."}],
        }

        async def scenario() -> list[tuple[int, str]]:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as client:
                responses = await asyncio.gather(
                    *(client.post("/v1/chat/completions", headers=headers, json=payload) for _ in range(20))
                )
                return [(response.status_code, response.text) for response in responses]

        try:
            results = asyncio.run(asyncio.wait_for(scenario(), timeout=30))
            assert all(status == 200 and "[DONE]" in body for status, body in results)
        finally:
            app.state.engine.dispose()


def test_leader_lock_elects_single_worker_on_postgres():
    with fresh_database() as url:
        engine = create_engine(url)
        first = LeaderLock(engine, "notifications")
        second = LeaderLock(engine, "notifications")
        other = LeaderLock(engine, "otlp_export")
        try:
            assert first.try_acquire() is True
            assert first.held
            assert second.try_acquire() is False
            assert not second.held
            assert other.try_acquire() is True
            first.release()
            assert not first.held
            assert second.try_acquire() is True
            second.release()
            other.release()
        finally:
            engine.dispose()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_process(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False)
    else:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def test_uvicorn_multi_worker_cluster_on_postgres(tmp_path: Path):
    with fresh_database() as url:
        port = _free_port()
        env = {
            **os.environ,
            "MODELGUARD_DATABASE_URL": url,
            "MODELGUARD_DATA_DIR": str(tmp_path),
            "MODELGUARD_ALLOW_ANONYMOUS": "false",
            "MODELGUARD_NOTIFICATION_WORKER_ENABLED": "false",
            "MODELGUARD_OTLP_WORKER_ENABLED": "false",
            "MODELGUARD_DB_POOL_SIZE": "10",
            "MODELGUARD_DB_MAX_OVERFLOW": "20",
        }
        log_path = tmp_path / "uvicorn.log"
        base_url = f"http://127.0.0.1:{port}"
        with log_path.open("w", encoding="utf-8") as log_file:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--workers",
                    "2",
                    "--log-level",
                    "warning",
                ],
                cwd=str(BACKEND_DIR),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                deadline = time.perf_counter() + 45.0
                last_error: Exception | None = None
                while time.perf_counter() < deadline:
                    if proc.poll() is not None:
                        pytest.fail(f"uvicorn exited early: {log_path.read_text(encoding='utf-8')[-2000:]}")
                    try:
                        response = httpx.get(f"{base_url}/api/health", timeout=1.0)
                        if response.status_code == 200:
                            break
                    except Exception as exc:  # noqa: BLE001
                        last_error = exc
                    time.sleep(0.25)
                else:
                    pytest.fail(f"server did not become ready: {last_error}")

                key = _key(tmp_path)
                headers = {"Authorization": f"Bearer {key}"}
                with httpx.Client(base_url=base_url, timeout=15.0) as client:
                    for index in range(10):
                        response = client.post(
                            "/v1/chat/completions",
                            headers=headers,
                            json={
                                "model": "mock-orion-small",
                                "messages": [{"role": "user", "content": f"What is {index} + 2?"}],
                                "temperature": 0,
                            },
                        )
                        assert response.status_code == 200
                    listing = client.get("/api/traces", params={"limit": 50})
                    assert listing.status_code == 200
                    assert listing.json()["total"] >= 10
            finally:
                _stop_process(proc)
