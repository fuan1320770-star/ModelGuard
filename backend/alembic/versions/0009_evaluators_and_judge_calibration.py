"""Evaluator registration, revisions and judge calibration runs (G.2)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-23 00:00:01.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "evaluator_definitions",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("application_id", sa.String(length=80), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("current_revision_id", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_evaluator_definitions_workspace_id"), "evaluator_definitions", ["workspace_id"])
    op.create_index(op.f("ix_evaluator_definitions_created_at"), "evaluator_definitions", ["created_at"])
    op.create_index("ix_evaluator_definitions_kind_workspace", "evaluator_definitions", ["kind", "workspace_id"])

    op.create_table(
        "evaluator_revisions",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("evaluator_id", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("revision_label", sa.String(length=60), nullable=False),
        sa.Column("system_prompt", sa.Text(), nullable=False),
        sa.Column("rubric", sa.JSON(), nullable=False),
        sa.Column("output_schema", sa.JSON(), nullable=False),
        sa.Column("model", sa.String(length=160), nullable=True),
        sa.Column("provider_id", sa.String(length=32), nullable=True),
        sa.Column("temperature", sa.Float(), nullable=False),
        sa.Column("input_mapping", sa.JSON(), nullable=False),
        sa.Column("calibration", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("frozen_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["evaluator_id"], ["evaluator_definitions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("evaluator_id", "revision", name="uq_evaluator_revision_number"),
    )
    op.create_index(op.f("ix_evaluator_revisions_workspace_id"), "evaluator_revisions", ["workspace_id"])
    op.create_index(op.f("ix_evaluator_revisions_evaluator_id"), "evaluator_revisions", ["evaluator_id"])
    op.create_index(op.f("ix_evaluator_revisions_created_at"), "evaluator_revisions", ["created_at"])
    op.create_index("ix_evaluator_revisions_evaluator_status", "evaluator_revisions", ["evaluator_id", "status"])

    op.create_table(
        "evaluator_calibration_runs",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("evaluator_id", sa.String(length=32), nullable=False),
        sa.Column("evaluator_revision_id", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("report", sa.JSON(), nullable=False),
        sa.Column("samples", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["evaluator_id"], ["evaluator_definitions.id"]),
        sa.ForeignKeyConstraint(["evaluator_revision_id"], ["evaluator_revisions.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_evaluator_calibration_runs_workspace_id"), "evaluator_calibration_runs", ["workspace_id"])
    op.create_index(op.f("ix_evaluator_calibration_runs_evaluator_id"), "evaluator_calibration_runs", ["evaluator_id"])
    op.create_index(
        op.f("ix_evaluator_calibration_runs_evaluator_revision_id"),
        "evaluator_calibration_runs",
        ["evaluator_revision_id"],
    )
    op.create_index(op.f("ix_evaluator_calibration_runs_created_at"), "evaluator_calibration_runs", ["created_at"])
    op.create_index(
        "ix_evaluator_calibration_evaluator",
        "evaluator_calibration_runs",
        ["evaluator_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_evaluator_calibration_evaluator", table_name="evaluator_calibration_runs")
    op.drop_index(op.f("ix_evaluator_calibration_runs_created_at"), table_name="evaluator_calibration_runs")
    op.drop_index(op.f("ix_evaluator_calibration_runs_evaluator_revision_id"), table_name="evaluator_calibration_runs")
    op.drop_index(op.f("ix_evaluator_calibration_runs_evaluator_id"), table_name="evaluator_calibration_runs")
    op.drop_index(op.f("ix_evaluator_calibration_runs_workspace_id"), table_name="evaluator_calibration_runs")
    op.drop_table("evaluator_calibration_runs")

    op.drop_index("ix_evaluator_revisions_evaluator_status", table_name="evaluator_revisions")
    op.drop_index(op.f("ix_evaluator_revisions_created_at"), table_name="evaluator_revisions")
    op.drop_index(op.f("ix_evaluator_revisions_evaluator_id"), table_name="evaluator_revisions")
    op.drop_index(op.f("ix_evaluator_revisions_workspace_id"), table_name="evaluator_revisions")
    op.drop_table("evaluator_revisions")

    op.drop_index("ix_evaluator_definitions_kind_workspace", table_name="evaluator_definitions")
    op.drop_index(op.f("ix_evaluator_definitions_created_at"), table_name="evaluator_definitions")
    op.drop_index(op.f("ix_evaluator_definitions_workspace_id"), table_name="evaluator_definitions")
    op.drop_table("evaluator_definitions")
