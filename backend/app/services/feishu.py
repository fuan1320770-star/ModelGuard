"""Minimal Feishu Open API client used by notifications and the Bitable ledger sink.

Only the endpoints ModelGuard needs are implemented: tenant token, custom-bot
webhook, app chat message, and Bitable table/field/record operations. The
authentication model matches the local feishu-bitable skill (tenant access
token from a self-built app), so the same Feishu app credentials can be reused.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from ..config import Settings

TOKEN_ERROR_CODES = {"99991661", "99991663", "99991668"}

# Standard Bitable field types: 1 = text, 3 = single select, 5 = date (ms timestamp).
BITABLE_FIELDS: list[dict[str, Any]] = [
    {"field_name": "事件标题", "type": 1},
    {
        "field_name": "事件类型",
        "type": 3,
        "property": {
            "options": [
                {"name": "模型调用报错"},
                {"name": "安全探针漏洞"},
                {"name": "运行时安全发现"},
                {"name": "测试通知"},
            ]
        },
    },
    {
        "field_name": "严重级别",
        "type": 3,
        "property": {
            "options": [
                {"name": "critical"},
                {"name": "high"},
                {"name": "medium"},
                {"name": "low"},
                {"name": "info"},
            ]
        },
    },
    {
        "field_name": "状态",
        "type": 3,
        "property": {
            "options": [
                {"name": "待处理"},
                {"name": "处理中"},
                {"name": "已解决"},
                {"name": "已忽略"},
            ]
        },
    },
    {"field_name": "问题描述", "type": 1},
    {"field_name": "建议动作", "type": 1},
    {"field_name": "证据详情", "type": 1},
    {"field_name": "模型与供应商", "type": 1},
    {"field_name": "关联对象", "type": 1},
    {"field_name": "事件ID", "type": 1},
    {"field_name": "指纹", "type": 1},
    {"field_name": "控制台链接", "type": 1},
    {"field_name": "发生时间", "type": 5},
]
BITABLE_FIELD_NAMES = [item["field_name"] for item in BITABLE_FIELDS]


class FeishuError(RuntimeError):
    """A Feishu API call failed or returned a non-zero business code."""


def webhook_sign(timestamp: str, secret: str) -> str:
    """Signature required by Feishu custom bots when signing is enabled."""
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def mask_target(channel: str, target: str) -> str:
    if channel == "feishu_webhook":
        parsed = urlparse(target)
        tail = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        suffix = tail[-4:] if len(tail) > 4 else tail
        host = parsed.hostname or "webhook"
        return f"{host}/…{suffix}" if suffix else host
    if len(target) <= 10:
        return f"{target[:4]}…" if len(target) > 4 else "…"
    return f"{target[:6]}…{target[-4:]}"


def _parse_json(response: httpx.Response, what: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code >= 400:
        raise FeishuError(f"{what} failed with HTTP {response.status_code}: {response.text[:300]}")
    if not isinstance(data, dict):
        raise FeishuError(f"{what} returned a non-JSON response")
    return data


class FeishuClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.settings = settings
        self.base = settings.feishu_api_base.rstrip("/")
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(timeout=settings.feishu_timeout_seconds)
        self._token: str | None = None
        self._token_expires_at = 0.0

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    async def _tenant_token(self, *, force_refresh: bool = False) -> str:
        if not self.settings.feishu_credentials_ready:
            raise FeishuError(
                "Feishu app credentials are not configured (MODELGUARD_FEISHU_APP_ID / MODELGUARD_FEISHU_APP_SECRET)."
            )
        now = time.monotonic()
        if not force_refresh and self._token and now < self._token_expires_at:
            return self._token
        response = await self.http.post(
            f"{self.base}/open-apis/auth/v3/tenant_access_token/internal",
            json={
                "app_id": self.settings.feishu_app_id.strip(),
                "app_secret": self.settings.feishu_app_secret.strip(),
            },
        )
        data = _parse_json(response, "Feishu tenant token")
        token = data.get("tenant_access_token")
        if data.get("code") != 0 or not token:
            raise FeishuError(f"Feishu tenant token failed: code={data.get('code')} msg={data.get('msg')}")
        self._token = str(token)
        self._token_expires_at = now + max(60, int(data.get("expire") or 7200) - 60)
        return self._token

    async def _authed_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None,
        what: str,
    ) -> dict[str, Any]:
        for attempt in range(2):
            token = await self._tenant_token(force_refresh=attempt > 0)
            response = await self.http.request(
                method,
                f"{self.base}{path}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            data = _parse_json(response, what)
            code = data.get("code", 0)
            if code == 0:
                return data
            if str(code) in TOKEN_ERROR_CODES and attempt == 0:
                continue
            raise FeishuError(f"{what} failed: code={code} msg={data.get('msg')}")
        raise FeishuError(f"{what} failed: tenant token was rejected")

    async def send_webhook(self, target_url: str, secret: str | None, card: dict[str, Any]) -> int:
        body: dict[str, Any] = {"msg_type": "interactive", "card": card}
        if secret:
            timestamp = str(int(time.time()))
            body["timestamp"] = timestamp
            body["sign"] = webhook_sign(timestamp, secret)
        response = await self.http.post(target_url, json=body)
        data = _parse_json(response, "Feishu webhook")
        code = data.get("code", data.get("StatusCode", 0))
        if code != 0:
            raise FeishuError(f"Feishu webhook failed: code={code} msg={data.get('msg') or data.get('StatusMessage')}")
        return response.status_code

    async def send_chat_card(self, chat_id: str, card: dict[str, Any]) -> int:
        await self._authed_json(
            "POST",
            "/open-apis/im/v1/messages?receive_id_type=chat_id",
            body={
                "receive_id": chat_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
            what="Feishu chat message",
        )
        return 200

    async def create_bitable_record(self, app_token: str, table_id: str, fields: dict[str, Any]) -> str:
        data = await self._authed_json(
            "POST",
            f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            body={"fields": fields},
            what="Feishu Bitable record creation",
        )
        record = (data.get("data") or {}).get("record") or {}
        record_id = record.get("record_id")
        if not record_id:
            raise FeishuError("Feishu Bitable record creation returned no record_id")
        return str(record_id)

    async def list_bitable_tables(self, app_token: str) -> list[dict[str, Any]]:
        data = await self._authed_json(
            "GET",
            f"/open-apis/bitable/v1/apps/{app_token}/tables?page_size=100",
            body=None,
            what="Feishu Bitable table listing",
        )
        return list((data.get("data") or {}).get("items") or [])

    async def create_bitable_table(self, app_token: str, name: str, fields: list[dict[str, Any]]) -> str:
        data = await self._authed_json(
            "POST",
            f"/open-apis/bitable/v1/apps/{app_token}/tables",
            body={"table": {"name": name, "default_view_name": "全部事件", "fields": fields}},
            what="Feishu Bitable table creation",
        )
        payload = data.get("data") or {}
        table_id = payload.get("table_id") or (payload.get("table") or {}).get("table_id")
        if not table_id:
            raise FeishuError("Feishu Bitable table creation returned no table_id")
        return str(table_id)

    async def list_bitable_fields(self, app_token: str, table_id: str) -> list[dict[str, Any]]:
        data = await self._authed_json(
            "GET",
            f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields?page_size=100",
            body=None,
            what="Feishu Bitable field listing",
        )
        return list((data.get("data") or {}).get("items") or [])

    # --- Feishu Sheets (spreadsheet token from a wiki node of type "sheet") ---

    async def list_spreadsheet_sheets(self, spreadsheet_token: str) -> list[dict[str, Any]]:
        data = await self._authed_json(
            "GET",
            f"/open-apis/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query",
            body=None,
            what="Feishu Sheets tab listing",
        )
        return list((data.get("data") or {}).get("sheets") or [])

    async def create_spreadsheet_sheet(self, spreadsheet_token: str, title: str) -> str:
        data = await self._authed_json(
            "POST",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/sheets_batch_update",
            body={"requests": [{"addSheet": {"properties": {"title": title}}}]},
            what="Feishu Sheets tab creation",
        )
        for reply in (data.get("data") or {}).get("replies") or []:
            properties = ((reply or {}).get("addSheet") or {}).get("properties") or {}
            sheet_id = properties.get("sheetId") or properties.get("sheet_id")
            if sheet_id:
                return str(sheet_id)
        raise FeishuError("Feishu Sheets tab creation returned no sheetId")

    async def read_sheet_values(self, spreadsheet_token: str, cell_range: str) -> list[list[Any]]:
        data = await self._authed_json(
            "GET",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values/{quote(cell_range, safe='')}",
            body=None,
            what="Feishu Sheets read",
        )
        values = ((data.get("data") or {}).get("valueRange") or {}).get("values") or []
        return [row if isinstance(row, list) else [row] for row in values]

    async def write_sheet_values(self, spreadsheet_token: str, cell_range: str, values: list[list[Any]]) -> None:
        await self._authed_json(
            "PUT",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values",
            body={"valueRange": {"range": cell_range, "values": values}},
            what="Feishu Sheets write",
        )

    async def append_sheet_values(self, spreadsheet_token: str, sheet_id: str, values: list[list[Any]]) -> str:
        data = await self._authed_json(
            "POST",
            f"/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values_append"
            "?insertDataOption=INSERT_ROWS&valueInputOption=USER_ENTERED",
            body={"valueRange": {"range": f"{sheet_id}!A1", "values": values}},
            what="Feishu Sheets append",
        )
        updates = (data.get("data") or {}).get("updates") or {}
        return str(updates.get("updatedRange") or "")
