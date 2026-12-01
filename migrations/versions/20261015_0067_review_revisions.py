"""独立重新审核任务和旧来源挂起，不修改历史事实。"""

from alembic import op

from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ReviewRevisionRow,
    ReviewRevisionSourceRow,
)

revision = "20261015_0067_review_revisions"
down_revision = "20261013_0066_memory_accuracy_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ReviewRevisionRow.__table__.create(op.get_bind())
    ReviewRevisionSourceRow.__table__.create(op.get_bind())


def downgrade() -> None:
    if op.get_bind().exec_driver_sql("SELECT 1 FROM review_revisions LIMIT 1").first():
        raise RuntimeError("Cannot remove immutable review revision facts")
    ReviewRevisionSourceRow.__table__.drop(op.get_bind())
    ReviewRevisionRow.__table__.drop(op.get_bind())
