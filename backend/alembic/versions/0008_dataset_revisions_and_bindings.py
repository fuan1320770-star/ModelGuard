"""Dataset revisions, case reviews and asset evaluation bindings (G.1)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-22 00:00:01.000000

"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _canonical_hash(payload: object) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _json_value(value: object) -> object:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return []
    return value or []


def upgrade() -> None:
    op.add_column("eval_datasets", sa.Column("current_revision_id", sa.String(length=32), nullable=True))
    op.add_column("eval_datasets", sa.Column("approved_revision_id", sa.String(length=32), nullable=True))

    op.create_table(
        "dataset_revisions",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("dataset_id", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("cases", sa.JSON(), nullable=False),
        sa.Column("case_count", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("label_hash", sa.String(length=64), nullable=False),
        sa.Column("source_summary", sa.JSON(), nullable=False),
        sa.Column("split_config", sa.JSON(), nullable=False),
        sa.Column("origin", sa.String(length=30), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("approved_by", sa.String(length=120), nullable=True),
        sa.Column("frozen_by", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("frozen_at", sa.DateTime(), nullable=True),
        sa.Column("retired_at", sa.DateTime(), nullable=True),
        sa.Column("retirement_reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["dataset_id"], ["eval_datasets.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dataset_id", "revision", name="uq_dataset_revision_number"),
    )
    op.create_index(op.f("ix_dataset_revisions_workspace_id"), "dataset_revisions", ["workspace_id"], unique=False)
    op.create_index(op.f("ix_dataset_revisions_dataset_id"), "dataset_revisions", ["dataset_id"], unique=False)
    op.create_index(op.f("ix_dataset_revisions_status"), "dataset_revisions", ["status"], unique=False)
    op.create_index(op.f("ix_dataset_revisions_created_at"), "dataset_revisions", ["created_at"], unique=False)
    op.create_index("ix_dataset_revisions_dataset_status", "dataset_revisions", ["dataset_id", "status"], unique=False)

    op.create_table(
        "dataset_case_reviews",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("dataset_revision_id", sa.String(length=32), nullable=False),
        sa.Column("case_id", sa.String(length=64), nullable=False),
        sa.Column("reviewer", sa.String(length=120), nullable=False),
        sa.Column("review_rule_version", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["dataset_revision_id"], ["dataset_revisions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dataset_revision_id", "case_id", "reviewer", name="uq_dataset_case_review"),
    )
    op.create_index(
        op.f("ix_dataset_case_reviews_workspace_id"), "dataset_case_reviews", ["workspace_id"], unique=False
    )
    op.create_index(
        op.f("ix_dataset_case_reviews_dataset_revision_id"),
        "dataset_case_reviews",
        ["dataset_revision_id"],
        unique=False,
    )
    op.create_index(op.f("ix_dataset_case_reviews_status"), "dataset_case_reviews", ["status"], unique=False)
    op.create_index(
        "ix_dataset_case_reviews_revision_status",
        "dataset_case_reviews",
        ["dataset_revision_id", "status"],
        unique=False,
    )

    op.create_table(
        "asset_eval_bindings",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("asset_id", sa.String(length=32), nullable=False),
        sa.Column("asset_type", sa.String(length=20), nullable=False),
        sa.Column("application_id", sa.String(length=80), nullable=False),
        sa.Column("dataset_id", sa.String(length=32), nullable=False),
        sa.Column("dataset_revision_id", sa.String(length=32), nullable=False),
        sa.Column("roles", sa.JSON(), nullable=False),
        sa.Column("risk_level", sa.String(length=20), nullable=False),
        sa.Column("policy", sa.JSON(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["dataset_id"], ["eval_datasets.id"]),
        sa.ForeignKeyConstraint(["dataset_revision_id"], ["dataset_revisions.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_asset_eval_bindings_workspace_id"), "asset_eval_bindings", ["workspace_id"], unique=False)
    op.create_index(op.f("ix_asset_eval_bindings_asset_id"), "asset_eval_bindings", ["asset_id"], unique=False)
    op.create_index(op.f("ix_asset_eval_bindings_dataset_id"), "asset_eval_bindings", ["dataset_id"], unique=False)
    op.create_index(
        op.f("ix_asset_eval_bindings_dataset_revision_id"),
        "asset_eval_bindings",
        ["dataset_revision_id"],
        unique=False,
    )
    op.create_index(op.f("ix_asset_eval_bindings_created_at"), "asset_eval_bindings", ["created_at"], unique=False)
    op.create_index("ix_asset_eval_bindings_asset", "asset_eval_bindings", ["asset_id", "active"], unique=False)

    # Historical datasets migrate into an immutable legacy revision, never auto-promoted.
    bind = op.get_bind()
    datasets = sa.table(
        "eval_datasets",
        sa.column("id", sa.String),
        sa.column("workspace_id", sa.String),
        sa.column("cases", sa.JSON),
        sa.column("current_revision_id", sa.String),
        sa.column("approved_revision_id", sa.String),
    )
    revisions = sa.table(
        "dataset_revisions",
        sa.column("id", sa.String),
        sa.column("workspace_id", sa.String),
        sa.column("dataset_id", sa.String),
        sa.column("revision", sa.Integer),
        sa.column("status", sa.String),
        sa.column("cases", sa.JSON),
        sa.column("case_count", sa.Integer),
        sa.column("content_hash", sa.String),
        sa.column("label_hash", sa.String),
        sa.column("source_summary", sa.JSON),
        sa.column("split_config", sa.JSON),
        sa.column("origin", sa.String),
        sa.column("created_by", sa.String),
        sa.column("approved_by", sa.String),
        sa.column("frozen_by", sa.String),
        sa.column("created_at", sa.DateTime),
        sa.column("approved_at", sa.DateTime),
        sa.column("frozen_at", sa.DateTime),
    )
    rows = bind.execute(sa.select(datasets.c.id, datasets.c.workspace_id, datasets.c.cases)).all()
    now = datetime.utcnow()
    for row in rows:
        dataset_id = row.id
        cases = _json_value(row.cases)
        revision_id = "dsr_" + hashlib.sha1(f"{dataset_id}:1:legacy".encode()).hexdigest()[:24]
        content_hash = _canonical_hash(cases)
        label_hash = _canonical_hash(
            [
                {
                    "id": case.get("id"),
                    "expected_skills_status": case.get("expected_skills_status"),
                    "expected_skills": case.get("expected_skills") or [],
                    "tool_call_labels": case.get("tool_call_labels") or [],
                }
                for case in cases
                if isinstance(case, dict)
            ]
        )
        bind.execute(
            revisions.insert().values(
                id=revision_id,
                workspace_id=row.workspace_id or "ws_default",
                dataset_id=dataset_id,
                revision=1,
                status="frozen",
                cases=cases,
                case_count=len(cases),
                content_hash=content_hash,
                label_hash=label_hash,
                source_summary={"origin": "legacy_import", "case_count": len(cases)},
                split_config={"splits": {"development": len(cases)}, "groups": {}},
                origin="legacy_import",
                created_by="migration",
                approved_by="migration",
                frozen_by="migration",
                created_at=now,
                approved_at=now,
                frozen_at=now,
            )
        )
        bind.execute(
            sa.update(datasets)
            .where(datasets.c.id == dataset_id)
            .values(current_revision_id=revision_id, approved_revision_id=revision_id)
        )


def downgrade() -> None:
    op.drop_index("ix_asset_eval_bindings_asset", table_name="asset_eval_bindings")
    op.drop_index(op.f("ix_asset_eval_bindings_created_at"), table_name="asset_eval_bindings")
    op.drop_index(op.f("ix_asset_eval_bindings_dataset_revision_id"), table_name="asset_eval_bindings")
    op.drop_index(op.f("ix_asset_eval_bindings_dataset_id"), table_name="asset_eval_bindings")
    op.drop_index(op.f("ix_asset_eval_bindings_asset_id"), table_name="asset_eval_bindings")
    op.drop_index(op.f("ix_asset_eval_bindings_workspace_id"), table_name="asset_eval_bindings")
    op.drop_table("asset_eval_bindings")

    op.drop_index("ix_dataset_case_reviews_revision_status", table_name="dataset_case_reviews")
    op.drop_index(op.f("ix_dataset_case_reviews_status"), table_name="dataset_case_reviews")
    op.drop_index(op.f("ix_dataset_case_reviews_dataset_revision_id"), table_name="dataset_case_reviews")
    op.drop_index(op.f("ix_dataset_case_reviews_workspace_id"), table_name="dataset_case_reviews")
    op.drop_table("dataset_case_reviews")

    op.drop_index("ix_dataset_revisions_dataset_status", table_name="dataset_revisions")
    op.drop_index(op.f("ix_dataset_revisions_created_at"), table_name="dataset_revisions")
    op.drop_index(op.f("ix_dataset_revisions_status"), table_name="dataset_revisions")
    op.drop_index(op.f("ix_dataset_revisions_dataset_id"), table_name="dataset_revisions")
    op.drop_index(op.f("ix_dataset_revisions_workspace_id"), table_name="dataset_revisions")
    op.drop_table("dataset_revisions")

    op.drop_column("eval_datasets", "approved_revision_id")
    op.drop_column("eval_datasets", "current_revision_id")
