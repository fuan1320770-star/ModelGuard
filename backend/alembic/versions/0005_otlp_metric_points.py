"""OTLP metric point storage

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-21 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "otlp_metric_points",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("unit", sa.String(length=80), nullable=False),
        sa.Column("metric_type", sa.String(length=30), nullable=False),
        sa.Column("aggregation_temporality", sa.Integer(), nullable=False),
        sa.Column("is_monotonic", sa.Boolean(), nullable=False),
        sa.Column("value", sa.Float(), nullable=True),
        sa.Column("count", sa.Integer(), nullable=True),
        sa.Column("sum_value", sa.Float(), nullable=True),
        sa.Column("min_value", sa.Float(), nullable=True),
        sa.Column("max_value", sa.Float(), nullable=True),
        sa.Column("bucket_counts", sa.JSON(), nullable=True),
        sa.Column("explicit_bounds", sa.JSON(), nullable=True),
        sa.Column("extra_json", sa.JSON(), nullable=False),
        sa.Column("attributes", sa.JSON(), nullable=False),
        sa.Column("resource", sa.JSON(), nullable=False),
        sa.Column("scope", sa.String(length=200), nullable=False),
        sa.Column("service_name", sa.String(length=200), nullable=True),
        sa.Column("session_id", sa.String(length=120), nullable=True),
        sa.Column("trace_id", sa.String(length=32), nullable=True),
        sa.Column("span_id", sa.String(length=16), nullable=True),
        sa.Column("start_time_unix_nano", sa.BigInteger(), nullable=False),
        sa.Column("time_unix_nano", sa.BigInteger(), nullable=False),
        sa.Column("source_key", sa.String(length=80), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_key", name="uq_otlp_metric_point_source_key"),
    )
    op.create_index(op.f("ix_otlp_metric_points_created_at"), "otlp_metric_points", ["created_at"], unique=False)
    op.create_index(op.f("ix_otlp_metric_points_name"), "otlp_metric_points", ["name"], unique=False)
    op.create_index("ix_otlp_metric_points_name_time", "otlp_metric_points", ["name", "time_unix_nano"], unique=False)
    op.create_index(op.f("ix_otlp_metric_points_service_name"), "otlp_metric_points", ["service_name"], unique=False)
    op.create_index(op.f("ix_otlp_metric_points_session_id"), "otlp_metric_points", ["session_id"], unique=False)
    op.create_index(op.f("ix_otlp_metric_points_workspace_id"), "otlp_metric_points", ["workspace_id"], unique=False)


def downgrade() -> None:
    op.drop_table("otlp_metric_points")
