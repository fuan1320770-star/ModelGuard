from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..ids import new_id
from ..models import ApiKey, User, Workspace, utcnow
from ..schemas import UserCreate, UserUpdate
from ..serializers import api_key_public, user_public
from ..services.rbac import ROLE_ADMIN, ROLE_OWNER, ROLE_RANK, request_context
from .deps import get_db

router = APIRouter(prefix="/api", tags=["users"])


def _active_owners(db: Session, workspace_id: str, *, exclude_id: str | None = None) -> int:
    query = (
        select(func.count())
        .select_from(User)
        .where(
            User.workspace_id == workspace_id,
            User.role == ROLE_OWNER,
            User.status == "active",
        )
    )
    if exclude_id:
        query = query.where(User.id != exclude_id)
    return int(db.scalar(query) or 0)


def _user_or_404(db: Session, user_id: str, workspace_id: str) -> User:
    user = db.get(User, user_id)
    if not user or user.workspace_id != workspace_id:
        raise HTTPException(status_code=404, detail="User not found")
    return user


def _assert_can_manage(context, role: str) -> None:
    if ROLE_RANK.get(role, -1) >= ROLE_RANK[ROLE_ADMIN] and context.role != ROLE_OWNER:
        raise HTTPException(status_code=403, detail=f"Role '{context.role}' cannot grant or modify '{role}'")


@router.get("/auth/me")
def auth_me(request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    workspace = db.get(Workspace, context.workspace_id)
    return {
        **context.public(),
        "workspace_name": workspace.name if workspace else None,
        "roles": sorted(ROLE_RANK, key=ROLE_RANK.get),
    }


@router.get("/users")
def list_users(request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    users = list(
        db.scalars(select(User).where(User.workspace_id == context.workspace_id).order_by(User.created_at, User.email))
    )
    return {"items": [user_public(user) for user in users]}


@router.get("/users/{user_id}")
def get_user(user_id: str, request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    return user_public(_user_or_404(db, user_id, context.workspace_id))


@router.get("/users/{user_id}/keys")
def list_user_keys(user_id: str, request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    _user_or_404(db, user_id, context.workspace_id)
    keys = list(
        db.scalars(
            select(ApiKey).where(ApiKey.user_id == user_id, ApiKey.revoked.is_(False)).order_by(ApiKey.created_at)
        )
    )
    return {"items": [api_key_public(key) for key in keys]}


@router.post("/users", status_code=201)
def create_user(payload: UserCreate, request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    _assert_can_manage(context, payload.role)
    workspace_id = payload.workspace_id or context.workspace_id
    if workspace_id != context.workspace_id and context.role != ROLE_OWNER:
        raise HTTPException(status_code=403, detail="Only owners can manage other workspaces")
    workspace = db.get(Workspace, workspace_id)
    if workspace is None:
        if context.role != ROLE_OWNER:
            raise HTTPException(status_code=404, detail="Workspace not found")
        workspace = Workspace(id=workspace_id, name=workspace_id)
        db.add(workspace)
        db.flush()
    user = User(
        id=new_id("usr"),
        workspace_id=workspace_id,
        email=str(payload.email).strip().lower(),
        display_name=payload.display_name.strip(),
        role=payload.role,
        status="active",
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="A user with this email already exists") from exc
    return user_public(user)


@router.patch("/users/{user_id}")
def update_user(user_id: str, payload: UserUpdate, request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    user = _user_or_404(db, user_id, context.workspace_id)
    new_role = payload.role or user.role
    new_status = payload.status or user.status
    _assert_can_manage(context, user.role)
    _assert_can_manage(context, new_role)
    if (
        user.role == ROLE_OWNER
        and (new_role != ROLE_OWNER or new_status != "active")
        and _active_owners(db, user.workspace_id, exclude_id=user.id) == 0
    ):
        raise HTTPException(status_code=409, detail="Cannot demote or disable the last active owner")
    if user.id == context.user_id and new_status != "active":
        raise HTTPException(status_code=409, detail="You cannot disable your own account")
    if payload.display_name is not None:
        user.display_name = payload.display_name.strip()
    user.role = new_role
    user.status = new_status
    user.updated_at = utcnow()
    db.commit()
    return user_public(user)


@router.delete("/users/{user_id}")
def disable_user(user_id: str, request: Request, db: Session = Depends(get_db)):
    context = request_context(request)
    user = _user_or_404(db, user_id, context.workspace_id)
    _assert_can_manage(context, user.role)
    if user.id == context.user_id:
        raise HTTPException(status_code=409, detail="You cannot disable your own account")
    if user.role == ROLE_OWNER and _active_owners(db, user.workspace_id, exclude_id=user.id) == 0:
        raise HTTPException(status_code=409, detail="Cannot disable the last active owner")
    user.status = "disabled"
    user.updated_at = utcnow()
    for key in db.scalars(select(ApiKey).where(ApiKey.user_id == user.id, ApiKey.revoked.is_(False))):
        key.revoked = True
    db.commit()
    return {"disabled": user.id}
