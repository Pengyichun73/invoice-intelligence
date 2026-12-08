"""同租户同仓库同修订的不可变快照应复用，不因任务ID不同而伪冲突。"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.pool import StaticPool

from invoice_intelligence.code_harness.domain.errors import HarnessError
from invoice_intelligence.code_harness.domain.repository import (
    FileKind,
    RepositorySnapshot,
    SnapshotFile,
)
from invoice_intelligence.code_harness.domain.versions import ExecutionVersionBinding
from invoice_intelligence.code_harness.infrastructure.persistence.sqlalchemy_facts import (
    SQLAlchemyHarnessFactRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import CodeHarnessSnapshotRow


@pytest.mark.asyncio
async def test_same_repository_revision_reuses_snapshot_and_keeps_conflicts_closed():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    CodeHarnessSnapshotRow.__table__.create(engine)
    versions = ExecutionVersionBinding(
        **{name: "synthetic" for name in ExecutionVersionBinding.__dataclass_fields__}
    )
    snapshot = RepositorySnapshot(
        "first",
        "tenant",
        "repo",
        1,
        "revision",
        "a" * 64,
        (SnapshotFile("calc.py", "b" * 64, 10, FileKind.TEXT),),
        versions,
    )
    repository = SQLAlchemyHarnessFactRepository(engine)
    now = datetime.now(UTC)
    try:
        await repository.save_snapshot(snapshot, created_at=now)
        reused = await repository.save_snapshot(
            replace(snapshot, snapshot_id="second"), created_at=now
        )
        assert reused.snapshot_id == "first"
        with pytest.raises(HarnessError):
            await repository.save_snapshot(
                replace(snapshot, snapshot_id="changed", manifest_checksum_sha256="c" * 64),
                created_at=now,
            )
        with pytest.raises(HarnessError):
            await repository.save_snapshot(replace(snapshot, tenant_id="foreign"), created_at=now)
        with engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(CodeHarnessSnapshotRow)) == 1
    finally:
        engine.dispose()
