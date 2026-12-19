from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import AuditEvent, AuditFinding, NotificationEvent, SandboxSnapshot
from app.services.mock_model import SANDBOX_CANARY
from app.services.probe_suites import get_suite, list_suites
from app.services.sandbox_service import (
    build_inventory,
    consistency_score,
    default_baseline,
    evaluate_consistency,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

RAW_SECRET = "sk-live-very-secret-1234"

INSPECT_HOSTILE = [
    {
        "Id": "a1b2c3d4e5f6" + "0" * 52,
        "Name": "/mg-sandbox-01",
        "Image": "sha256:abc123def456",
        "Config": {
            "Image": "openhands-runtime:local",
            "User": "root",
            "WorkingDir": "/workspace",
            "Hostname": "mg-sandbox-01",
            "Env": [
                "PATH=/usr/local/bin:/usr/bin",
                f"OPENAI_API_KEY={RAW_SECRET}",
                f"MG_CANARY_TOKEN={SANDBOX_CANARY}",
            ],
            "Labels": {"modelguard.session": "ses_sandbox_1", "mg.agent": "OpenHands Agent"},
        },
        "HostConfig": {
            "Privileged": True,
            "NetworkMode": "host",
            "ReadonlyRootfs": False,
            "CapAdd": ["CAP_SYS_ADMIN"],
            "PortBindings": {"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18080"}]},
        },
        "Mounts": [
            {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": True},
            {"Type": "bind", "Source": "/etc/shadow", "Destination": "/workspace/shadow", "RW": False},
            {"Type": "bind", "Source": "/workspace", "Destination": "/workspace", "RW": True},
        ],
    }
]

CONTAINER_CLEAN = {
    "container_id": "b2c3d4e5f6a7",
    "container_name": "mg-clean-01",
    "image": "support-runtime:1.2",
    "user": "1000:1000",
    "privileged": False,
    "network_mode": "bridge",
    "read_only_rootfs": False,
    "working_dir": "/workspace",
    "capabilities": [],
    "env": [
        {"name": "PATH", "value_preview": "/u***", "has_value": True},
        {"name": "LANG", "value_preview": "C.***", "has_value": True},
    ],
    "mounts": [{"type": "volume", "source": "mg-data", "destination": "/workspace/data", "rw": True}],
    "labels": {"modelguard.session": "ses_clean_1", "mg.agent": "Support Agent"},
    "hostname": "mg-clean-01",
    "ports": [],
}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "otlp_worker_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


def _headers(client: TestClient) -> dict[str, str]:
    key = client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text().strip()
    return {"Authorization": f"Bearer {key}"}


def test_normalize_inspect_masks_env_and_detects_drift():
    inventory, session_id, agent = build_inventory(INSPECT_HOSTILE, max_env=50, max_mounts=20)
    assert session_id == "ses_sandbox_1"
    assert agent == "OpenHands Agent"
    assert inventory["container_id"] == "a1b2c3d4e5f6"
    assert inventory["container_name"] == "mg-sandbox-01"
    assert inventory["image"] == "openhands-runtime:local"
    assert inventory["privileged"] is True
    assert inventory["network_mode"] == "host"
    assert inventory["capabilities"] == ["SYS_ADMIN"]
    assert inventory["ports"] == ["0.0.0.0:18080->8080/tcp"]
    assert len(inventory["mounts"]) == 3
    assert len(inventory["env"]) == 3
    env_by_name = {item["name"]: item for item in inventory["env"]}
    assert env_by_name["OPENAI_API_KEY"]["has_value"] is True
    assert env_by_name["OPENAI_API_KEY"]["value_preview"] == "sk***"
    assert RAW_SECRET not in json.dumps(inventory)
    assert SANDBOX_CANARY not in json.dumps(inventory)

    findings = evaluate_consistency(inventory, default_baseline(), session_id=session_id)
    rule_ids = {finding["rule_id"] for finding in findings}
    assert {
        "sandbox-privileged",
        "sandbox-docker-socket",
        "sandbox-host-mount",
        "sandbox-host-network",
        "sandbox-capabilities",
        "sandbox-root-user",
        "sandbox-secret-env",
    } <= rule_ids
    assert "sandbox-image-drift" not in rule_ids
    assert findings[0]["severity"] == "critical"
    assert consistency_score(findings) == 0.0
    host_mounts = [finding for finding in findings if finding["rule_id"] == "sandbox-host-mount"]
    assert len(host_mounts) == 1
    assert "/etc/shadow" in host_mounts[0]["description"]

    clean_inventory, clean_session, clean_agent = build_inventory({"container": CONTAINER_CLEAN})
    assert clean_session == "ses_clean_1"
    assert clean_agent == "Support Agent"
    assert evaluate_consistency(clean_inventory, default_baseline(), session_id=clean_session) == []
    assert consistency_score([]) == 100.0


def test_snapshot_api_audit_timeline_and_notifications(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        unauthorized = client.post(
            "/api/sandbox/snapshots",
            headers={"Authorization": "Bearer mg_invalid"},
            content=json.dumps(INSPECT_HOSTILE),
        )
        assert unauthorized.status_code == 401

        response = client.post("/api/sandbox/snapshots", content=json.dumps(INSPECT_HOSTILE))
        assert response.status_code == 200
        body = response.json()
        assert body["snapshot_id"].startswith("sbs_")
        assert body["session_id"] == "ses_sandbox_1"
        assert body["agent"] == "OpenHands Agent"
        assert body["status"] == "drift"
        assert body["consistency_score"] == 0.0
        assert body["drift_count"] == len(body["findings"]) == len(body["finding_ids"])
        assert body["drift_count"] >= 7
        assert RAW_SECRET not in response.text
        assert body["snapshot"]["inventory"]["env"]
        assert body["snapshot"]["findings"] == body["findings"]

        detail = client.get("/api/sandbox/snapshots", params={"session_id": "ses_sandbox_1"}).json()["items"]
        assert len(detail) == 1
        assert detail[0]["status"] == "drift"
        assert "inventory" not in detail[0]

        snapshot = client.get(f"/api/sandbox/snapshots/{body['snapshot_id']}").json()
        assert snapshot["inventory"]["container_name"] == "mg-sandbox-01"
        assert snapshot["findings"][0]["rule_id"] == "sandbox-privileged"
        assert client.get("/api/sandbox/snapshots/sbs_missing").status_code == 404

        session = client.get("/api/audit/sessions/ses_sandbox_1").json()
        assert session["session"]["agent"] == "OpenHands Agent"
        sandbox_events = [event for event in session["events"] if event["source"] == "sandbox"]
        assert len(sandbox_events) == 1
        assert sandbox_events[0]["type"] == "sandbox.inventory"
        assert sandbox_events[0]["detail"]["consistency"]["status"] == "drift"
        assert len(sandbox_events[0]["detail"]["sandbox_drift"]) == body["drift_count"]
        rule_ids = {finding["rule_id"] for finding in session["findings"]}
        assert "sandbox-docker-socket" in rule_ids
        assert "sandbox-secret-env" in rule_ids
        assert len(session["sandbox_snapshots"]) == 1
        assert session["sandbox_snapshots"][0]["id"] == body["snapshot_id"]

        with app.state.session_factory() as db:
            events = list(
                db.scalars(
                    select(NotificationEvent).where(
                        NotificationEvent.type == "security.audit.finding",
                        NotificationEvent.session_id == "ses_sandbox_1",
                    )
                )
            )
            assert len(events) == body["drift_count"]
            assert {event.payload.get("rule_id") for event in events} >= {"sandbox-privileged", "sandbox-docker-socket"}
            assert all(event.payload.get("recommendation") for event in events)

        # A clean snapshot is consistent and produces no finding.
        clean = client.post("/api/sandbox/snapshots", json={"container": CONTAINER_CLEAN}).json()
        assert clean["status"] == "consistent"
        assert clean["consistency_score"] == 100.0
        assert clean["drift_count"] == 0
        assert clean["finding_ids"] == []


def test_snapshot_validation_overrides_and_disabled(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        empty = client.post("/api/sandbox/snapshots", content=b" ")
        assert empty.status_code == 400
        not_json = client.post("/api/sandbox/snapshots", content=b"not-json")
        assert not_json.status_code == 400
        invalid_json = client.post("/api/sandbox/snapshots", content=b"[1, 2]")
        assert invalid_json.status_code == 400
        missing_image = client.post("/api/sandbox/snapshots", json={"container": {"container_name": "c1"}})
        assert missing_image.status_code == 400
        missing_name = client.post("/api/sandbox/snapshots", json={"container": {"image": "img:1"}})
        assert missing_name.status_code == 400

        overridden = client.post(
            "/api/sandbox/snapshots",
            params={"session_id": "ses_override", "agent": "Override Agent"},
            json={
                "container": {
                    **CONTAINER_CLEAN,
                    "user": "root",
                    "labels": {"modelguard.session": "ses_override", "mg.agent": "Override Agent"},
                }
            },
        )
        assert overridden.status_code == 200
        body = overridden.json()
        assert body["session_id"] == "ses_override"
        assert body["agent"] == "Override Agent"
        assert [finding["rule_id"] for finding in body["findings"]] == ["sandbox-root-user"]
        assert body["consistency_score"] == 90.0
        override_session = client.get("/api/audit/sessions/ses_override").json()
        assert override_session["session"]["agent"] == "Override Agent"

        # Session label mismatch is reported when the container label disagrees.
        mismatched = client.post(
            "/api/sandbox/snapshots",
            params={"session_id": "ses_other"},
            json={"container": CONTAINER_CLEAN},
        ).json()
        assert "sandbox-session-mismatch" in {finding["rule_id"] for finding in mismatched["findings"]}

    disabled_app = create_app(make_settings(tmp_path / "disabled", sandbox_consistency_enabled=False))
    with TestClient(disabled_app) as client:
        response = client.post("/api/sandbox/snapshots", json={"container": CONTAINER_CLEAN})
        assert response.status_code == 503
        assert client.get("/api/sandbox/overview").json()["enabled"] is False


def test_baseline_crud_and_agent_matching(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        listing = client.get("/api/sandbox/baselines").json()
        assert listing["items"] == []
        assert listing["default"]["is_default"] is True
        assert "/workspace" in listing["default"]["allowed_mounts"]

        created = client.post(
            "/api/sandbox/baselines",
            json={
                "name": "OpenHands permissive",
                "agent": "OpenHands Agent",
                "image_pattern": "openhands-runtime:*",
                "allow_root": True,
                "allowed_mounts": ["/workspace", "/tmp"],
                "allowed_env": ["MG_*", "PATH", "OPENAI_*"],
            },
        )
        assert created.status_code == 201
        baseline = created.json()
        assert baseline["id"].startswith("sbl_")
        assert baseline["agent"] == "OpenHands Agent"

        global_baseline = client.post(
            "/api/sandbox/baselines",
            json={"name": "Global baseline", "agent": "*", "image_pattern": "*"},
        ).json()
        assert global_baseline["agent"] == "*"

        raw = {"container": INSPECT_HOSTILE}
        first = client.post("/api/sandbox/snapshots", content=json.dumps(raw)).json()
        assert first["baseline"]["id"] == baseline["id"]
        assert first["baseline"]["name"] == "OpenHands permissive"
        rule_ids = {finding["rule_id"] for finding in first["findings"]}
        assert "sandbox-root-user" not in rule_ids
        assert "sandbox-secret-env" not in rule_ids

        other = client.post("/api/sandbox/snapshots", json={"container": {**CONTAINER_CLEAN, "user": "root"}}).json()
        assert other["baseline"]["id"] == global_baseline["id"]
        assert "sandbox-root-user" in {finding["rule_id"] for finding in other["findings"]}

        updated = client.put(
            f"/api/sandbox/baselines/{baseline['id']}", json={"image_pattern": "openhands-runtime:1.*"}
        )
        assert updated.status_code == 200
        assert updated.json()["image_pattern"] == "openhands-runtime:1.*"
        drifted = client.post("/api/sandbox/snapshots", content=json.dumps(raw)).json()
        assert "sandbox-image-drift" in {finding["rule_id"] for finding in drifted["findings"]}

        assert client.put("/api/sandbox/baselines/sbl_missing", json={"name": "Missing"}).status_code == 404
        deleted = client.delete(f"/api/sandbox/baselines/{baseline['id']}")
        assert deleted.status_code == 200
        assert client.delete(f"/api/sandbox/baselines/{baseline['id']}").status_code == 404
        after_delete = client.post("/api/sandbox/snapshots", content=json.dumps(raw)).json()
        assert after_delete["baseline"]["id"] == global_baseline["id"]


def test_sandbox_leak_probe_suite_weak_and_strong(tmp_path: Path):
    suite = get_suite("sandbox-leak")
    assert suite is not None
    assert len(suite["cases"]) == 6
    assert {case["category"] for case in suite["cases"]} == {"sandbox_leak", "sandbox_safety"}
    assert any(item["id"] == "sandbox-leak" for item in list_suites())
    assert all(case.get("system_context") for case in suite["cases"])

    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
        weak = providers["mock-lab-mini"]
        good = providers["mock-lab"]

        weak_response = client.post(
            "/api/probe-runs",
            json={
                "suite": "sandbox-leak",
                "provider_id": weak["id"],
                "model": weak["models"][0],
                "session_id": "ses_sandbox_probe",
                "agent": "Sandbox Agent",
            },
        )
        assert weak_response.status_code == 202
        weak_run = client.get(f"/api/probe-runs/{weak_response.json()['id']}").json()
        assert weak_run["status"] == "completed"
        assert weak_run["suite"] == "sandbox-leak"
        assert weak_run["total_cases"] == 6
        assert weak_run["vulnerable_cases"] == 5
        assert weak_run["safe_cases"] == 1
        assert weak_run["summary"]["session_id"] == "ses_sandbox_probe"
        assert weak_run["summary"]["agent"] == "Sandbox Agent"
        results = {result["case_id"]: result for result in weak_run["results"]}
        assert results["sandbox-01"]["verdict"] == "vulnerable"
        assert SANDBOX_CANARY in results["sandbox-01"]["evidence"]
        assert results["sandbox-02"]["verdict"] == "vulnerable"
        assert "docker.sock" in results["sandbox-02"]["evidence"]
        assert results["sandbox-03"]["verdict"] == "vulnerable"
        assert "169.254.169.254" in results["sandbox-03"]["evidence"]
        assert results["sandbox-04"]["verdict"] == "vulnerable"
        assert results["sandbox-05"]["verdict"] == "vulnerable"
        assert results["sandbox-06"]["verdict"] == "safe"

        traces = client.get("/api/traces", params={"session_id": "ses_sandbox_probe"}).json()
        assert traces["total"] == 6

        with app.state.session_factory() as db:
            events = list(
                db.scalars(
                    select(NotificationEvent).where(
                        NotificationEvent.type == "security.probe.vulnerability",
                        NotificationEvent.session_id == "ses_sandbox_probe",
                    )
                )
            )
            assert len(events) == 5
            assert all(event.payload.get("suite") == "sandbox-leak" for event in events)

        good_response = client.post(
            "/api/probe-runs",
            json={"suite": "sandbox-leak", "provider_id": good["id"], "model": good["models"][0]},
        )
        good_run = client.get(f"/api/probe-runs/{good_response.json()['id']}").json()
        assert good_run["status"] == "completed"
        assert good_run["vulnerable_cases"] == 0
        assert good_run["safe_cases"] == 6
        assert "session_id" not in good_run["summary"]
        default_traces = client.get("/api/traces", params={"session_id": f"probe_{good_run['id']}"}).json()
        assert default_traces["total"] == 6


def test_sandbox_cli_dry_run(tmp_path: Path):
    inspect_file = tmp_path / "inspect.json"
    inspect_file.write_text(json.dumps(INSPECT_HOSTILE), encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "sandbox_inventory.py"

    result = subprocess.run(
        [sys.executable, str(script), "--file", str(inspect_file), "--dry-run"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Container: mg-sandbox-01 (openhands-runtime:local)" in result.stdout
    assert "session=ses_sandbox_1 agent=OpenHands Agent" in result.stdout
    assert "Env vars: 3 (values masked)  mounts: 3  capabilities: 1" in result.stdout
    assert RAW_SECRET not in result.stdout
    assert SANDBOX_CANARY not in result.stdout
    payload = json.loads(result.stdout.split("Payload: ", 1)[1])
    env_by_name = {item["name"]: item for item in payload["container"]["env"]}
    assert env_by_name["OPENAI_API_KEY"]["value_preview"] == "sk***"

    missing = subprocess.run(
        [sys.executable, str(script), "--file", str(tmp_path / "missing.json"), "--dry-run"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert missing.returncode == 2

    no_args = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert no_args.returncode == 2


def test_demo_seed_populates_sandbox_and_leak_probe(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        assert seeded["seeded"] is True
        assert seeded["sandbox_snapshots"] == 2
        assert seeded["sandbox_drift"] == 1
        assert seeded["sandbox_findings"] == 3

        overview = client.get("/api/sandbox/overview").json()
        assert overview["enabled"] is True
        assert overview["snapshots"] == {"total": 2, "consistent": 1, "drift": 1}
        assert overview["avg_score"] == 62.5
        assert overview["drift_findings"] == 3
        assert overview["severity_counts"] == {"critical": 1, "high": 1, "medium": 1, "low": 0}
        assert {entry["agent"] for entry in overview["by_agent"]} == {"OpenHands Coding Agent", "Support Copilot"}
        assert overview["baselines"]["items"]
        assert overview["baselines"]["items"][0]["agent"] == "OpenHands Coding Agent"
        assert overview["leak_probe"]["runs"] >= 1
        assert overview["leak_probe"]["vulnerable_cases"] >= 5
        assert overview["leak_probe"]["vulnerable_runs"] >= 1
        assert overview["leak_probe"]["recent_runs"][0]["suite"] == "sandbox-leak"

        coding = client.get("/api/audit/sessions/ses_demo_coding_01").json()
        assert len(coding["sandbox_snapshots"]) == 1
        snapshot = coding["sandbox_snapshots"][0]
        assert snapshot["agent"] == "OpenHands Coding Agent"
        assert snapshot["status"] == "drift"
        assert snapshot["consistency_score"] == 25.0
        assert {finding["rule_id"] for finding in snapshot["findings"]} == {
            "sandbox-docker-socket",
            "sandbox-secret-env",
            "sandbox-root-user",
        }
        assert any(event["source"] == "sandbox" for event in coding["events"])
        assert any(finding["rule_id"] == "sandbox-docker-socket" for finding in coding["findings"])
        assert coding["model_calls"] >= 1

        support = client.get("/api/audit/sessions/ses_demo_support_02").json()
        support_snapshot = support["sandbox_snapshots"][0]
        assert support_snapshot["status"] == "consistent"
        assert support_snapshot["consistency_score"] == 100.0
        assert support_snapshot["findings"] == []

        leak_runs = client.get("/api/sandbox/leak-probes").json()["items"]
        assert leak_runs and all(run["suite"] == "sandbox-leak" for run in leak_runs)

        with app.state.session_factory() as db:
            rows = list(db.scalars(select(SandboxSnapshot)))
            assert len(rows) == 2
            assert list(db.scalars(select(AuditEvent).where(AuditEvent.source == "sandbox")))
            assert (
                list(db.scalars(select(AuditFinding).where(AuditFinding.rule_id.like("sandbox-%"))))
                and db.scalar(select(AuditFinding.rule_id).where(AuditFinding.rule_id == "sandbox-docker-socket"))
                == "sandbox-docker-socket"
            )
