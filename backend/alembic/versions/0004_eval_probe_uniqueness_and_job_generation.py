"""eval probe uniqueness and job generation

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-21 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    for table in ("eval_results", "probe_results"):
        # Drop duplicate rows left by pre-constraint race conditions, keeping the oldest row.
        bind.execute(
            sa.text(f"DELETE FROM {table} WHERE id NOT IN (SELECT MIN(id) FROM {table} GROUP BY run_id, case_id)")
        )
    with op.batch_alter_table("eval_results") as batch_op:
        batch_op.create_unique_constraint("uq_eval_result_run_case", ["run_id", "case_id"])
    with op.batch_alter_table("probe_results") as batch_op:
        batch_op.create_unique_constraint("uq_probe_result_run_case", ["run_id", "case_id"])
    op.add_column(
        "jobs",
        sa.Column("execution_generation", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    op.drop_column("jobs", "execution_generation")
    with op.batch_alter_table("probe_results") as batch_op:
        batch_op.drop_constraint("uq_probe_result_run_case", type_="unique")
    with op.batch_alter_table("eval_results") as batch_op:
        batch_op.drop_constraint("uq_eval_result_run_case", type_="unique")
