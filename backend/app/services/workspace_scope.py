"""Transparent workspace scoping for request-bound ORM sessions.

Only sessions created through the scoped session class apply filters. The workspace
comes from a context variable set by the RBAC middleware, so gateway calls, console
APIs and background helpers that run inside a request all see the same tenant.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session, with_loader_criteria

from ..models import Base

_current_workspace: ContextVar[str | None] = ContextVar("modelguard_workspace", default=None)


def set_workspace(workspace_id: str) -> Token:
    return _current_workspace.set(workspace_id)


def reset_workspace(token: Token) -> None:
    _current_workspace.reset(token)


def current_workspace() -> str | None:
    return _current_workspace.get()


class WorkspaceScopedSession(Session):
    """Session that applies ``workspace_id == current`` to every ORM select."""

    def get(self, entity, ident, **kwargs):  # type: ignore[no-untyped-def]
        obj = super().get(entity, ident, **kwargs)
        workspace_id = _current_workspace.get()
        if obj is not None and workspace_id and getattr(obj, "workspace_id", None) not in (None, workspace_id):
            return None
        return obj


def _workspace_mappers() -> list[type[Any]]:
    classes: list[type[Any]] = []
    for mapper in Base.registry.mappers:
        if any(column.key == "workspace_id" for column in mapper.columns):
            classes.append(mapper.class_)
    return classes


@event.listens_for(WorkspaceScopedSession, "do_orm_execute")
def _scope_select(execute_state: Any) -> None:
    workspace_id = _current_workspace.get()
    if not workspace_id or not execute_state.is_select:
        return
    if execute_state.execution_options.get("skip_workspace_scope"):
        return
    options = [
        with_loader_criteria(cls, cls.workspace_id == workspace_id, include_aliases=True)  # type: ignore[attr-defined]
        for cls in _workspace_mappers()
    ]
    if options:
        execute_state.statement = execute_state.statement.options(*options)


@event.listens_for(WorkspaceScopedSession, "before_flush")
def _default_workspace(session: Session, flush_context: Any, instances: Any) -> None:
    workspace_id = _current_workspace.get()
    if not workspace_id:
        return
    for obj in list(session.new):
        if hasattr(obj, "workspace_id") and getattr(obj, "workspace_id", None) in (None, "", "ws_default"):
            try:
                obj.workspace_id = workspace_id  # type: ignore[attr-defined]
            except AttributeError:  # pragma: no cover - read-only property
                continue
