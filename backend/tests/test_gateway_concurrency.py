from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import httpx
from app.config import Settings
from app.main import create_app
from app.models import ApiKey
from fastapi.testclient import TestClient
from sqlalchemy import select


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _key(tmp_path: Path) -> str:
    return (tmp_path / "gateway_key.txt").read_text(encoding="utf-8").strip()


def _payload(*, stream: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": "mock-orion-small",
        "messages": [{"role": "user", "content": "What is 2 + 2?"}],
        "temperature": 0,
    }
    if stream:
        payload["stream"] = True
    return payload


def _last_used_at(app) -> Any:
    with app.state.session_factory() as db:
        row = db.scalar(select(ApiKey))
        assert row is not None
        return row.last_used_at


def test_gateway_40_concurrent_requests_do_not_stall(tmp_path: Path):
    # A tiny pool reproduces the old pool-exhaustion deadlock if any request keeps a
    # Session open across await.
    settings = make_settings(tmp_path, db_pool_size=3, db_max_overflow=2, db_pool_timeout_seconds=2.0)
    app = create_app(settings)
    key = _key(tmp_path)
    headers = {"Authorization": f"Bearer {key}"}

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as client:
            health_latencies: list[float] = []
            stop = asyncio.Event()

            async def health_probe() -> None:
                while not stop.is_set():
                    started = time.perf_counter()
                    response = await client.get("/api/health")
                    health_latencies.append(time.perf_counter() - started)
                    assert response.status_code == 200
                    await asyncio.sleep(0.05)

            async def one(index: int) -> int:
                response = await client.post(
                    "/v1/chat/completions",
                    json=_payload(),
                    headers={**headers, "X-ModelGuard-Session": f"ses_conc_{index}"},
                )
                return response.status_code

            probe = asyncio.create_task(health_probe())
            try:
                statuses = await asyncio.wait_for(
                    asyncio.gather(*[one(i) for i in range(40)]),
                    timeout=20.0,
                )
            finally:
                stop.set()
                await probe

            assert statuses == [200] * 40
            assert health_latencies
            assert max(health_latencies) < 2.5

    asyncio.run(scenario())


def test_gateway_20_concurrent_streams_complete(tmp_path: Path):
    settings = make_settings(tmp_path, db_pool_size=3, db_max_overflow=2, db_pool_timeout_seconds=2.0)
    app = create_app(settings)
    key = _key(tmp_path)
    headers = {"Authorization": f"Bearer {key}"}

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as client:

            async def one(index: int) -> tuple[int, bytes]:
                async with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    json=_payload(stream=True),
                    headers={**headers, "X-ModelGuard-Session": f"ses_stream_{index}"},
                ) as response:
                    body = b"".join([chunk async for chunk in response.aiter_bytes()])
                    return response.status_code, body

            results = await asyncio.wait_for(
                asyncio.gather(*[one(i) for i in range(20)]),
                timeout=20.0,
            )
            assert all(status == 200 for status, _ in results)
            assert all(b"[DONE]" in body for _, body in results)

    asyncio.run(scenario())


def test_gateway_returns_503_when_pool_exhausted(tmp_path: Path):
    settings = make_settings(tmp_path, db_pool_size=2, db_max_overflow=0, db_pool_timeout_seconds=0.5)
    app = create_app(settings)
    key = _key(tmp_path)
    engine = app.state.engine
    held = [engine.connect(), engine.connect()]
    try:

        async def scenario() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10.0) as client:
                started = time.perf_counter()
                response = await client.post(
                    "/v1/chat/completions",
                    json=_payload(),
                    headers={"Authorization": f"Bearer {key}"},
                )
                elapsed = time.perf_counter() - started
                assert response.status_code == 503
                assert response.headers.get("retry-after") == "1"
                assert response.json()["error"]["type"] == "service_unavailable"
                assert elapsed < 5.0

        asyncio.run(scenario())
    finally:
        for connection in held:
            connection.close()
        engine.dispose()


def test_api_key_last_used_at_is_throttled(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    key = _key(tmp_path)
    headers = {"Authorization": f"Bearer {key}"}
    with TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=_payload(), headers=headers).status_code == 200
        first = _last_used_at(app)
        assert first is not None
        time.sleep(0.02)
        assert client.post("/v1/chat/completions", json=_payload(), headers=headers).status_code == 200
        second = _last_used_at(app)
        assert second == first

    zero_dir = tmp_path / "zero"
    zero_dir.mkdir()
    zero_app = create_app(make_settings(zero_dir, api_key_last_used_interval_seconds=0))
    zero_key = _key(zero_dir)
    zero_headers = {"Authorization": f"Bearer {zero_key}"}
    with TestClient(zero_app) as client:
        assert client.post("/v1/chat/completions", json=_payload(), headers=zero_headers).status_code == 200
        first_zero = _last_used_at(zero_app)
        time.sleep(0.02)
        assert client.post("/v1/chat/completions", json=_payload(), headers=zero_headers).status_code == 200
        second_zero = _last_used_at(zero_app)
        assert first_zero is not None and second_zero is not None
        assert second_zero > first_zero
