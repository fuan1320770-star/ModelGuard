"""Tool schema assets on prompt_versions, trace tool summary, and gateway tool_schema header

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-24 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("prompt_versions", sa.Column("tool_schema", sa.JSON(), nullable=True))
    op.add_column("traces", sa.Column("tools_count", sa.Integer(), nullable=True))
    op.add_column("traces", sa.Column("tool_names", sa.JSON(), nullable=True))
    op.add_column("traces", sa.Column("tools_hash", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("traces", "tools_hash")
    op.drop_column("traces", "tool_names")
    op.drop_column("traces", "tools_count")
    op.drop_column("prompt_versions", "tool_schema")
