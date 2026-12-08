"""冲突决定必须先于复核任务写入，失败时整个事务回滚。"""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import (
    ResourceConflictError,
    ServiceUnavailableError,
    WorkflowPersistenceError,
)
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.domain.admission import (
    MemoryConflictRecord,
    MemoryConflictReevaluationTarget,
    MemoryConflictReevaluationTargetType,
    MemoryConflictResolutionDecision,
    MemoryConflictStatus,
)
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_admission import (
    SQLAlchemyMemoryConflictRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    MemoryConflictReevaluationRequestRow,
    MemoryConflictResolutionDecisionRow,
    MemoryConflictRow,
    ReviewedExampleRow,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_child", [False, True])
async def test_parent_order_idempotency_and_atomic_rollback(fail_child):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            ReviewedExampleRow(
                example_id="example-1",
                tenant_id="tenant-a",
                replay_key="replay-1",
                semantic_fingerprint="fp-1",
                source_feedback_id="feedback-1",
                document_id="document-1",
                run_id="run-1",
                document_type="invoice",
                field_path="invoice_number",
                schema_version="5.0.0",
                catalog_version="catalog-1",
                model_version_id="model-1",
                prompt_version_id="prompt-1",
                label_type="confirmed_correct",
                evidence_reference_json={},
                reviewer_id="reviewer-1",
                is_reviewed=True,
                is_valid=True,
                occurrence_count=1,
                created_at=now,
                updated_at=now,
                last_seen_at=now,
            )
        )
    repo = SQLAlchemyMemoryConflictRepository(engine)
    record = MemoryConflictRecord(
        conflict_id="conflict-1",
        tenant_id="tenant-a",
        example_ids=("example-1",),
        document_type="invoice",
        field_path="invoice_number",
        schema_version="5.0.0",
        conflict_type="value_conflict",
        fingerprint="fp-conflict",
        reason_codes=("conflict",),
        evidence_references=("evidence-1",),
        status=MemoryConflictStatus.OPEN,
        detected_at=now,
        resolved_at=None,
        resolution_decision_id=None,
    )
    await repo.save(record)
    # 上游模型/文档使用隔离占位事实；被测治理事务必须启用真实外键。
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    decision = MemoryConflictResolutionDecision(
        resolution_decision_id="resolution-1",
        tenant_id="tenant-a",
        conflict_id="conflict-1",
        previous_status=MemoryConflictStatus.OPEN,
        target_status=MemoryConflictStatus.DISMISSED,
        selected_canonical_field_path=None,
        reviewer_id="reviewer-1",
        reason="context_verified",
        resolution_note=None,
        idempotency_key_hash="key-1",
        policy_version="policy-1",
        decided_at=now,
        reevaluation_targets=(
            MemoryConflictReevaluationTarget(
                MemoryConflictReevaluationTargetType.MEMORY_ADMISSION, "example-1"
            ),
        ),
    )

    @event.listens_for(engine, "before_cursor_execute")
    def fail_child_write(_connection, _cursor, statement, _parameters, _context, _many):
        if fail_child and statement.startswith("INSERT INTO memory_conflict_reevaluation_requests"):
            raise OperationalError("controlled child failure", {}, Exception("isolated failure"))

    try:
        if fail_child:
            with pytest.raises(WorkflowPersistenceError):
                await repo.resolve_with_decision(decision)
        else:
            assert (
                await repo.resolve_with_decision(decision)
            ).status is MemoryConflictStatus.DISMISSED
            assert (
                await repo.resolve_with_decision(decision)
            ).resolution_decision_id == "resolution-1"
        with Session(engine) as session:
            assert session.scalar(
                select(func.count()).select_from(MemoryConflictResolutionDecisionRow)
            ) == (0 if fail_child else 1)
            assert session.scalar(
                select(func.count()).select_from(MemoryConflictReevaluationRequestRow)
            ) == (0 if fail_child else 1)
            assert session.get(MemoryConflictRow, "conflict-1").status == (
                "open" if fail_child else "dismissed"
            )
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
async def test_storage_failure_is_not_reported_as_stale_state(concurrent):
    now = datetime.now(UTC)
    record = MemoryConflictRecord(
        conflict_id="conflict-1",
        tenant_id="tenant-a",
        example_ids=("example-1",),
        document_type="invoice",
        field_path="invoice_number",
        schema_version="5.0.0",
        conflict_type="value_conflict",
        fingerprint="fp-conflict",
        reason_codes=("conflict",),
        evidence_references=("evidence-1",),
        status=MemoryConflictStatus.OPEN,
        detected_at=now,
        resolved_at=None,
        resolution_decision_id=None,
    )
    latest = (
        replace(
            record,
            status=MemoryConflictStatus.DISMISSED,
            resolved_at=now,
            resolution_decision_id="other",
        )
        if concurrent
        else record
    )
    instance = object.__new__(MemoryGovernanceService)
    instance._conflict_resolution_policy_version = "policy-1"
    instance._conflicts = SimpleNamespace(
        get=AsyncMock(side_effect=[record, latest]),
        get_resolution_by_idempotency_hash=AsyncMock(return_value=None),
        resolve_with_decision=AsyncMock(side_effect=WorkflowPersistenceError("controlled failure")),
    )
    context = TrustedTenantContext(
        "tenant-a", "reviewer-1", frozenset({MemoryPermission.GOVERN.value})
    )
    with pytest.raises(ResourceConflictError if concurrent else ServiceUnavailableError):
        await instance.dismiss_field_semantic_conflict(
            context,
            "conflict-1",
            expected_status=MemoryConflictStatus.OPEN,
            reason="context_verified",
            selected_canonical_field_path=None,
            resolution_note=None,
            idempotency_key="test-conflict-key",
        )
