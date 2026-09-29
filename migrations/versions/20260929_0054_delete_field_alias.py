"""Allow audited soft deletion of field aliases."""

from collections.abc import Sequence

from alembic import op

revision: str = "20260929_0054_delete_field_alias"
down_revision: str | None = "20260929_0053_reject_field_alias"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTIONS = (
    "'approve_admission', 'reject_admission', 'quarantine_admission', "
    "'requeue_admission', 'approve_field_alias', 'reject_field_alias', "
    "'disable_field_alias', 'resolve_conflict', 'dismiss_conflict', "
    "'disable_example', 'invalidate_schema', 'rebuild_index', 'submit_feedback'"
)


def upgrade() -> None:
    with op.batch_alter_table("memory_governance_audits") as batch:
        batch.drop_constraint("ck_memory_governance_audits_action", type_="check")
        batch.create_check_constraint(
            "ck_memory_governance_audits_action",
            f"action IN ({_ACTIONS}, 'delete_field_alias')",
        )


def downgrade() -> None:
    used = op.get_bind().exec_driver_sql(
        "SELECT 1 FROM memory_governance_audits "
        "WHERE action = 'delete_field_alias' LIMIT 1"
    ).first()
    if used is not None:
        raise RuntimeError("Cannot remove immutable field alias deletion audits")
    with op.batch_alter_table("memory_governance_audits") as batch:
        batch.drop_constraint("ck_memory_governance_audits_action", type_="check")
        batch.create_check_constraint(
            "ck_memory_governance_audits_action", f"action IN ({_ACTIONS})",
        )
