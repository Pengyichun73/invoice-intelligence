"""Replace disposable pgvector correction projections with 1024-dimension storage."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "20261001_0059_correction_memory_1024"
down_revision: str | None = "20260930_0058_model_human_decision_links"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(sa.text("DELETE FROM correction_memory_sources"))
    op.execute(sa.text("DELETE FROM correction_memories"))
    op.drop_index("ix_correction_memories_embedding_hnsw", table_name="correction_memories")
    op.alter_column(
        "correction_memories", "embedding", existing_type=Vector(1536),
        type_=Vector(1024), postgresql_using="embedding::vector(1024)",
        existing_nullable=False,
    )
    op.create_index(
        "ix_correction_memories_embedding_hnsw", "correction_memories", ["embedding"],
        postgresql_using="hnsw", postgresql_ops={"embedding": "vector_cosine_ops"},
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    if op.get_bind().exec_driver_sql("SELECT 1 FROM correction_memories LIMIT 1").first():
        raise RuntimeError("Cannot downgrade nonempty 1024-dimensional correction memory")
    op.drop_index("ix_correction_memories_embedding_hnsw", table_name="correction_memories")
    op.alter_column(
        "correction_memories", "embedding", existing_type=Vector(1024),
        type_=Vector(1536), postgresql_using="embedding::vector(1536)",
        existing_nullable=False,
    )
    op.create_index(
        "ix_correction_memories_embedding_hnsw", "correction_memories", ["embedding"],
        postgresql_using="hnsw", postgresql_ops={"embedding": "vector_cosine_ops"},
    )
