"""允许来源证据修订审计，保留所有旧操作及不可变记录。"""

from alembic import op

revision = "20261009_0063_source_evidence_audit"
down_revision = "20261006_0062_evaluation_index_lock"
branch_labels = None
depends_on = None

_ACTIONS = (
    "'approve_admission', 'reject_admission', 'quarantine_admission', "
    "'requeue_admission', 'approve_field_alias', 'reject_field_alias', "
    "'disable_field_alias', 'delete_field_alias', 'resolve_conflict', 'dismiss_conflict', "
    "'disable_example', 'invalidate_schema', 'rebuild_index', 'submit_feedback'"
)


def upgrade() -> None:
    with op.batch_alter_table("memory_governance_audits") as batch:
        batch.drop_constraint("ck_memory_governance_audits_action", type_="check")
        batch.create_check_constraint(
            "ck_memory_governance_audits_action",
            f"action IN ({_ACTIONS}, 'revise_source_evidence')",
        )


def downgrade() -> None:
    if op.get_bind().exec_driver_sql(
        "SELECT 1 FROM memory_governance_audits "
        "WHERE action = 'revise_source_evidence' LIMIT 1"
    ).first() is not None:
        raise RuntimeError("Cannot remove immutable source evidence revision audits")
    with op.batch_alter_table("memory_governance_audits") as batch:
        batch.drop_constraint("ck_memory_governance_audits_action", type_="check")
        batch.create_check_constraint("ck_memory_governance_audits_action", f"action IN ({_ACTIONS})")
