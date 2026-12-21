from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.config import Settings
from app.main import create_app
from app.models import Provider
from app.services import provider_probe
from app.services.invoke import ProviderNotFound, resolve_provider
from app.services.provider_probe import normalize_base_url, pick_chat_model
from fastapi.testclient import TestClient
from sqlalchemy import select


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
        "provider_probe_timeout_seconds": 2.0,
    }
    values.update(overrides)
    return Settings(**values)


def make_client(tmp_path: Path, **settings: Any) -> TestClient:
    app = create_app(make_settings(tmp_path, **settings))
    return TestClient(app)


def _gateway_headers(client: TestClient) -> dict[str, str]:
    key = client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text(encoding="utf-8").strip()
    return {"Authorization": f"Bearer {key}"}


def _create_openai_provider(client: TestClient, *, name: str = "real-a", models: list[str] | None = None, **extra: Any):
    body = {
        "name": name,
        "kind": "openai",
        "base_url": "https://api.example.test/v1",
        "api_key": "sk-test-secret",
        "models": models if models is not None else ["real-model"],
        **extra,
    }
    response = client.post("/api/providers", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_provider_presets_are_available(tmp_path: Path):
    with make_client(tmp_path) as client:
        response = client.get("/api/providers/presets")
        assert response.status_code == 200
        presets = {item["id"]: item for item in response.json()["items"]}
    assert {"openai", "deepseek", "deepseek-anthropic", "anthropic", "ollama", "vllm", "litellm", "custom"} <= set(
        presets
    )
    assert presets["deepseek"]["base_url"] == "https://api.deepseek.com"
    assert presets["deepseek-anthropic"]["base_url"] == "https://api.deepseek.com/anthropic"
    assert presets["deepseek-anthropic"]["kind"] == "anthropic"
    assert presets["anthropic"]["kind"] == "anthropic"
    assert presets["deepseek"]["models"]
    assert presets["ollama"]["local"] is True
    assert presets["custom"]["base_url"] == ""


def test_provider_validation_and_cleanup(tmp_path: Path):
    with make_client(tmp_path) as client:
        missing = client.post("/api/providers", json={"name": "no-url", "kind": "openai", "models": ["m"]})
        assert missing.status_code == 422
        assert "base_url" in missing.json()["detail"]

        bad_scheme = client.post(
            "/api/providers",
            json={"name": "ftp", "kind": "openai", "base_url": "ftp://example.test/v1", "models": ["m"]},
        )
        assert bad_scheme.status_code == 422

        embedded = client.post(
            "/api/providers",
            json={"name": "creds", "kind": "openai", "base_url": "https://u:p@example.test/v1", "models": ["m"]},
        )
        assert embedded.status_code == 422

        fragment = client.post(
            "/api/providers",
            json={"name": "frag", "kind": "openai", "base_url": "https://example.test/v1#x", "models": ["m"]},
        )
        assert fragment.status_code == 422

        created = client.post(
            "/api/providers",
            json={
                "name": "clean-provider",
                "kind": "openai",
                "base_url": " https://api.example.test/v1/ ",
                "models": [" m-1 ", "m-1", "m-2"],
                "options": {"accept_any_model": "yes"},
            },
        )
        assert created.status_code == 201, created.text
        provider = created.json()
        assert provider["base_url"] == "https://api.example.test/v1"
        assert provider["models"] == ["m-1", "m-2"]
        assert provider["options"]["accept_any_model"] is True
        assert provider["has_api_key"] is False

        cleared = client.patch(f"/api/providers/{provider['id']}", json={"base_url": ""})
        assert cleared.status_code == 422

        updated = client.patch(
            f"/api/providers/{provider['id']}",
            json={"models": ["m-3"], "options": {"accept_any_model": False}},
        )
        assert updated.status_code == 200
        assert updated.json()["models"] == ["m-3"]
        assert updated.json()["options"]["accept_any_model"] is False


def test_draft_connection_test_calls_real_probe(tmp_path: Path, monkeypatch):
    captured: dict[str, Any] = {}

    async def fake_probe(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "ok": True,
            "status_code": 200,
            "latency_ms": 42,
            "models": ["discovered-chat"],
            "model_tested": "declared-chat",
            "detail": "",
            "steps": [
                {"name": "models", "ok": True, "status_code": 200, "latency_ms": 10, "detail": ""},
                {"name": "chat", "ok": True, "status_code": 200, "latency_ms": 32, "detail": ""},
            ],
        }

    monkeypatch.setattr("app.api.providers.probe_provider_endpoint", fake_probe)
    with make_client(tmp_path) as client:
        response = client.post(
            "/api/providers/test-connection",
            json={
                "kind": "openai",
                "base_url": "https://api.example.test/v1/",
                "api_key": " sk-draft ",
                "models": ["declared-chat", "declared-chat"],
                "stream": True,
            },
        )
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert response.json()["models"] == ["discovered-chat"]

        invalid = client.post(
            "/api/providers/test-connection",
            json={"kind": "openai", "base_url": "not-a-url", "models": ["m"]},
        )
        assert invalid.status_code == 422

        mock_result = client.post(
            "/api/providers/test-connection",
            json={"kind": "mock", "stream": True},
        )
        assert mock_result.status_code == 200
        assert mock_result.json()["ok"] is True
        assert [step["name"] for step in mock_result.json()["steps"]] == ["mock", "stream"]

    assert captured["base_url"] == "https://api.example.test/v1"
    assert captured["api_key"] == "sk-draft"
    assert captured["models"] == ["declared-chat"]
    assert captured["stream"] is True


def test_saved_provider_test_uses_decrypted_key(tmp_path: Path, monkeypatch):
    captured: list[dict[str, Any]] = []

    async def fake_probe(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {
            "ok": False,
            "status_code": 401,
            "latency_ms": 15,
            "models": [],
            "model_tested": "real-model",
            "detail": "Invalid API key",
            "steps": [{"name": "chat", "ok": False, "status_code": 401, "latency_ms": 15, "detail": "Invalid API key"}],
        }

    monkeypatch.setattr("app.api.providers.probe_provider_endpoint", fake_probe)
    with make_client(tmp_path) as client:
        provider = _create_openai_provider(client)
        response = client.post(f"/api/providers/{provider['id']}/test", json={"stream": True})
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is False
        assert payload["detail"] == "Invalid API key"
        assert payload["steps"][0]["status_code"] == 401

        # Calling without a body must remain supported for existing clients.
        legacy = client.post(f"/api/providers/{provider['id']}/test")
        assert legacy.status_code == 200

    first = captured[0]
    assert first["api_key"] == "sk-test-secret"
    assert first["base_url"] == "https://api.example.test/v1"
    assert first["models"] == ["real-model"]
    assert first["stream"] is True
    assert captured[1]["stream"] is False


def test_connection_test_can_reuse_stored_key_when_editing(tmp_path: Path, monkeypatch):
    captured: dict[str, Any] = {}

    async def fake_probe(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "ok": True,
            "status_code": 200,
            "latency_ms": 12,
            "models": ["real-model"],
            "model_tested": "real-model",
            "detail": "",
            "steps": [],
        }

    monkeypatch.setattr("app.api.providers.probe_provider_endpoint", fake_probe)
    with make_client(tmp_path) as client:
        provider = _create_openai_provider(client)
        response = client.post(
            "/api/providers/test-connection",
            json={
                "kind": "openai",
                "base_url": "https://edited.example.test/v1",
                "models": ["real-model"],
                "provider_id": provider["id"],
            },
        )
        assert response.status_code == 200
        assert response.json()["ok"] is True

        missing = client.post(
            "/api/providers/test-connection",
            json={
                "kind": "openai",
                "base_url": "https://edited.example.test/v1",
                "models": ["real-model"],
                "provider_id": "prov_missing",
            },
        )
        assert missing.status_code == 404

    assert captured["api_key"] == "sk-test-secret"
    assert captured["base_url"] == "https://edited.example.test/v1"


def test_sync_models_updates_provider_only_on_success(tmp_path: Path, monkeypatch):
    models_response = {
        "ok": True,
        "status_code": 200,
        "latency_ms": 11,
        "models": ["real-model", "new-model"],
        "detail": "",
    }
    failing_response = {
        "ok": False,
        "status_code": 500,
        "latency_ms": 11,
        "models": [],
        "detail": "Upstream unavailable",
    }
    responses = [models_response, failing_response]

    async def fake_discover(
        base_url: str, api_key: str | None, *, settings: Settings, kind: str = "openai"
    ) -> dict[str, Any]:
        assert base_url == "https://api.example.test/v1"
        assert api_key == "sk-test-secret"
        assert kind == "openai"
        return responses.pop(0)

    monkeypatch.setattr("app.api.providers.discover_models", fake_discover)
    with make_client(tmp_path) as client:
        provider = _create_openai_provider(client, models=["old-model"])
        synced = client.post(f"/api/providers/{provider['id']}/sync-models")
        assert synced.status_code == 200
        payload = synced.json()
        assert payload["ok"] is True
        assert payload["models"] == ["real-model", "new-model"]
        assert payload["added"] == ["real-model", "new-model"]
        assert payload["removed"] == ["old-model"]
        assert payload["provider"]["models"] == ["real-model", "new-model"]

        failed = client.post(f"/api/providers/{provider['id']}/sync-models")
        assert failed.status_code == 200
        assert failed.json()["ok"] is False
        assert failed.json()["detail"] == "Upstream unavailable"
        stored = client.get("/api/providers").json()["items"]
        stored_provider = next(item for item in stored if item["id"] == provider["id"])
        assert stored_provider["models"] == ["real-model", "new-model"]


def test_strict_routing_requires_declared_model_or_explicit_passthrough(tmp_path: Path):
    with make_client(tmp_path) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_gateway_headers(client),
            json={"model": "not-declared-anywhere", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 404
        body = response.json()
        assert body["error"]["type"] == "not_found_error"
        assert "No provider is configured" in body["error"]["message"]
        assert body["detail"] == body["error"]["message"]
        assert client.get("/api/traces").json()["total"] == 0

        with client.app.state.session_factory() as db:
            with pytest.raises(ProviderNotFound):
                resolve_provider(db, "not-declared-anywhere")

            real = Provider(
                id="prov_real_a",
                name="real-a",
                kind="openai",
                base_url="https://api.example.test/v1",
                models=["real-model"],
                options={},
                enabled=True,
            )
            db.add(real)
            db.commit()
            provider, upstream = resolve_provider(db, "real-model")
            assert provider.id == "prov_real_a" and upstream == "real-model"

            provider, upstream = resolve_provider(db, "real-a/arbitrary-model")
            assert provider.id == "prov_real_a" and upstream == "arbitrary-model"

            with pytest.raises(ProviderNotFound):
                resolve_provider(db, "typo-model")

            fallback_provider, _ = resolve_provider(db, "typo-model", mock_fallback=True)
            assert fallback_provider.kind == "mock"

            pass_through = Provider(
                id="prov_pass",
                name="pass-through",
                kind="openai",
                base_url="https://api.example.test/v1",
                models=[],
                options={"accept_any_model": True},
                enabled=True,
            )
            db.add(pass_through)
            db.commit()
            provider, upstream = resolve_provider(db, "brand-new-model")
            assert provider.id == "prov_pass" and upstream == "brand-new-model"


def test_gateway_auth_errors_use_openai_shape(tmp_path: Path):
    with make_client(tmp_path) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 401
        body = response.json()
        assert body["error"]["type"] == "authentication_error"
        assert body["error"]["code"] == 401
        assert "Missing API key" in body["error"]["message"]


def test_existing_mock_provider_test_still_passes(tmp_path: Path):
    with make_client(tmp_path) as client:
        providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
        mock = providers["mock-lab"]
        response = client.post(f"/api/providers/{mock['id']}/test")
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        assert payload["models"] == ["mock-orion-large"]
        assert payload["steps"][0]["name"] == "mock"


def test_normalize_base_url_and_model_picker():
    assert normalize_base_url(" https://api.example.test/v1/// ", required=True) == "https://api.example.test/v1"
    assert normalize_base_url(None, required=False) is None
    for bad in ("ftp://x", "https://u:p@x/v1", "https://x/v1#frag", "file:///tmp/sock"):
        try:
            normalize_base_url(bad, required=True)
        except ValueError:
            pass
        else:  # pragma: no cover - failure path
            raise AssertionError(f"Expected {bad} to be rejected")
    assert pick_chat_model(["text-embedding-3-small", "gpt-4.1-mini"]) == "gpt-4.1-mini"
    assert pick_chat_model(["text-embedding-3-small", "rerank-v1"]) == "text-embedding-3-small"
    assert pick_chat_model([]) is None


def _mock_probe_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_probe_discover_chat_and_stream_with_mock_transport(tmp_path: Path, monkeypatch):
    settings = make_settings(tmp_path)
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = {}
        if request.content:
            import json

            payload = json.loads(request.content.decode())
        requests.append({"path": request.url.path, "auth": request.headers.get("authorization"), "payload": payload})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "text-embedding-3-small"}, {"id": "gpt-4.1-mini"}]})
        if request.url.path.endswith("/chat/completions"):
            if payload.get("stream"):
                stream_body = (
                    'data: {"choices":[{"delta":{"content":"O"}}]}\n\n'
                    'data: {"choices":[{"delta":{"content":"K"}}]}\n\n'
                    "data: [DONE]\n\n"
                )
                return httpx.Response(200, text=stream_body, headers={"content-type": "text/event-stream"})
            if "max_tokens" in payload:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unsupported parameter: max_tokens; use max_completion_tokens"}},
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
                },
            )
        return httpx.Response(404, json={"error": {"message": "not found"}})

    async def scenario() -> None:
        client = _mock_probe_client(handler)
        monkeypatch.setattr(provider_probe, "client_for_url", lambda _url: client)
        try:
            discovery = await provider_probe.discover_models("https://api.example.test/v1", "sk-1", settings=settings)
            assert discovery["ok"] is True
            assert discovery["models"] == ["text-embedding-3-small", "gpt-4.1-mini"]

            chat = await provider_probe.probe_chat(
                "https://api.example.test/v1", "sk-1", "gpt-4.1-mini", settings=settings
            )
            assert chat["ok"] is True
            assert chat["reply_preview"] == "OK"
            assert chat["usage"]["total_tokens"] == 6
            assert len([item for item in requests if item["path"].endswith("/chat/completions")]) == 2

            stream = await provider_probe.probe_stream(
                "https://api.example.test/v1",
                "sk-1",
                "gpt-4.1-mini",
                settings=settings,
            )
            assert stream["ok"] is True
            assert stream["first_token_ms"] is not None
            assert stream["reply_preview"].startswith("O")

            result = await provider_probe.probe_provider_endpoint(
                base_url="https://api.example.test/v1",
                api_key="sk-1",
                models=[],
                model=None,
                stream=True,
                settings=settings,
            )
            assert result["ok"] is True
            assert result["model_tested"] == "gpt-4.1-mini"
            assert [step["name"] for step in result["steps"]] == ["models", "chat", "stream"]
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert all(item["auth"] == "Bearer sk-1" for item in requests)


def test_probe_reports_upstream_errors_without_leaking_http_noise(tmp_path: Path, monkeypatch):
    settings = make_settings(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(404, json={"error": {"message": "models endpoint unsupported"}})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(401, json={"error": {"message": "Incorrect API key provided"}})
        return httpx.Response(404)

    async def scenario() -> None:
        client = _mock_probe_client(handler)
        monkeypatch.setattr(provider_probe, "client_for_url", lambda _url: client)
        try:
            result = await provider_probe.probe_provider_endpoint(
                base_url="https://api.example.test/v1",
                api_key="bad-key",
                models=["gpt-4.1-mini"],
                model=None,
                stream=False,
                settings=settings,
            )
            assert result["ok"] is False
            assert result["status_code"] == 401
            assert "Incorrect API key provided" in result["detail"]
            assert result["steps"][0]["name"] == "models"
            assert result["steps"][0]["ok"] is False
            assert result["steps"][1]["name"] == "chat"
            assert result["steps"][1]["ok"] is False
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_declared_model_matches_created_provider(tmp_path: Path):
    with (
        make_client(tmp_path) as client,
        client.app.state.session_factory() as db,
    ):
        existing = list(db.scalars(select(Provider)))
        assert existing
        db.add(
            Provider(
                id="prov_later",
                name="later",
                kind="openai",
                base_url="https://api.example.test/v1",
                models=["shared-model"],
                options={},
                enabled=True,
            )
        )
        db.commit()
        provider, upstream = resolve_provider(db, "shared-model")
        assert provider.name == "later" and upstream == "shared-model"
