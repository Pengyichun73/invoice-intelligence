"""验收重试沿用同一任务，仅使用隔离SQLite。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.workflow import WorkflowIdentity
from invoice_intelligence.infrastructure.persistence.sqlalchemy_extraction_queue import (
    SQLAlchemyExtractionQueueRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    DocumentRow,
    ExtractionResultRow,
    ExtractionRunRow,
    ExtractionWorkItemRow,
    IdempotencyRequestRow,
    MemoryReviewRecoveryRow,
    ModelCallEventRow,
    ReviewTaskRow,
    StoredObjectRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


@pytest.fixture
def queue(tmp_path):
    engine = create_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'retry.sqlite').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(
        engine,
        tables=[
            StoredObjectRow.__table__,
            DocumentRow.__table__,
            ExtractionRunRow.__table__,
            ExtractionWorkItemRow.__table__,
            ExtractionResultRow.__table__,
            ModelCallEventRow.__table__,
            ReviewTaskRow.__table__,
            MemoryReviewRecoveryRow.__table__,
            IdempotencyRequestRow.__table__,
        ],
    )
    yield (
        SQLAlchemyExtractionQueueRepository(engine),
        SQLAlchemyBusinessRepository(engine, PydanticExtractionStateCodec()),
        engine,
    )
    engine.dispose()


async def failed(queue):
    q, business, _ = queue
    await business.save_document(
        DocumentReference("doc", "memory://stub", "image/png", "d" * 64, 10), "tenant"
    )
    await q.enqueue_start(
        WorkflowIdentity(thread_id="thread", run_id="run", document_id="doc"),
        "tenant",
        idempotency_hash="key",
        request_hash="hash",
        trace_id=None,
        actor_id="actor",
    )
    lease = await q.claim("worker", 60)
    assert await q.retry(lease, error_code="ResourceConflictError", max_attempts=1, delay_seconds=0)
    return await q.failed_start("tenant", "run")


async def test_retry_is_atomic_preserves_failure_and_attempt_budget(queue):
    snapshot = await failed(queue)
    q, business, engine = queue
    before = await business.get_run("run", "tenant")
    assert not await q.requeue_failed_start("other", snapshot, trace_id=None)
    assert not await q.requeue_failed_start(
        "tenant", replace(snapshot, attempt_count=9), trace_id=None
    )
    assert await q.requeue_failed_start("tenant", snapshot, trace_id=None)
    assert not await q.requeue_failed_start("tenant", snapshot, trace_id=None)
    after = await business.get_run("run", "tenant")
    assert after.identity == before.identity
    assert after.failure_message == before.failure_message
    with Session(engine) as session:
        task = session.scalar(select(ExtractionWorkItemRow))
        assert task.task_id == snapshot.task_id
        assert task.attempt_count == 1
        assert task.last_error_code == "ResourceConflictError"
    assert (await q.claim("worker", 60)).attempt_count == 2


async def test_model_send_blocks_snapshot_and_cas(queue):
    snapshot = await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        session.add(
            ModelCallEventRow(
                event_id="event",
                tenant_id="tenant",
                source_type="extraction",
                source_id=snapshot.task_id,
                run_id="run",
                operation="vision",
                provider="qwen",
                model_version="stub",
                execution_id="e" * 32,
                call_number=1,
                attempt_number=1,
                outcome="failed",
                latency_ms=1,
                occurred_at=datetime.now(UTC),
            )
        )
    assert await q.failed_start("tenant", "run") is None
    assert not await q.requeue_failed_start("tenant", snapshot, trace_id=None)


async def test_result_blocks_retry_without_overwriting(queue):
    snapshot = await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        session.add(
            ExtractionResultRow(
                run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
            )
        )
    assert await q.failed_start("tenant", "run") is None
    assert not await q.requeue_failed_start("tenant", snapshot, trace_id=None)


async def test_cross_tenant_failed_snapshot_is_hidden(queue):
    await failed(queue)
    assert await queue[0].failed_start("other", "run") is None


async def test_concurrent_retry_only_requeues_once(queue):
    snapshot = await failed(queue)
    results = await asyncio.gather(
        *(queue[0].requeue_failed_start("tenant", snapshot, trace_id=None) for _ in range(2))
    )
    assert results.count(True) == 1


@pytest.mark.parametrize(
    "change", [None, "success", "result", "lease", "pending", "incomplete", "wrong_operation"]
)
async def test_independent_attempt_only_for_exhausted_transient_failures(queue, change):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        for attempt in (1, 3) if change == "incomplete" else (1, 2, 3):
            session.add(
                ModelCallEventRow(
                    event_id=f"send-{attempt}",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation=("other" if change == "wrong_operation" else "vision_extraction"),
                    provider="qwen",
                    model_version="stub",
                    execution_id="e" * 32,
                    call_number=1,
                    attempt_number=attempt,
                    outcome="success"
                    if change == "success" and attempt == 1
                    else "transient_error",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
        task = session.scalar(select(ExtractionWorkItemRow))
        if change == "lease":
            task.claim_token = "lease"
        if change == "pending":
            task.status = "pending"
        if change == "result":
            session.add(
                ExtractionResultRow(
                    run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
                )
            )
    assert await q.failed_transient_execution("tenant", "run") is (change is None)
    assert not await q.failed_transient_execution("other", "run")


@pytest.mark.parametrize("count", [1, 2, 4, 7])
async def test_terminal_transient_failure_supports_configured_provider_retries(queue, count):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        for number in range(1, count + 1):
            session.add(
                ModelCallEventRow(
                    event_id=f"single-{number}",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation="vision_extraction",
                    provider="mock",
                    model_version="mock",
                    execution_id="e" * 32,
                    call_number=1,
                    attempt_number=number,
                    outcome="transient_error",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
    assert await q.failed_transient_execution("tenant", "run")


@pytest.mark.parametrize(
    "change",
    [
        None,
        "code",
        "outcome",
        "operation",
        "lease",
        "pending",
        "result",
        "extra_send",
    ],
)
async def test_access_failure_proof_is_separate_from_automatic_retry(queue, change):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        session.get(ExtractionRunRow, "run").failure_message = (
            "extract_invoice failed: VisionExtractionError [vision.remote.access_denied]"
            if change != "code"
            else "extract_invoice failed: contract_invalid"
        )
        for attempt in range(1, 3 if change == "extra_send" else 2):
            session.add(
                ModelCallEventRow(
                    event_id=f"access-{attempt}",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation=("other" if change == "operation" else "vision_extraction"),
                    provider="mock",
                    model_version="mock",
                    execution_id="e" * 32,
                    call_number=1,
                    attempt_number=attempt,
                    outcome="schema_error" if change == "outcome" else "access_error",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
        task = session.scalar(select(ExtractionWorkItemRow))
        if change == "lease":
            task.claim_token = "lease"
        if change == "pending":
            task.status = "pending"
        if change == "result":
            session.add(
                ExtractionResultRow(
                    run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
                )
            )
    assert await q.failed_access_execution("tenant", "run") is (change is None)
    assert not await q.failed_access_execution("other", "run")
    assert not await q.failed_transient_execution("tenant", "run")
    assert await q.failed_start("tenant", "run") is None


@pytest.mark.parametrize(
    "code",
    [
        "vision.response.contract_invalid",
        "vision.qwen.schema_retry_exhausted",
        "vision.openai.schema_retry_exhausted",
    ],
)
async def test_contract_failure_never_grants_independent_or_same_run_retry(queue, code):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        session.get(ExtractionRunRow, "run").failure_message = f"extract_invoice failed: [{code}]"
        for attempt in range(1, 4):
            session.add(
                ModelCallEventRow(
                    event_id=f"contract-{attempt}",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation="vision_extraction",
                    provider="mock",
                    model_version="mock",
                    execution_id="e" * 32,
                    call_number=1,
                    attempt_number=attempt,
                    outcome="schema_error",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
    assert not await q.failed_transient_execution("tenant", "run")
    assert await q.failed_start("tenant", "run") is None
    assert await q.failed_postprocessing_execution("tenant", "run") is None


@pytest.mark.parametrize(
    "change", [None, "scope", "lease", "pending", "result", "failure", "operation", "extra_send"]
)
async def test_postprocessing_snapshot_requires_saved_success_and_no_outputs(queue, change):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        run = session.get(ExtractionRunRow, "run")
        run.failure_message = (
            "extract_invoice failed: ValueError"
            if change != "failure"
            else "other failed: ValueError"
        )
        for i, operation in enumerate(("vision_extraction", "field_pattern_batch_matching")):
            session.add(
                ModelCallEventRow(
                    event_id=f"success-{i}",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation=operation,
                    provider="qwen",
                    model_version="stub",
                    execution_id="e" * 32,
                    call_number=i + 1,
                    attempt_number=1,
                    outcome="transient_error" if change == "operation" else "success",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
        task = session.scalar(select(ExtractionWorkItemRow))
        if change == "lease":
            task.claim_token = "lease"
        if change == "pending":
            task.status = "pending"
        if change == "result":
            session.add(
                ExtractionResultRow(
                    run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
                )
            )
        if change == "extra_send":
            session.add(
                ModelCallEventRow(
                    event_id="extra",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation="field_pattern_batch_matching",
                    provider="qwen",
                    model_version="stub",
                    execution_id="e" * 32,
                    call_number=3,
                    attempt_number=1,
                    outcome="success",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
    evidence = await q.failed_postprocessing_execution(
        "other" if change == "scope" else "tenant", "run"
    )
    assert (evidence is not None) is (change is None)
    if evidence:
        assert len(evidence.evidence_checksum) == 64
        assert await q.failed_postprocessing_execution("tenant", "run") == evidence


@pytest.mark.parametrize(
    "change",
    [
        None,
        "scope",
        "lease",
        "result",
        "vision",
        "text_success",
        "extra_send",
        "execution",
        "failure",
        "pending",
        "attempt",
    ],
)
async def test_text_retry_requires_one_successful_visual_and_one_failed_text(queue, change):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        run = session.get(ExtractionRunRow, "run")
        run.failure_message = (
            "extract_invoice failed: VisionExtractionError"
            if change == "failure"
            else "extract_invoice failed: QwenRemoteRequestError"
        )
        for i, operation in enumerate(("vision_extraction", "field_pattern_batch_matching")):
            outcome = "success" if i == 0 else "request_error"
            if change == "vision" and i == 0:
                outcome = "request_error"
            if change == "text_success" and i == 1:
                outcome = "success"
            session.add(
                ModelCallEventRow(
                    event_id=f"text-retry-{i}",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation=operation,
                    provider="local_codex",
                    model_version="stub",
                    execution_id="other" if change == "execution" and i else "e",
                    call_number=i + 1,
                    attempt_number=2 if change == "attempt" and i else 1,
                    outcome=outcome,
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
        task = session.scalar(select(ExtractionWorkItemRow))
        if change == "lease":
            task.claim_token = "active"
        if change == "pending":
            task.status = "pending"
        if change == "result":
            session.add(
                ExtractionResultRow(
                    run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
                )
            )
        if change == "extra_send":
            session.add(
                ModelCallEventRow(
                    event_id="extra",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation="field_pattern_batch_matching",
                    provider="local_codex",
                    model_version="stub",
                    execution_id="e",
                    call_number=3,
                    attempt_number=1,
                    outcome="request_error",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
    evidence = await q.failed_postprocessing_execution(
        "other" if change == "scope" else "tenant",
        "run",
    )
    assert (evidence is not None) is (change is None)
    assert not await q.failed_transient_execution("tenant", "run")
    if evidence:
        assert evidence.reason_code == "saved_visual_text_request_failure"
        assert evidence == await q.failed_postprocessing_execution("tenant", "run")


async def test_transient_text_failure_allows_only_fresh_transient_recovery(queue):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        session.get(
            ExtractionRunRow, "run"
        ).failure_message = "extract_invoice failed: QwenRemoteUnavailableError"
        for i, (operation, outcome) in enumerate(
            (
                ("vision_extraction", "success"),
                ("field_pattern_batch_matching", "transient_error"),
            )
        ):
            session.add(
                ModelCallEventRow(
                    event_id=f"transient-text-{i}",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation=operation,
                    provider="local_codex",
                    model_version="stub",
                    execution_id="e",
                    call_number=i + 1,
                    attempt_number=1,
                    outcome=outcome,
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
    evidence = await q.failed_postprocessing_execution("tenant", "run")
    assert evidence is not None
    assert evidence.reason_code == "saved_visual_text_transient_failure"
    assert await q.failed_transient_execution("tenant", "run")


@pytest.mark.parametrize(
    "change",
    [
        None,
        "scope",
        "lease",
        "pending",
        "result",
        "failure",
        "operation",
        "outcome",
        "attempt",
        "call",
        "extra_send",
    ],
)
async def test_retrieval_failure_reuses_only_one_completed_visual(queue, change):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        run = session.get(ExtractionRunRow, "run")
        run.failure_message = (
            "other failed: ValueError"
            if change == "failure"
            else "retrieve_correction_context failed: ValueError"
        )
        session.add(
            ModelCallEventRow(
                event_id="visual",
                tenant_id="tenant",
                source_type="extraction",
                source_id="run",
                run_id="run",
                operation="other" if change == "operation" else "vision_extraction",
                provider="mock",
                model_version="stub",
                execution_id="execution",
                call_number=2 if change == "call" else 1,
                attempt_number=2 if change == "attempt" else 1,
                outcome="request_error" if change == "outcome" else "success",
                latency_ms=1,
                occurred_at=datetime.now(UTC),
            )
        )
        task = session.scalar(select(ExtractionWorkItemRow))
        if change == "lease":
            task.claim_token = "active"
        if change == "pending":
            task.status = "pending"
        if change == "result":
            session.add(
                ExtractionResultRow(
                    run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
                )
            )
        if change == "extra_send":
            session.add(
                ModelCallEventRow(
                    event_id="text",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation="field_pattern_batch_matching",
                    provider="mock",
                    model_version="stub",
                    execution_id="execution",
                    call_number=2,
                    attempt_number=1,
                    outcome="success",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
    evidence = await q.failed_postprocessing_execution(
        "other" if change == "scope" else "tenant",
        "run",
    )
    assert (evidence is not None) is (change is None)
    assert not await q.failed_transient_execution("tenant", "run")
    if evidence:
        assert evidence.reason_code == "saved_visual_retrieval_failure"
        assert evidence == await q.failed_postprocessing_execution("tenant", "run")


@pytest.mark.parametrize(
    "change", [None, "scope", "lease", "result", "attempt", "extra_send", "success"]
)
async def test_reused_visual_text_failure_provides_only_execution_proof(queue, change):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        session.get(
            ExtractionRunRow, "run"
        ).failure_message = "extract_invoice failed: QwenRemoteRequestError"
        session.add(
            ModelCallEventRow(
                event_id="text",
                tenant_id="tenant",
                source_type="extraction",
                source_id="run",
                run_id="run",
                operation="field_pattern_batch_matching",
                provider="mock",
                model_version="stub",
                execution_id="execution",
                call_number=1,
                attempt_number=2 if change == "attempt" else 1,
                outcome="success" if change == "success" else "request_error",
                latency_ms=1,
                occurred_at=datetime.now(UTC),
            )
        )
        if change == "lease":
            session.scalar(select(ExtractionWorkItemRow)).claim_token = "active"
        if change == "result":
            session.add(
                ExtractionResultRow(
                    run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
                )
            )
        if change == "extra_send":
            session.add(
                ModelCallEventRow(
                    event_id="extra",
                    tenant_id="tenant",
                    source_type="extraction",
                    source_id="run",
                    run_id="run",
                    operation="field_pattern_batch_matching",
                    provider="mock",
                    model_version="stub",
                    execution_id="execution",
                    call_number=2,
                    attempt_number=1,
                    outcome="request_error",
                    latency_ms=1,
                    occurred_at=datetime.now(UTC),
                )
            )
    proof = await q.failed_postprocessing_execution(
        "other" if change == "scope" else "tenant", "run"
    )
    assert (proof is not None) is (change is None)
    if proof:
        assert proof.reason_code == "reused_visual_text_request_failure"


@pytest.mark.parametrize("change", [None, "scope", "lease", "no_result", "vision", "status"])
async def test_completed_repair_snapshot_requires_read_only_safe_execution(queue, change):
    await failed(queue)
    q, _, engine = queue
    with Session(engine) as session, session.begin():
        session.get(ExtractionRunRow, "run").status = (
            "failed" if change == "status" else "completed"
        )
        task = session.scalar(select(ExtractionWorkItemRow))
        task.status = "done"
        if change == "lease":
            task.claim_token = "active"
        if change != "no_result":
            session.add(
                ExtractionResultRow(
                    run_id="run", document_id="doc", result_json={}, created_at=datetime.now(UTC)
                )
            )
        session.add(
            ModelCallEventRow(
                event_id="pattern",
                tenant_id="tenant",
                source_type="extraction",
                source_id="run",
                run_id="run",
                operation=(
                    "vision_extraction" if change == "vision" else "field_pattern_batch_matching"
                ),
                provider="qwen",
                model_version="stub",
                execution_id="e" * 32,
                call_number=1,
                attempt_number=1,
                outcome="success",
                latency_ms=1,
                occurred_at=datetime.now(UTC),
            )
        )
    snapshot = await q.completed_pattern_execution(
        "other" if change == "scope" else "tenant", "run"
    )
    assert (snapshot is not None) is (change is None)
    if snapshot:
        assert await q.completed_pattern_execution("tenant", "run") == snapshot
        with Session(engine) as session:
            assert session.get(ExtractionRunRow, "run").status == "completed"
            assert session.get(ExtractionResultRow, "run").result_json == {}
