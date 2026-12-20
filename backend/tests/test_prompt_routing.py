from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from app.config import Settings
from app.main import create_app
from app.models import ApiKey, AssetUsage, PromptAsset, PromptSessionBinding, utcnow
from app.security import api_key_prefix, hash_api_key
from app.services.prompt_routing import (
    PromptTemplateError,
    apply_injection_to_payload,
    bucket_for,
    close_session_bindings,
    parse_skill_headers,
    render_prompt_template,
    resolve_prompt,
)
from app.services.prompt_service import estimate_tokens
from fastapi.testclient import TestClient
from sqlalchemy import func, select


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
        # Routing lifecycle tests isolate sticky bindings from the phase 10.5 release gate.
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


def _create_asset(client: TestClient, name: str, *, asset_type: str = "prompt", workspace_id: str = "ws_default"):
    response = client.post(
        "/api/prompts",
        json={"name": name, "asset_type": asset_type, "workspace_id": workspace_id},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _create_version(client: TestClient, asset_id: str, content: str, **extra: Any):
    response = client.post(f"/api/prompts/{asset_id}/versions", json={"content": content, **extra})
    assert response.status_code == 201, response.text
    return response.json()["version"]


def _asset(client: TestClient, asset_id: str, workspace_id: str = "ws_default") -> dict[str, Any]:
    response = client.get(f"/api/prompts/{asset_id}", params={"workspace_id": workspace_id})
    assert response.status_code == 200, response.text
    return response.json()


def _release(client: TestClient, asset_id: str, action: str, payload: dict[str, Any]):
    return client.post(f"/api/prompts/{asset_id}/{action}", json=payload)


def _pick_identity(
    asset_id: str,
    experiment_id: str,
    *,
    below: int,
    want_canary: bool,
    prefix: str = "ses-pick",
) -> str:
    for index in range(2000):
        candidate = f"{prefix}-{index}"
        in_canary = bucket_for("ws_default", asset_id, experiment_id, candidate) < below
        if in_canary == want_canary:
            return candidate
    raise AssertionError("could not pick a routing identity for the requested bucket")


def _resolve(client: TestClient, ref: str, **params: Any):
    return client.get(f"/api/prompts/{ref}/resolve", params=params, headers=_auth(client))


def test_bucket_is_deterministic_and_scoped():
    first = bucket_for("ws_default", "prm_a", "exp_1", "ses_1")
    assert first == bucket_for("ws_default", "prm_a", "exp_1", "ses_1")
    assert 0 <= first <= 99
    spread = {bucket_for("ws_default", "prm_a", "exp_1", f"ses-{index}") for index in range(200)}
    assert len(spread) > 20
    assert (
        bucket_for("ws_other", "prm_a", "exp_1", "ses_1") != first
        or bucket_for("ws_default", "prm_a", "exp_2", "ses_1") != first
    )
    assert (
        len({bucket_for("ws_default", "prm_a", experiment, "ses_1") for experiment in ("exp_1", "exp_2", "exp_3")}) > 1
    )


def test_session_mode_rollout_stickiness_and_experiment_lifecycle(client: TestClient):
    asset = _create_asset(client, "prompt-session")
    v1 = _create_version(client, asset["id"], "v1 body")
    v2 = _create_version(client, asset["id"], "v2 body")
    _create_version(client, asset["id"], "v3 body")

    detail = _asset(client, asset["id"])
    assert detail["active_version_id"] == v1["id"]
    assert detail["routing_revision"] == 1
    initial_releases = client.get(f"/api/prompts/{asset['id']}/releases").json()["items"]
    assert [item["action"] for item in initial_releases] == ["initial"]
    assert initial_releases[0]["to_active_version_id"] == v1["id"]

    started = _release(
        client,
        asset["id"],
        "rollout",
        {
            "version": "v2",
            "canary_percent": 10,
            "expected_routing_revision": 1,
            "gate_report_id": "gtr_1",
            "gate_report": {"decision": "pass"},
            "eval_experiment_id": "eval_exp_1",
            "operator": "alice",
            "note": "start canary",
        },
    )
    assert started.status_code == 200, started.text
    start_body = started.json()
    release = start_body["release"]
    experiment_id = release["experiment_id"]
    assert experiment_id
    assert release["action"] == "rollout"
    assert release["canary_version_id"] == v2["id"]
    assert release["canary_percent"] == 10
    assert release["from_active_version_id"] == v1["id"]
    assert release["to_active_version_id"] == v1["id"]
    assert release["routing_revision"] == 2
    assert release["previous_release_id"] == initial_releases[0]["id"]
    assert release["gate_report_id"] == "gtr_1"
    assert release["gate_report"] == {"decision": "pass"}
    assert release["eval_experiment_id"] == "eval_exp_1"
    assert release["operator"] == "alice"
    assert start_body["impact"]["affects_existing_sessions"] is False

    canary_session = _pick_identity(asset["id"], experiment_id, below=10, want_canary=True)
    # Pick a session whose bucket is in [10, 50): stable at 10%, would be canary at 50%.
    stable_session = ""
    for index in range(2000):
        candidate = f"ses-mid-{index}"
        if 10 <= bucket_for("ws_default", asset["id"], experiment_id, candidate) < 50:
            stable_session = candidate
            break
    assert stable_session

    canary_resolved = _resolve(client, asset["name"], session_id=canary_session).json()
    assert canary_resolved["version_id"] == v2["id"]
    assert canary_resolved["variant"] == "canary"
    assert canary_resolved["experiment_id"] == experiment_id
    assert canary_resolved["release_id"] == release["id"]
    assert canary_resolved["routing_revision"] == 2
    assert canary_resolved["bound"] is True
    assert canary_resolved["experiment_traffic"] is True
    assert canary_resolved["non_experiment"] is False
    assert canary_resolved["content"] == "v2 body"

    stable_resolved = _resolve(client, asset["name"], session_id=stable_session).json()
    assert stable_resolved["version_id"] == v1["id"]
    assert stable_resolved["variant"] == "stable"
    assert stable_resolved["experiment_id"] == experiment_id
    assert stable_resolved["experiment_traffic"] is True
    assert stable_resolved["bound"] is True

    anonymous = _resolve(client, asset["id"]).json()
    assert anonymous["version_id"] == v1["id"]
    assert anonymous["variant"] == "stable"
    assert anonymous["experiment_id"] is None
    assert anonymous["non_experiment"] is True
    assert anonymous["bound"] is False

    # Adjusting percent keeps the experiment id and existing bindings; new sessions use the new percent.
    adjusted = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 50, "expected_routing_revision": 2}
    )
    assert adjusted.status_code == 200, adjusted.text
    adjusted_body = adjusted.json()
    assert adjusted_body["release"]["experiment_id"] == experiment_id
    assert adjusted_body["release"]["previous_release_id"] == release["id"]
    assert adjusted_body["release"]["routing_revision"] == 3
    assert adjusted_body["asset"]["canary_percent"] == 50

    assert _resolve(client, asset["id"], session_id=stable_session).json()["version_id"] == v1["id"]
    assert _resolve(client, asset["id"], session_id=canary_session).json()["version_id"] == v2["id"]
    fresh = ""
    for index in range(2000):
        candidate = f"ses-fresh-{index}"
        if bucket_for("ws_default", asset["id"], experiment_id, candidate) < 50:
            fresh = candidate
            break
    assert fresh
    assert _resolve(client, asset["id"], session_id=fresh).json()["version_id"] == v2["id"]

    # Changing the candidate opens a new experiment; old sessions keep their binding + experiment attribution.
    switched = _release(
        client, asset["id"], "rollout", {"version": "v3", "canary_percent": 50, "expected_routing_revision": 3}
    )
    assert switched.status_code == 200, switched.text
    new_experiment = switched.json()["release"]["experiment_id"]
    assert new_experiment != experiment_id
    assert _resolve(client, asset["id"], session_id=canary_session).json()["experiment_id"] == experiment_id
    assert _resolve(client, asset["id"], session_id=canary_session).json()["version_id"] == v2["id"]
    assert _resolve(client, asset["id"], session_id=stable_session).json()["experiment_id"] == experiment_id

    # Zeroing ends the experiment.
    zeroed = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 0, "expected_routing_revision": 4}
    )
    assert zeroed.status_code == 200, zeroed.text
    assert zeroed.json()["release"]["experiment_id"] == new_experiment
    assert zeroed.json()["release"]["canary_version_id"] is None
    assert zeroed.json()["asset"]["current_experiment_id"] is None
    assert zeroed.json()["asset"]["canary_version_id"] is None
    new_session = _resolve(client, asset["id"], session_id="ses-after-zero").json()
    assert new_session["version_id"] == v1["id"]
    assert new_session["experiment_id"] is None
    assert new_session["non_experiment"] is True

    history = client.get(f"/api/prompts/{asset['id']}/releases").json()["items"]
    assert [item["action"] for item in history] == ["rollout", "rollout", "rollout", "rollout", "initial"]
    assert [item["routing_revision"] for item in history] == [5, 4, 3, 2, 1]


def test_rollout_validation_and_concurrency_guard(client: TestClient):
    asset = _create_asset(client, "prompt-rollout-errors", asset_type="prompt")
    v1 = _create_version(client, asset["id"], "v1")
    v2 = _create_version(client, asset["id"], "v2")

    stale = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 10, "expected_routing_revision": 0}
    )
    assert stale.status_code == 409
    same_as_active = _release(
        client, asset["id"], "rollout", {"version": "v1", "canary_percent": 10, "expected_routing_revision": 1}
    )
    assert same_as_active.status_code == 422
    unknown_version = _release(
        client, asset["id"], "rollout", {"version": "v9", "canary_percent": 10, "expected_routing_revision": 1}
    )
    assert unknown_version.status_code == 422
    zero_without_experiment = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 0, "expected_routing_revision": 1}
    )
    assert zero_without_experiment.status_code == 422
    assert (
        _release(
            client,
            "prm_missing",
            "rollout",
            {"version": "v2", "canary_percent": 10, "expected_routing_revision": 1},
        ).status_code
        == 404
    )
    assert _release(client, asset["id"], "promote", {"expected_routing_revision": 1}).status_code == 422
    assert _release(client, asset["id"], "rollback", {"expected_routing_revision": 1}).status_code == 422
    assert _release(client, asset["id"], "clear-override", {"expected_routing_revision": 1}).status_code == 422

    started = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 10, "expected_routing_revision": 1}
    )
    assert started.status_code == 200
    assert v2["id"] != v1["id"]


def test_user_mode_groups_and_experiment_switch(client: TestClient):
    asset = _create_asset(client, "prompt-user")
    v1 = _create_version(client, asset["id"], "v1 body")
    v2 = _create_version(client, asset["id"], "v2 body")
    v3 = _create_version(client, asset["id"], "v3 body")

    started = _release(
        client,
        asset["id"],
        "rollout",
        {"version": "v2", "canary_percent": 50, "routing_key": "user_id", "expected_routing_revision": 1},
    )
    assert started.status_code == 200, started.text
    experiment_id = started.json()["release"]["experiment_id"]
    assert started.json()["asset"]["routing_key"] == "user_id"

    canary_user = _pick_identity(asset["id"], experiment_id, below=20, want_canary=True, prefix="user-a")
    stable_user = _pick_identity(asset["id"], experiment_id, below=50, want_canary=False, prefix="user-b")
    for index in range(2000):
        candidate = f"user-new-{index}"
        if 20 <= bucket_for("ws_default", asset["id"], experiment_id, candidate) < 50:
            new_user = candidate
            break
    else:  # pragma: no cover
        raise AssertionError("no mid-bucket user found")

    first = _resolve(client, asset["id"], user_id=canary_user).json()
    assert first["version_id"] == v2["id"]
    assert first["variant"] == "canary"
    assert first["experiment_id"] == experiment_id
    assert first["bound"] is True
    assert first["binding_id"]
    assert first["experiment_traffic"] is True

    # A new session for the same user group inherits the assigned version and is sticky.
    session_user = _resolve(client, asset["id"], user_id=canary_user, session_id="ses-user-a-1").json()
    assert session_user["version_id"] == v2["id"]
    assert session_user["variant"] == "canary"
    assert session_user["binding_id"] != first["binding_id"]
    again = _resolve(client, asset["id"], user_id=canary_user, session_id="ses-user-a-1").json()
    assert again["binding_id"] == session_user["binding_id"]
    assert again["version_id"] == v2["id"]

    stable_first = _resolve(client, asset["id"], user_id=stable_user).json()
    assert stable_first["version_id"] == v1["id"]
    assert stable_first["variant"] == "stable"
    assert stable_first["experiment_id"] == experiment_id

    # Percent reduction: existing groups keep their assignment; new users follow the new percent.
    reduced = _release(
        client,
        asset["id"],
        "rollout",
        {"version": "v2", "canary_percent": 20, "routing_key": "user_id", "expected_routing_revision": 2},
    )
    assert reduced.status_code == 200
    assert reduced.json()["release"]["experiment_id"] == experiment_id
    assert _resolve(client, asset["id"], user_id=canary_user).json()["version_id"] == v2["id"]
    assert _resolve(client, asset["id"], user_id=stable_user).json()["version_id"] == v1["id"]
    new_user_resolution = _resolve(client, asset["id"], user_id=new_user).json()
    assert new_user_resolution["version_id"] == v1["id"]
    assert new_user_resolution["variant"] == "stable"
    assert new_user_resolution["experiment_id"] == experiment_id

    # Missing trusted user identity in user routing mode -> stable, non-experiment, never bound.
    anonymous = _resolve(client, asset["id"], session_id="ses-anon-only").json()
    assert anonymous["version_id"] == v1["id"]
    assert anonymous["non_experiment"] is True
    assert anonymous["bound"] is False
    assert anonymous["experiment_id"] is None

    # New candidate starts a new experiment and closes the old user groups.
    switched = _release(
        client,
        asset["id"],
        "rollout",
        {"version": "v3", "canary_percent": 100, "routing_key": "user_id", "expected_routing_revision": 3},
    )
    assert switched.status_code == 200
    second_experiment = switched.json()["release"]["experiment_id"]
    assert second_experiment != experiment_id
    with client.app.state.session_factory() as db:
        old_groups = list(
            db.scalars(
                select(PromptSessionBinding).where(
                    PromptSessionBinding.asset_id == asset["id"],
                    PromptSessionBinding.binding_scope == "user",
                    PromptSessionBinding.experiment_id == experiment_id,
                )
            )
        )
        assert old_groups
        assert all(group.ended_at is not None for group in old_groups)
        assert all(group.end_reason == "experiment_ended" for group in old_groups)
    new_assignment = _resolve(client, asset["id"], user_id=canary_user).json()
    assert new_assignment["version_id"] == v3["id"]
    assert new_assignment["variant"] == "canary"
    assert new_assignment["experiment_id"] == second_experiment
    with client.app.state.session_factory() as db:
        active_groups = list(
            db.scalars(
                select(PromptSessionBinding).where(
                    PromptSessionBinding.asset_id == asset["id"],
                    PromptSessionBinding.binding_scope == "user",
                    PromptSessionBinding.ended_at.is_(None),
                )
            )
        )
        assert active_groups
        assert all(group.experiment_id == second_experiment for group in active_groups)


def test_promote_rollback_emergency_override_and_clear(client: TestClient):
    asset = _create_asset(client, "prompt-release")
    v1 = _create_version(client, asset["id"], "v1 body")
    v2 = _create_version(client, asset["id"], "v2 body")
    initial_id = client.get(f"/api/prompts/{asset['id']}/releases").json()["items"][0]["id"]

    started = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 100, "expected_routing_revision": 1}
    )
    assert started.status_code == 200, started.text
    experiment_id = started.json()["release"]["experiment_id"]
    bound_session = _resolve(client, asset["id"], session_id="ses-bound-canary").json()
    assert bound_session["version_id"] == v2["id"]
    assert bound_session["variant"] == "canary"

    promoted = _release(client, asset["id"], "promote", {"expected_routing_revision": 2, "operator": "bob"})
    assert promoted.status_code == 200, promoted.text
    promote_body = promoted.json()
    assert promote_body["release"]["action"] == "promote"
    assert promote_body["release"]["from_active_version_id"] == v1["id"]
    assert promote_body["release"]["to_active_version_id"] == v2["id"]
    assert promote_body["release"]["canary_version_id"] is None
    assert promote_body["release"]["canary_percent"] == 0
    assert promote_body["release"]["experiment_id"] == experiment_id
    assert promote_body["asset"]["active_version_id"] == v2["id"]
    assert promote_body["asset"]["canary_version_id"] is None
    assert promote_body["asset"]["current_experiment_id"] is None
    assert promote_body["asset"]["routing_revision"] == 3
    assert promote_body["impact"]["affects_existing_sessions"] is False

    # Existing session keeps its bound canary version and original experiment attribution.
    still_bound = _resolve(client, asset["id"], session_id="ses-bound-canary").json()
    assert still_bound["version_id"] == v2["id"]
    assert still_bound["variant"] == "canary"
    assert still_bound["experiment_id"] == experiment_id
    new_after_promote = _resolve(client, asset["id"], session_id="ses-after-promote").json()
    assert new_after_promote["version_id"] == v2["id"]
    assert new_after_promote["variant"] == "stable"
    assert new_after_promote["experiment_id"] is None
    assert new_after_promote["non_experiment"] is True

    # Default rollback targets the previous stable release (v1).
    rolled = _release(client, asset["id"], "rollback", {"expected_routing_revision": 3, "note": "revert"})
    assert rolled.status_code == 200, rolled.text
    rollback_body = rolled.json()
    assert rollback_body["release"]["action"] == "rollback"
    assert rollback_body["release"]["from_active_version_id"] == v2["id"]
    assert rollback_body["release"]["to_active_version_id"] == v1["id"]
    assert rollback_body["release"]["rollback_target_release_id"] == initial_id
    assert rollback_body["asset"]["active_version_id"] == v1["id"]
    assert rollback_body["asset"]["routing_revision"] == 4
    assert rollback_body["impact"]["affects_existing_sessions"] is False
    # Normal rollback leaves existing session bindings intact.
    assert _resolve(client, asset["id"], session_id="ses-bound-canary").json()["version_id"] == v2["id"]
    assert _resolve(client, asset["id"], session_id="ses-after-promote").json()["version_id"] == v2["id"]
    bound_v1 = _resolve(client, asset["id"], session_id="ses-on-v1").json()
    assert bound_v1["version_id"] == v1["id"]
    assert bound_v1["variant"] == "stable"

    # Emergency rollback defaults to the previous stable (v2), forces it and invalidates other bindings.
    emergency = _release(
        client,
        asset["id"],
        "rollback",
        {"mode": "emergency", "expected_routing_revision": 4, "note": "urgent"},
    )
    assert emergency.status_code == 200, emergency.text
    emergency_body = emergency.json()
    assert emergency_body["release"]["action"] == "emergency_rollback"
    assert emergency_body["release"]["to_active_version_id"] == v2["id"]
    assert emergency_body["release"]["emergency_override_version_id"] == v2["id"]
    assert emergency_body["asset"]["emergency_override_version_id"] == v2["id"]
    assert emergency_body["asset"]["active_version_id"] == v2["id"]
    assert emergency_body["asset"]["routing_revision"] == 5
    assert emergency_body["impact"]["affects_existing_sessions"] is True
    assert emergency_body["impact"]["closed_bindings"] >= 1

    # Bindings on the forced version survive; bindings on other versions are closed and recorded.
    with client.app.state.session_factory() as db:
        closed = list(
            db.scalars(
                select(PromptSessionBinding).where(
                    PromptSessionBinding.asset_id == asset["id"],
                    PromptSessionBinding.end_reason == "emergency_rollback",
                )
            )
        )
        assert closed
        assert all(row.ended_at is not None and row.version_id != v2["id"] for row in closed)
        surviving = db.scalar(
            select(PromptSessionBinding).where(
                PromptSessionBinding.asset_id == asset["id"],
                PromptSessionBinding.binding_key == "ws_default:ses-bound-canary",
                PromptSessionBinding.ended_at.is_(None),
            )
        )
        assert surviving is not None

    # Override forces the version regardless of identity or existing binding.
    forced_anon = _resolve(client, asset["id"]).json()
    assert forced_anon["version_id"] == v2["id"]
    assert forced_anon["variant"] == "override"
    assert forced_anon["non_experiment"] is True
    forced_new_session = _resolve(client, asset["id"], session_id="ses-ignored").json()
    assert forced_new_session["version_id"] == v2["id"]
    assert forced_new_session["variant"] == "override"

    # While the override is active, rollout / promote / normal rollback are blocked.
    assert (
        _release(
            client, asset["id"], "rollout", {"version": "v1", "canary_percent": 10, "expected_routing_revision": 5}
        ).status_code
        == 409
    )
    assert _release(client, asset["id"], "promote", {"expected_routing_revision": 5}).status_code == 409
    assert _release(client, asset["id"], "rollback", {"expected_routing_revision": 5}).status_code == 409

    cleared = _release(client, asset["id"], "clear-override", {"expected_routing_revision": 5, "operator": "carol"})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["release"]["action"] == "clear_override"
    assert cleared.json()["release"]["emergency_override_version_id"] is None
    assert cleared.json()["asset"]["emergency_override_version_id"] is None
    assert cleared.json()["asset"]["active_version_id"] == v2["id"]
    assert cleared.json()["asset"]["routing_revision"] == 6
    assert cleared.json()["impact"]["affects_existing_sessions"] is False

    # After clearing, resolution resumes from the restored Stable; closed bindings are not revived.
    after_clear = _resolve(client, asset["id"], session_id="ses-ignored").json()
    assert after_clear["version_id"] == v2["id"]
    assert after_clear["variant"] == "stable"
    assert after_clear["non_experiment"] is True
    assert after_clear["bound"] is True
    rebound_v1 = _resolve(client, asset["id"], session_id="ses-on-v1").json()
    assert rebound_v1["version_id"] == v2["id"]
    assert rebound_v1["variant"] == "stable"
    assert rebound_v1["bound"] is True
    with client.app.state.session_factory() as db:
        stale = db.scalar(
            select(PromptSessionBinding).where(
                PromptSessionBinding.asset_id == asset["id"],
                PromptSessionBinding.binding_key == "ws_default:ses-on-v1",
                PromptSessionBinding.end_reason == "emergency_rollback",
            )
        )
        assert stale is not None and stale.ended_at is not None
        assert stale.id != rebound_v1["binding_id"]
        active_count = db.scalar(
            select(func.count())
            .select_from(PromptSessionBinding)
            .where(
                PromptSessionBinding.asset_id == asset["id"],
                PromptSessionBinding.binding_key == "ws_default:ses-on-v1",
                PromptSessionBinding.ended_at.is_(None),
            )
        )
        assert active_count == 1

    # Explicit rollback target, then rejection of no-op rollback.
    explicit = _release(client, asset["id"], "rollback", {"target_version": "v1", "expected_routing_revision": 6})
    assert explicit.status_code == 200
    assert explicit.json()["release"]["to_active_version_id"] == v1["id"]
    assert explicit.json()["release"]["rollback_target_release_id"] is not None
    noop = _release(client, asset["id"], "rollback", {"target_version": "v1", "expected_routing_revision": 7})
    assert noop.status_code == 422

    history = client.get(f"/api/prompts/{asset['id']}/releases").json()["items"]
    assert [item["action"] for item in history] == [
        "rollback",
        "clear_override",
        "emergency_rollback",
        "rollback",
        "promote",
        "rollout",
        "initial",
    ]
    assert [item["routing_revision"] for item in history] == [7, 6, 5, 4, 3, 2, 1]


def test_rollback_without_previous_stable_is_rejected(client: TestClient):
    asset = _create_asset(client, "prompt-only-one")
    _create_version(client, asset["id"], "only body")
    response = _release(client, asset["id"], "rollback", {"expected_routing_revision": 1})
    assert response.status_code == 422
    assert "previous stable" in response.json()["detail"]


def test_resolve_api_auth_and_workspace_isolation(client: TestClient):
    asset = _create_asset(client, "prompt-auth")
    version = _create_version(client, asset["id"], "hello {{name}}")
    skill = _create_asset(client, "skill-auth", asset_type="skill")
    skill_version = _create_version(
        client,
        skill["id"],
        "skill body",
        package_files=[
            {"path": "SKILL.md", "content": "skill body"},
            {"path": "scripts/check.py", "content": "print('ok')\n"},
        ],
    )

    unauthorized = client.get(f"/api/prompts/{asset['id']}/resolve", params={"session_id": "ses-auth-1"})
    assert unauthorized.status_code == 401
    wrong_key = client.get(
        f"/api/prompts/{asset['id']}/resolve",
        params={"session_id": "ses-auth-1"},
        headers={"Authorization": "Bearer mg_wrong"},
    )
    assert wrong_key.status_code == 401

    resolved = _resolve(client, asset["name"], session_id="ses-auth-1")
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["asset_id"] == asset["id"]
    assert body["asset_name"] == "prompt-auth"
    assert body["asset_type"] == "prompt"
    assert body["version_id"] == version["id"]
    assert body["version"] == "v1"
    assert body["release_id"] == _asset(client, asset["id"])["current_release_id"]
    assert body["variant"] == "stable"
    assert body["routing_revision"] == 1
    assert body["content"] == "hello {{name}}"
    assert body["content_hash"] == version["content_hash"]
    assert body["package_ref"] is None
    assert body["package_hash"] is None
    assert body["bound"] is True
    assert body["binding_id"]

    skill_resolved = _resolve(client, skill["id"])
    assert skill_resolved.status_code == 200
    skill_body = skill_resolved.json()
    assert skill_body["asset_type"] == "skill"
    assert skill_body["package_ref"] == skill_version["package_ref"]
    assert skill_body["package_hash"] == skill_version["package_ref"].removeprefix("pkg/")
    assert len(skill_body["package_manifest"]) == 2
    assert skill_body["bound"] is False
    assert skill_body["non_experiment"] is True

    # Another workspace's API key cannot resolve this workspace's asset by name or id.
    raw_other = "mg_other_workspace_key_for_test"
    with client.app.state.session_factory() as db:
        db.add(
            ApiKey(
                id="key_other_ws",
                workspace_id="ws_other",
                name="other-ws",
                prefix=api_key_prefix(raw_other),
                key_hash=hash_api_key(raw_other),
            )
        )
        db.commit()
    other_headers = {"Authorization": f"Bearer {raw_other}"}
    assert client.get(f"/api/prompts/{asset['name']}/resolve", headers=other_headers).status_code == 404
    assert client.get(f"/api/prompts/{asset['id']}/resolve", headers=other_headers).status_code == 404

    # Archived assets cannot be resolved.
    with client.app.state.session_factory() as db:
        row = db.get(PromptAsset, asset["id"])
        row.status = "archived"
        db.commit()
    archived = _resolve(client, asset["id"])
    assert archived.status_code == 409


def test_admin_key_required_for_release_management(tmp_path: Path):
    app = create_app(make_settings(tmp_path, prompt_admin_key="operator-secret"))
    with TestClient(app) as secured:
        asset = _create_asset(secured, "prompt-admin")
        _create_version(secured, asset["id"], "v1")
        _create_version(secured, asset["id"], "v2")
        payload = {"version": "v2", "canary_percent": 10, "expected_routing_revision": 1}

        missing = _release(secured, asset["id"], "rollout", payload)
        assert missing.status_code == 403
        wrong = secured.post(
            f"/api/prompts/{asset['id']}/rollout",
            json=payload,
            headers={"X-ModelGuard-Admin-Key": "nope"},
        )
        assert wrong.status_code == 403
        ok = secured.post(
            f"/api/prompts/{asset['id']}/rollout",
            json=payload,
            headers={"X-ModelGuard-Admin-Key": "operator-secret"},
        )
        assert ok.status_code == 200, ok.text
        # Reads and runtime resolution stay available without the operator key.
        assert secured.get(f"/api/prompts/{asset['id']}/releases").status_code == 200
        assert _resolve(secured, asset["id"], session_id="ses-admin").status_code == 200


def test_concurrent_session_binding_is_single(client: TestClient):
    asset = _create_asset(client, "prompt-concurrent-binding")
    _create_version(client, asset["id"], "v1 body")
    _create_version(client, asset["id"], "v2 body")
    started = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 50, "expected_routing_revision": 1}
    )
    assert started.status_code == 200
    app = client.app
    settings: Settings = app.state.settings
    factory = app.state.session_factory

    def resolve_once(_index: int):
        with factory() as db:
            result = resolve_prompt(db, settings, asset["id"], session_id="ses-race-1")
            return result["version"].id, result["variant"], result["binding_id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(resolve_once, range(4)))
    assert len({outcome[0] for outcome in outcomes}) == 1
    assert len({outcome[1] for outcome in outcomes}) == 1
    assert len({outcome[2] for outcome in outcomes}) == 1
    with factory() as db:
        active = int(
            db.scalar(
                select(func.count())
                .select_from(PromptSessionBinding)
                .where(
                    PromptSessionBinding.asset_id == asset["id"],
                    PromptSessionBinding.binding_key == "ws_default:ses-race-1",
                    PromptSessionBinding.ended_at.is_(None),
                )
            )
            or 0
        )
        assert active == 1


def test_close_session_bindings_and_idle_expiry(client: TestClient):
    asset = _create_asset(client, "prompt-binding-lifecycle")
    _create_version(client, asset["id"], "v1 body")
    _create_version(client, asset["id"], "v2 body")
    started = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 100, "expected_routing_revision": 1}
    )
    assert started.json()["release"]["experiment_id"]
    first = _resolve(client, asset["id"], session_id="ses-close-a").json()
    second = _resolve(client, asset["id"], session_id="ses-close-b").json()
    assert first["version"] == "v2" and second["version"] == "v2"

    factory = client.app.state.session_factory
    with factory() as db:
        closed = close_session_bindings(db, asset["id"], "ses-close-a", reason="session_end")
        assert closed == 1
        rows = {
            row.binding_key: row
            for row in db.scalars(select(PromptSessionBinding).where(PromptSessionBinding.asset_id == asset["id"]))
        }
        assert rows["ws_default:ses-close-a"].end_reason == "session_end"
        assert rows["ws_default:ses-close-a"].ended_at is not None
        assert rows["ws_default:ses-close-b"].ended_at is None

    # Re-entering a closed session re-resolves under current configuration and creates a new binding.
    rebound = _resolve(client, asset["id"], session_id="ses-close-a").json()
    assert rebound["bound"] is True
    assert rebound["binding_id"] != first["binding_id"]
    assert rebound["version"] == "v2"

    # Idle expiry closes the stale binding and re-resolves (here after the experiment is zeroed).
    zeroed = _release(
        client, asset["id"], "rollout", {"version": "v2", "canary_percent": 0, "expected_routing_revision": 2}
    )
    assert zeroed.status_code == 200
    with factory() as db:
        binding = db.scalar(
            select(PromptSessionBinding).where(
                PromptSessionBinding.asset_id == asset["id"],
                PromptSessionBinding.binding_key == "ws_default:ses-close-b",
                PromptSessionBinding.ended_at.is_(None),
            )
        )
        assert binding is not None
        binding.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    expired_resolution = _resolve(client, asset["id"], session_id="ses-close-b").json()
    assert expired_resolution["version"] == "v1"
    assert expired_resolution["variant"] == "stable"
    assert expired_resolution["experiment_id"] is None
    assert expired_resolution["binding_id"] != second["binding_id"]
    with factory() as db:
        old = db.get(PromptSessionBinding, second["binding_id"])
        assert old is not None and old.end_reason == "expired" and old.ended_at is not None


def test_prompt_template_rendering_and_system_merge(tmp_path: Path):
    assert render_prompt_template("Hi {{ name }} / {{count}}", {"name": "Ada", "count": 0}) == "Hi Ada / 0"
    with pytest.raises(PromptTemplateError, match="role"):
        render_prompt_template("You are {{role}}", {})
    assert parse_skill_headers(["a, b", "b", " c ", ""]) == ["a", "b", "c"]

    payload = {
        "model": "mock-orion-large",
        "messages": [
            {"role": "system", "content": "original rules"},
            {"role": "user", "content": "hi"},
        ],
    }
    plan = {"system_messages": ["managed system", "managed system"]}

    prepend_settings = Settings(data_dir=tmp_path, prompt_system_merge="prepend")
    prepended = apply_injection_to_payload(payload, plan, prepend_settings)
    assert [m["content"] for m in prepended["messages"]] == ["managed system", "original rules", "hi"]
    # Original payload is untouched and exact duplicates are not injected again.
    assert len(payload["messages"]) == 2
    repeated = apply_injection_to_payload(prepended, plan, prepend_settings)
    assert [m["content"] for m in repeated["messages"]] == ["managed system", "original rules", "hi"]

    replace_settings = Settings(data_dir=tmp_path, prompt_system_merge="replace")
    replaced = apply_injection_to_payload(payload, plan, replace_settings)
    assert [m["content"] for m in replaced["messages"]] == ["managed system", "hi"]


def _usage_rows(client: TestClient, trace_id: str) -> list[AssetUsage]:
    with client.app.state.session_factory() as db:
        return list(
            db.scalars(
                select(AssetUsage).where(AssetUsage.trace_id == trace_id).order_by(AssetUsage.created_at, AssetUsage.id)
            )
        )


def test_gateway_prompt_and_skill_injection_non_stream_and_stream(client: TestClient):
    prompt_asset = _create_asset(client, "gw-prompt")
    _create_version(client, prompt_asset["id"], "You are {{role}}. Be brief.")
    prompt_v2 = _create_version(client, prompt_asset["id"], "You are {{role}}. Be verbose.")
    rolled = _release(
        client,
        prompt_asset["id"],
        "rollout",
        {"version": "v2", "canary_percent": 100, "expected_routing_revision": 1},
    )
    assert rolled.status_code == 200, rolled.text
    experiment_id = rolled.json()["release"]["experiment_id"]
    release_id = rolled.json()["release"]["id"]

    skill_a = _create_asset(client, "gw-skill-a", asset_type="skill")
    skill_a_v1 = _create_version(client, skill_a["id"], "Skill A body")
    skill_b = _create_asset(client, "gw-skill-b", asset_type="skill")
    skill_b_v1 = _create_version(client, skill_b["id"], "Skill B body")

    headers = {
        **_auth(client),
        "X-ModelGuard-Session": "ses-gw-inject",
        "X-ModelGuard-Prompt": "gw-prompt",
        "X-ModelGuard-Prompt-Vars": json.dumps({"role": "auditor"}),
    }
    response = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "mock-orion-large",
            "messages": [
                {"role": "system", "content": "original rules"},
                {"role": "user", "content": "What is 17 multiplied by 23?"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["X-ModelGuard-Prompt-Version"] == "v2"
    assert response.headers["X-ModelGuard-Prompt-Variant"] == "canary"
    trace_id = response.headers["X-ModelGuard-Trace-Id"]
    trace = client.get(f"/api/traces/{trace_id}").json()["trace"]
    assert trace["prompt_asset_id"] == prompt_asset["id"]
    assert trace["prompt_name"] == "gw-prompt"
    assert trace["prompt_version_id"] == prompt_v2["id"]
    assert trace["prompt_version"] == "v2"
    assert trace["prompt_variant"] == "canary"
    assert trace["skills_loaded"] == []
    assert trace["skill_token_overhead"] == 0
    messages = trace["request_json"]["messages"]
    rendered = "You are auditor. Be verbose."
    assert messages[0] == {"role": "system", "content": rendered}
    assert messages[1] == {"role": "system", "content": "original rules"}
    assert messages[2]["content"] == "What is 17 multiplied by 23?"
    usage = _usage_rows(client, trace_id)
    assert len(usage) == 1
    assert usage[0].asset_id == prompt_asset["id"]
    assert usage[0].version_id == prompt_v2["id"]
    assert usage[0].usage_kind == "injected"
    assert usage[0].evidence_source == "gateway"
    assert usage[0].trace_id == trace_id
    assert usage[0].session_id == "ses-gw-inject"
    assert usage[0].release_id == release_id
    assert usage[0].experiment_id == experiment_id
    assert usage[0].variant == "canary"
    assert usage[0].token_overhead == estimate_tokens(rendered)

    # Missing template variables and malformed variable header fail fast.
    missing_vars = client.post(
        "/v1/chat/completions",
        headers={**_auth(client), "X-ModelGuard-Session": "ses-gw-missing", "X-ModelGuard-Prompt": "gw-prompt"},
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert missing_vars.status_code == 400
    assert "role" in missing_vars.json()["detail"]
    bad_vars = client.post(
        "/v1/chat/completions",
        headers={
            **_auth(client),
            "X-ModelGuard-Prompt": "gw-prompt",
            "X-ModelGuard-Prompt-Vars": "not-json",
        },
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert bad_vars.status_code == 400
    unknown_asset = client.post(
        "/v1/chat/completions",
        headers={**_auth(client), "X-ModelGuard-Prompt": "no-such-prompt"},
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert unknown_asset.status_code == 404
    wrong_type = client.post(
        "/v1/chat/completions",
        headers={**_auth(client), "X-ModelGuard-Prompt": "gw-skill-a"},
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert wrong_type.status_code == 422

    # Duplicate injection is prevented when the exact managed system message is already present.
    duplicate = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "mock-orion-large",
            "messages": [
                {"role": "system", "content": rendered},
                {"role": "user", "content": "What is 17 multiplied by 23?"},
            ],
        },
    )
    assert duplicate.status_code == 200
    duplicate_trace = client.get(f"/api/traces/{duplicate.headers['X-ModelGuard-Trace-Id']}").json()["trace"]
    systems = [m for m in duplicate_trace["request_json"]["messages"] if m["role"] == "system"]
    assert [m["content"] for m in systems] == [rendered]

    # Skill headers support comma-separated and repeated values; both are injected and attributed.
    skill_response = client.post(
        "/v1/chat/completions",
        headers={
            **_auth(client),
            "X-ModelGuard-Session": "ses-gw-skills",
            "X-ModelGuard-Skill": "gw-skill-a, gw-skill-b",
        },
        json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "run checks"}]},
    )
    assert skill_response.status_code == 200, skill_response.text
    skill_trace_id = skill_response.headers["X-ModelGuard-Trace-Id"]
    skill_trace = client.get(f"/api/traces/{skill_trace_id}").json()["trace"]
    assert skill_trace["skills_loaded"] == ["gw-skill-a", "gw-skill-b"]
    assert skill_trace["prompt_asset_id"] is None
    expected_overhead = estimate_tokens("Skill A body") + estimate_tokens("Skill B body")
    assert skill_trace["skill_token_overhead"] == expected_overhead
    assert [m["content"] for m in skill_trace["request_json"]["messages"][:2]] == ["Skill A body", "Skill B body"]
    skill_usage = _usage_rows(client, skill_trace_id)
    assert {row.asset_id for row in skill_usage} == {skill_a["id"], skill_b["id"]}
    assert {row.version_id for row in skill_usage} == {skill_a_v1["id"], skill_b_v1["id"]}
    assert all(row.usage_kind == "injected" for row in skill_usage)
    assert sum(row.token_overhead for row in skill_usage) == expected_overhead

    # Streaming path reuses the same injection + binding logic and response headers.
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "mock-orion-large",
            "stream": True,
            "messages": [{"role": "user", "content": "What is 17 multiplied by 23?"}],
        },
    ) as stream_response:
        assert stream_response.status_code == 200
        assert stream_response.headers["X-ModelGuard-Prompt-Version"] == "v2"
        assert stream_response.headers["X-ModelGuard-Prompt-Variant"] == "canary"
        stream_trace_id = stream_response.headers["X-ModelGuard-Trace-Id"]
        body = "".join(stream_response.iter_text())
    assert "data: [DONE]" in body
    stream_trace = client.get(f"/api/traces/{stream_trace_id}").json()["trace"]
    assert stream_trace["streamed"] is True
    assert stream_trace["prompt_version"] == "v2"
    assert stream_trace["prompt_variant"] == "canary"
    assert stream_trace["request_json"]["messages"][0] == {"role": "system", "content": rendered}
    assert stream_trace["request_json"]["messages"][1]["role"] == "user"
    assert len(_usage_rows(client, stream_trace_id)) == 1

    # Non-stream and stream requests of the same session share one sticky binding.
    with client.app.state.session_factory() as db:
        bindings = list(
            db.scalars(
                select(PromptSessionBinding).where(
                    PromptSessionBinding.asset_id == prompt_asset["id"],
                    PromptSessionBinding.binding_key == "ws_default:ses-gw-inject",
                )
            )
        )
        assert len(bindings) == 1
        assert bindings[0].variant == "canary"
        assert bindings[0].version_id == prompt_v2["id"]
