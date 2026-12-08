"""长版本绑定不超出现有存储列，修复来源必须指向真正成功的执行。"""

from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.code_harness.application.services.worker import (
    HarnessWorkerConfig,
    HarnessWorkerService,
    _version_scope,
)
from invoice_intelligence.code_harness.domain.errors import HarnessError
from invoice_intelligence.code_harness.domain.execution import (
    ExecutionBudget,
    HarnessTask,
    HarnessTaskStatus,
)
from invoice_intelligence.code_harness.domain.postmortem import PostmortemSourceEvent
from invoice_intelligence.code_harness.domain.versions import ExecutionVersionBinding
from invoice_intelligence.code_harness.workflow.state import HarnessStage, HarnessState


def test_long_version_scope_fits_existing_column_without_losing_identity():
    versions = ExecutionVersionBinding(
        **{name: "synthetic-v1" for name in ExecutionVersionBinding.__dataclass_fields__}
    )
    scope = _version_scope(versions)
    assert len(scope) <= 256
    changed = ExecutionVersionBinding(**{**versions.as_dict(), "model_version": "different-model"})
    assert _version_scope(changed) != scope


def test_version_scope_encoding_cannot_confuse_delimiters_in_values():
    from dataclasses import replace

    base = ExecutionVersionBinding(
        **{name: "v" for name in ExecutionVersionBinding.__dataclass_fields__}
    )
    first = replace(base, repository_version="a|snapshot_version=b", snapshot_version="c")
    second = replace(base, repository_version="a", snapshot_version="b|snapshot_version=c")
    assert _version_scope(first) != _version_scope(second)


@pytest.mark.asyncio
async def test_postmortem_points_to_successful_internal_repair_execution():
    now = datetime.now(UTC)
    versions = ExecutionVersionBinding(
        **{name: "synthetic-v1" for name in ExecutionVersionBinding.__dataclass_fields__}
    )
    task = HarnessTask(
        "task",
        "tenant",
        "repo",
        "request",
        HarnessTaskStatus.RUNNING,
        2,
        1,
        versions,
        ExecutionBudget(),
        None,
        now,
        now,
    )
    state = HarnessState(
        "task",
        "tenant",
        None,
        "repo",
        "snapshot",
        1,
        versions,
        task.budget,
        2,
        HarnessStage.REPAIR_OR_FINISH,
        status=HarnessTaskStatus.SUCCEEDED,
        error_signatures=("synthetic-error",),
        patch_id="patch",
    )
    postmortems = SimpleNamespace(record_source_event=AsyncMock())
    worker = HarnessWorkerService(
        repository=object(),
        workflow=object(),
        config=HarnessWorkerConfig("worker"),
        clock=lambda: now,
        postmortems=postmortems,
    )
    await worker._record_postmortem(task, state)
    event = postmortems.record_source_event.await_args.args[0]
    assert event.source_execution_id == sha256(b"task|2").hexdigest()
    assert event.event_id == "harness:task:1"


@pytest.mark.asyncio
async def test_postmortem_event_replay_cannot_return_a_foreign_tenant_case():
    from dataclasses import replace

    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from invoice_intelligence.code_harness.infrastructure.persistence import (
        sqlalchemy_postmortems as postmortem_store,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        CodeHarnessPostmortemRow,
        CodeHarnessPostmortemSourceEventRow,
    )

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    for table in (
        CodeHarnessPostmortemRow.__table__,
        CodeHarnessPostmortemSourceEventRow.__table__,
    ):
        table.create(engine)
    repository = postmortem_store.SQLAlchemyPostmortemRepository(engine)
    event = PostmortemSourceEvent(
        "event",
        "tenant",
        "f" * 64,
        "v1",
        "harness_success",
        "synthetic",
        "a" * 64,
        datetime.now(UTC),
    )
    try:
        own = await repository.record_source_event(event)
        replay = await repository.record_source_event(event)
        assert replay.postmortem_id == own.postmortem_id
        with pytest.raises(HarnessError):
            await repository.record_source_event(replace(event, tenant_id="foreign"))
    finally:
        engine.dispose()
