"""目录验收审计必须同时通过新建库及迁移约束。"""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, insert
from sqlalchemy.exc import IntegrityError

from invoice_intelligence.domain.governance import GovernanceAction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryGovernanceAuditRow,
)


@pytest.mark.parametrize("migrated", [False, True])
def test_all_governance_actions_are_persistable(migrated):
    engine = create_engine("sqlite://")
    table = MemoryGovernanceAuditRow.__table__
    with engine.begin() as connection:
        table.create(connection)
        if migrated:
            path = Path(__file__).resolve().parents[1] / (
                "migrations/versions/20261019_0068_catalog_discard_audit.py"
            )
            spec = importlib.util.spec_from_file_location("catalog_audit_migration", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.op = Operations(MigrationContext.configure(
                connection, opts={"target_metadata": table.metadata},
            ))
            module.downgrade()
            module.upgrade()
        for number, action in enumerate(GovernanceAction):
            connection.execute(insert(table).values(
                audit_id=str(number), tenant_id="isolated", action=action.value,
                resource_type="catalog_accuracy_validation", resource_id="run_isolated",
                reviewer_id="reviewer", reason="隔离回归", resource_version="index-isolated",
                idempotency_key_hash=f"{number:064x}", created_at=datetime.now(UTC),
            ))
        if migrated:
            with pytest.raises(RuntimeError, match="immutable"):
                module.downgrade()
        with pytest.raises(IntegrityError):
            connection.execute(insert(table).values(
                audit_id="invalid", tenant_id="isolated", action="untrusted_action",
                resource_type="catalog_accuracy_validation", resource_id="run_isolated",
                reviewer_id="reviewer", reason="隔离回归", idempotency_key_hash="f" * 64,
                created_at=datetime.now(UTC),
            ))
    engine.dispose()
