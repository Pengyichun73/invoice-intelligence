"""保存每份 Gold 的脱敏配对判定，支持评估任务恢复。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260930_0057_memory_benefit_checkpoints"
down_revision: str | None = "20260930_0056_model_call_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "memory_benefit_checkpoints",
        sa.Column("checkpoint_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column(
            "run_id", sa.String(64),
            sa.ForeignKey("evaluation_jobs.job_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "document_id", sa.String(36),
            sa.ForeignKey("documents.document_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("document_checksum", sa.String(64), nullable=False),
        sa.Column("gold_checksum", sa.String(64), nullable=False),
        sa.Column("dataset_digest", sa.String(64), nullable=False),
        sa.Column("bindings_digest", sa.String(64), nullable=False),
        sa.Column("judgments_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("run_id", "document_id", name="uq_memory_benefit_checkpoint_document"),
    )
    op.create_index(
        "ix_memory_benefit_checkpoints_tenant_id",
        "memory_benefit_checkpoints", ["tenant_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_memory_benefit_checkpoints_tenant_id",
        table_name="memory_benefit_checkpoints",
    )
    op.drop_table("memory_benefit_checkpoints")
