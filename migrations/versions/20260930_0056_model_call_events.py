"""Persist content-free model call attempts for tenant-scoped inspection."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260930_0056_model_call_events"
down_revision: str | None = "20260930_0055_example_schema_migrations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "model_call_events",
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("source_type", sa.String(64), nullable=False),
        sa.Column("source_id", sa.String(128), nullable=False),
        sa.Column("batch_id", sa.String(64)),
        sa.Column("run_id", sa.String(64)),
        sa.Column("trace_id", sa.String(64)),
        sa.Column("operation", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model_version", sa.String(128), nullable=False),
        sa.Column("execution_id", sa.String(32), nullable=False),
        sa.Column("call_number", sa.Integer(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("latency_ms", sa.Float(), nullable=False),
        sa.Column("input_tokens", sa.Integer()),
        sa.Column("output_tokens", sa.Integer()),
        sa.Column("estimated_cost", sa.Float()),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_model_calls_tenant_time", "model_call_events", ["tenant_id", "occurred_at"])
    op.create_index("ix_model_calls_tenant_run", "model_call_events", ["tenant_id", "run_id"])
    op.create_index("ix_model_calls_tenant_batch", "model_call_events", ["tenant_id", "batch_id"])
    op.create_index("ix_model_calls_tenant_source", "model_call_events", ["tenant_id", "source_type", "source_id"])
    op.create_table(
        "model_decision_events",
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("source_type", sa.String(64), nullable=False),
        sa.Column("source_id", sa.String(128), nullable=False),
        sa.Column("batch_id", sa.String(64)),
        sa.Column("run_id", sa.String(64)),
        sa.Column("operation", sa.String(64), nullable=False),
        sa.Column("evidence_id", sa.String(128)),
        sa.Column("field_path", sa.String(128)),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("candidate_count", sa.Integer(), nullable=False),
        sa.Column("blocker_codes", sa.JSON(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_model_decisions_tenant_time", "model_decision_events", ["tenant_id", "occurred_at"])
    op.create_index("ix_model_decisions_tenant_run", "model_decision_events", ["tenant_id", "run_id"])
    op.create_index("ix_model_decisions_tenant_batch", "model_decision_events", ["tenant_id", "batch_id"])


def downgrade() -> None:
    op.drop_table("model_decision_events")
    op.drop_table("model_call_events")
