from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..models import ApiKey, AuditSession, User, utcnow
from ..security import hash_api_key
from .invoke import ProviderNotFound, resolve_provider
from .provider_view import ProviderView


@dataclass(frozen=True)
class GatewayRequestContext:
    api_key_name: str | None
    user_id: str
    session_id: str | None
    requested_model: str
    upstream_model: str
    provider: ProviderView
    workspace_id: str = "ws_default"


def _raw_api_key(authorization: str | None, x_api_key: str | None) -> str:
    header = authorization or ""
    if header.lower().startswith("bearer "):
        return header.split(" ", 1)[1].strip()
    if x_api_key:
        return x_api_key.strip()
    return ""


def touch_api_key_usage(db: Session, key: ApiKey, settings: Settings) -> bool:
    """Update last_used_at at most once per configured interval; returns True when written."""
    now = utcnow()
    interval = max(0.0, float(settings.api_key_last_used_interval_seconds))
    last = key.last_used_at
    if last is not None and interval > 0 and (now - last).total_seconds() < interval:
        return False
    key.last_used_at = now
    db.commit()
    return True


def authenticate_api_key(
    db: Session,
    settings: Settings,
    *,
    authorization: str | None,
    x_api_key: str | None,
) -> ApiKey | None:
    if settings.allow_anonymous:
        return None
    raw = _raw_api_key(authorization, x_api_key)
    if not raw:
        raise HTTPException(
            status_code=401,
            detail="Missing API key. Send Authorization: Bearer <ModelGuard key>.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    key = db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw), ApiKey.revoked.is_(False)))
    if not key:
        raise HTTPException(status_code=401, detail="Invalid or revoked API key")
    if key.expires_at is not None and key.expires_at <= utcnow():
        raise HTTPException(status_code=401, detail="API key expired")
    if key.user_id:
        user = db.get(User, key.user_id)
        if user is not None:
            if user.status != "active":
                raise HTTPException(status_code=403, detail="User is disabled")
            now = utcnow()
            interval = max(0.0, float(settings.api_key_last_used_interval_seconds))
            if user.last_seen_at is None or interval == 0 or (now - user.last_seen_at).total_seconds() >= interval:
                user.last_seen_at = now
    touch_api_key_usage(db, key, settings)
    return key


def prepare_gateway_request(
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    authorization: str | None,
    x_api_key: str | None,
    provider_mode: str | None,
    requested_model: str,
    session_id: str | None,
    user_id_header: str | None,
    user_id_meta: str | None,
    user_field: str | None,
) -> GatewayRequestContext:
    """Authenticate, resolve the provider and read quarantine state in one short transaction."""
    with factory() as db:
        key = authenticate_api_key(db, settings, authorization=authorization, x_api_key=x_api_key)
        api_key_name = key.name if key else None
        try:
            provider, upstream_model = resolve_provider(
                db,
                requested_model,
                provider_id=provider_mode,
                mock_fallback=settings.mock_fallback,
            )
        except ProviderNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        normalised_session = str(session_id) if session_id else None
        if normalised_session:
            audit_session = db.get(AuditSession, normalised_session)
            if audit_session and audit_session.quarantined:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"Session '{normalised_session}' is quarantined: "
                        f"{audit_session.quarantine_reason or 'security quarantine active'}"
                    ),
                )

        provider_view = ProviderView.from_provider(provider)
        user_id = (
            (user_id_header or "").strip()
            or str(user_id_meta or "").strip()
            or str(user_field or "").strip()
            or (api_key_name or "")
            or "anonymous"
        )[:120]
        return GatewayRequestContext(
            api_key_name=api_key_name,
            user_id=user_id,
            session_id=normalised_session,
            requested_model=requested_model,
            upstream_model=upstream_model,
            provider=provider_view,
            workspace_id=key.workspace_id if key else "ws_default",
        )
