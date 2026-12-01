"""为隔离配对任务保存索引内容锁；不改业务或 Checkpointer 表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261006_0062_evaluation_index_lock"
down_revision: str | None = "20261002_0061_catalog_merges"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("evaluation_jobs", sa.Column("index_content_digest", sa.String(64)))
    op.add_column("evaluation_jobs", sa.Column(
        "index_isolated", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))


def downgrade() -> None:
    op.drop_column("evaluation_jobs", "index_isolated")
    op.drop_column("evaluation_jobs", "index_content_digest")
