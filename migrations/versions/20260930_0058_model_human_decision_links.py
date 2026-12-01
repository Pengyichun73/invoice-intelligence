"""Link persisted human facts to exact model proposals without invoice content."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260930_0058_model_human_decision_links"
down_revision: str | None = "20260930_0057_memory_benefit_checkpoints"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("model_decision_events", sa.Column("proposal_id", sa.String(128)))
    op.create_index("ix_model_decisions_tenant_proposal", "model_decision_events", ["tenant_id", "operation", "proposal_id"])
    op.create_table(
        "model_human_decision_links",
        sa.Column("tenant_id", sa.String(128), primary_key=True),
        sa.Column("fact_type", sa.String(64), primary_key=True),
        sa.Column("fact_id", sa.String(128), primary_key=True),
        sa.Column("model_event_id", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer()),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_model_human_links_tenant_event", "model_human_decision_links", ["tenant_id", "model_event_id"])


def downgrade() -> None:
    op.drop_table("model_human_decision_links")
    op.drop_index("ix_model_decisions_tenant_proposal", table_name="model_decision_events")
    op.drop_column("model_decision_events", "proposal_id")
