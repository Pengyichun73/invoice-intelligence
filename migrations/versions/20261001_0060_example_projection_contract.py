"""Persist the immutable reviewed-example projection contract."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261001_0060_example_projection_contract"
down_revision: str | None = "20261001_0059_correction_memory_1024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("index_versions") as batch:
        batch.add_column(sa.Column(
            "projection_contract", sa.String(length=32), nullable=False,
            server_default="legacy_values_v1",
        ))
        batch.create_check_constraint(
            "ck_index_versions_projection_contract",
            "projection_contract IN ('legacy_values_v1', 'field_pattern_v1')",
        )


def downgrade() -> None:
    with op.batch_alter_table("index_versions") as batch:
        batch.drop_constraint("ck_index_versions_projection_contract", type_="check")
        batch.drop_column("projection_contract")
