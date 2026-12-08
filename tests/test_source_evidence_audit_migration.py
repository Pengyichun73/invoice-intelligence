"""来源修订审计约束迁移与旧记录保护。"""

from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError


def test_revision_audit_migration_preserves_records_and_rejects_unknown_actions():
    migration = import_module("migrations.versions.20261009_0063_source_evidence_audit")
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE memory_governance_audits (audit_id TEXT PRIMARY KEY, action TEXT, "
            "CONSTRAINT ck_memory_governance_audits_action CHECK "
            f"(action IN ({migration._ACTIONS})))"
        )
        connection.exec_driver_sql(
            "INSERT INTO memory_governance_audits VALUES ('old', 'approve_admission')"
        )
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        connection.exec_driver_sql(
            "INSERT INTO memory_governance_audits VALUES ('new', 'revise_source_evidence')"
        )
        assert (
            connection.exec_driver_sql("SELECT count(*) FROM memory_governance_audits").scalar()
            == 2
        )
        with pytest.raises(IntegrityError):
            connection.exec_driver_sql(
                "INSERT INTO memory_governance_audits VALUES ('bad', 'unknown')"
            )
        with pytest.raises(RuntimeError, match="immutable"):
            migration.downgrade()
