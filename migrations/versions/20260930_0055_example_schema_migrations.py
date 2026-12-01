"""Track immutable source-to-target example Schema migration facts."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260930_0055_example_schema_migrations"
down_revision: str | None = "20260929_0054_delete_field_alias"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "example_schema_migrations",
        sa.Column("tenant_id", sa.String(128), primary_key=True),
        sa.Column("source_example_id", sa.String(64), sa.ForeignKey(
            "reviewed_examples.example_id", ondelete="RESTRICT"
        ), primary_key=True),
        sa.Column("target_example_id", sa.String(64), sa.ForeignKey(
            "reviewed_examples.example_id", ondelete="RESTRICT"
        ), nullable=False, unique=True),
        sa.Column("source_schema_version", sa.String(64), nullable=False),
        sa.Column("target_schema_version", sa.String(64), nullable=False),
        sa.Column("source_checksum", sa.String(64), nullable=False),
        sa.Column("snapshot_checksum", sa.String(64), nullable=False),
        sa.Column("migrated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    if op.get_bind().exec_driver_sql(
        "SELECT 1 FROM example_schema_migrations LIMIT 1"
    ).first() is not None:
        raise RuntimeError("Cannot remove immutable example migration audit")
    op.drop_table("example_schema_migrations")
