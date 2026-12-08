"""修复成功分支必须记录稳定执行引用，并通过真实 Repository 幂等落库。"""

from dataclasses import fields
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from invoice_intelligence.code_harness.application.services.worker import (
    HarnessWorkerConfig,
    HarnessWorkerService,
)
from invoice_intelligence.code_harness.domain.execution import (
    ExecutionBudget,
    HarnessTask,
    HarnessTaskStatus,
)
from invoice_intelligence.code_harness.domain.versions import ExecutionVersionBinding
from invoice_intelligence.code_harness.infrastructure.persistence.sqlalchemy_postmortems import (
    SQLAlchemyPostmortemRepository,
)
from invoice_intelligence.code_harness.workflow.state import HarnessStage, HarnessState
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    CodeHarnessPostmortemRow,
    CodeHarnessPostmortemSourceEventRow,
)


@pytest.mark.asyncio
async def test_successful_repair_records_execution_reference_and_replay_is_idempotent(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'harness.sqlite'}")
    for row in (CodeHarnessPostmortemRow, CodeHarnessPostmortemSourceEventRow):
        row.__table__.create(engine)
    now = datetime.now(UTC)
    versions = ExecutionVersionBinding(
        **{item.name: "synthetic-v1" for item in fields(ExecutionVersionBinding)}
    )
    task = HarnessTask(
        "task",
        "tenant",
        "repository",
        "request",
        HarnessTaskStatus.RUNNING,
        3,
        2,
        versions,
        ExecutionBudget(),
        None,
        now,
        now,
        trace_id="synthetic-trace",
    )
    state = HarnessState(
        task.task_id,
        task.tenant_id,
        task.trace_id,
        task.repository_id,
        "snapshot",
        1,
        versions,
        task.budget,
        2,
        HarnessStage.REPAIR_OR_FINISH,
        status=HarnessTaskStatus.SUCCEEDED,
        error_signatures=("synthetic-error",),
        patch_id="patch",
        source_revision="revision",
    )
    claimed = SimpleNamespace(
        task=task,
        attempt=SimpleNamespace(
            attempt_id="attempt", revision=3, worker_id="worker", lease_token="lease"
        ),
    )
    repository = SimpleNamespace(
        claim_next=AsyncMock(side_effect=[claimed, claimed, None]),
        update_task=AsyncMock(side_effect=lambda updated, **kwargs: updated),
        complete_attempt=AsyncMock(),
    )
    worker = HarnessWorkerService(
        repository=repository,
        workflow=SimpleNamespace(run=AsyncMock(return_value=state)),
        config=HarnessWorkerConfig("worker"),
        clock=lambda: now,
        postmortems=SQLAlchemyPostmortemRepository(engine),
    )
    try:
        assert (await worker.execute_one()).status is HarnessTaskStatus.SUCCEEDED
        assert (await worker.execute_one()).status is HarnessTaskStatus.SUCCEEDED
        assert await worker.execute_one() is None
        with Session(engine) as session:
            events = list(session.scalars(select(CodeHarnessPostmortemSourceEventRow)))
            cases = list(session.scalars(select(CodeHarnessPostmortemRow)))
            assert len(events) == len(cases) == 1
            assert events[0].tenant_id == "tenant"
            assert events[0].event_id == "harness:task:2"
            assert events[0].source_task_id == "task"
            assert events[0].source_execution_id == sha256(b"task|2").hexdigest()
            assert events[0].source_snapshot_id == "snapshot"
            assert events[0].source_patch_id == "patch"
            assert cases[0].occurrence_count == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("attempt", [0, 1, 2])
def test_shared_execution_id_preserves_legacy_encoding(attempt):
    from invoice_intelligence.code_harness.domain.execution import harness_execution_id

    assert harness_execution_id("task", attempt) == sha256(f"task|{attempt}".encode()).hexdigest()
