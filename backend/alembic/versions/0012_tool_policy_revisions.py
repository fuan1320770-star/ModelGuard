"""Tool policy revision history for rollback and auditing of tool policies.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-24 00:00:01.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tool_policy_revisions",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=30), nullable=False),
        sa.Column("policy_id", sa.String(length=32), nullable=True),
        sa.Column("profile_id", sa.String(length=64), nullable=True),
        sa.Column("policies", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("change_note", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_tool_policy_revisions_workspace_id"), "tool_policy_revisions", ["workspace_id"], unique=False
    )
    op.create_index(
        op.f("ix_tool_policy_revisions_created_at"), "tool_policy_revisions", ["created_at"], unique=False
    )
    op.create_index(
        "ix_tool_policy_revisions_workspace_created",
        "tool_policy_revisions",
        ["workspace_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_tool_policy_revisions_workspace_revision",
        "tool_policy_revisions",
        ["workspace_id", "revision"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_tool_policy_revisions_workspace_revision", table_name="tool_policy_revisions")
    op.drop_index("ix_tool_policy_revisions_workspace_created", table_name="tool_policy_revisions")
    op.drop_index(op.f("ix_tool_policy_revisions_created_at"), table_name="tool_policy_revisions")
    op.drop_index(op.f("ix_tool_policy_revisions_workspace_id"), table_name="tool_policy_revisions")
    op.drop_table("tool_policy_revisions")
