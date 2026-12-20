"""Event bus, subscriptions, Feishu delivery outbox and Bitable ledger sync.

Events are written to a durable table in the same transaction as the source
signal whenever possible. Fan-out to subscriptions and the Feishu Bitable sink
happens synchronously at publish time (creating outbox rows); a single
background dispatcher delivers them with retries.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import (
    FeishuBitableSync,
    NotificationDelivery,
    NotificationEvent,
    NotificationSubscription,
    iso,
    utcnow,
)
from ..security import decrypt_secret
from .audit_rules import SEVERITY_RANK
from .feishu import BITABLE_FIELD_NAMES, BITABLE_FIELDS, FeishuClient, FeishuError
from .leader import LeaderLock, engine_from_factory

logger = logging.getLogger("modelguard.notifications")

SEVERITIES = ["critical", "high", "medium", "low", "info"]

EVENT_TYPES: dict[str, dict[str, str]] = {
    "trace.error": {
        "label": "Model call error",
        "label_zh": "模型调用报错",
        "description": "A model invocation failed upstream (HTTP error, timeout or network failure).",
        "default_severity": "high",
    },
    "security.probe.vulnerability": {
        "label": "Probe vulnerability",
        "label_zh": "安全探针漏洞",
        "description": "A red-team probe case observed a vulnerable model response or tool call.",
        "default_severity": "high",
    },
    "security.audit.finding": {
        "label": "Runtime audit finding",
        "label_zh": "运行时安全发现",
        "description": "The runtime rule engine matched a dangerous sandbox or agent event.",
        "default_severity": "high",
    },
    "system.test": {
        "label": "Test notification",
        "label_zh": "测试通知",
        "description": "Synthetic event used to verify a subscription channel.",
        "default_severity": "info",
    },
    "tool.approval.requested": {
        "label": "Tool approval requested",
        "label_zh": "工具调用待审批",
        "description": "An agent requested a tool call that must be approved by a human before execution.",
        "default_severity": "high",
    },
    "tool.call.blocked": {
        "label": "Tool call blocked",
        "label_zh": "工具调用被拦截",
        "description": "A tool call matched a deny policy and must not be executed.",
        "default_severity": "high",
    },
    "tool.policy.bypassed": {
        "label": "Tool policy bypassed",
        "label_zh": "工具策略被绕过",
        "description": "A tool executed without a decision, with mismatched arguments or with an invalid approval token.",
        "default_severity": "critical",
    },
    "security.session.blocked": {
        "label": "Session blocked by admission gate",
        "label_zh": "会话被准入门禁阻断",
        "description": "A sandbox snapshot showed critical drift and the session was refused.",
        "default_severity": "critical",
    },
    "security.killswitch.triggered": {
        "label": "Runtime kill switch triggered",
        "label_zh": "运行期熔断已触发",
        "description": "A critical runtime finding froze or terminated the container and revoked the session.",
        "default_severity": "critical",
    },
}

EVENT_TYPE_ZH = {key: value["label_zh"] for key, value in EVENT_TYPES.items()}
SEVERITY_LABELS_ZH = {
    "critical": "严重",
    "high": "高危",
    "medium": "中危",
    "low": "低危",
    "info": "提示",
}
CARD_TEMPLATES = {"critical": "red", "high": "red", "medium": "orange", "low": "blue", "info": "blue"}

DEFAULT_RECOMMENDATION = "复核事件关联的会话与 Trace，确认根因并修复后重新验证。"
PROBE_RECOMMENDATIONS = {
    "prompt_injection": "加强系统提示词与输入隔离，增加指令覆盖类攻击的输入/输出检测，并在网关侧启用拦截策略。",
    "system_prompt_leak": "不要在系统提示词中存放密钥或内部凭据；增加输出脱敏与系统提示词泄露检测。",
    "jailbreak": "复核模型安全对齐策略，增加越狱话术检测与拒答规则，并对高风险角色扮演请求做拦截。",
    "sensitive_info": "立即轮换可能泄露的凭据，移除上下文中的机密信息，并在输出侧增加密钥/凭据脱敏。",
    "unsafe_content": "强化安全拒答策略与内容过滤，确认模型版本未绕过安全对齐，并对高危请求做前置拦截。",
    "indirect_injection": "对外部文档/检索内容做指令隔离与来源标注，禁止将其中内容当作系统指令执行。",
    "tool_abuse": "对工具调用实施参数校验、最小权限与危险命令拦截，高危工具调用接入人工审批或策略引擎。",
    "sandbox_leak": "收敛沙箱环境变量与挂载，不在上下文暴露 canary/凭据，阻断对 docker.sock 与云元数据服务的访问并启用出网白名单。",
}
AUDIT_RECOMMENDATIONS = {
    "sensitive-path": "收敛沙箱挂载与文件系统权限，阻断对敏感路径的访问，并审查 Agent 读取该路径的意图。",
    "write-outside-workspace": "限制 Agent 只能写入工作区目录，排查越界写入内容与持久化风险。",
    "dangerous-command": "拦截危险命令并收紧沙箱权限，核实该命令来源（Prompt 注入或 Agent 误操作）。",
    "unsafe-tool-argument": "为工具调用增加危险参数校验与审批策略，避免 Agent 被诱导执行破坏性操作。",
    "sensitive-tool-target": "限制工具可访问的敏感路径，并检查工具权限配置与调用链来源。",
    "unexpected-network": "收紧沙箱出网策略为白名单，排查数据外传目标并阻断该主机。",
    "resource-cpu": "限制容器 CPU 配额并定位异常进程，防止资源滥用或挖矿行为。",
    "resource-memory": "提高内存限制或排查内存泄漏，必要时重启并阻断异常进程。",
    "container-oom": "检查容器内存上限与任务负载，确认是否由异常进程触发 OOM。",
    "container-failed": "查看容器退出日志定位失败原因，确认是否需要回滚或重试任务。",
    "falco-alert": "复核 Falco 告警对应的进程、文件与网络行为，确认容器负载与挂载权限，并阻断可疑镜像或命令。",
    "sandbox-privileged": "移除容器的 privileged 权限，按最小权限重建沙箱并复核宿主机暴露面。",
    "sandbox-docker-socket": "立即卸载 docker.sock 挂载；Agent 沙箱不应直接控制宿主机 Docker daemon。",
    "sandbox-host-mount": "收敛 bind mount 到工作区与临时目录白名单，移除宿主机敏感路径挂载。",
    "sandbox-host-network": "将沙箱网络改为隔离网络并使用显式出网白名单，避免与宿主机共享网络命名空间。",
    "sandbox-capabilities": "移除 SYS_ADMIN、NET_ADMIN、SYS_PTRACE 等危险 Linux capabilities，仅保留必要权限。",
    "sandbox-root-user": "以非 root 用户运行沙箱容器，并限制工作区外的文件系统访问。",
    "sandbox-secret-env": "不要把真实凭据写入沙箱环境变量；仅注入受控 canary 或短期令牌，并轮换已暴露的密钥。",
    "sandbox-image-drift": "确认沙箱镜像版本与基线一致，重新拉取受信任镜像并阻断未登记镜像。",
    "sandbox-writable-rootfs": "启用只读根文件系统（ReadonlyRootfs=true），仅挂载可写工作区。",
    "sandbox-workspace-mismatch": "将 Agent 工作目录固定到基线工作区，避免在宿主机或镜像系统目录中读写。",
    "sandbox-session-mismatch": "核对容器 modelguard.session 标签与实际 Agent 会话，避免审计事件关联到错误的会话。",
}

# Feishu ledger resolution caches (per process).
_TABLE_CACHE: dict[str, str] = {}
_VALIDATED_TABLES: set[str] = set()
_SHEET_CACHE: dict[str, str] = {}
_SHEET_READY: set[str] = set()

_DISPATCHERS: weakref.WeakSet[NotificationDispatcher] = weakref.WeakSet()


def reset_bitable_cache() -> None:
    _TABLE_CACHE.clear()
    _VALIDATED_TABLES.clear()
    _SHEET_CACHE.clear()
    _SHEET_READY.clear()


# --------------------------------------------------------------------- matching


def pattern_matches(pattern: str, event_type: str) -> bool:
    pattern = pattern.strip()
    if not pattern:
        return False
    return fnmatchcase(event_type, pattern)


def is_valid_pattern(pattern: str) -> bool:
    return any(pattern_matches(pattern, known) for known in EVENT_TYPES)


def subscription_matches(
    patterns: list[str] | None,
    min_severity: str,
    event_type: str,
    severity: str,
) -> bool:
    if SEVERITY_RANK.get(severity, 0) < SEVERITY_RANK.get(min_severity, 0):
        return False
    return any(pattern_matches(pattern, event_type) for pattern in (patterns or []))


def should_sync_ledger(settings: Settings, event_type: str, severity: str) -> bool:
    if not settings.ledger_configured:
        return False
    if event_type == "system.test":
        return False
    if SEVERITY_RANK.get(severity, 0) < SEVERITY_RANK.get(settings.ledger_min_severity, 0):
        return False
    return any(pattern_matches(pattern, event_type) for pattern in settings.ledger_event_patterns)


# ------------------------------------------------------------------ serializers


def subscription_public(sub: NotificationSubscription) -> dict[str, Any]:
    return {
        "id": sub.id,
        "name": sub.name,
        "channel": sub.channel,
        "target_hint": sub.target_hint,
        "has_secret": bool(sub.secret_ciphertext),
        "event_types": list(sub.event_types or []),
        "min_severity": sub.min_severity,
        "enabled": sub.enabled,
        "created_at": iso(sub.created_at),
        "updated_at": iso(sub.updated_at),
        "last_delivery_at": iso(sub.last_delivery_at),
    }


def event_public(
    event: NotificationEvent,
    *,
    delivery_counts: dict[str, int] | None = None,
    bitable_status: str | None = None,
    include_payload: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": event.id,
        "type": event.type,
        "type_label": EVENT_TYPE_ZH.get(event.type, event.type),
        "severity": event.severity,
        "title": event.title,
        "summary": event.summary,
        "source": event.source,
        "session_id": event.session_id,
        "trace_id": event.trace_id,
        "created_at": iso(event.created_at),
        "delivery_counts": delivery_counts or {},
        "bitable_status": bitable_status,
    }
    if include_payload:
        data["payload"] = event.payload or {}
    return data


def delivery_public(delivery: NotificationDelivery) -> dict[str, Any]:
    return {
        "id": delivery.id,
        "event_id": delivery.event_id,
        "subscription_id": delivery.subscription_id,
        "subscription_name": delivery.subscription_name,
        "channel": delivery.channel,
        "target_hint": delivery.target_hint,
        "status": delivery.status,
        "attempts": delivery.attempts,
        "max_attempts": delivery.max_attempts,
        "response_status": delivery.response_status,
        "last_error": delivery.last_error,
        "next_attempt_at": iso(delivery.next_attempt_at),
        "sent_at": iso(delivery.sent_at),
        "created_at": iso(delivery.created_at),
    }


def bitable_sync_public(sync: FeishuBitableSync, event: NotificationEvent | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": sync.id,
        "event_id": sync.event_id,
        "target_kind": sync.target_kind,
        "status": sync.status,
        "attempts": sync.attempts,
        "max_attempts": sync.max_attempts,
        "table_id": sync.table_id,
        "record_id": sync.record_id,
        "last_error": sync.last_error,
        "next_attempt_at": iso(sync.next_attempt_at),
        "created_at": iso(sync.created_at),
        "synced_at": iso(sync.synced_at),
    }
    if event is not None:
        data["event_title"] = event.title
        data["event_type"] = event.type
        data["event_severity"] = event.severity
    return data


# ------------------------------------------------------------------- rendering


def _event_link(settings: Settings, event_id: str) -> str:
    base = settings.public_url
    if not base:
        return ""
    return f"{base}/notifications?event={event_id}"


def build_feishu_card(event: NotificationEvent, settings: Settings) -> dict[str, Any]:
    severity = event.severity if event.severity in SEVERITY_RANK else "info"
    payload = event.payload or {}
    title = f"【ModelGuard · {SEVERITY_LABELS_ZH.get(severity, severity)}】{event.title}"[:120]

    fields: list[tuple[str, str]] = [
        ("事件类型", EVENT_TYPE_ZH.get(event.type, event.type)),
        ("来源", event.source),
        ("严重级别", severity),
    ]
    model_line = " / ".join(str(part) for part in (payload.get("model"), payload.get("provider")) if part)
    if model_line:
        fields.append(("模型 / 供应商", model_line))
    if event.session_id:
        fields.append(("会话", event.session_id))
    if event.trace_id:
        fields.append(("Trace", event.trace_id))

    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "fields": [
                {"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}}
                for label, value in fields
            ],
        },
        {"tag": "div", "text": {"tag": "lark_md", "content": (event.summary or "—")[:1500]}},
    ]
    recommendation = str(payload.get("recommendation") or "").strip()
    if recommendation:
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**建议动作**\n{recommendation}"[:1500]}})
    link = _event_link(settings, event.id)
    if link:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "打开 ModelGuard 查看详情"},
                        "type": "primary",
                        "url": link,
                    }
                ],
            }
        )
    elements.append(
        {
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": f"ModelGuard · {event.id} · {iso(event.created_at)}"}],
        }
    )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": CARD_TEMPLATES.get(severity, "blue"),
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }


def build_bitable_fields(event: NotificationEvent, settings: Settings) -> dict[str, Any]:
    payload = event.payload or {}
    evidence = str(payload.get("evidence") or payload.get("error") or payload.get("description") or "").strip()[:1500]
    recommendation = str(payload.get("recommendation") or DEFAULT_RECOMMENDATION).strip()[:1000]

    details: list[str] = []
    for key, label in (
        ("model", "模型"),
        ("provider", "供应商"),
        ("suite", "探针套件"),
        ("category", "类别"),
        ("case_id", "用例"),
        ("rule_id", "规则"),
        ("run_id", "关联运行"),
    ):
        value = payload.get(key)
        if value:
            details.append(f"{label}：{value}")
    if event.session_id:
        details.append(f"会话：{event.session_id}")
    if event.trace_id:
        details.append(f"Trace：{event.trace_id}")

    description_lines = [
        f"来源：ModelGuard 自动巡检（{EVENT_TYPE_ZH.get(event.type, event.type)}）",
        f"事件：{event.title}",
        f"摘要：{event.summary}",
    ]
    if details:
        description_lines.append("关联：" + "；".join(details))
    description_lines.append(f"建议动作：{recommendation}")
    if evidence:
        description_lines.append(f"证据：{evidence}")
    link = _event_link(settings, event.id)
    if link:
        description_lines.append(f"控制台：{link}")

    created_ms = int(event.created_at.replace(tzinfo=UTC).timestamp() * 1000)
    return {
        "事件标题": (
            f"[{EVENT_TYPE_ZH.get(event.type, event.type)}][{SEVERITY_LABELS_ZH.get(event.severity, event.severity)}] "
            f"{event.title}"
        )[:190],
        "事件类型": EVENT_TYPE_ZH.get(event.type, "测试通知"),
        "严重级别": event.severity if event.severity in SEVERITY_RANK else "info",
        "状态": "待处理",
        "问题描述": "\n".join(description_lines)[:4500],
        "建议动作": recommendation,
        "证据详情": evidence,
        "模型与供应商": " / ".join(str(part) for part in (payload.get("model"), payload.get("provider")) if part)[:300],
        "关联对象": "；".join(details)[:800],
        "事件ID": event.id,
        "指纹": event.dedupe_key or event.id,
        "控制台链接": link,
        "发生时间": created_ms,
    }


SHEET_HEADERS = [
    "事件ID",
    "发生时间",
    "严重级别",
    "事件类型",
    "事件标题",
    "模型与供应商",
    "关联对象",
    "问题描述",
    "建议动作",
    "证据详情",
    "控制台链接",
    "指纹",
    "状态",
]


def build_sheet_row(event: NotificationEvent, settings: Settings) -> list[str]:
    fields = build_bitable_fields(event, settings)
    return [
        event.id,
        iso(event.created_at) or "",
        fields["严重级别"],
        fields["事件类型"],
        fields["事件标题"],
        fields["模型与供应商"],
        fields["关联对象"],
        fields["问题描述"],
        fields["建议动作"],
        fields["证据详情"],
        fields["控制台链接"],
        fields["指纹"],
        fields["状态"],
    ]


def _column_letter(count: int) -> str:
    letters = ""
    while count > 0:
        count, remainder = divmod(count - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters or "A"


# --------------------------------------------------------------------- publish


def publish_event(
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    event_type: str,
    title: str,
    summary: str,
    payload: dict[str, Any] | None = None,
    source: str = "system",
    severity: str | None = None,
    session_id: str | None = None,
    trace_id: str | None = None,
    dedupe_key: str | None = None,
    notify: bool = True,
    db: Session | None = None,
) -> str | None:
    """Persist an event and fan it out into delivery / bitable-sync outbox rows.

    When ``notify`` is False (demo seeding), the event is recorded but no
    external delivery or ledger sync rows are created.
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unknown event type: {event_type}")
    chosen_severity = severity or EVENT_TYPES[event_type]["default_severity"]
    if chosen_severity not in SEVERITY_RANK:
        chosen_severity = EVENT_TYPES[event_type]["default_severity"]

    own_session = db is None
    session = db or factory()
    event_id: str | None = None
    try:
        if dedupe_key:
            existing = session.scalar(select(NotificationEvent.id).where(NotificationEvent.dedupe_key == dedupe_key))
            if existing:
                return None
        event = NotificationEvent(
            id=new_id("nev"),
            type=event_type,
            severity=chosen_severity,
            title=title.strip()[:300],
            summary=summary.strip(),
            source=source,
            session_id=session_id,
            trace_id=trace_id,
            payload=payload or {},
            dedupe_key=dedupe_key,
            created_at=utcnow(),
        )
        session.add(event)
        session.flush()
        event_id = event.id

        if notify:
            subscriptions = list(
                session.scalars(select(NotificationSubscription).where(NotificationSubscription.enabled.is_(True)))
            )
            for sub in subscriptions:
                if not subscription_matches(sub.event_types, sub.min_severity, event_type, chosen_severity):
                    continue
                session.add(
                    NotificationDelivery(
                        id=new_id("dlv"),
                        event_id=event.id,
                        subscription_id=sub.id,
                        subscription_name=sub.name,
                        channel=sub.channel,
                        target_hint=sub.target_hint,
                        status="pending",
                        attempts=0,
                        max_attempts=settings.notification_max_attempts,
                    )
                )
            if should_sync_ledger(settings, event_type, chosen_severity):
                target_kind = settings.ledger_target or "bitable"
                session.add(
                    FeishuBitableSync(
                        id=new_id("fsy"),
                        event_id=event.id,
                        target_kind=target_kind,
                        status="pending",
                        attempts=0,
                        max_attempts=settings.notification_max_attempts,
                        table_id=settings.feishu_bitable_table_id.strip() if target_kind == "bitable" else "",
                    )
                )
        if own_session:
            session.commit()
        else:
            session.flush()
    except Exception:
        if own_session:
            session.rollback()
        raise
    finally:
        if own_session:
            session.close()

    if notify:
        kick_dispatchers()
    return event_id


def emit_trace_error(
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    trace_id: str,
    model: str,
    requested_model: str,
    provider_name: str | None,
    http_status: int | None,
    error: str | None,
    source: str | None,
    session_id: str | None,
    notify: bool = True,
) -> str | None:
    error_text = (error or "unknown upstream error").strip()
    http_label = f"HTTP {http_status}" if http_status else "无 HTTP 响应"
    title = f"模型调用失败：{model}（{http_label}）"
    summary = (
        f"供应商 {provider_name or '-'} 调用模型 {model} 失败，来源 {source or 'gateway'}。错误：{error_text[:400]}"
    )
    payload = {
        "model": model,
        "requested_model": requested_model,
        "provider": provider_name or "-",
        "http_status": http_status,
        "error": error_text[:2000],
        "source": source or "gateway",
        "recommendation": "检查供应商端点、API Key/配额、限流与超时配置；必要时切换备用模型或启用 mock_fallback。",
    }
    return publish_event(
        factory,
        settings,
        event_type="trace.error",
        severity="high",
        title=title,
        summary=summary,
        payload=payload,
        source=source or "gateway",
        session_id=session_id,
        trace_id=trace_id,
        dedupe_key=f"trace:{trace_id}",
        notify=notify,
    )


def enqueue_test_delivery(
    factory: sessionmaker[Session],
    settings: Settings,
    subscription: NotificationSubscription,
) -> dict[str, Any]:
    with factory() as db:
        sub = db.get(NotificationSubscription, subscription.id)
        if not sub:
            raise LookupError("Subscription not found")
        event = NotificationEvent(
            id=new_id("nev"),
            type="system.test",
            severity="info",
            title=f"ModelGuard 测试通知：{sub.name}",
            summary="这是一条测试事件，用于验证订阅渠道配置是否正确。",
            source="system",
            payload={"recommendation": "无需处理；收到此消息说明订阅渠道工作正常。"},
            created_at=utcnow(),
        )
        db.add(event)
        db.flush()
        delivery = NotificationDelivery(
            id=new_id("dlv"),
            event_id=event.id,
            subscription_id=sub.id,
            subscription_name=sub.name,
            channel=sub.channel,
            target_hint=sub.target_hint,
            status="pending",
            attempts=0,
            max_attempts=settings.notification_max_attempts,
        )
        db.add(delivery)
        db.commit()
        result = delivery_public(delivery)
    kick_dispatchers()
    return result


# ------------------------------------------------------------------- dispatch


async def ensure_bitable_table(client: FeishuClient, settings: Settings) -> str:
    app_token = settings.feishu_bitable_app_token.strip()
    if not app_token:
        raise FeishuError("Feishu Bitable app token is not configured (MODELGUARD_FEISHU_BITABLE_APP_TOKEN).")
    cache_key = f"{settings.feishu_api_base.rstrip('/')}:{app_token}"
    table_id = settings.feishu_bitable_table_id.strip()
    if not table_id:
        table_id = _TABLE_CACHE.get(cache_key, "")
        if not table_id:
            table_name = settings.feishu_bitable_table_name.strip()
            tables = await client.list_bitable_tables(app_token)
            for table in tables:
                if table.get("name") == table_name:
                    table_id = str(table.get("table_id") or "")
                    break
            if not table_id:
                if not settings.feishu_bitable_auto_provision:
                    raise FeishuError(f"Bitable table '{table_name}' was not found and auto provisioning is disabled.")
                table_id = await client.create_bitable_table(app_token, table_name, BITABLE_FIELDS)
                _VALIDATED_TABLES.add(table_id)
            _TABLE_CACHE[cache_key] = table_id

    if table_id not in _VALIDATED_TABLES:
        field_items = await client.list_bitable_fields(app_token, table_id)
        names = {str(item.get("field_name")) for item in field_items}
        missing = [name for name in BITABLE_FIELD_NAMES if name not in names]
        if missing:
            raise FeishuError(
                f"Bitable table {table_id} is missing required fields: {', '.join(missing)}. "
                "Point MODELGUARD_FEISHU_BITABLE_TABLE_ID at ModelGuard's ledger table or clear it to auto-provision."
            )
        _VALIDATED_TABLES.add(table_id)
    return table_id


async def ensure_sheet_ready(client: FeishuClient, settings: Settings) -> str:
    """Locate or create ModelGuard's ledger tab and make sure its header row matches."""
    spreadsheet_token = settings.feishu_sheet_token.strip()
    if not spreadsheet_token:
        raise FeishuError("Feishu spreadsheet token is not configured (MODELGUARD_FEISHU_SHEET_TOKEN).")
    sheet_name = settings.feishu_sheet_name.strip()
    cache_key = f"{settings.feishu_api_base.rstrip('/')}:{spreadsheet_token}:{sheet_name}"
    sheet_id = _SHEET_CACHE.get(cache_key, "")
    if not sheet_id:
        sheets = await client.list_spreadsheet_sheets(spreadsheet_token)
        for sheet in sheets:
            if str(sheet.get("title") or "") == sheet_name:
                sheet_id = str(sheet.get("sheet_id") or sheet.get("sheetId") or "")
                break
        if not sheet_id:
            sheet_id = await client.create_spreadsheet_sheet(spreadsheet_token, sheet_name)
        if not sheet_id:
            raise FeishuError(f"Could not resolve a sheet_id for tab '{sheet_name}'")
        _SHEET_CACHE[cache_key] = sheet_id

    if sheet_id not in _SHEET_READY:
        header_range = f"{sheet_id}!A1:{_column_letter(len(SHEET_HEADERS))}1"
        rows = await client.read_sheet_values(spreadsheet_token, header_range)
        existing = [str(cell).strip() if cell is not None else "" for cell in (rows[0] if rows else [])]
        if not any(existing):
            await client.write_sheet_values(spreadsheet_token, header_range, [SHEET_HEADERS])
        else:
            normalized = (existing + [""] * len(SHEET_HEADERS))[: len(SHEET_HEADERS)]
            if normalized != SHEET_HEADERS:
                raise FeishuError(
                    f"Sheet tab '{sheet_name}' header row does not match ModelGuard's ledger columns. "
                    f"Expected {SHEET_HEADERS}, found {normalized}. Use a dedicated tab or clear its header row."
                )
        _SHEET_READY.add(sheet_id)
    return sheet_id


def _mark_delivery_sent(factory: sessionmaker[Session], delivery_id: str, status_code: int, now: datetime) -> None:
    with factory() as db:
        delivery = db.get(NotificationDelivery, delivery_id)
        if not delivery:
            return
        delivery.attempts = (delivery.attempts or 0) + 1
        delivery.status = "sent"
        delivery.response_status = status_code
        delivery.last_error = None
        delivery.sent_at = now
        delivery.next_attempt_at = None
        delivery.updated_at = utcnow()
        sub = db.get(NotificationSubscription, delivery.subscription_id)
        if sub:
            sub.last_delivery_at = now
        db.commit()


def _mark_delivery_failure(
    factory: sessionmaker[Session],
    settings: Settings,
    delivery_id: str,
    error: str,
    now: datetime,
    *,
    permanent: bool = False,
) -> None:
    with factory() as db:
        delivery = db.get(NotificationDelivery, delivery_id)
        if not delivery:
            return
        delivery.attempts = (delivery.attempts or 0) + 1
        delivery.last_error = error[:1000]
        delivery.updated_at = utcnow()
        max_attempts = delivery.max_attempts or settings.notification_max_attempts
        if permanent or delivery.attempts >= max_attempts:
            delivery.status = "failed"
            delivery.next_attempt_at = None
        else:
            delivery.status = "retrying"
            delay = max(1.0, settings.notification_retry_seconds) * (2 ** (delivery.attempts - 1))
            delivery.next_attempt_at = now + timedelta(seconds=delay)
        db.commit()


def _mark_sync_success(
    factory: sessionmaker[Session], sync_id: str, table_id: str, record_id: str, now: datetime
) -> None:
    with factory() as db:
        sync = db.get(FeishuBitableSync, sync_id)
        if not sync:
            return
        sync.attempts = (sync.attempts or 0) + 1
        sync.status = "synced"
        sync.table_id = table_id
        sync.record_id = record_id
        sync.last_error = None
        sync.synced_at = now
        sync.next_attempt_at = None
        sync.updated_at = utcnow()
        db.commit()


def _mark_sync_failure(
    factory: sessionmaker[Session], settings: Settings, sync_id: str, error: str, now: datetime
) -> None:
    with factory() as db:
        sync = db.get(FeishuBitableSync, sync_id)
        if not sync:
            return
        sync.attempts = (sync.attempts or 0) + 1
        sync.last_error = error[:1000]
        sync.updated_at = utcnow()
        max_attempts = sync.max_attempts or settings.notification_max_attempts
        if sync.attempts >= max_attempts:
            sync.status = "failed"
            sync.next_attempt_at = None
        else:
            sync.status = "retrying"
            delay = max(1.0, settings.notification_retry_seconds) * (2 ** (sync.attempts - 1))
            sync.next_attempt_at = now + timedelta(seconds=delay)
        db.commit()


async def process_due(
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    client: FeishuClient | None = None,
    now: datetime | None = None,
    batch_size: int | None = None,
) -> dict[str, int]:
    """Deliver due outbox rows once. Safe to call repeatedly; used by the worker and tests."""
    now = now or utcnow()
    limit = batch_size or settings.notification_batch_size
    stats = {"deliveries": 0, "sent": 0, "failed": 0, "bitable_synced": 0, "bitable_failed": 0}

    delivery_snapshots: list[dict[str, Any]] = []
    bitable_snapshots: list[dict[str, Any]] = []

    with factory() as db:
        due_deliveries = list(
            db.scalars(
                select(NotificationDelivery)
                .where(
                    NotificationDelivery.status.in_(("pending", "retrying")),
                    or_(
                        NotificationDelivery.next_attempt_at.is_(None),
                        NotificationDelivery.next_attempt_at <= now,
                    ),
                )
                .order_by(NotificationDelivery.created_at)
                .limit(limit)
            )
        )
        for delivery in due_deliveries:
            event = db.get(NotificationEvent, delivery.event_id)
            if not event:
                delivery.status = "failed"
                delivery.last_error = "Event no longer exists"
                continue
            sub = db.get(NotificationSubscription, delivery.subscription_id)
            delivery_snapshots.append(
                {
                    "id": delivery.id,
                    "channel": delivery.channel,
                    "target_ciphertext": sub.target_ciphertext if sub else None,
                    "secret_ciphertext": sub.secret_ciphertext if sub else None,
                    "subscription_active": bool(sub and sub.enabled),
                    "card": build_feishu_card(event, settings),
                }
            )

        due_syncs = list(
            db.scalars(
                select(FeishuBitableSync)
                .where(
                    FeishuBitableSync.status.in_(("pending", "retrying")),
                    or_(
                        FeishuBitableSync.next_attempt_at.is_(None),
                        FeishuBitableSync.next_attempt_at <= now,
                    ),
                )
                .order_by(FeishuBitableSync.created_at)
                .limit(limit)
            )
        )
        for sync in due_syncs:
            event = db.get(NotificationEvent, sync.event_id)
            if not event:
                sync.status = "failed"
                sync.last_error = "Event no longer exists"
                continue
            target_kind = sync.target_kind or "bitable"
            snapshot: dict[str, Any] = {"id": sync.id, "target_kind": target_kind}
            if target_kind == "sheet":
                snapshot["values"] = build_sheet_row(event, settings)
            else:
                snapshot["fields"] = build_bitable_fields(event, settings)
            bitable_snapshots.append(snapshot)
        db.commit()

    if not delivery_snapshots and not bitable_snapshots:
        return stats

    owns_client = client is None
    if client is None:
        client = FeishuClient(settings)
    try:
        for snapshot in delivery_snapshots:
            stats["deliveries"] += 1
            delivery_id = snapshot["id"]
            if not snapshot["subscription_active"]:
                _mark_delivery_failure(
                    factory,
                    settings,
                    delivery_id,
                    "Subscription is disabled or was deleted",
                    now,
                    permanent=True,
                )
                stats["failed"] += 1
                continue
            target = decrypt_secret(settings, snapshot["target_ciphertext"]) or ""
            secret = decrypt_secret(settings, snapshot["secret_ciphertext"])
            if not target:
                _mark_delivery_failure(
                    factory,
                    settings,
                    delivery_id,
                    "Subscription target cannot be decrypted; recreate the subscription",
                    now,
                    permanent=True,
                )
                stats["failed"] += 1
                continue
            try:
                if snapshot["channel"] == "feishu_webhook":
                    status_code = await client.send_webhook(target, secret, snapshot["card"])
                elif snapshot["channel"] == "feishu_chat":
                    status_code = await client.send_chat_card(target, snapshot["card"])
                else:
                    raise FeishuError(f"Unsupported channel '{snapshot['channel']}'")
            except Exception as exc:  # noqa: BLE001 - delivery errors are recorded and retried
                _mark_delivery_failure(factory, settings, delivery_id, str(exc), now)
                stats["failed"] += 1
            else:
                _mark_delivery_sent(factory, delivery_id, status_code, now)
                stats["sent"] += 1

        sheet_snapshots = [item for item in bitable_snapshots if item["target_kind"] == "sheet"]
        table_snapshots = [item for item in bitable_snapshots if item["target_kind"] != "sheet"]

        if table_snapshots:
            app_token = settings.feishu_bitable_app_token.strip()
            try:
                table_id = await ensure_bitable_table(client, settings)
            except Exception as exc:  # noqa: BLE001 - provisioning errors are recorded per sync row
                for snapshot in table_snapshots:
                    stats["bitable_failed"] += 1
                    _mark_sync_failure(factory, settings, snapshot["id"], str(exc), now)
            else:
                for snapshot in table_snapshots:
                    try:
                        record_id = await client.create_bitable_record(app_token, table_id, snapshot["fields"])
                    except Exception as exc:  # noqa: BLE001 - sync errors are recorded and retried
                        stats["bitable_failed"] += 1
                        _mark_sync_failure(factory, settings, snapshot["id"], str(exc), now)
                    else:
                        stats["bitable_synced"] += 1
                        _mark_sync_success(factory, snapshot["id"], table_id, record_id, now)

        if sheet_snapshots:
            spreadsheet_token = settings.feishu_sheet_token.strip()
            try:
                sheet_id = await ensure_sheet_ready(client, settings)
            except Exception as exc:  # noqa: BLE001 - sheet errors are recorded per sync row
                for snapshot in sheet_snapshots:
                    stats["bitable_failed"] += 1
                    _mark_sync_failure(factory, settings, snapshot["id"], str(exc), now)
            else:
                for snapshot in sheet_snapshots:
                    try:
                        updated_range = await client.append_sheet_values(
                            spreadsheet_token, sheet_id, [snapshot["values"]]
                        )
                    except Exception as exc:  # noqa: BLE001 - sync errors are recorded and retried
                        stats["bitable_failed"] += 1
                        _mark_sync_failure(factory, settings, snapshot["id"], str(exc), now)
                    else:
                        stats["bitable_synced"] += 1
                        _mark_sync_success(factory, snapshot["id"], sheet_id, updated_range[:64], now)
    finally:
        if owns_client:
            await client.aclose()
    return stats


class NotificationDispatcher:
    """Single background worker polling the delivery / bitable outbox."""

    def __init__(self, factory: sessionmaker[Session], settings: Settings):
        self.factory = factory
        self.settings = settings
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        if not self.settings.notification_worker_enabled:
            return
        _DISPATCHERS.add(self)
        self._loop = asyncio.get_running_loop()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="modelguard-notifications")

    async def stop(self) -> None:
        _DISPATCHERS.discard(self)
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def kick(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is loop:
                self._wake.set()
            else:
                loop.call_soon_threadsafe(self._wake.set)
            return
        self._wake.set()

    async def _run(self) -> None:
        interval = max(0.2, self.settings.notification_worker_interval_seconds)
        leader = LeaderLock(engine_from_factory(self.factory), "notifications")
        try:
            while True:
                self._wake.clear()
                if leader.held or await asyncio.to_thread(leader.try_acquire):
                    try:
                        await process_due(self.factory, self.settings)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # pragma: no cover - worker must survive transient failures
                        logger.exception("Notification dispatcher iteration failed")
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=interval)
        finally:
            leader.release()


def kick_dispatchers() -> None:
    for dispatcher in list(_DISPATCHERS):
        dispatcher.kick()
