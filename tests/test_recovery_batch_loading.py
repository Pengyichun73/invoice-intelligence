"""审核事实批量装载的 SQL 数量、实时读取和租户隔离契约。"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import get_ident
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from invoice_intelligence.application.errors import ResourceConflictError, WorkflowPersistenceError
from invoice_intelligence.application.services.execution_optimization import (
    execution_optimization_scope,
    optimization_enabled,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    CorrectionEventRow,
    DocumentRow,
    ExtractionRunRow,
    HumanCorrectionRow,
    MemoryReviewRecoveryRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)


@pytest.fixture
def engine(tmp_path):
    database = create_engine(f"sqlite:///{tmp_path / 'recovery-batch.db'}")
    for row_type in (
        DocumentRow, ExtractionRunRow, HumanCorrectionRow, CorrectionEventRow,
        MemoryReviewRecoveryRow,
    ):
        row_type.__table__.create(database)
    yield database
    database.dispose()


def seed(engine, *, count=3, events_per_row=3, prefix="one", tenant="tenant-1"):
    now = datetime.now(UTC)
    run, document = f"{prefix}-run", f"{prefix}-document"
    with Session(engine) as session:
        session.add(DocumentRow(
            document_id=document, tenant_id=tenant, storage_uri=f"memory://{document}",
            mime_type="application/pdf", checksum="a" * 64, created_at=now,
        ))
        session.add(ExtractionRunRow(
            run_id=run, tenant_id=tenant, thread_id=f"{prefix}-thread", document_id=document,
            status="completed", created_at=now, updated_at=now,
        ))
        # 插入顺序故意与 created_at 顺序相反。
        for index in reversed(range(count)):
            key = f"{prefix}-{index}"
            event_ids = [f"{key}-event-{number}" for number in reversed(range(events_per_row))]
            for event_id in event_ids:
                session.add(CorrectionEventRow(
                    event_id=event_id, run_id=run, document_id=document, document_checksum="a" * 64,
                    document_type="InvoiceExtraction", field_path="invoice_number",
                    model_value_json="synthetic-before", corrected_value_json="synthetic-after",
                    correction_reason="synthetic-review", vendor_features_json={},
                    template_features_json={}, document_reference=document, schema_version="5.0.0",
                    is_reviewed=True, is_valid=True, created_at=now,
                ))
            session.add(HumanCorrectionRow(
                correction_id=key, run_id=run, created_at=now,
                correction_json={"reviewer_id": f"reviewer-{index}", "corrected_invoice": None,
                                 "document_type": "InvoiceExtraction", "fields": [
                                     {"field_path": "invoice_number", "action": "confirm_correct"},
                                 ]},
            ))
            session.add(MemoryReviewRecoveryRow(
                recovery_id=key, tenant_id=tenant, run_id=run, document_id=document,
                correction_id=key, trace_id=key, status="completed",
                correction_event_ids_json=event_ids, original_result_json={"synthetic": "before"},
                reviewed_result_json={"synthetic": "after"}, example_ids_json=[f"example-{key}"],
                attempt_count=1, created_at=now + timedelta(seconds=index), updated_at=now,
            ))
        session.commit()
    return tenant, run, document


def repository(engine, *, callback=optimization_enabled):
    return SQLAlchemyBusinessRepository(
        engine, SimpleNamespace(), execution_optimization_enabled=callback,
    )


@contextmanager
def count_selects(engine):
    statements = []

    def before_execute(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)


@pytest.mark.asyncio
async def test_batch_equals_legacy_records_and_preserves_history_event_order(engine):
    args = seed(engine)
    with Session(engine) as session:
        row = session.get(MemoryReviewRecoveryRow, "one-0")
        row.correction_event_ids_json = [*row.correction_event_ids_json, "one-0-event-2"]
        session.commit()
    repo = repository(engine)
    async with execution_optimization_scope(args[0], "scope-off", enabled=False):
        with count_selects(engine) as legacy_sql:
            legacy = await repo.list_run_review_recoveries(*args)
    async with execution_optimization_scope(args[0], "scope-on", enabled=True):
        with count_selects(engine) as batch_sql:
            batched = await repo.list_run_review_recoveries(*args)
    assert batched == legacy
    assert [record.recovery_id for record in batched] == ["one-0", "one-1", "one-2"]
    assert [item.event_id for item in batched[0].correction_events] == [
        "one-0-event-2", "one-0-event-1", "one-0-event-0", "one-0-event-2",
    ]
    assert len(batch_sql) == 3
    assert len(legacy_sql) == 20


@pytest.mark.asyncio
async def test_default_callback_retains_original_query_path_even_in_enabled_scope(engine):
    args = seed(engine)
    default_repo = SQLAlchemyBusinessRepository(engine, SimpleNamespace())
    configured_repo = repository(engine)
    async with execution_optimization_scope(args[0], "scope-on", enabled=True):
        with count_selects(engine) as default_sql:
            default_result = await default_repo.list_run_review_recoveries(*args)
    async with execution_optimization_scope(args[0], "scope-off", enabled=False):
        with count_selects(engine) as disabled_sql:
            disabled_result = await configured_repo.list_run_review_recoveries(*args)
    assert default_result == disabled_result
    assert default_sql == disabled_sql


@pytest.mark.asyncio
@pytest.mark.parametrize("count,events,expected_sql", [(0, 0, 1), (4, 0, 2), (100, 1, 3),
                                                       (1, 501, 4)])
async def test_batch_query_count_is_bounded(engine, count, events, expected_sql):
    args = seed(engine, count=count, events_per_row=events)
    async with execution_optimization_scope(args[0], "bounded", enabled=True):
        with count_selects(engine) as statements:
            result = await repository(engine).list_run_review_recoveries(*args)
    assert len(result) == count
    assert len(statements) == expected_sql


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_more_than_100_rows_still_fails_before_loading_associations(engine, enabled):
    args = seed(engine, count=101, events_per_row=0)
    async with execution_optimization_scope(args[0], "bounded", enabled=enabled):
        with count_selects(engine) as statements:
            with pytest.raises(WorkflowPersistenceError, match="history exceeds bounds"):
                await repository(engine).list_run_review_recoveries(*args)
    assert len(statements) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["run", "document", "correction", "event"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_missing_associated_fact_is_never_silently_dropped(engine, missing, enabled):
    args = seed(engine, count=1)
    row_type, key = {
        "run": (ExtractionRunRow, args[1]), "document": (DocumentRow, args[2]),
        "correction": (HumanCorrectionRow, "one-0"), "event": (CorrectionEventRow, "one-0-event-0"),
    }[missing]
    with Session(engine) as session:
        session.delete(session.get(row_type, key))
        session.commit()
    async with execution_optimization_scope(args[0], "missing", enabled=enabled):
        with pytest.raises(WorkflowPersistenceError, match="missing"):
            await repository(engine).list_run_review_recoveries(*args)


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign", [
    "run", "document", "correction", "event_run", "event_document",
])
async def test_foreign_or_mismatched_associations_fail_closed(engine, foreign):
    args = seed(engine, count=1)
    other = seed(engine, count=1, prefix="other", tenant="tenant-2")
    with Session(engine) as session:
        if foreign == "run":
            session.get(ExtractionRunRow, args[1]).tenant_id = other[0]
        elif foreign == "document":
            session.get(DocumentRow, args[2]).tenant_id = other[0]
        elif foreign == "correction":
            session.get(HumanCorrectionRow, "one-0").run_id = other[1]
        elif foreign == "event_run":
            session.get(CorrectionEventRow, "one-0-event-0").run_id = other[1]
        else:
            session.get(CorrectionEventRow, "one-0-event-0").document_id = other[2]
        session.commit()
    async with execution_optimization_scope(args[0], "foreign", enabled=True):
        with pytest.raises(WorkflowPersistenceError, match="missing"):
            await repository(engine).list_run_review_recoveries(*args)


@pytest.mark.asyncio
async def test_every_call_reads_fresh_facts_without_cross_node_cache(engine):
    args = seed(engine, count=1)
    repo = repository(engine)
    async with execution_optimization_scope(args[0], "live", enabled=True):
        first = await repo.list_run_review_recoveries(*args)
        with Session(engine) as session:
            correction = session.get(HumanCorrectionRow, "one-0")
            correction.correction_json = {**correction.correction_json, "reviewer_id": "updated"}
            session.get(CorrectionEventRow, "one-0-event-0").is_valid = False
            session.commit()
        with count_selects(engine) as statements:
            second = await repo.list_run_review_recoveries(*args)
        assert len(statements) == 3
        assert first[0].review.reviewer_id != second[0].review.reviewer_id == "updated"
        assert second[0].correction_events[-1].event.is_valid is False
        with Session(engine) as session:
            session.delete(session.get(CorrectionEventRow, "one-0-event-0"))
            session.commit()
        with pytest.raises(WorkflowPersistenceError, match="missing"):
            await repo.list_run_review_recoveries(*args)


@pytest.mark.asyncio
async def test_recovery_query_stays_tenant_run_document_scoped(engine):
    args = seed(engine)
    seed(engine, prefix="other", tenant="tenant-2")
    repo = repository(engine, callback=lambda tenant: True)
    async with execution_optimization_scope(args[0], "scope", enabled=True):
        assert len(await repo.list_run_review_recoveries(*args)) == 3
        for wrong_args in (("tenant-2", args[1], args[2]),
                           (args[0], "other-run", args[2]),
                           (args[0], args[1], "other-document")):
            assert await repo.list_run_review_recoveries(*wrong_args) == ()


@pytest.mark.asyncio
async def test_callback_rejects_mismatched_execution_tenant_before_sql(engine):
    args = seed(engine)
    async with execution_optimization_scope("other-tenant", "scope", enabled=True):
        with count_selects(engine) as statements:
            with pytest.raises(ResourceConflictError):
                await repository(engine).list_run_review_recoveries(*args)
    assert not statements


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_malformed_event_identifiers_still_fail(engine, enabled):
    args = seed(engine, count=1)
    with Session(engine) as session:
        session.get(MemoryReviewRecoveryRow, "one-0").correction_event_ids_json = [123]
        session.commit()
    async with execution_optimization_scope(args[0], "malformed", enabled=enabled):
        with pytest.raises(WorkflowPersistenceError):
            await repository(engine).list_run_review_recoveries(*args)


@pytest.mark.asyncio
async def test_get_run_projection_equals_legacy_without_recovery_json(engine):
    tenant, run, document = seed(engine)
    repo = repository(engine)
    with Session(engine) as session:
        latest = session.get(MemoryReviewRecoveryRow, "one-2")
        latest.status = "failed_retryable"
        latest.last_error_code = "synthetic_error"
        latest.last_error_at = datetime.now(UTC)
        run_row = session.get(ExtractionRunRow, run)
        run_row.failure_message = "synthetic_failure"
        run_row.status = "failed"
        run_row.validation_route = "review_required"
        session.commit()
    async with execution_optimization_scope(tenant, "off", enabled=False):
        with count_selects(engine) as legacy_sql:
            legacy = await repo.get_run(run, tenant)
    async with execution_optimization_scope(tenant, "on", enabled=True):
        with count_selects(engine) as optimized_sql:
            optimized = await repo.get_run(run, tenant)
    assert optimized == legacy
    assert optimized.identity.document_id == document
    assert optimized.failure_message == "synthetic_failure"
    assert optimized.status.value == "failed"
    assert optimized.validation_route.value == "review_required"
    assert optimized.memory_trace_id == "one-2"
    assert optimized.memory_error_code == "synthetic_error"
    assert optimized.memory_status.value == "failed_retryable"
    assert len(optimized_sql) == 1
    assert len(legacy_sql) == 2
    assert "extraction_runs" in optimized_sql[0]
    recovery_sql = optimized_sql[0]
    assert "original_result_json" not in recovery_sql
    assert "reviewed_result_json" not in recovery_sql
    projection = recovery_sql.split("FROM", 1)[0]
    assert projection.count("memory_review_recoveries.") == 3
    for column in ("status", "trace_id", "last_error_code"):
        assert f"memory_review_recoveries.{column}" in projection
    assert "original_result_json" in legacy_sql[1]
    assert "reviewed_result_json" in legacy_sql[1]
    assert "ORDER BY memory_review_recoveries.created_at DESC" in recovery_sql
    assert "LEFT OUTER JOIN" in recovery_sql
    assert "LATERAL" not in recovery_sql


@pytest.mark.asyncio
async def test_get_run_projection_reads_dynamic_status_and_latest_recovery_every_time(engine):
    tenant, run, _ = seed(engine)
    repo = repository(engine)
    async with execution_optimization_scope(tenant, "live", enabled=True):
        first = await repo.get_run(run, tenant)
        with Session(engine) as session:
            row = session.get(MemoryReviewRecoveryRow, "one-2")
            row.status = "failed_retryable"
            row.last_error_code = "synthetic_error"
            row.last_error_at = datetime.now(UTC)
            session.commit()
        with count_selects(engine) as statements:
            second = await repo.get_run(run, tenant)
        assert len(statements) == 1
        assert first.memory_status.value == "completed"
        assert second.memory_status.value == "failed_retryable"
        assert second.memory_error_code == "synthetic_error"
        assert replace(second, memory_status=first.memory_status, memory_error_code=None) == first
        with Session(engine) as session:
            session.delete(session.get(MemoryReviewRecoveryRow, "one-2"))
            session.commit()
        third = await repo.get_run(run, tenant)
        assert third.memory_trace_id == "one-1"
        assert third.memory_status.value == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_get_run_missing_run_recovery_and_foreign_tenant(engine, enabled):
    tenant, run, _ = seed(engine)
    # 同 run 下的伪跨租户 recovery 不能覆盖当前租户记录。
    with Session(engine) as session:
        latest = session.get(MemoryReviewRecoveryRow, "one-2")
        latest.tenant_id = "foreign-tenant"
        session.commit()
    repo = repository(engine)
    async with execution_optimization_scope(tenant, "tenant", enabled=enabled):
        assert (await repo.get_run(run, tenant)).memory_trace_id == "one-1"
        with count_selects(engine) as statements:
            assert await repo.get_run("missing", tenant) is None
        assert len(statements) == 1
    async with execution_optimization_scope("foreign-tenant", "tenant", enabled=enabled):
        with count_selects(engine) as statements:
            assert await repo.get_run(run, "foreign-tenant") is None
        assert len(statements) == 1
    with Session(engine) as session:
        session.delete(session.get(MemoryReviewRecoveryRow, "one-0"))
        session.delete(session.get(MemoryReviewRecoveryRow, "one-1"))
        session.commit()
    async with execution_optimization_scope(tenant, "empty", enabled=enabled):
        with count_selects(engine) as statements:
            record = await repo.get_run(run, tenant)
        assert len(statements) == (1 if enabled else 2)
        assert record.memory_status is record.memory_trace_id is record.memory_error_code is None


@pytest.mark.asyncio
async def test_get_run_callback_evaluated_before_thread_and_private_default_is_legacy(engine):
    tenant, run, _ = seed(engine)
    callback_threads = []

    def enabled(tenant_id):
        callback_threads.append(get_ident())
        return optimization_enabled(tenant_id)

    repo = repository(engine, callback=enabled)
    with count_selects(engine) as statements:
        legacy = repo._get_run_sync(run, tenant)
    assert "original_result_json" in statements[1]
    async with execution_optimization_scope(tenant, "on", enabled=True):
        assert await repo.get_run(run, tenant) == legacy
        assert callback_threads == [get_ident()]
        with count_selects(engine) as statements:
            assert repo._get_run_sync(run, tenant) == legacy
        assert "original_result_json" in statements[1]
    async with execution_optimization_scope("wrong-tenant", "wrong", enabled=True):
        with count_selects(engine) as statements:
            with pytest.raises(ResourceConflictError):
                await repo.get_run(run, tenant)
        assert not statements
        assert callback_threads == [get_ident(), get_ident()]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_get_run_projection_retains_sql_exception_translation(engine, enabled):
    tenant, run, _ = seed(engine)

    def fail_recovery_query(connection, cursor, statement, parameters, context, executemany):
        if (statement.lstrip().upper().startswith("SELECT")
                and "memory_review_recoveries" in statement):
            raise SQLAlchemyError("synthetic database failure")

    event.listen(engine, "before_cursor_execute", fail_recovery_query)
    try:
        async with execution_optimization_scope(tenant, "failure", enabled=enabled):
            with pytest.raises(WorkflowPersistenceError, match="Unable to retrieve extraction run"):
                await repository(engine).get_run(run, tenant)
    finally:
        event.remove(engine, "before_cursor_execute", fail_recovery_query)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_get_run_projection_retains_invalid_enum_exception_translation(engine, enabled):
    tenant, run, _ = seed(engine)
    with Session(engine) as session:
        session.get(ExtractionRunRow, run).status = "synthetic-invalid-status"
        session.commit()
    async with execution_optimization_scope(tenant, "invalid-enum", enabled=enabled):
        with pytest.raises(WorkflowPersistenceError, match="Unable to retrieve extraction run"):
            await repository(engine).get_run(run, tenant)


@pytest.mark.asyncio
async def test_joined_recovery_columns_share_one_row_and_exclude_other_runs(engine):
    tenant, run, _ = seed(engine)
    seed(engine, prefix="newer-same-tenant", tenant=tenant)
    timestamp = datetime.now(UTC) - timedelta(days=1)
    states = ("pending", "failed_retryable", "completed")
    expected = set()
    with Session(engine) as session:
        for index, status in enumerate(states):
            recovery = session.get(MemoryReviewRecoveryRow, f"one-{index}")
            recovery.created_at = timestamp
            recovery.status = status
            recovery.last_error_code = f"synthetic-error-{index}"
            recovery.last_error_at = timestamp
            expected.add((status, recovery.trace_id, recovery.last_error_code))
        session.commit()
    async with execution_optimization_scope(tenant, "same-row", enabled=True):
        with count_selects(engine) as statements:
            result = await repository(engine).get_run(run, tenant)
    assert len(statements) == 1
    actual = (result.memory_status.value, result.memory_trace_id, result.memory_error_code)
    assert actual in expected
