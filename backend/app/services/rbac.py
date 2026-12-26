"""Role-based access control and workspace isolation.

The local single-user console keeps ``MODELGUARD_RBAC_ENABLED=false``. When enabled,
every ``/api`` and ``/v1`` request must present a gateway API key; the key resolves
to a user and role (``viewer`` < ``operator`` < ``admin`` < ``owner``) and a
workspace. ORM queries in request scope are transparently filtered by workspace, and
new rows inherit the active workspace.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..config import Settings
from ..models import ApiKey, User
from .gateway_request import authenticate_api_key

ROLE_VIEWER = "viewer"
ROLE_OPERATOR = "operator"
ROLE_ADMIN = "admin"
ROLE_OWNER = "owner"
ROLES = (ROLE_VIEWER, ROLE_OPERATOR, ROLE_ADMIN, ROLE_OWNER)
ROLE_RANK = {role: index for index, role in enumerate(ROLES)}

_WRITE_ADMIN_PREFIXES = ("/api/users", "/api/keys", "/api/workspaces", "/api/system/retention")
_READ_ADMIN_PREFIXES = ("/api/users", "/api/keys", "/api/system/retention/runs")
_EXEMPT_PATHS = {"/api/health", "/api/health/workers"}


@dataclass(frozen=True)
class AuthContext:
    authenticated: bool
    workspace_id: str
    user_id: str | None = None
    user_email: str | None = None
    role: str = ROLE_OWNER
    key_id: str | None = None
    key_name: str | None = None
    rbac_enabled: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "authenticated": self.authenticated,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "user_email": self.user_email,
            "role": self.role,
            "key_id": self.key_id,
            "key_name": self.key_name,
            "rbac_enabled": self.rbac_enabled,
        }


def normalize_role(role: str | None, fallback: str = ROLE_VIEWER) -> str:
    value = (role or "").strip().lower()
    return value if value in ROLE_RANK else fallback


def role_at_least(role: str | None, minimum: str) -> bool:
    return ROLE_RANK.get(normalize_role(role), -1) >= ROLE_RANK.get(normalize_role(minimum), 99)


def required_role(method: str, path: str) -> str | None:
    method = method.upper()
    if method == "OPTIONS":
        return None
    if method in {"GET", "HEAD"}:
        if any(path.startswith(prefix) for prefix in _READ_ADMIN_PREFIXES):
            return ROLE_ADMIN
        return ROLE_VIEWER
    if any(path.startswith(prefix) for prefix in _WRITE_ADMIN_PREFIXES):
        return ROLE_ADMIN
    if method == "DELETE":
        return ROLE_ADMIN
    return ROLE_OPERATOR


def _context_for_key(db: Session, settings: Settings, key: ApiKey | None) -> AuthContext:
    if key is None:
        return AuthContext(
            authenticated=False,
            workspace_id=settings.otlp_ingest_workspace_id,
            role=normalize_role(settings.rbac_anonymous_role, ROLE_OWNER),
            rbac_enabled=settings.rbac_enabled,
        )
    user = db.get(User, key.user_id) if key.user_id else None
    role = normalize_role(key.role or (user.role if user else None), settings.rbac_default_role)
    return AuthContext(
        authenticated=True,
        workspace_id=key.workspace_id or "ws_default",
        user_id=user.id if user else key.user_id,
        user_email=user.email if user else None,
        role=role,
        key_id=key.id,
        key_name=key.name,
        rbac_enabled=settings.rbac_enabled,
    )


def resolve_auth(
    db: Session,
    settings: Settings,
    *,
    authorization: str | None,
    x_api_key: str | None,
    allow_missing: bool = False,
) -> AuthContext:
    if settings.rbac_enabled:
        key = authenticate_api_key(db, settings, authorization=authorization, x_api_key=x_api_key)
        return _context_for_key(db, settings, key)
    if allow_missing or settings.allow_anonymous:
        raw = (authorization or "") or (x_api_key or "")
        if not raw.strip():
            return _context_for_key(db, settings, None)
        try:
            key = authenticate_api_key(db, settings, authorization=authorization, x_api_key=x_api_key)
        except Exception:  # noqa: BLE001 - RBAC disabled: bad optional credentials stay anonymous
            return _context_for_key(db, settings, None)
        return _context_for_key(db, settings, key)
    return _context_for_key(db, settings, None)


def _error_response(method: str, status_code: int, message: str) -> JSONResponse:
    if method.upper() == "OPTIONS":
        return JSONResponse({"detail": message}, status_code=status_code)
    return JSONResponse({"detail": message}, status_code=status_code)


async def rbac_middleware(request: Request, call_next, *, settings: Settings, factory):
    from .workspace_scope import reset_workspace, set_workspace

    path = request.url.path
    method = request.method.upper()
    if (
        not settings.rbac_enabled
        or method == "OPTIONS"
        or path in _EXEMPT_PATHS
        or not (path.startswith("/api") or path.startswith("/v1"))
    ):
        return await call_next(request)
    def _resolve() -> AuthContext:
        with factory() as db:
            return resolve_auth(
                db,
                settings,
                authorization=request.headers.get("authorization"),
                x_api_key=request.headers.get("x-api-key"),
            )

    try:
        context = await run_in_threadpool(_resolve)
    except Exception as exc:  # HTTPException carries 401/403 detail
        detail = getattr(exc, "detail", str(exc))
        status_code = int(getattr(exc, "status_code", 401))
        return _error_response(method, status_code, str(detail))
    minimum = required_role(method, path)
    if minimum is not None and not role_at_least(context.role, minimum):
        return _error_response(
            method,
            403,
            f"Role '{context.role}' cannot perform {method} {path}; '{minimum}' required",
        )
    request.state.auth = context
    token = set_workspace(context.workspace_id)
    try:
        return await call_next(request)
    finally:
        reset_workspace(token)


def request_context(request: Request) -> AuthContext:
    context = getattr(request.state, "auth", None)
    if isinstance(context, AuthContext):
        return context
    return AuthContext(authenticated=False, workspace_id="ws_default", role=ROLE_OWNER)


def context_json(context: AuthContext) -> str:
    return json.dumps(context.public(), ensure_ascii=False)
