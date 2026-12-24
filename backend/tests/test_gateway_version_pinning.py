"""Phase 5: gateway request-level version pinning (X-ModelGuard-Prompt-Version / X-ModelGuard-Skill-Version)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from app.config import Settings
from app.main import create_app
from app.models import AssetUsage, PromptAsset, PromptSessionBinding
from app.services.prompt_routing import (
    parse_skill_headers,
    parse_skill_inline_versions,
    parse_skill_version_headers,
    resolve_prompt,
)
from app.services.prompt_service import PromptValidationError, estimate_tokens
from fastapi.testclient import TestClient
from sqlalchemy import func, select


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
        "prompt_gate_enforce": False,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as test_client:
        yield test_client


def _key(client: TestClient) -> str:
    return client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text().strip()


def _auth(client: TestClient) -> dict[str, str]:
    return {"Authorization": f"Bearer {_key(client)}"}


def _create_asset(client: TestClient, name: str, *, asset_type: str = "prompt") -> dict[str, Any]:
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": asset_type, "workspace_id": "ws_default"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _create_version(client: TestClient, asset_id: str, content: str, **extra: Any) -> dict[str, Any]:
    response = client.post(f"/api/prompts/{asset_id}/versions", json={"content": content, **extra})
    assert response.status_code == 201, response.text
    return response.json()["version"]


def _usage_rows(client: TestClient, trace_id: str) -> list[AssetUsage]:
    with client.app.state.session_factory() as db:
        return list(
            db.scalars(
                select(AssetUsage).where(AssetUsage.trace_id == trace_id).order_by(AssetUsage.created_at, AssetUsage.id)
            )
        )


def test_parse_skill_version_headers_and_inline_clauses():
    assert parse_skill_headers(["a, b", "b", " c ", "", "d@v2"]) == ["a", "b", "c", "d"]
    assert parse_skill_version_headers(["a=v1, b=v2", "a=v1"]) == {"a": "v1", "b": "v2"}
    assert parse_skill_version_headers(["x@v3"]) == {"x": "v3"}
    assert parse_skill_version_headers([]) == {}
    with pytest.raises(PromptValidationError):
        parse_skill_version_headers(["no-version-clause"])
    with pytest.raises(PromptValidationError):
        parse_skill_version_headers(["a=v1", "a=v2"])
    assert parse_skill_inline_versions(["a@v2, plain"]) == {"a": "v2"}
    assert parse_skill_inline_versions(["plain"]) == {}
    with pytest.raises(PromptValidationError):
        parse_skill_inline_versions(["a@v1", "a@v2"])


def test_resolve_prompt_pinned_version_overrides_routing_and_binding(client: TestClient):
    asset = _create_asset(client, "pin-resolve-prompt")
    v1 = _create_version(client, asset["id"], "Pinned prompt v1 body")
    v2 = _create_version(client, asset["id"], "Pinned prompt v2 body")
    rolled = client.post(
        f"/api/prompts/{asset['id']}/rollout",
        json={"version": "v2", "canary_percent": 100, "expected_routing_revision": 1},
    )
    assert rolled.status_code == 200, rolled.text

    settings = client.app.state.settings
    factory = client.app.state.session_factory
    with factory() as db:
        pinned = resolve_prompt(db, settings, asset["id"], session_id="ses-pin", pinned_version_id="v1")
        assert pinned["version"].id == v1["id"]
        assert pinned["variant"] == "pinned"
        assert pinned["experiment_id"] is None
        assert pinned["binding_id"] is None
        assert pinned["bound"] is False
        # Pinned resolution never creates sticky session bindings.
        bindings = db.scalar(
            select(func.count()).select_from(PromptSessionBinding).where(PromptSessionBinding.asset_id == asset["id"])
        )
        assert bindings == 0

        # Version id works as well as the version label.
        by_id = resolve_prompt(db, settings, asset["id"], session_id="ses-pin", pinned_version_id=v2["id"])
        assert by_id["version"].id == v2["id"]
        assert by_id["variant"] == "pinned"

        with pytest.raises(PromptValidationError):
            resolve_prompt(db, settings, asset["id"], session_id="ses-pin", pinned_version_id="v999")

        # An active emergency override still wins over a request-level pin.
        asset_row = db.get(PromptAsset, asset["id"])
        assert asset_row is not None
        asset_row.emergency_override_version_id = v2["id"]
        db.commit()
        overridden = resolve_prompt(db, settings, asset["id"], session_id="ses-pin", pinned_version_id="v1")
        assert overridden["version"].id == v2["id"]
        assert overridden["variant"] == "override"
        asset_row.emergency_override_version_id = None
        db.commit()

    # Resolve API exposes the same pinned resolution via ?version=.
    api_pinned = client.get(
        f"/api/prompts/{asset['id']}/resolve",
        params={"version": "v1"},
        headers=_auth(client),
    )
    assert api_pinned.status_code == 200, api_pinned.text
    body = api_pinned.json()
    assert body["version"] == "v1"
    assert body["variant"] == "pinned"


def test_gateway_pinned_headers_inject_exact_versions_and_record_trace(client: TestClient):
    prompt = _create_asset(client, "pin-gw-prompt")
    prompt_v1 = _create_version(client, prompt["id"], "Pinned gateway prompt v1")
    prompt_v2 = _create_version(client, prompt["id"], "Pinned gateway prompt v2")
    rolled = client.post(
        f"/api/prompts/{prompt['id']}/rollout",
        json={"version": "v2", "canary_percent": 100, "expected_routing_revision": 1},
    )
    assert rolled.status_code == 200, rolled.text

    skill = _create_asset(client, "pin-gw-skill", asset_type="skill")
    skill_v1 = _create_version(client, skill["id"], "Pinned skill v1 body", declared_tools=["load_skill"])
    skill_v2 = _create_version(client, skill["id"], "Pinned skill v2 body", declared_tools=["load_skill"])

    response = client.post(
        "/v1/chat/completions",
        headers={
            **_auth(client),
            "X-ModelGuard-Session": "ses-pin-gw",
            "X-ModelGuard-Prompt": "pin-gw-prompt",
            "X-ModelGuard-Prompt-Version": "v1",
            "X-ModelGuard-Skill": "pin-gw-skill",
            "X-ModelGuard-Skill-Version": "pin-gw-skill=v1",
        },
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "What is 17 multiplied by 23?"}]},
    )
    assert response.status_code == 200, response.text
    assert response.headers["X-ModelGuard-Prompt-Version"] == "v1"
    assert response.headers["X-ModelGuard-Prompt-Variant"] == "pinned"
    trace_id = response.headers["X-ModelGuard-Trace-Id"]
    trace = client.get(f"/api/traces/{trace_id}").json()["trace"]
    assert trace["prompt_version_id"] == prompt_v1["id"]
    assert trace["prompt_version"] == "v1"
    assert trace["prompt_variant"] == "pinned"
    assert trace["skills_loaded"] == ["pin-gw-skill"]
    assert trace["skill_versions"] == [
        {
            "asset": "pin-gw-skill",
            "version": "v1",
            "version_id": skill_v1["id"],
            "variant": "pinned",
        }
    ]
    messages = trace["request_json"]["messages"]
    assert messages[0] == {"role": "system", "content": "Pinned gateway prompt v1"}
    assert messages[1] == {"role": "system", "content": "Pinned skill v1 body"}
    usage = _usage_rows(client, trace_id)
    by_asset = {row.asset_id: row for row in usage}
    assert by_asset[prompt["id"]].version_id == prompt_v1["id"]
    assert by_asset[prompt["id"]].variant == "pinned"
    assert by_asset[prompt["id"]].experiment_id is None
    assert by_asset[prompt["id"]].token_overhead == estimate_tokens("Pinned gateway prompt v1")
    assert by_asset[skill["id"]].version_id == skill_v1["id"]
    assert by_asset[skill["id"]].variant == "pinned"
    assert by_asset[skill["id"]].experiment_id is None
    # Pinned requests must not create sticky session bindings.
    with client.app.state.session_factory() as db:
        binding_count = db.scalar(
            select(func.count())
            .select_from(PromptSessionBinding)
            .where(PromptSessionBinding.asset_id.in_([prompt["id"], skill["id"]]))
        )
        assert binding_count == 0

    # Inline name@version clause and skill-name aliasing also pin.
    inline = client.post(
        "/v1/chat/completions",
        headers={
            **_auth(client),
            "X-ModelGuard-Session": "ses-pin-inline",
            "X-ModelGuard-Prompt": "pin-gw-prompt",
            "X-ModelGuard-Prompt-Version": "v2",
            "X-ModelGuard-Skill": "pin-gw-skill@v2",
        },
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert inline.status_code == 200, inline.text
    inline_trace = client.get(f"/api/traces/{inline.headers['X-ModelGuard-Trace-Id']}").json()["trace"]
    assert inline_trace["prompt_version_id"] == prompt_v2["id"]
    assert inline_trace["skill_versions"][0]["version_id"] == skill_v2["id"]
    assert inline_trace["skill_versions"][0]["variant"] == "pinned"

    # Rejections: pin without a prompt ref, unknown version, version for an unrequested skill, bad clause.
    no_prompt = client.post(
        "/v1/chat/completions",
        headers={**_auth(client), "X-ModelGuard-Prompt-Version": "v1"},
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert no_prompt.status_code == 422
    unknown_version = client.post(
        "/v1/chat/completions",
        headers={
            **_auth(client),
            "X-ModelGuard-Prompt": "pin-gw-prompt",
            "X-ModelGuard-Prompt-Version": "v999",
        },
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert unknown_version.status_code == 422
    unknown_skill = client.post(
        "/v1/chat/completions",
        headers={
            **_auth(client),
            "X-ModelGuard-Skill": "pin-gw-skill",
            "X-ModelGuard-Skill-Version": "other-skill=v1",
        },
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert unknown_skill.status_code == 422
    bad_clause = client.post(
        "/v1/chat/completions",
        headers={**_auth(client), "X-ModelGuard-Skill": "pin-gw-skill", "X-ModelGuard-Skill-Version": "pin-gw-skill"},
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert bad_clause.status_code == 422

    # Non-pinned request on the same asset still follows canary routing (v2/100% -> canary).
    routed = client.post(
        "/v1/chat/completions",
        headers={
            **_auth(client),
            "X-ModelGuard-Session": "ses-unpinned",
            "X-ModelGuard-Prompt": "pin-gw-prompt",
            "X-ModelGuard-Skill": "pin-gw-skill",
        },
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert routed.status_code == 200, routed.text
    assert routed.headers["X-ModelGuard-Prompt-Version"] == "v2"
    routed_trace = client.get(f"/api/traces/{routed.headers['X-ModelGuard-Trace-Id']}").json()["trace"]
    assert routed_trace["prompt_variant"] == "canary"
    # Non-pinned skill resolution still reports the resolved stable version in skill_versions.
    assert routed_trace["skill_versions"][0]["version_id"] == skill_v1["id"]
    assert routed_trace["skill_versions"][0]["variant"] == "stable"
