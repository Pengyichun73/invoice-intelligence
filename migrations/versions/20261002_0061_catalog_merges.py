"""Record source approvals for merged field-semantic catalog drafts."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261002_0061_catalog_merges"
down_revision: str | None = "20261001_0060_example_projection_contract"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "field_semantic_catalog_merges",
        sa.Column("merge_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("catalog_version_id", sa.String(64), sa.ForeignKey(
            "field_semantic_catalog_versions.catalog_version_id", ondelete="RESTRICT",
        ), nullable=False, unique=True),
        sa.Column("schema_version", sa.String(64), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("source_alias_ids_json", sa.JSON(), nullable=False),
        sa.Column("source_decision_ids_json", sa.JSON(), nullable=False),
        sa.Column("projected_alias_count", sa.Integer(), nullable=False),
        sa.Column("idempotency_key_hash", sa.String(64), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('pending', 'ready')", name="ck_catalog_merge_status"),
        sa.UniqueConstraint("tenant_id", "idempotency_key_hash", name="uq_catalog_merge_idempotency"),
    )
    op.create_index("ix_field_semantic_catalog_merges_tenant_id", "field_semantic_catalog_merges", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_field_semantic_catalog_merges_tenant_id", table_name="field_semantic_catalog_merges")
    op.drop_table("field_semantic_catalog_merges")
