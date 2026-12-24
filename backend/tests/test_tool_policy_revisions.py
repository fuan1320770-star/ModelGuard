"""Phase 3: ToolPolicy revision history, listing, detail and restore-to-revision."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import ToolPolicy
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


def test_policy_mutations_append_revisions_and_restore_roundtrip(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        # Bootstrap seeds the default policy set and captures it as revision 1.
        revisions = client.get("/api/tool-gate/policy-revisions").json()["items"]
        assert len(revisions) == 1
        seed = revisions[0]
        assert seed["revision"] == 1
        assert seed["action"] == "seed"
        assert seed["policy_count"] == 4
        assert len(seed["content_hash"]) == 64
        assert "policies" in seed

        created = client.post(
            "/api/tool-gate/policies",
            json={
                "name": "Deny custom deploy",
                "action": "deny",
                "priority": 300,
                "tool_pattern": "custom_deploy",
                "severity": "critical",
                "reason": "custom deploy is forbidden",
            },
        )
        assert created.status_code == 201
        policy_id = created.json()["id"]

        after_create = client.get("/api/tool-gate/policy-revisions").json()["items"]
        assert [item["revision"] for item in after_create] == [2, 1]
        assert after_create[0]["action"] == "create"
        assert after_create[0]["policy_id"] == policy_id
        assert after_create[0]["policy_count"] == 5

        updated = client.put(
            f"/api/tool-gate/policies/{policy_id}",
            json={"priority": 350, "reason": "still forbidden"},
        )
        assert updated.status_code == 200
        after_update = client.get("/api/tool-gate/policy-revisions").json()["items"]
        assert after_update[0]["revision"] == 3
        assert after_update[0]["action"] == "update"
        detail = client.get(f"/api/tool-gate/policy-revisions/{after_update[0]['id']}").json()
        restored_entry = next(item for item in detail["policies"] if item["id"] == policy_id)
        assert restored_entry["priority"] == 350
        assert restored_entry["reason"] == "still forbidden"

        deleted = client.delete(f"/api/tool-gate/policies/{policy_id}")
        assert deleted.status_code == 200
        after_delete = client.get("/api/tool-gate/policy-revisions").json()["items"]
        assert after_delete[0]["revision"] == 4
        assert after_delete[0]["action"] == "delete"
        assert after_delete[0]["policy_count"] == 4
        live_names = {item["name"] for item in client.get("/api/tool-gate/policies").json()["items"]}
        assert "Deny custom deploy" not in live_names

        # Restore the revision that still contained the deleted policy.
        target_revision_id = next(item["id"] for item in after_create if item["revision"] == 2)
        restored = client.post(
            f"/api/tool-gate/policy-revisions/{target_revision_id}/restore",
            json={"operator": "alice", "note": "rollback deploy policy"},
        )
        assert restored.status_code == 200, restored.text
        body = restored.json()
        assert len(body["policies"]) == 5
        assert any(item["name"] == "Deny custom deploy" for item in body["policies"])
        assert body["removed_policy_ids"]
        assert body["revision"]["action"] == "restore"
        assert body["revision"]["revision"] == 5
        assert body["revision"]["created_by"] == "alice"
        assert "rollback deploy policy" in body["revision"]["change_note"]

        live = client.get("/api/tool-gate/policies").json()["items"]
        assert len(live) == 5
        restored_policy = next(item for item in live if item["name"] == "Deny custom deploy")
        # Revision 2 was captured at creation time (priority 300); the later update lived only in revision 3.
        assert restored_policy["priority"] == 300
        # The restored policy actually takes effect again.
        check = client.post(
            "/api/tool-gate/check",
            json={"tool": "custom_deploy", "arguments": {}},
        )
        assert check.status_code == 200
        assert check.json()["decision"] == "deny"

        # History is append-only: restoring never mutates earlier revisions.
        revisions_after = client.get("/api/tool-gate/policy-revisions").json()["items"]
        assert [item["revision"] for item in revisions_after] == [5, 4, 3, 2, 1]
        original_seed = client.get(f"/api/tool-gate/policy-revisions/{seed['id']}").json()
        assert original_seed["policy_count"] == 4

        with app.state.session_factory() as db:
            assert db.scalar(select(ToolPolicy).where(ToolPolicy.name == "Deny custom deploy")) is not None


def test_policy_revision_restore_limit_and_profile_apply_records_revision(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        profiles = client.get("/api/tool-gate/profiles").json()["items"]
        assert profiles
        profile_id = profiles[0]["id"]
        applied = client.post(f"/api/tool-gate/profiles/{profile_id}/apply")
        assert applied.status_code == 201, applied.text
        body = applied.json()
        assert body["revision"]["action"] == "profile"
        assert body["profile_id"] == profile_id or body["revision"]["profile_id"] == profile_id

        revisions = client.get("/api/tool-gate/policy-revisions").json()["items"]
        assert revisions[0]["action"] == "profile"
        assert revisions[0]["profile_id"] == profile_id

        limited = client.get("/api/tool-gate/policy-revisions", params={"limit": 1}).json()["items"]
        assert len(limited) == 1
        assert limited[0]["revision"] == revisions[0]["revision"]

        # Workspace isolation: another workspace sees no revisions, and unknown ids 404.
        assert client.get("/api/tool-gate/policy-revisions", params={"workspace_id": "ws_other"}).json()["items"] == []
        assert client.get("/api/tool-gate/policy-revisions/tpr_missing").status_code == 404
        assert client.post("/api/tool-gate/policy-revisions/tpr_missing/restore").status_code == 404
