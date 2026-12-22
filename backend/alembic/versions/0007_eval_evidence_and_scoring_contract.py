"""Evaluation evidence grade and frozen scoring contract

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-22 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "eval_datasets",
        sa.Column("dataset_role", sa.String(length=30), nullable=False, server_default="smoke"),
    )
    op.add_column(
        "eval_datasets",
        sa.Column("source_kind", sa.String(length=30), nullable=False, server_default="unknown"),
    )
    op.add_column(
        "eval_runs",
        sa.Column("scoring_version", sa.String(length=40), nullable=False, server_default="legacy-5dim-v1"),
    )
    op.add_column(
        "prompt_experiments",
        sa.Column("scoring_version", sa.String(length=40), nullable=False, server_default="legacy-5dim-v1"),
    )


def downgrade() -> None:
    op.drop_column("prompt_experiments", "scoring_version")
    op.drop_column("eval_runs", "scoring_version")
    op.drop_column("eval_datasets", "source_kind")
    op.drop_column("eval_datasets", "dataset_role")
