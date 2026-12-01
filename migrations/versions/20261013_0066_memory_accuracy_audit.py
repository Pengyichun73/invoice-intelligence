"""允许案例验收审计动作，不修改历史事实。"""

from alembic import op

revision = "20261013_0066_memory_accuracy_audit"
down_revision = "20261013_0065_catalog_accuracy_audit"
branch_labels = None
depends_on = None

_OLD = (
    "'approve_admission', 'reject_admission', 'quarantine_admission', 'requeue_admission', "
    "'approve_field_alias', 'reject_field_alias', 'disable_field_alias', 'delete_field_alias', "
    "'resolve_conflict', 'dismiss_conflict', 'disable_example', 'invalidate_schema', "
    "'rebuild_index', 'submit_feedback', 'revise_source_evidence', 'revise_reviewed_value', "
    "'create_catalog_validation', 'issue_catalog_acceptance'"
)
_NEW = "'create_memory_validation', 'issue_memory_acceptance'"


def upgrade() -> None:
    with op.batch_alter_table("memory_governance_audits") as batch:
        batch.drop_constraint("ck_memory_governance_audits_action", type_="check")
        batch.create_check_constraint("ck_memory_governance_audits_action",
                                      f"action IN ({_OLD}, {_NEW})")


def downgrade() -> None:
    if op.get_bind().exec_driver_sql(
        f"SELECT 1 FROM memory_governance_audits WHERE action IN ({_NEW}) LIMIT 1"
    ).first() is not None:
        raise RuntimeError("Cannot remove immutable memory accuracy audits")
    with op.batch_alter_table("memory_governance_audits") as batch:
        batch.drop_constraint("ck_memory_governance_audits_action", type_="check")
        batch.create_check_constraint("ck_memory_governance_audits_action", f"action IN ({_OLD})")
