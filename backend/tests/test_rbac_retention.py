from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from app.config import Settings
from app.main import create_app
from app.models import (
    AssetUsage,
    AuditEvent,
    AuditFinding,
    AuditSession,
    EvalDataset,
    EvalResult,
    EvalRun,
    FeishuBitableSync,
    IntegrationRecord,
    Job,
    NotificationDelivery,
    NotificationEvent,
    OtlpMetricPoint,
    ProbeResult,
    ProbeRun,
    RetentionRun,
    SkillEvent,
    Trace,
    TraceExport,
)
from app.services.retention import run_retention
from fastapi.testclient import TestClient
from sqlalchemy import func, select

OLD = datetime(2020, 1, 1, 12, 0, 0)
NOW = datetime(2026, 12, 21, 12, 0, 0)


def _settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        data_dir=tmp_path,
        allow_anonymous=False,
        notification_worker_enabled=False,
        otlp_worker_enabled=False,
        otlp_grpc_enabled=False,
        embedded_worker_enabled=False,
        retention_enabled=False,
    )
    base.update(overrides)
    return Settings(**base)


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture()
def rbac_client(tmp_path: Path):
    settings = _settings(tmp_path, rbac_enabled=True)
    app = create_app(settings)
    with TestClient(app) as client:
        client.owner_key = (tmp_path / "gateway_key.txt").read_text().strip()  # type: ignore[attr-defined]
        yield client


def _create_user(client: TestClient, owner_key: str, email: str, role: str, workspace_id: str | None = None):
    payload = {"email": email, "display_name": role.title(), "role": role}
    if workspace_id:
        payload["workspace_id"] = workspace_id
    response = client.post("/api/users", headers=_auth(owner_key), json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _create_key(client: TestClient, owner_key: str, name: str, user_id: str, role: str, **extra):
    response = client.post(
        "/api/keys",
        headers=_auth(owner_key),
        json={"name": name, "user_id": user_id, "role": role, **extra},
    )
    assert response.status_code == 201, response.text
    return response.json()["key"]


def test_rbac_role_matrix_and_key_lifecycle(rbac_client: TestClient):
    client = rbac_client
    owner = client.owner_key  # type: ignore[attr-defined]
    me = client.get("/api/auth/me", headers=_auth(owner))
    assert me.status_code == 200
    assert me.json()["role"] == "owner"
    assert me.json()["workspace_id"] == "ws_default"

    viewer = _create_user(client, owner, "viewer@example.com", "viewer")
    viewer_key = _create_key(client, owner, "viewer-key", viewer["id"], "viewer")
    operator = _create_user(client, owner, "operator@example.com", "operator")
    operator_key = _create_key(client, owner, "operator-key", operator["id"], "operator")
    admin = _create_user(client, owner, "admin@example.com", "admin")
    admin_key = _create_key(client, owner, "admin-key", admin["id"], "admin")

    assert client.get("/api/traces", headers=_auth(viewer_key)).status_code == 200
    event = {"events": [{"session_id": "ses_rbac", "type": "tool.executed", "target": "run_shell"}]}
    assert client.post("/api/audit/events", headers=_auth(viewer_key), json=event).status_code == 403
    assert client.post("/api/audit/events", headers=_auth(operator_key), json=event).status_code == 200
    assert client.get("/api/users", headers=_auth(operator_key)).status_code == 403
    assert (
        client.post(
            "/api/users",
            headers=_auth(operator_key),
            json={
                "email": "x@example.com",
                "role": "viewer",
            },
        ).status_code
        == 403
    )
    assert client.get("/api/users", headers=_auth(admin_key)).status_code == 200
    assert (
        client.post(
            "/api/users",
            headers=_auth(admin_key),
            json={
                "email": "owner2@example.com",
                "role": "owner",
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/providers",
            headers=_auth(viewer_key),
            json={
                "name": "blocked",
                "kind": "mock",
            },
        ).status_code
        == 403
    )

    owner_user = client.get("/api/auth/me", headers=_auth(owner)).json()
    assert (
        client.patch(f"/api/users/{owner_user['user_id']}", headers=_auth(owner), json={"role": "viewer"}).status_code
        == 409
    )
    assert client.delete(f"/api/users/{owner_user['user_id']}", headers=_auth(owner)).status_code == 409

    expired = _create_key(
        client,
        owner,
        "expired",
        viewer["id"],
        "viewer",
        expires_at="2020-01-01T00:00:00Z",
    )
    assert client.get("/api/traces", headers=_auth(expired)).status_code == 401

    assert (
        client.patch(f"/api/users/{viewer['id']}", headers=_auth(owner), json={"status": "disabled"}).status_code == 200
    )
    assert client.get("/api/traces", headers=_auth(viewer_key)).status_code == 403
    assert client.get("/api/keys", headers=_auth(operator_key)).status_code == 403
    assert client.post("/api/system/retention/run", headers=_auth(operator_key)).status_code == 403


def test_rbac_workspace_isolation(rbac_client: TestClient):
    client = rbac_client
    owner = client.owner_key  # type: ignore[attr-defined]
    owner_two = _create_user(client, owner, "owner-two@example.com", "owner", workspace_id="ws_two")
    key_two = _create_key(client, owner, "owner-two-key", owner_two["id"], "owner")

    assert (
        client.post(
            "/api/audit/events",
            headers=_auth(owner),
            json={
                "events": [
                    {
                        "session_id": "ses_ws_default",
                        "type": "tool.executed",
                        "target": "tool-a",
                    }
                ]
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/audit/events",
            headers=_auth(key_two),
            json={
                "events": [
                    {
                        "session_id": "ses_ws_two",
                        "type": "tool.executed",
                        "target": "tool-b",
                    }
                ]
            },
        ).status_code
        == 200
    )

    with client.app.state.session_factory() as db:
        db.add(
            Trace(
                id="trc_ws_two",
                workspace_id="ws_two",
                session_id="ses_ws_two_trace",
                requested_model="model-two",
                model="model-two",
                created_at=NOW,
            )
        )
        db.commit()

    default_sessions = {row["id"] for row in client.get("/api/audit/sessions", headers=_auth(owner)).json()["items"]}
    two_sessions = {row["id"] for row in client.get("/api/audit/sessions", headers=_auth(key_two)).json()["items"]}
    assert "ses_ws_default" in default_sessions and "ses_ws_two" not in default_sessions
    assert "ses_ws_two" in two_sessions and "ses_ws_default" not in two_sessions
    assert client.get("/api/audit/sessions/ses_ws_two", headers=_auth(owner)).status_code == 404
    assert client.get("/api/audit/sessions/ses_ws_two", headers=_auth(key_two)).status_code == 200

    default_users = client.get("/api/users", headers=_auth(owner)).json()["items"]
    two_users = client.get("/api/users", headers=_auth(key_two)).json()["items"]
    assert {row["workspace_id"] for row in default_users} == {"ws_default"}
    assert {row["workspace_id"] for row in two_users} == {"ws_two"}

    default_traces = client.get("/api/traces", headers=_auth(owner)).json()["items"]
    two_traces = client.get("/api/traces", headers=_auth(key_two)).json()["items"]
    assert all(row["id"] != "trc_ws_two" for row in default_traces)
    assert any(row["id"] == "trc_ws_two" for row in two_traces)
    assert client.get("/api/traces/trc_ws_two", headers=_auth(owner)).status_code == 404
    assert client.get("/api/traces/trc_ws_two", headers=_auth(key_two)).status_code == 200


def _seed_old_rows(factory) -> None:
    with factory() as db:
        dataset_id = db.scalar(select(EvalDataset.id).limit(1))
        assert dataset_id
        db.add(
            Trace(
                id="trc_old",
                workspace_id="ws_default",
                session_id="ses_old",
                requested_model="old-model",
                model="old-model",
                created_at=OLD,
            )
        )
        db.add(
            Trace(
                id="trc_new",
                workspace_id="ws_default",
                session_id="ses_new",
                requested_model="new-model",
                model="new-model",
                created_at=NOW,
            )
        )
        db.flush()
        db.add(
            AuditSession(
                id="ses_old",
                agent="agent",
                status="active",
                started_at=OLD,
                last_event_at=OLD,
            )
        )
        db.add(
            AuditEvent(
                id="evt_old",
                session_id="ses_old",
                ts=OLD,
                source="agent",
                type="tool.executed",
                detail={"tool": "old"},
                severity="info",
            )
        )
        db.flush()
        db.add(
            AuditFinding(
                id="fnd_old",
                session_id="ses_old",
                event_id="evt_old",
                rule_id="rule",
                title="Old finding",
                severity="high",
                description="old",
                created_at=OLD,
            )
        )
        db.add(
            TraceExport(
                id="tex_old",
                trace_id="trc_old",
                status="sent",
                created_at=OLD,
                sent_at=OLD,
            )
        )
        db.add(
            TraceExport(
                id="tex_pending",
                trace_id="trc_new",
                status="pending",
                created_at=OLD,
            )
        )
        db.add(
            IntegrationRecord(
                id="int_old",
                source="test",
                external_id="old-record",
                trace_id="trc_old",
                created_at=OLD,
            )
        )
        db.add(
            OtlpMetricPoint(
                id="met_old",
                workspace_id="ws_default",
                name="old.metric",
                source_key="old-source-key",
                created_at=OLD,
            )
        )
        db.add(
            NotificationEvent(
                id="nev_old",
                type="trace.error",
                severity="high",
                title="Old event",
                created_at=OLD,
            )
        )
        db.flush()
        db.add(
            NotificationDelivery(
                id="ndl_old",
                event_id="nev_old",
                subscription_id="sub_old",
                created_at=OLD,
            )
        )
        db.add(
            FeishuBitableSync(
                id="nbs_old",
                event_id="nev_old",
                created_at=OLD,
            )
        )
        db.add(
            Job(
                id="job_old",
                kind="eval_run",
                status="succeeded",
                created_at=OLD,
                available_at=OLD,
            )
        )
        db.add(
            EvalRun(
                id="evr_old",
                workspace_id="ws_default",
                dataset_id=dataset_id,
                provider_id="prov_old",
                model="old-model",
                created_at=OLD,
            )
        )
        db.flush()
        db.add(
            EvalResult(
                id="ers_old",
                run_id="evr_old",
                case_id="case-1",
                input="old",
            )
        )
        db.add(
            ProbeRun(
                id="prb_old",
                workspace_id="ws_default",
                suite="old-suite",
                provider_id="prov_old",
                model="old-model",
                created_at=OLD,
            )
        )
        db.flush()
        db.add(
            ProbeResult(
                id="prs_old",
                run_id="prb_old",
                case_id="case-1",
                name="Old probe",
                category="injection",
                prompt="old",
            )
        )
        db.add(
            AssetUsage(
                id="aus_old",
                workspace_id="ws_default",
                asset_id="asset_old",
                version_id="ver_old",
                source_event_type="trace",
                source_event_id="trc_old",
                trace_id="trc_old",
                created_at=OLD,
            )
        )
        db.add(
            SkillEvent(
                id="ske_old",
                workspace_id="ws_default",
                event_stage="selection_finished",
                idempotency_key="retention-old",
                created_at=OLD,
            )
        )
        db.commit()


def test_retention_dry_run_and_sweep(tmp_path: Path):
    settings = _settings(tmp_path, retention_days=30, retention_audit_days=90, retention_job_days=7)
    app = create_app(settings)
    factory = app.state.session_factory
    _seed_old_rows(factory)

    dry = run_retention(factory, settings, dry_run=True, now=NOW, trigger="test")
    assert dry["status"] == "succeeded"
    assert dry["deleted"]["traces"] == 1
    assert dry["deleted"]["audit_events"] == 1
    assert dry["deleted"]["trace_exports"] == 1
    assert dry["deleted"]["jobs"] == 1
    with factory() as db:
        assert db.get(Trace, "trc_old") is not None
        assert db.get(AuditEvent, "evt_old") is not None

    result = run_retention(factory, settings, dry_run=False, now=NOW, trigger="test")
    assert result["deleted"]["traces"] == 1
    with factory() as db:
        assert db.get(Trace, "trc_old") is None
        assert db.get(Trace, "trc_new") is not None
        assert db.get(AuditEvent, "evt_old") is None
        assert db.get(AuditFinding, "fnd_old") is None
        assert db.get(AuditSession, "ses_old") is None
        assert db.get(TraceExport, "tex_old") is None
        assert db.get(TraceExport, "tex_pending") is not None
        assert db.get(IntegrationRecord, "int_old") is None
        assert db.get(OtlpMetricPoint, "met_old") is None
        assert db.get(NotificationEvent, "nev_old") is None
        assert db.get(NotificationDelivery, "ndl_old") is None
        assert db.get(FeishuBitableSync, "nbs_old") is None
        assert db.get(Job, "job_old") is None
        assert db.get(EvalRun, "evr_old") is None
        assert db.get(EvalResult, "ers_old") is None
        assert db.get(ProbeRun, "prb_old") is None
        assert db.get(ProbeResult, "prs_old") is None
        assert db.get(AssetUsage, "aus_old") is None
        assert db.get(SkillEvent, "ske_old") is None
        run = db.get(RetentionRun, result["id"])
        assert run is not None and run.status == "succeeded"
        event = db.scalar(select(AuditEvent).where(AuditEvent.type == "system.retention"))
        assert event is not None
        assert db.scalar(select(func.count()).select_from(RetentionRun)) >= 2


def test_retention_api_and_disabled_mode(tmp_path: Path):
    settings = _settings(tmp_path, retention_enabled=False)
    app = create_app(settings)
    with TestClient(app) as client:
        status = client.get("/api/system/retention").json()
        assert status["enabled"] is False
        assert status["policy_days"]["traces"] == 30
        run = client.post("/api/system/retention/run", params={"dry_run": "true"})
        assert run.status_code == 200
        assert run.json()["dry_run"] is True
        runs = client.get("/api/system/retention/runs").json()["items"]
        assert runs and runs[0]["dry_run"] is True

    rbac_settings = _settings(tmp_path / "rbac", rbac_enabled=True)
    app = create_app(rbac_settings)
    with TestClient(app) as client:
        owner = (tmp_path / "rbac" / "gateway_key.txt").read_text().strip()
        assert client.post("/api/system/retention/run", headers=_auth(owner)).status_code == 200
        viewer = _create_user(client, owner, "retention-viewer@example.com", "viewer")
        viewer_key = _create_key(client, owner, "retention-viewer-key", viewer["id"], "viewer")
        assert client.get("/api/system/retention", headers=_auth(viewer_key)).status_code == 200
        assert client.post("/api/system/retention/run", headers=_auth(viewer_key)).status_code == 403
