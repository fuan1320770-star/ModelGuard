from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..ids import new_id
from ..models import (
    FeishuBitableSync,
    NotificationDelivery,
    NotificationEvent,
    NotificationSubscription,
    utcnow,
)
from ..schemas import SubscriptionCreate, SubscriptionUpdate
from ..security import decrypt_secret, encrypt_secret
from ..services.feishu import BITABLE_FIELD_NAMES, mask_target
from ..services.notifications import (
    EVENT_TYPE_ZH,
    EVENT_TYPES,
    SEVERITIES,
    SHEET_HEADERS,
    bitable_sync_public,
    build_bitable_fields,
    delivery_public,
    enqueue_test_delivery,
    event_public,
    is_valid_pattern,
    kick_dispatchers,
    should_sync_ledger,
    subscription_public,
)
from .deps import get_db, get_runtime_settings

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


def _validate_patterns(patterns: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in patterns:
        pattern = raw.strip()
        if not pattern:
            continue
        if not is_valid_pattern(pattern):
            raise HTTPException(
                status_code=400, detail=f"Event pattern '{pattern}' does not match any known event type"
            )
        if pattern not in cleaned:
            cleaned.append(pattern)
    if not cleaned:
        raise HTTPException(status_code=400, detail="Select at least one event type")
    return cleaned


def _validate_channel(settings: Settings, channel: str, target: str, secret: str | None) -> tuple[str, str | None, str]:
    target = target.strip()
    secret = secret.strip() if secret and secret.strip() else None
    if channel == "feishu_webhook":
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise HTTPException(status_code=400, detail="Webhook target must be an http(s) URL")
        return target, secret, mask_target(channel, target)
    if channel == "feishu_chat":
        if not settings.feishu_credentials_ready:
            raise HTTPException(
                status_code=400,
                detail="Feishu app credentials are not configured (MODELGUARD_FEISHU_APP_ID / MODELGUARD_FEISHU_APP_SECRET)",
            )
        if not target:
            raise HTTPException(status_code=400, detail="Chat target must be a Feishu chat_id (oc_...)")
        return target, None, mask_target(channel, target)
    raise HTTPException(status_code=400, detail=f"Unsupported channel '{channel}'")


def _group_counts(db: Session, column: Any) -> dict[str, int]:
    rows = db.execute(select(column, func.count()).group_by(column)).all()
    return {str(key): int(count) for key, count in rows}


def _delivery_counts_for(db: Session, event_ids: list[str]) -> dict[str, dict[str, int]]:
    if not event_ids:
        return {}
    rows = db.execute(
        select(NotificationDelivery.event_id, NotificationDelivery.status, func.count())
        .where(NotificationDelivery.event_id.in_(event_ids))
        .group_by(NotificationDelivery.event_id, NotificationDelivery.status)
    ).all()
    result: dict[str, dict[str, int]] = {}
    for event_id, status, count in rows:
        bucket = result.setdefault(str(event_id), {})
        bucket[str(status)] = int(count)
    for bucket in result.values():
        bucket["total"] = sum(value for key, value in bucket.items() if key != "total")
    return result


@router.get("/meta")
def meta(db: Session = Depends(get_db), settings: Settings = Depends(get_runtime_settings)):
    deliveries = {status: 0 for status in ("pending", "retrying", "sent", "failed")}
    deliveries.update(_group_counts(db, NotificationDelivery.status))
    bitable = {status: 0 for status in ("pending", "retrying", "synced", "failed")}
    bitable.update(_group_counts(db, FeishuBitableSync.status))
    severity_counts = _group_counts(db, NotificationEvent.severity)
    subscriptions_total = db.scalar(select(func.count()).select_from(NotificationSubscription)) or 0
    subscriptions_enabled = (
        db.scalar(
            select(func.count()).select_from(NotificationSubscription).where(NotificationSubscription.enabled.is_(True))
        )
        or 0
    )
    events_total = db.scalar(select(func.count()).select_from(NotificationEvent)) or 0
    channels = [
        {
            "id": "feishu_webhook",
            "label": "Feishu custom bot webhook",
            "description": "Paste the webhook URL of a Feishu group custom bot (optional signing secret supported).",
            "available": True,
        },
        {
            "id": "feishu_chat",
            "label": "Feishu app chat message",
            "description": "Send an interactive card to a chat_id through the configured Feishu app.",
            "available": settings.feishu_credentials_ready,
        },
    ]
    app_token = settings.feishu_bitable_app_token.strip()
    sheet_token = settings.feishu_sheet_token.strip()
    return {
        "event_types": [{"id": key, **value} for key, value in EVENT_TYPES.items()],
        "event_type_labels": EVENT_TYPE_ZH,
        "channels": channels,
        "severities": SEVERITIES,
        "feishu": {
            "credentials_ready": settings.feishu_credentials_ready,
            "api_base": settings.feishu_api_base.rstrip("/"),
            "bitable_enabled": settings.feishu_bitable_enabled,
            "bitable_configured": settings.bitable_configured,
            "app_token_hint": mask_target("feishu_chat", app_token) if app_token else "",
            "table_id": settings.feishu_bitable_table_id.strip(),
            "table_name": settings.feishu_bitable_table_name.strip(),
            "auto_provision": settings.feishu_bitable_auto_provision,
            "event_types": settings.bitable_event_pattern_list,
            "min_severity": settings.feishu_bitable_min_severity,
            "fields": BITABLE_FIELD_NAMES,
            "sheet": {
                "enabled": settings.feishu_sheet_enabled,
                "configured": settings.sheet_configured,
                "token_hint": mask_target("feishu_chat", sheet_token) if sheet_token else "",
                "sheet_name": settings.feishu_sheet_name.strip(),
                "headers": SHEET_HEADERS,
                "event_types": settings.sheet_event_pattern_list,
                "min_severity": settings.feishu_sheet_min_severity,
            },
            "ledger_configured": settings.ledger_configured,
            "ledger_target": settings.ledger_target,
            "ledger_event_types": settings.ledger_event_patterns,
            "ledger_min_severity": settings.ledger_min_severity,
            "public_base_url": settings.public_url,
        },
        "stats": {
            "events_total": events_total,
            "events_by_severity": severity_counts,
            "subscriptions_total": subscriptions_total,
            "subscriptions_enabled": subscriptions_enabled,
            "deliveries": deliveries,
            "bitable_syncs": bitable,
        },
    }


# ------------------------------------------------------------------ subscriptions


@router.get("/subscriptions")
def list_subscriptions(db: Session = Depends(get_db)):
    items = list(db.scalars(select(NotificationSubscription).order_by(NotificationSubscription.created_at.desc())))
    return {"items": [subscription_public(item) for item in items]}


@router.post("/subscriptions", status_code=201)
def create_subscription(
    payload: SubscriptionCreate,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Subscription name is required")
    patterns = _validate_patterns(payload.event_types)
    target, secret, hint = _validate_channel(settings, payload.channel, payload.target, payload.secret)
    subscription = NotificationSubscription(
        id=new_id("sub"),
        name=name,
        channel=payload.channel,
        target_ciphertext=encrypt_secret(settings, target),
        target_hint=hint,
        secret_ciphertext=encrypt_secret(settings, secret) if secret else None,
        event_types=patterns,
        min_severity=payload.min_severity,
        enabled=payload.enabled,
    )
    db.add(subscription)
    db.commit()
    db.refresh(subscription)
    return subscription_public(subscription)


@router.get("/subscriptions/{subscription_id}")
def get_subscription(subscription_id: str, db: Session = Depends(get_db)):
    subscription = db.get(NotificationSubscription, subscription_id)
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")
    return subscription_public(subscription)


@router.patch("/subscriptions/{subscription_id}")
def update_subscription(
    subscription_id: str,
    payload: SubscriptionUpdate,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    subscription = db.get(NotificationSubscription, subscription_id)
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")

    updates = payload.model_dump(exclude_unset=True)
    if "name" in updates and payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Subscription name is required")
        subscription.name = name
    if "event_types" in updates and payload.event_types is not None:
        subscription.event_types = _validate_patterns(payload.event_types)
    if "min_severity" in updates and payload.min_severity is not None:
        subscription.min_severity = payload.min_severity
    if "enabled" in updates and payload.enabled is not None:
        subscription.enabled = payload.enabled

    channel = payload.channel or subscription.channel
    target_changed = payload.target is not None
    channel_changed = payload.channel is not None and payload.channel != subscription.channel
    secret_changed = payload.secret is not None or payload.clear_secret
    if target_changed or channel_changed or secret_changed or payload.channel is not None:
        existing_target = decrypt_secret(settings, subscription.target_ciphertext) or ""
        target_value = payload.target if payload.target is not None else existing_target
        if payload.secret is not None:
            secret_value: str | None = payload.secret
        elif payload.clear_secret:
            secret_value = None
        else:
            secret_value = decrypt_secret(settings, subscription.secret_ciphertext)
        target, secret, hint = _validate_channel(settings, channel, target_value, secret_value)
        subscription.channel = channel
        subscription.target_ciphertext = encrypt_secret(settings, target)
        subscription.target_hint = hint
        subscription.secret_ciphertext = encrypt_secret(settings, secret) if secret else None
    subscription.updated_at = utcnow()
    db.commit()
    db.refresh(subscription)
    return subscription_public(subscription)


@router.delete("/subscriptions/{subscription_id}")
def delete_subscription(subscription_id: str, db: Session = Depends(get_db)):
    subscription = db.get(NotificationSubscription, subscription_id)
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")
    db.execute(
        delete(NotificationDelivery).where(
            NotificationDelivery.subscription_id == subscription_id,
            NotificationDelivery.status.in_(("pending", "retrying")),
        )
    )
    db.delete(subscription)
    db.commit()
    return {"deleted": subscription_id}


@router.post("/subscriptions/{subscription_id}/test", status_code=202)
def test_subscription(
    subscription_id: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    subscription = db.get(NotificationSubscription, subscription_id)
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if not subscription.enabled:
        raise HTTPException(status_code=400, detail="Enable the subscription before sending a test notification")
    if subscription.channel == "feishu_chat" and not settings.feishu_credentials_ready:
        raise HTTPException(status_code=400, detail="Feishu app credentials are not configured")
    return enqueue_test_delivery(request.app.state.session_factory, settings, subscription)


# ------------------------------------------------------------------------- events


@router.get("/events")
def list_events(
    type: str | None = None,
    severity: str | None = None,
    session_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    filters = []
    if type:
        filters.append(NotificationEvent.type == type)
    if severity:
        filters.append(NotificationEvent.severity == severity)
    if session_id:
        filters.append(NotificationEvent.session_id == session_id)
    count_query = select(func.count()).select_from(NotificationEvent)
    query = select(NotificationEvent).order_by(NotificationEvent.created_at.desc())
    for clause in filters:
        count_query = count_query.where(clause)
        query = query.where(clause)
    total = db.scalar(count_query) or 0
    events = list(db.scalars(query.offset(offset).limit(limit)))
    ids = [event.id for event in events]
    delivery_counts = _delivery_counts_for(db, ids)
    syncs = (
        {
            sync.event_id: sync
            for sync in db.scalars(select(FeishuBitableSync).where(FeishuBitableSync.event_id.in_(ids)))
        }
        if ids
        else {}
    )
    return {
        "items": [
            event_public(
                event,
                delivery_counts=delivery_counts.get(event.id, {}),
                bitable_status=syncs[event.id].status if event.id in syncs else None,
            )
            for event in events
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/events/{event_id}")
def get_event(
    event_id: str,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_runtime_settings),
):
    event = db.get(NotificationEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    deliveries = list(
        db.scalars(
            select(NotificationDelivery)
            .where(NotificationDelivery.event_id == event_id)
            .order_by(NotificationDelivery.created_at.desc())
        )
    )
    sync = db.scalar(select(FeishuBitableSync).where(FeishuBitableSync.event_id == event_id))
    counts: dict[str, int] = {}
    for delivery in deliveries:
        counts[delivery.status] = counts.get(delivery.status, 0) + 1
    if counts:
        counts["total"] = len(deliveries)
    return {
        "event": event_public(
            event,
            include_payload=True,
            delivery_counts=counts,
            bitable_status=sync.status if sync else None,
        ),
        "deliveries": [delivery_public(delivery) for delivery in deliveries],
        "bitable_sync": bitable_sync_public(sync, event) if sync else None,
        "bitable_preview": {
            "configured": settings.ledger_configured,
            "target": settings.ledger_target,
            "eligible": should_sync_ledger(settings, event.type, event.severity),
            "table_name": settings.feishu_bitable_table_name.strip(),
            "table_id": settings.feishu_bitable_table_id.strip(),
            "sheet_name": settings.feishu_sheet_name.strip(),
            "fields": build_bitable_fields(event, settings),
        },
    }


# --------------------------------------------------------------------- deliveries


@router.get("/deliveries")
def list_deliveries(
    event_id: str | None = None,
    subscription_id: str | None = None,
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=200),
    db: Session = Depends(get_db),
):
    query = select(NotificationDelivery).order_by(NotificationDelivery.created_at.desc()).limit(limit)
    if event_id:
        query = query.where(NotificationDelivery.event_id == event_id)
    if subscription_id:
        query = query.where(NotificationDelivery.subscription_id == subscription_id)
    if status:
        query = query.where(NotificationDelivery.status == status)
    items = list(db.scalars(query))
    return {"items": [delivery_public(item) for item in items]}


@router.post("/deliveries/{delivery_id}/retry")
def retry_delivery(delivery_id: str, db: Session = Depends(get_db)):
    delivery = db.get(NotificationDelivery, delivery_id)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery not found")
    delivery.status = "pending"
    delivery.attempts = 0
    delivery.next_attempt_at = None
    delivery.last_error = None
    delivery.updated_at = utcnow()
    db.commit()
    kick_dispatchers()
    return delivery_public(delivery)


@router.get("/bitable-syncs")
def list_bitable_syncs(
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=200),
    db: Session = Depends(get_db),
):
    query = select(FeishuBitableSync).order_by(FeishuBitableSync.created_at.desc()).limit(limit)
    if status:
        query = query.where(FeishuBitableSync.status == status)
    syncs = list(db.scalars(query))
    event_ids = [sync.event_id for sync in syncs]
    events = (
        {event.id: event for event in db.scalars(select(NotificationEvent).where(NotificationEvent.id.in_(event_ids)))}
        if event_ids
        else {}
    )
    return {"items": [bitable_sync_public(sync, events.get(sync.event_id)) for sync in syncs]}


@router.post("/bitable-syncs/{sync_id}/retry")
def retry_bitable_sync(sync_id: str, db: Session = Depends(get_db)):
    sync = db.get(FeishuBitableSync, sync_id)
    if not sync:
        raise HTTPException(status_code=404, detail="Bitable sync record not found")
    sync.status = "pending"
    sync.attempts = 0
    sync.next_attempt_at = None
    sync.last_error = None
    sync.updated_at = utcnow()
    db.commit()
    kick_dispatchers()
    return bitable_sync_public(sync)
