"""Task outcomes, feedback, shadow experiments, release policies, knowledge (G.4/G.5)

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-23 00:00:02.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_outcomes",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("task_id", sa.String(length=80), nullable=False),
        sa.Column("session_id", sa.String(length=120), nullable=True),
        sa.Column("asset_id", sa.String(length=32), nullable=True),
        sa.Column("asset_type", sa.String(length=20), nullable=True),
        sa.Column("version_id", sa.String(length=32), nullable=True),
        sa.Column("experiment_id", sa.String(length=64), nullable=True),
        sa.Column("variant", sa.String(length=20), nullable=True),
        sa.Column("user_id", sa.String(length=120), nullable=True),
        sa.Column("app", sa.String(length=80), nullable=True),
        sa.Column("model", sa.String(length=160), nullable=True),
        sa.Column("trace_ids", sa.JSON(), nullable=False),
        sa.Column("label_status", sa.String(length=20), nullable=False),
        sa.Column("trust_level", sa.String(length=20), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column("labeler", sa.String(length=120), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("history", sa.JSON(), nullable=False),
        sa.Column("task_started_at", sa.DateTime(), nullable=True),
        sa.Column("task_finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "task_id", name="uq_task_outcome_workspace_task"),
    )
    op.create_index(op.f("ix_task_outcomes_workspace_id"), "task_outcomes", ["workspace_id"])
    op.create_index(op.f("ix_task_outcomes_task_id"), "task_outcomes", ["task_id"])
    op.create_index(op.f("ix_task_outcomes_session_id"), "task_outcomes", ["session_id"])
    op.create_index(op.f("ix_task_outcomes_asset_id"), "task_outcomes", ["asset_id"])
    op.create_index(op.f("ix_task_outcomes_version_id"), "task_outcomes", ["version_id"])
    op.create_index(op.f("ix_task_outcomes_experiment_id"), "task_outcomes", ["experiment_id"])
    op.create_index(op.f("ix_task_outcomes_label_status"), "task_outcomes", ["label_status"])
    op.create_index(op.f("ix_task_outcomes_trust_level"), "task_outcomes", ["trust_level"])
    op.create_index(op.f("ix_task_outcomes_created_at"), "task_outcomes", ["created_at"])
    op.create_index(op.f("ix_task_outcomes_updated_at"), "task_outcomes", ["updated_at"])
    op.create_index("ix_task_outcomes_asset_created", "task_outcomes", ["asset_id", "created_at"])
    op.create_index("ix_task_outcomes_experiment", "task_outcomes", ["experiment_id", "variant"])

    op.create_table(
        "task_feedback",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("task_id", sa.String(length=80), nullable=False),
        sa.Column("outcome_id", sa.String(length=32), nullable=True),
        sa.Column("session_id", sa.String(length=120), nullable=True),
        sa.Column("asset_id", sa.String(length=32), nullable=True),
        sa.Column("version_id", sa.String(length=32), nullable=True),
        sa.Column("app", sa.String(length=80), nullable=True),
        sa.Column("user_id", sa.String(length=120), nullable=True),
        sa.Column("feedback_type", sa.String(length=40), nullable=False),
        sa.Column("signal", sa.String(length=40), nullable=False),
        sa.Column("label_status", sa.String(length=20), nullable=True),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("evidence_refs", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column("trust_level", sa.String(length=20), nullable=False),
        sa.Column("authenticated_actor", sa.String(length=120), nullable=True),
        sa.Column("idempotency_key", sa.String(length=160), nullable=True),
        sa.Column("occurred_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_task_feedback_workspace_id"), "task_feedback", ["workspace_id"])
    op.create_index(op.f("ix_task_feedback_task_id"), "task_feedback", ["task_id"])
    op.create_index(op.f("ix_task_feedback_outcome_id"), "task_feedback", ["outcome_id"])
    op.create_index(op.f("ix_task_feedback_asset_id"), "task_feedback", ["asset_id"])
    op.create_index(op.f("ix_task_feedback_idempotency_key"), "task_feedback", ["idempotency_key"])
    op.create_index(op.f("ix_task_feedback_created_at"), "task_feedback", ["created_at"])
    op.create_index("ix_task_feedback_task", "task_feedback", ["task_id", "created_at"])
    op.create_index("ix_task_feedback_asset", "task_feedback", ["asset_id", "created_at"])

    op.create_table(
        "shadow_experiments",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("asset_id", sa.String(length=32), nullable=False),
        sa.Column("asset_type", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("candidate_version_id", sa.String(length=32), nullable=True),
        sa.Column("stable_version_id", sa.String(length=32), nullable=True),
        sa.Column("dataset_id", sa.String(length=32), nullable=True),
        sa.Column("provider_id", sa.String(length=32), nullable=True),
        sa.Column("model", sa.String(length=160), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("sampling", sa.JSON(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("report", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_shadow_experiments_workspace_id"), "shadow_experiments", ["workspace_id"])
    op.create_index(op.f("ix_shadow_experiments_asset_id"), "shadow_experiments", ["asset_id"])
    op.create_index(op.f("ix_shadow_experiments_status"), "shadow_experiments", ["status"])
    op.create_index(op.f("ix_shadow_experiments_created_at"), "shadow_experiments", ["created_at"])
    op.create_index("ix_shadow_experiments_asset_created", "shadow_experiments", ["asset_id", "created_at"])

    op.create_table(
        "release_policies",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("current_revision_id", sa.String(length=32), nullable=True),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "name", name="uq_release_policy_workspace_name"),
    )
    op.create_index(op.f("ix_release_policies_workspace_id"), "release_policies", ["workspace_id"])
    op.create_index(op.f("ix_release_policies_created_at"), "release_policies", ["created_at"])

    op.create_table(
        "release_policy_revisions",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("policy_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("environment", sa.String(length=20), nullable=False),
        sa.Column("application_id", sa.String(length=80), nullable=False),
        sa.Column("dataset_roles", sa.JSON(), nullable=False),
        sa.Column("min_independent_tasks", sa.Integer(), nullable=False),
        sa.Column("min_pass_rate", sa.Float(), nullable=False),
        sa.Column("min_quality_samples", sa.Integer(), nullable=False),
        sa.Column("observation_minutes", sa.Integer(), nullable=False),
        sa.Column("canary_stages", sa.JSON(), nullable=False),
        sa.Column("stage_min_samples", sa.Integer(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("frozen_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("frozen_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("policy_id", "revision", name="uq_release_policy_revision_number"),
    )
    op.create_index(op.f("ix_release_policy_revisions_workspace_id"), "release_policy_revisions", ["workspace_id"])
    op.create_index(op.f("ix_release_policy_revisions_policy_id"), "release_policy_revisions", ["policy_id"])
    op.create_index(op.f("ix_release_policy_revisions_name"), "release_policy_revisions", ["name"])
    op.create_index(op.f("ix_release_policy_revisions_created_at"), "release_policy_revisions", ["created_at"])
    op.create_index("ix_release_policy_revisions_policy_status", "release_policy_revisions", ["policy_id", "status"])

    op.create_table(
        "knowledge_entries",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("entry_key", sa.String(length=120), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("category", sa.String(length=40), nullable=False),
        sa.Column("application_id", sa.String(length=80), nullable=False),
        sa.Column("asset_id", sa.String(length=32), nullable=True),
        sa.Column("tool", sa.String(length=120), nullable=True),
        sa.Column("applicability", sa.JSON(), nullable=False),
        sa.Column("source_refs", sa.JSON(), nullable=False),
        sa.Column("trust_level", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("supersedes_id", sa.String(length=32), nullable=True),
        sa.Column("reviewed_by", sa.String(length=120), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("retired_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "entry_key", "revision", name="uq_knowledge_entry_key_revision"),
    )
    op.create_index(op.f("ix_knowledge_entries_workspace_id"), "knowledge_entries", ["workspace_id"])
    op.create_index(op.f("ix_knowledge_entries_entry_key"), "knowledge_entries", ["entry_key"])
    op.create_index(op.f("ix_knowledge_entries_created_at"), "knowledge_entries", ["created_at"])
    op.create_index("ix_knowledge_entries_status_workspace", "knowledge_entries", ["status", "workspace_id"])

    op.create_table(
        "pilot_observations",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workspace_id", sa.String(length=32), nullable=False),
        sa.Column("application_id", sa.String(length=80), nullable=False),
        sa.Column("asset_id", sa.String(length=32), nullable=True),
        sa.Column("experiment_id", sa.String(length=64), nullable=True),
        sa.Column("stage", sa.String(length=30), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("window_start", sa.DateTime(), nullable=True),
        sa.Column("window_end", sa.DateTime(), nullable=True),
        sa.Column("slo", sa.JSON(), nullable=False),
        sa.Column("metrics", sa.JSON(), nullable=False),
        sa.Column("decision", sa.JSON(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_pilot_observations_workspace_id"), "pilot_observations", ["workspace_id"])
    op.create_index(op.f("ix_pilot_observations_application_id"), "pilot_observations", ["application_id"])
    op.create_index(op.f("ix_pilot_observations_status"), "pilot_observations", ["status"])
    op.create_index(op.f("ix_pilot_observations_created_at"), "pilot_observations", ["created_at"])
    op.create_index("ix_pilot_observations_app_created", "pilot_observations", ["application_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_pilot_observations_app_created", table_name="pilot_observations")
    op.drop_index(op.f("ix_pilot_observations_created_at"), table_name="pilot_observations")
    op.drop_index(op.f("ix_pilot_observations_status"), table_name="pilot_observations")
    op.drop_index(op.f("ix_pilot_observations_application_id"), table_name="pilot_observations")
    op.drop_index(op.f("ix_pilot_observations_workspace_id"), table_name="pilot_observations")
    op.drop_table("pilot_observations")

    op.drop_index("ix_knowledge_entries_status_workspace", table_name="knowledge_entries")
    op.drop_index(op.f("ix_knowledge_entries_created_at"), table_name="knowledge_entries")
    op.drop_index(op.f("ix_knowledge_entries_entry_key"), table_name="knowledge_entries")
    op.drop_index(op.f("ix_knowledge_entries_workspace_id"), table_name="knowledge_entries")
    op.drop_table("knowledge_entries")

    op.drop_index("ix_release_policy_revisions_policy_status", table_name="release_policy_revisions")
    op.drop_index(op.f("ix_release_policy_revisions_created_at"), table_name="release_policy_revisions")
    op.drop_index(op.f("ix_release_policy_revisions_name"), table_name="release_policy_revisions")
    op.drop_index(op.f("ix_release_policy_revisions_policy_id"), table_name="release_policy_revisions")
    op.drop_index(op.f("ix_release_policy_revisions_workspace_id"), table_name="release_policy_revisions")
    op.drop_table("release_policy_revisions")

    op.drop_index(op.f("ix_release_policies_created_at"), table_name="release_policies")
    op.drop_index(op.f("ix_release_policies_workspace_id"), table_name="release_policies")
    op.drop_table("release_policies")

    op.drop_index("ix_shadow_experiments_asset_created", table_name="shadow_experiments")
    op.drop_index(op.f("ix_shadow_experiments_created_at"), table_name="shadow_experiments")
    op.drop_index(op.f("ix_shadow_experiments_status"), table_name="shadow_experiments")
    op.drop_index(op.f("ix_shadow_experiments_asset_id"), table_name="shadow_experiments")
    op.drop_index(op.f("ix_shadow_experiments_workspace_id"), table_name="shadow_experiments")
    op.drop_table("shadow_experiments")

    op.drop_index("ix_task_feedback_asset", table_name="task_feedback")
    op.drop_index("ix_task_feedback_task", table_name="task_feedback")
    op.drop_index(op.f("ix_task_feedback_created_at"), table_name="task_feedback")
    op.drop_index(op.f("ix_task_feedback_idempotency_key"), table_name="task_feedback")
    op.drop_index(op.f("ix_task_feedback_asset_id"), table_name="task_feedback")
    op.drop_index(op.f("ix_task_feedback_outcome_id"), table_name="task_feedback")
    op.drop_index(op.f("ix_task_feedback_task_id"), table_name="task_feedback")
    op.drop_index(op.f("ix_task_feedback_workspace_id"), table_name="task_feedback")
    op.drop_table("task_feedback")

    op.drop_index("ix_task_outcomes_experiment", table_name="task_outcomes")
    op.drop_index("ix_task_outcomes_asset_created", table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_updated_at"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_created_at"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_trust_level"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_label_status"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_experiment_id"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_version_id"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_asset_id"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_session_id"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_task_id"), table_name="task_outcomes")
    op.drop_index(op.f("ix_task_outcomes_workspace_id"), table_name="task_outcomes")
    op.drop_table("task_outcomes")
