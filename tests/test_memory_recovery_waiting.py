from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.memory_admission_worker import (
    MemoryAdmissionWorker,
    MemoryAdmissionWorkerConfig,
)


def fixture():
    worker = object.__new__(MemoryAdmissionWorker)
    worker._config = MemoryAdmissionWorkerConfig("worker", 1, 1, 1, 60, 3, 1, 60)
    worker._clock = lambda: datetime.now(UTC)
    worker._recoveries = SimpleNamespace(retry_memory_recovery=AsyncMock(return_value=True))
    worker._business = SimpleNamespace(
        get_result=AsyncMock(return_value=None),
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                identity=SimpleNamespace(document_id="document"),
                status=SimpleNamespace(value="pending_review"),
            )
        ),
    )
    worker._service = SimpleNamespace(materialize_claimed_review_candidates=AsyncMock())
    record = SimpleNamespace(
        attempt_count=20,
        tenant_id="isolated",
        identity=SimpleNamespace(run_id="run", document_id="document"),
        recovery_id="recovery",
        trace_id="trace",
    )
    return worker, SimpleNamespace(record=record, worker_id="worker")


@pytest.mark.asyncio
async def test_pending_review_waits_without_exhausting_local_recovery_or_sending():
    worker, lease = fixture()
    await worker._process_recovery_lease(lease)
    options = worker._recoveries.retry_memory_recovery.await_args.kwargs
    assert options["next_attempt_at"] is not None
    assert options["error_code"] == "extraction_result_not_ready"
    worker._service.materialize_claimed_review_candidates.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code",
    [("failed", "permanent.workflow_failed"), ("completed", "completed_result_not_ready")],
)
async def test_terminal_run_does_not_wait_forever(status, code):
    worker, lease = fixture()
    worker._business.get_run.return_value.status.value = status
    await worker._process_recovery_lease(lease)
    options = worker._recoveries.retry_memory_recovery.await_args.kwargs
    assert options["next_attempt_at"] is None
    assert options["error_code"] == code


@pytest.mark.asyncio
async def test_result_wakeup_is_scoped_idempotent_and_preserves_attempts(tmp_path):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        MemoryReviewRecoveryRow,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
        SQLAlchemyBusinessRepository,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'waiting.db'}")
    MemoryReviewRecoveryRow.__table__.create(engine)
    now = datetime.now(UTC)
    with Session(engine) as session:
        for identity, tenant, code, active_lease in [
            ("ready", "isolated", "extraction_result_not_ready", False),
            ("tenant", "other", "extraction_result_not_ready", False),
            ("failed", "isolated", "permanent.workflow_failed", False),
            ("leased", "isolated", "extraction_result_not_ready", True),
        ]:
            session.add(
                MemoryReviewRecoveryRow(
                    recovery_id=identity,
                    tenant_id=tenant,
                    run_id="run",
                    document_id="document",
                    correction_id=identity,
                    trace_id=identity,
                    status="failed_retryable",
                    correction_event_ids_json=[],
                    original_result_json={},
                    reviewed_result_json={},
                    example_ids_json=[],
                    attempt_count=5,
                    next_attempt_at=None,
                    last_error_code=code,
                    last_error_at=now,
                    created_at=now,
                    updated_at=now,
                    worker_id="worker" if active_lease else None,
                    lease_token="synthetic" if active_lease else None,
                    lease_expires_at=now + timedelta(minutes=1) if active_lease else None,
                )
            )
        session.commit()
    repository = object.__new__(SQLAlchemyBusinessRepository)
    from sqlalchemy.orm import sessionmaker

    repository._sessions = sessionmaker(engine)
    assert await repository.wake_result_waiters("isolated", "run", now=now) == 1
    assert await repository.wake_result_waiters("isolated", "run", now=now) == 0
    with Session(engine) as session:
        rows = {row.recovery_id: row for row in session.scalars(select(MemoryReviewRecoveryRow))}
        assert all(row.attempt_count == 5 for row in rows.values())
        assert rows["ready"].next_attempt_at is not None
        assert all(rows[key].next_attempt_at is None for key in ("tenant", "failed", "leased"))
    engine.dispose()
