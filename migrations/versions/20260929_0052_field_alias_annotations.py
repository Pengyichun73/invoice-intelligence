"""Persist source-bound alias annotations and durable suggestion tasks."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260929_0052_field_alias_annotations"
down_revision: str | None = "20260928_0051_invoice_owner_lists"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "field_alias_annotations",
        sa.Column("annotation_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("run_id", sa.String(64), sa.ForeignKey("extraction_runs.run_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("document_id", sa.String(36), sa.ForeignKey("documents.document_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("document_checksum", sa.String(64), nullable=False),
        sa.Column("reviewer_id", sa.String(128), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("box_json", sa.JSON(), nullable=False),
        sa.Column("observed_label", sa.String(256), nullable=False),
        sa.Column("canonical_field_path", sa.String(512), nullable=False),
        sa.Column("reason", sa.String(512), nullable=False),
        sa.Column("candidate_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_field_alias_annotations_tenant_id", "field_alias_annotations", ["tenant_id"])
    op.create_index("ix_field_alias_annotations_source", "field_alias_annotations", ["tenant_id", "run_id", "created_at"])
    op.create_table(
        "field_alias_suggestion_jobs",
        sa.Column("job_id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("run_id", sa.String(64), sa.ForeignKey("extraction_runs.run_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("document_id", sa.String(36), sa.ForeignKey("documents.document_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("requested_by", sa.String(128), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("suggestions_json", sa.JSON(), nullable=False),
        sa.Column("model_version", sa.String(128), nullable=True),
        sa.Column("failure_code", sa.String(128), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.String(64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_field_alias_suggestion_jobs_tenant_id", "field_alias_suggestion_jobs", ["tenant_id"])
    op.create_index("ix_field_alias_suggestion_jobs_status", "field_alias_suggestion_jobs", ["status"])
    op.create_index("ix_field_alias_suggestion_jobs_pending", "field_alias_suggestion_jobs", ["status", "lease_expires_at", "created_at"])


def downgrade() -> None:
    op.drop_table("field_alias_suggestion_jobs")
    op.drop_table("field_alias_annotations")
