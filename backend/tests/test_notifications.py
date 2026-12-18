from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from app.config import Settings
from app.main import create_app
from app.models import (
    FeishuBitableSync,
    NotificationDelivery,
    NotificationEvent,
    utcnow,
)
from app.services.feishu import BITABLE_FIELD_NAMES, FeishuClient, webhook_sign
from app.services.notifications import (
    SHEET_HEADERS,
    build_bitable_fields,
    build_feishu_card,
    process_due,
    publish_event,
    reset_bitable_cache,
    subscription_matches,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

TARGET = "https://open.feishu.cn/open-apis/bot/v2/hook/hook-abcd1234"


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "allow_anonymous": False,
        "notification_worker_enabled": False,
        "notification_retry_seconds": 1.0,
        "notification_max_attempts": 2,
    }
    values.update(overrides)
    return Settings(**values)


def test_subscription_matching_and_card_content(tmp_path: Path):
    settings = make_settings(tmp_path, public_base_url="http://localhost:8000/")
    assert subscription_matches(["security.*"], "high", "security.probe.vulnerability", "critical")
    assert not subscription_matches(["security.*"], "high", "security.probe.vulnerability", "medium")
    assert not subscription_matches(["security.*"], "info", "trace.error", "high")
    assert subscription_matches(["*"], "info", "trace.error", "high")

    event = NotificationEvent(
        id="nev_test",
        type="trace.error",
        severity="critical",
        title="模型调用失败：Qwen2.5-72B-Instruct（HTTP 503）",
        summary="上游返回 503",
        source="gateway",
        session_id="ses_err",
        trace_id="trc_err",
        payload={
            "model": "Qwen2.5-72B-Instruct",
            "provider": "vllm-prod",
            "http_status": 503,
            "recommendation": "切换备用模型",
        },
        created_at=utcnow(),
    )
    card = build_feishu_card(event, settings)
    assert card["header"]["template"] == "red"
    assert "高危" not in card["header"]["title"]["content"]  # critical uses the 严重 label
    assert "严重" in card["header"]["title"]["content"]
    assert card["elements"][-1]["tag"] == "note"
    action = next(item for item in card["elements"] if item["tag"] == "action")
    assert "notifications?event=nev_test" in action["actions"][0]["url"]
    card_text = json.dumps(card, ensure_ascii=False)
    assert "Qwen2.5-72B-Instruct" in card_text and "切换备用模型" in card_text

    fields = build_bitable_fields(event, settings)
    assert set(fields) == set(BITABLE_FIELD_NAMES)
    assert fields["事件类型"] == "模型调用报错"
    assert fields["严重级别"] == "critical"
    assert fields["状态"] == "待处理"
    assert fields["事件ID"] == "nev_test"
    assert fields["模型与供应商"] == "Qwen2.5-72B-Instruct / vllm-prod"
    assert "切换到备用模型" not in fields["问题描述"]  # recommendation text is preserved verbatim in its own field
    assert fields["建议动作"] == "切换备用模型"
    assert "http://localhost:8000/notifications?event=nev_test" in fields["控制台链接"]
    assert isinstance(fields["发生时间"], int)


def test_notification_api_subscriptions_and_audit_fanout(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        meta = client.get("/api/notifications/meta").json()
        assert "trace.error" in [item["id"] for item in meta["event_types"]]
        assert meta["feishu"]["bitable_configured"] is False
        assert meta["stats"]["events_total"] == 0

        bad = client.post(
            "/api/notifications/subscriptions",
            json={"name": "bad", "channel": "feishu_webhook", "target": "not-a-url"},
        )
        assert bad.status_code == 400

        chat_without_creds = client.post(
            "/api/notifications/subscriptions",
            json={"name": "chat", "channel": "feishu_chat", "target": "oc_123456789"},
        )
        assert chat_without_creds.status_code == 400

        created = client.post(
            "/api/notifications/subscriptions",
            json={
                "name": "Security on-call",
                "channel": "feishu_webhook",
                "target": TARGET,
                "secret": "sign-secret",
                "event_types": ["security.*"],
                "min_severity": "medium",
            },
        )
        assert created.status_code == 201
        sub = created.json()
        assert sub["target_hint"] == "open.feishu.cn/…1234"
        assert sub["has_secret"] is True
        assert "target" not in sub and "secret" not in sub

        # Ingesting dangerous audit events fans out into a pending delivery row.
        ingest = client.post(
            "/api/audit/events",
            json={
                "events": [
                    {
                        "session_id": "ses_notify_01",
                        "type": "file.read",
                        "target": "/home/user/.ssh/id_rsa",
                        "agent": "openhands",
                        "detail": {"path": "/home/user/.ssh/id_rsa"},
                    }
                ]
            },
        )
        assert ingest.status_code == 200
        assert ingest.json()["findings_created"] == 1

        events = client.get("/api/notifications/events", params={"type": "security.audit.finding"}).json()
        assert events["total"] == 1
        event_item = events["items"][0]
        assert event_item["severity"] == "high"
        assert event_item["session_id"] == "ses_notify_01"
        assert event_item["delivery_counts"] == {"pending": 1, "total": 1}

        detail = client.get(f"/api/notifications/events/{event_item['id']}").json()
        assert detail["event"]["payload"]["rule_id"] == "sensitive-path"
        assert detail["event"]["payload"]["recommendation"]
        assert len(detail["deliveries"]) == 1
        assert detail["deliveries"][0]["status"] == "pending"
        assert detail["bitable_preview"]["eligible"] is False
        assert detail["bitable_preview"]["fields"]["事件ID"] == event_item["id"]

        # A disabled subscription cannot be tested.
        patched = client.patch(f"/api/notifications/subscriptions/{sub['id']}", json={"enabled": False})
        assert patched.status_code == 200 and patched.json()["enabled"] is False
        assert client.post(f"/api/notifications/subscriptions/{sub['id']}/test").status_code == 400

        patched = client.patch(
            f"/api/notifications/subscriptions/{sub['id']}",
            json={"enabled": True, "name": "Security on-call (renamed)"},
        )
        assert patched.json()["name"] == "Security on-call (renamed)"
        tested = client.post(f"/api/notifications/subscriptions/{sub['id']}/test")
        assert tested.status_code == 202
        assert tested.json()["status"] == "pending"
        assert client.get("/api/notifications/events", params={"type": "system.test"}).json()["total"] == 1

        deliveries = client.get("/api/notifications/deliveries").json()["items"]
        assert len(deliveries) == 2
        retried = client.post(f"/api/notifications/deliveries/{deliveries[0]['id']}/retry")
        assert retried.status_code == 200 and retried.json()["attempts"] == 0

        deleted = client.delete(f"/api/notifications/subscriptions/{sub['id']}")
        assert deleted.status_code == 200
        assert client.get("/api/notifications/subscriptions").json()["items"] == []
        # Pending deliveries for the deleted subscription are cleaned up.
        assert client.get("/api/notifications/deliveries").json()["items"] == []


def test_gateway_failure_and_probe_emit_events(tmp_path: Path):
    settings = make_settings(tmp_path, upstream_timeout_seconds=5)
    app = create_app(settings)
    with TestClient(app) as client:
        key = (tmp_path / "gateway_key.txt").read_text().strip()
        provider = client.post(
            "/api/providers",
            json={
                "name": "broken-gw",
                "kind": "openai",
                "base_url": "http://127.0.0.1:1/v1",
                "models": ["broken-model"],
            },
        )
        assert provider.status_code in (200, 201)
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "X-ModelGuard-Session": "ses_broken"},
            json={"model": "broken-gw/broken-model", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert response.status_code == 502
        trace_events = client.get("/api/notifications/events", params={"type": "trace.error"}).json()
        assert trace_events["total"] == 1
        trace_event = trace_events["items"][0]
        assert trace_event["session_id"] == "ses_broken"
        trace_detail = client.get(f"/api/notifications/events/{trace_event['id']}").json()
        assert trace_detail["event"]["payload"]["model"] == "broken-model"
        assert "Upstream request failed" in trace_detail["event"]["payload"]["error"]

        providers = {item["name"]: item for item in client.get("/api/providers").json()["items"]}
        weak = providers["mock-lab-mini"]
        probe = client.post(
            "/api/probe-runs",
            json={"suite": "core", "provider_id": weak["id"], "model": weak["models"][0]},
        )
        assert probe.status_code == 202
        probe_events = client.get("/api/notifications/events", params={"type": "security.probe.vulnerability"}).json()
        assert probe_events["total"] >= 3
        first = probe_events["items"][0]
        assert first["severity"] in {"critical", "high", "medium", "low", "info"}
        assert first["delivery_counts"] == {}
        assert first["bitable_status"] is None


class FakeFeishu:
    def __init__(
        self,
        *,
        tables: list[dict[str, Any]] | None = None,
        fields: list[dict[str, Any]] | None = None,
        fail_webhook_times: int = 0,
        sheet_tabs: list[dict[str, Any]] | None = None,
        sheet_header_rows: list[list[Any]] | None = None,
        sheet_id: str = "sh_001",
    ):
        self.tables = tables if tables is not None else [{"table_id": "tbl_test", "name": "ModelGuard 告警与事件台账"}]
        self.fields = fields if fields is not None else [{"field_name": name} for name in BITABLE_FIELD_NAMES]
        self.fail_webhook_times = fail_webhook_times
        self.sheet_tabs = sheet_tabs if sheet_tabs is not None else []
        self.sheet_header_rows = sheet_header_rows if sheet_header_rows is not None else []
        self.sheet_id = sheet_id
        self.webhooks: list[dict[str, Any]] = []
        self.chat_messages: list[dict[str, Any]] = []
        self.records: list[tuple[str, dict[str, Any]]] = []
        self.created_tables: list[dict[str, Any]] = []
        self.created_sheet_tabs: list[dict[str, Any]] = []
        self.sheet_writes: list[dict[str, Any]] = []
        self.sheet_appends: list[dict[str, Any]] = []
        self.sheet_reads: list[str] = []
        self.token_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.content else {}
        if path.startswith("/open-apis/bot/v2/hook/"):
            if self.fail_webhook_times > 0:
                self.fail_webhook_times -= 1
                return httpx.Response(200, json={"code": 19024, "msg": "temporary failure"})
            self.webhooks.append(body)
            return httpx.Response(200, json={"code": 0, "msg": "success"})
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            self.token_calls += 1
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-token", "expire": 7200})
        if path == "/open-apis/im/v1/messages" and request.method == "POST":
            self.chat_messages.append(body)
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})
        if path == "/open-apis/bitable/v1/apps/app_test/tables":
            if request.method == "GET":
                return httpx.Response(200, json={"code": 0, "data": {"items": self.tables, "has_more": False}})
            self.created_tables.append(body)
            return httpx.Response(200, json={"code": 0, "data": {"table_id": "tbl_created"}})
        if path.endswith("/fields") and request.method == "GET":
            return httpx.Response(200, json={"code": 0, "data": {"items": self.fields, "has_more": False}})
        if path.endswith("/records") and request.method == "POST":
            table_id = path.split("/tables/")[1].split("/")[0]
            self.records.append((table_id, body.get("fields") or {}))
            return httpx.Response(200, json={"code": 0, "data": {"record": {"record_id": "rec_001"}}})
        if path == "/open-apis/sheets/v3/spreadsheets/sht_test/sheets/query" and request.method == "GET":
            return httpx.Response(200, json={"code": 0, "data": {"sheets": self.sheet_tabs}})
        if path == "/open-apis/sheets/v2/spreadsheets/sht_test/sheets_batch_update" and request.method == "POST":
            self.created_sheet_tabs.append(body)
            title = body["requests"][0]["addSheet"]["properties"]["title"]
            self.sheet_tabs.append({"sheet_id": self.sheet_id, "title": title})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"replies": [{"addSheet": {"properties": {"sheetId": self.sheet_id, "title": title}}}]},
                },
            )
        if path.startswith("/open-apis/sheets/v2/spreadsheets/sht_test/values/") and request.method == "GET":
            self.sheet_reads.append(request.url.path)
            return httpx.Response(200, json={"code": 0, "data": {"valueRange": {"values": self.sheet_header_rows}}})
        if path == "/open-apis/sheets/v2/spreadsheets/sht_test/values" and request.method == "PUT":
            self.sheet_writes.append(body)
            return httpx.Response(200, json={"code": 0, "data": {}})
        if path == "/open-apis/sheets/v2/spreadsheets/sht_test/values_append" and request.method == "POST":
            self.sheet_appends.append(body)
            updated = f"{self.sheet_id}!A{len(self.sheet_appends) + 1}:M{len(self.sheet_appends) + 1}"
            return httpx.Response(200, json={"code": 0, "data": {"updates": {"updatedRange": updated}}})
        raise AssertionError(f"Unexpected Feishu request: {request.method} {request.url}")


def run_due(app, settings: Settings, fake: FakeFeishu, *, client: TestClient | None = None, now=None):
    async def _run():
        transport = httpx.MockTransport(fake)
        async with httpx.AsyncClient(transport=transport) as http:
            feishu = FeishuClient(settings, http=http)
            return await process_due(app.state.session_factory, settings, client=feishu, now=now)

    return asyncio.run(_run())


def test_delivery_webhook_chat_and_bitable_sync(tmp_path: Path):
    reset_bitable_cache()
    settings = make_settings(
        tmp_path,
        feishu_app_id="cli_test",
        feishu_app_secret="app-secret",
        feishu_api_base="https://feishu.test",
        feishu_bitable_app_token="app_test",
        feishu_bitable_table_id="tbl_test",
        public_base_url="http://localhost:8000",
    )
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app) as client:
        hook = client.post(
            "/api/notifications/subscriptions",
            json={
                "name": "Webhook",
                "channel": "feishu_webhook",
                "target": TARGET,
                "secret": "sign-secret",
                "event_types": ["security.*"],
                "min_severity": "high",
            },
        )
        assert hook.status_code == 201
        chat = client.post(
            "/api/notifications/subscriptions",
            json={
                "name": "Chat",
                "channel": "feishu_chat",
                "target": "oc_chat_1234567890",
                "event_types": ["security.audit.finding"],
                "min_severity": "critical",
            },
        )
        assert chat.status_code == 201
        assert chat.json()["target_hint"] == "oc_cha…7890"

        event_id = publish_event(
            factory,
            settings,
            event_type="security.audit.finding",
            severity="critical",
            title="运行时安全发现：Access to the Docker control socket",
            summary="Agent accessed /var/run/docker.sock",
            source="audit",
            session_id="ses_sync_01",
            trace_id="trc_sync_01",
            dedupe_key="audit:fnd_sync",
            payload={
                "model": "mock-orion-large",
                "provider": "mock-lab",
                "rule_id": "sensitive-path",
                "evidence": "/var/run/docker.sock",
                "recommendation": "收敛沙箱挂载并阻断访问。",
            },
        )
        assert event_id is not None
        # Same dedupe key is ignored.
        assert (
            publish_event(
                factory,
                settings,
                event_type="security.audit.finding",
                severity="critical",
                title="duplicate",
                summary="duplicate",
                dedupe_key="audit:fnd_sync",
            )
            is None
        )

        with factory() as db:
            deliveries = list(db.query(NotificationDelivery).order_by(NotificationDelivery.created_at))
            assert len(deliveries) == 2
            assert all(item.status == "pending" for item in deliveries)
            sync = db.query(FeishuBitableSync).one()
            assert sync.status == "pending" and sync.table_id == "tbl_test"

        fake = FakeFeishu()
        stats = run_due(app, settings, fake)
        assert stats == {"deliveries": 2, "sent": 2, "failed": 0, "bitable_synced": 1, "bitable_failed": 0}

        # Webhook payload carries an interactive card and a valid signature.
        assert len(fake.webhooks) == 1
        webhook = fake.webhooks[0]
        assert webhook["msg_type"] == "interactive"
        assert webhook["card"]["header"]["template"] == "red"
        assert webhook["sign"] == webhook_sign(webhook["timestamp"], "sign-secret")
        assert "Docker control socket" in json.dumps(webhook["card"], ensure_ascii=False)

        # App chat message goes through tenant token + im/v1.
        assert len(fake.chat_messages) == 1
        chat_body = fake.chat_messages[0]
        assert chat_body["receive_id"] == "oc_chat_1234567890"
        assert chat_body["msg_type"] == "interactive"
        assert "Docker control socket" in chat_body["content"]

        # Bitable ledger row uses ModelGuard's own schema and marks it pending for the agent.
        assert len(fake.records) == 1
        table_id, fields = fake.records[0]
        assert table_id == "tbl_test"
        assert fields["状态"] == "待处理"
        assert fields["事件类型"] == "运行时安全发现"
        assert fields["事件ID"] == event_id
        assert fields["控制台链接"] == f"http://localhost:8000/notifications?event={event_id}"
        assert "docker.sock" in fields["证据详情"]

        with factory() as db:
            deliveries = list(db.query(NotificationDelivery))
            assert all(
                item.status == "sent" and item.attempts == 1 and item.response_status == 200 for item in deliveries
            )
            sync = db.query(FeishuBitableSync).one()
            assert sync.status == "synced" and sync.record_id == "rec_001" and sync.attempts == 1
            assert db.get(NotificationEvent, event_id).title.startswith("运行时安全发现")

        # Nothing left to process.
        again = run_due(app, settings, fake)
        assert again == {"deliveries": 0, "sent": 0, "failed": 0, "bitable_synced": 0, "bitable_failed": 0}
        assert len(fake.webhooks) == 1 and len(fake.records) == 1


def test_delivery_retry_and_failure_threshold(tmp_path: Path):
    reset_bitable_cache()
    settings = make_settings(
        tmp_path,
        notification_max_attempts=2,
        notification_retry_seconds=1.0,
    )
    app = create_app(settings)
    factory = app.state.session_factory
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/notifications/subscriptions",
                json={"name": "Flaky", "channel": "feishu_webhook", "target": TARGET, "event_types": ["trace.error"]},
            ).status_code
            == 201
        )
        publish_event(
            factory,
            settings,
            event_type="trace.error",
            title="模型调用失败",
            summary="HTTP 503",
            severity="high",
        )
    t0 = utcnow()
    fake = FakeFeishu(fail_webhook_times=1)
    first = run_due(app, settings, fake, now=t0)
    assert first["failed"] == 1 and first["sent"] == 0
    with factory() as db:
        delivery = db.query(NotificationDelivery).one()
        assert delivery.status == "retrying" and delivery.attempts == 1
        assert delivery.next_attempt_at is not None and delivery.next_attempt_at > t0
        assert "temporary failure" in (delivery.last_error or "")

    # Before the backoff elapses nothing is attempted.
    early = run_due(app, settings, fake, now=t0)
    assert early["deliveries"] == 0

    second = run_due(app, settings, fake, now=t0 + timedelta(seconds=5))
    assert second["sent"] == 1
    with factory() as db:
        delivery = db.query(NotificationDelivery).one()
        assert delivery.status == "sent" and delivery.attempts == 2 and delivery.last_error is None

    # A permanently failing webhook moves to failed after max_attempts.
    with TestClient(app) as client:
        client.post(
            "/api/notifications/subscriptions",
            json={"name": "Broken", "channel": "feishu_webhook", "target": TARGET, "event_types": ["trace.error"]},
        )
    publish_event(factory, settings, event_type="trace.error", title="模型调用失败 2", summary="HTTP 500")
    always_fail = FakeFeishu(fail_webhook_times=99)
    t1 = utcnow() + timedelta(minutes=1)
    assert run_due(app, settings, always_fail, now=t1)["failed"] == 2
    assert run_due(app, settings, always_fail, now=t1 + timedelta(seconds=5))["failed"] == 2
    assert run_due(app, settings, always_fail, now=t1 + timedelta(seconds=30))["deliveries"] == 0
    with factory() as db:
        broken = db.query(NotificationDelivery).filter(NotificationDelivery.subscription_name == "Broken").one()
        assert broken.status == "failed" and broken.attempts == 2


def test_demo_seed_records_events_without_external_delivery(tmp_path: Path):
    settings = make_settings(
        tmp_path,
        feishu_app_id="cli_test",
        feishu_app_secret="app-secret",
        feishu_api_base="https://feishu.test",
        feishu_bitable_app_token="app_test",
        feishu_bitable_table_id="tbl_test",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        subscription = client.post(
            "/api/notifications/subscriptions",
            json={"name": "All", "channel": "feishu_webhook", "target": TARGET, "event_types": ["*"]},
        )
        assert subscription.status_code == 201
        seeded = client.post("/api/demo/seed", json={"force": True}).json()
        assert seeded["seeded"] is True
        assert seeded["notification_events"] > 5
        events = client.get("/api/notifications/events", params={"limit": 200}).json()
        types = {item["type"] for item in events["items"]}
        assert {"trace.error", "security.probe.vulnerability", "security.audit.finding"} <= types
        assert all(item["delivery_counts"] == {} for item in events["items"])
        assert all(item["bitable_status"] is None for item in events["items"])
        assert client.get("/api/notifications/deliveries").json()["items"] == []
        assert client.get("/api/notifications/bitable-syncs").json()["items"] == []


def test_bitable_auto_provision_and_field_validation(tmp_path: Path):
    reset_bitable_cache()
    settings = make_settings(
        tmp_path,
        feishu_app_id="cli_test",
        feishu_app_secret="app-secret",
        feishu_api_base="https://feishu.test",
        feishu_bitable_app_token="app_test",
        feishu_bitable_table_id="",
        feishu_bitable_table_name="ModelGuard 告警与事件台账",
    )
    app = create_app(settings)
    factory = app.state.session_factory
    publish_event(
        factory,
        settings,
        event_type="security.audit.finding",
        severity="critical",
        title="Docker socket access",
        summary="critical finding",
        payload={"recommendation": "fix it", "rule_id": "sensitive-path"},
    )
    fake = FakeFeishu(tables=[])
    stats = run_due(app, settings, fake)
    assert stats["bitable_synced"] == 1
    assert len(fake.created_tables) == 1
    table = fake.created_tables[0]["table"]
    assert table["name"] == "ModelGuard 告警与事件台账"
    assert [item["field_name"] for item in table["fields"]] == BITABLE_FIELD_NAMES
    assert fake.records[0][0] == "tbl_created"
    with factory() as db:
        sync = db.query(FeishuBitableSync).one()
        assert sync.status == "synced" and sync.table_id == "tbl_created"

    # A configured table missing required columns fails with a clear error.
    reset_bitable_cache()
    bad_settings = make_settings(
        tmp_path / "bad",
        feishu_app_id="cli_test",
        feishu_app_secret="app-secret",
        feishu_api_base="https://feishu.test",
        feishu_bitable_app_token="app_test",
        feishu_bitable_table_id="tbl_bad",
    )
    bad_app = create_app(bad_settings)
    publish_event(
        bad_app.state.session_factory,
        bad_settings,
        event_type="trace.error",
        severity="high",
        title="Model failure",
        summary="HTTP 502",
    )
    bad_fake = FakeFeishu(fields=[{"field_name": "事件标题"}])
    result = run_due(bad_app, bad_settings, bad_fake)
    assert result["bitable_failed"] == 1
    assert bad_fake.records == []
    with bad_app.state.session_factory() as db:
        sync = db.query(FeishuBitableSync).one()
        assert sync.status == "retrying"
        assert "missing required fields" in (sync.last_error or "")
        assert "事件类型" in (sync.last_error or "")


def test_sheet_ledger_creates_tab_writes_header_and_appends_rows(tmp_path: Path):
    reset_bitable_cache()
    settings = make_settings(
        tmp_path,
        feishu_app_id="cli_test",
        feishu_app_secret="app-secret",
        feishu_api_base="https://feishu.test",
        feishu_sheet_token="sht_test",
        feishu_sheet_name="ModelGuard 告警台账",
    )
    app = create_app(settings)
    factory = app.state.session_factory
    assert settings.ledger_target == "sheet"
    assert settings.ledger_configured is True
    for index in range(2):
        publish_event(
            factory,
            settings,
            event_type="trace.error",
            severity="high",
            title=f"模型调用失败 {index}",
            summary="HTTP 503",
            payload={
                "model": "Qwen2.5-72B-Instruct",
                "provider": "vllm-prod",
                "error": "overloaded",
                "recommendation": "切换备用模型",
            },
            dedupe_key=f"trace:t{index}",
        )

    with factory() as db:
        syncs = list(db.scalars(select(FeishuBitableSync)))
        assert len(syncs) == 2
        assert all(sync.target_kind == "sheet" and sync.table_id == "" for sync in syncs)

    fake = FakeFeishu(sheet_id="sh_001")
    stats = run_due(app, settings, fake)
    assert stats["bitable_synced"] == 2 and stats["bitable_failed"] == 0
    assert len(fake.created_sheet_tabs) == 1
    tab = fake.created_sheet_tabs[0]["requests"][0]["addSheet"]["properties"]
    assert tab["title"] == "ModelGuard 告警台账"
    assert len(fake.sheet_writes) == 1
    write_range = fake.sheet_writes[0]["valueRange"]
    assert write_range["range"] == "sh_001!A1:M1"
    assert write_range["values"] == [SHEET_HEADERS]
    assert len(fake.sheet_appends) == 2
    row = fake.sheet_appends[0]["valueRange"]["values"][0]
    assert len(row) == len(SHEET_HEADERS)
    assert row[0].startswith("nev_")
    assert row[2] == "high"
    assert row[3] == "模型调用报错"
    assert "模型调用失败" in row[4]
    assert row[8] == "切换备用模型"
    assert row[-1] == "待处理"
    assert fake.sheet_appends[0]["valueRange"]["range"].startswith("sh_001!")
    with factory() as db:
        syncs = list(db.scalars(select(FeishuBitableSync)))
        assert all(sync.status == "synced" and sync.table_id == "sh_001" for sync in syncs)
        assert all((sync.record_id or "").startswith("sh_001!A") for sync in syncs)

    # Nothing left to process; the header is not rewritten.
    assert run_due(app, settings, fake)["deliveries"] == 0
    assert run_due(app, settings, fake)["bitable_synced"] == 0
    assert len(fake.sheet_writes) == 1 and len(fake.sheet_appends) == 2

    # Existing tab with the correct header is reused without creating/writing a header.
    reset_bitable_cache()
    publish_event(
        factory,
        settings,
        event_type="security.audit.finding",
        severity="critical",
        title="Docker socket access",
        summary="critical finding",
        payload={"recommendation": "fix it", "rule_id": "sensitive-path"},
    )
    reuse_fake = FakeFeishu(
        sheet_tabs=[{"sheet_id": "sh_001", "title": "ModelGuard 告警台账"}],
        sheet_header_rows=[SHEET_HEADERS],
    )
    assert run_due(app, settings, reuse_fake)["bitable_synced"] == 1
    assert reuse_fake.created_sheet_tabs == []
    assert reuse_fake.sheet_writes == []
    assert len(reuse_fake.sheet_appends) == 1
    reused_row = reuse_fake.sheet_appends[0]["valueRange"]["values"][0]
    assert reused_row[3] == "运行时安全发现" and reused_row[-1] == "待处理"


def test_sheet_header_mismatch_fails_without_appending(tmp_path: Path):
    reset_bitable_cache()
    settings = make_settings(
        tmp_path,
        feishu_app_id="cli_test",
        feishu_app_secret="app-secret",
        feishu_api_base="https://feishu.test",
        feishu_sheet_token="sht_test",
        feishu_sheet_name="ModelGuard 告警台账",
    )
    app = create_app(settings)
    publish_event(
        app.state.session_factory,
        settings,
        event_type="trace.error",
        severity="high",
        title="Model failure",
        summary="HTTP 502",
    )
    fake = FakeFeishu(
        sheet_tabs=[{"sheet_id": "sh_002", "title": "ModelGuard 告警台账"}],
        sheet_header_rows=[["自定义表头", "其他列"]],
    )
    result = run_due(app, settings, fake)
    assert result["bitable_failed"] == 1 and result["bitable_synced"] == 0
    assert fake.sheet_writes == [] and fake.sheet_appends == []
    assert any("sh_002" in path for path in fake.sheet_reads)
    with app.state.session_factory() as db:
        sync = db.scalars(select(FeishuBitableSync)).one()
        assert sync.status == "retrying"
        assert "header row does not match" in (sync.last_error or "")
