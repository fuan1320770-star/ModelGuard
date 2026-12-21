from __future__ import annotations

from datetime import UTC

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ids import new_api_key, new_id
from ..models import ApiKey, User
from ..schemas import KeyCreate
from ..security import api_key_prefix, hash_api_key
from ..serializers import api_key_public
from ..services.rbac import ROLE_RANK, normalize_role, request_context
from .deps import get_db

router = APIRouter(prefix="/api/keys", tags=["keys"])


def _naive_utc(value):
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


@router.get("")
def list_keys(request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    query = select(ApiKey).where(ApiKey.revoked.is_(False)).order_by(ApiKey.created_at)
    if context.authenticated:
        query = query.where(ApiKey.workspace_id == context.workspace_id)
    keys = list(db.scalars(query))
    return {"items": [api_key_public(key) for key in keys]}


@router.post("", status_code=201)
def create_key(payload: KeyCreate, request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    workspace_id = context.workspace_id
    user_id = payload.user_id or context.user_id
    role = normalize_role(payload.role, context.role) if payload.role else None

    if context.authenticated:
        target_user = (
            db.execute(
                select(User).where(User.id == user_id),
                execution_options={"skip_workspace_scope": True},
            ).scalar_one_or_none()
            if user_id
            else None
        )
        if user_id and target_user is None:
            raise HTTPException(status_code=404, detail="User not found")
        if target_user is not None and target_user.workspace_id != workspace_id:
            if context.role == "owner":
                workspace_id = target_user.workspace_id
            else:
                raise HTTPException(status_code=404, detail="User not found")
        if role is not None and ROLE_RANK.get(role, -1) > ROLE_RANK.get(context.role, -1):
            raise HTTPException(status_code=403, detail=f"Role '{context.role}' cannot grant '{role}'")
        if role is None and target_user is not None:
            role = target_user.role

    raw = new_api_key()
    key = ApiKey(
        id=new_id("key"),
        workspace_id=workspace_id,
        user_id=user_id,
        name=payload.name,
        prefix=api_key_prefix(raw),
        key_hash=hash_api_key(raw),
        role=role,
        expires_at=_naive_utc(payload.expires_at),
    )
    db.add(key)
    db.commit()
    data = api_key_public(key)
    data["key"] = raw
    return data


@router.delete("/{key_id}")
def revoke_key(key_id: str, request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    key = db.get(ApiKey, key_id)
    if not key or (context.authenticated and key.workspace_id != context.workspace_id):
        raise HTTPException(status_code=404, detail="API key not found")
    key.revoked = True
    db.commit()
    return {"revoked": key_id}
