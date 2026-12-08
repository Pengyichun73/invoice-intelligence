"""准入分页批量装载：SQL次数、租户、全状态、游标和缺失行为。"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import Engine, create_engine, event, select, update
from sqlalchemy.orm import Session

from invoice_intelligence.application.errors import (
    ForbiddenError,
    ResourceNotFoundError,
    WorkflowPersistenceError,
)
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_admission import (
    SQLAlchemyMemoryAdmissionRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_examples import (
    SQLAlchemyExampleRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryAdmissionRecordRow,
    ModelVersionRow,
    PromptVersionRow,
    ReviewedExampleRow,
)

CONTEXT = TrustedTenantContext("tenant-a", "actor", frozenset({MemoryPermission.GOVERN}))
STATUSES = tuple(MemoryAdmissionStatus)


@pytest.fixture
def database(tmp_path) -> Iterator[Engine]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'governance.db'}", connect_args={"check_same_thread": False}
    )
    # 仅装载读取所需表；本批不验证外键事务或真实PG执行计划。
    for row in (ModelVersionRow, PromptVersionRow, ReviewedExampleRow, MemoryAdmissionRecordRow):
        row.__table__.create(engine)
    now = datetime(2026, 12, 8, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        session.add(ModelVersionRow(
            model_version_id="model", tenant_id="tenant-a", version="synthetic", created_at=now
        ))
        session.add(PromptVersionRow(
            prompt_version_id="prompt", tenant_id="tenant-a", version="synthetic", created_at=now
        ))
        for ordinal in range(206):
            identifier = f"case-{ordinal:03d}"
            tenant = "tenant-b" if ordinal == 205 else "tenant-a"
            session.add(ReviewedExampleRow(
                example_id=identifier, tenant_id=tenant, replay_key=identifier,
                semantic_fingerprint=identifier, source_feedback_id=identifier,
                document_id="synthetic-document", run_id="synthetic-run", document_type="invoice",
                field_path="invoice_number", schema_version="5.0.0", catalog_version="catalog",
                model_version_id="model", prompt_version_id="prompt",
                label_type="confirmed_correct",
                model_value_json=None, reviewed_value_json=None,
                evidence_reference_json={"document_reference": "synthetic-document"},
                reviewer_id="reviewer", is_reviewed=True, is_valid=ordinal % 2 == 0,
                invalidated_reason="synthetic" if ordinal % 2 else None,
                invalidated_at=now if ordinal % 2 else None,
                occurrence_count=1, created_at=now, updated_at=now, last_seen_at=now,
            ))
            session.add(MemoryAdmissionRecordRow(
                example_id=identifier, tenant_id=tenant, schema_version="5.0.0",
                status=STATUSES[ordinal % len(STATUSES)].value,
                current_decision_id=identifier, policy_version="policy", revision=1,
                attempt_count=0, created_at=now, updated_at=now,
            ))
    try:
        yield engine
    finally:
        engine.dispose()


@contextmanager
def count_sql(engine):
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def service_for(engine):
    service = object.__new__(MemoryGovernanceService)
    service._admissions = SQLAlchemyMemoryAdmissionRepository(engine)
    service._examples = SQLAlchemyExampleRepository(engine)
    service._source_evidence = None
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 10, 50, 100])
async def test_page_sql_is_bounded_and_items_equal_individual_reads(database, limit):
    service = service_for(database)
    records = await service._admissions.list_by_status("tenant-a", STATUSES, limit=limit + 1)
    expected = tuple([
        await service._admission_item("tenant-a", record) for record in records[:limit]
    ])
    with count_sql(database) as statements:
        page = await service.list_admissions(CONTEXT, statuses=STATUSES, limit=limit, cursor=None)
    assert page.items == expected
    assert len(statements) == 2, f"page={limit}, SQL={len(statements)}"
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
    assert page.next_cursor == records[limit - 1].example_id


@pytest.mark.asyncio
async def test_batch_preserves_unique_order_all_states_missing_and_tenant(database):
    repository = SQLAlchemyExampleRepository(database)
    ids = ("case-004", "case-205", "absent", "case-001", "case-004", "case-002")
    expected = tuple([await repository.get_for_governance("tenant-a", identifier)
                      for identifier in ("case-004", "case-001", "case-002")])
    with count_sql(database) as statements:
        actual = await repository.get_many_for_governance("tenant-a", ids)
    assert actual == expected
    assert actual[1].is_valid is False
    assert len(statements) == 1
    assert await repository.get_many_for_governance("tenant-b", ids) == (
        await repository.get_for_governance("tenant-b", "case-205"),
    )


@pytest.mark.asyncio
async def test_batch_chunks_and_reads_fresh_without_mutating(database):
    repository = SQLAlchemyExampleRepository(database)
    ids = tuple(f"case-{ordinal:03d}" for ordinal in range(205))
    with Session(database) as session:
        before = tuple(session.execute(select(ReviewedExampleRow.__table__)).all())
    with count_sql(database) as statements:
        first = await repository.get_many_for_governance("tenant-a", ids)
    assert len(first) == 205 and len(statements) == 3
    with Session(database) as session, session.begin():
        assert tuple(session.execute(select(ReviewedExampleRow.__table__)).all()) == before
        session.execute(update(ReviewedExampleRow).where(
            ReviewedExampleRow.example_id == ids[0]
        ).values(is_valid=False, invalidated_reason="synthetic", invalidated_at=datetime.now(UTC)))
    second = await repository.get_many_for_governance("tenant-a", ids[:1])
    assert first[0].is_valid is True and second[0].is_valid is False


@pytest.mark.asyncio
async def test_empty_batch_does_not_open_session(database):
    repository = SQLAlchemyExampleRepository(database)
    repository._sessions = Mock(side_effect=AssertionError("不应创建Session"))
    assert await repository.get_many_for_governance("tenant-a", ()) == ()
    repository._sessions.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant,ids", [("", ()), (" ", ()), ("tenant-a", ("",)),
                                        ("tenant-a", (" ",))])
async def test_batch_rejects_invalid_ids_before_query(database, tenant, ids):
    repository = SQLAlchemyExampleRepository(database)
    repository._sessions = Mock(side_effect=AssertionError("不应创建Session"))
    with pytest.raises(ValueError):
        await repository.get_many_for_governance(tenant, ids)
    repository._sessions.assert_not_called()


@pytest.mark.asyncio
async def test_pagination_status_and_field_filters_remain(database):
    service = service_for(database)
    first = await service.list_admissions(CONTEXT, statuses=STATUSES, limit=100, cursor=None)
    with count_sql(database) as statements:
        second = await service.list_admissions(
            CONTEXT, statuses=STATUSES, limit=100, cursor=first.next_cursor
        )
    assert len(statements) == 3  # 游标核对、准入页、案例批量。
    assert not ({item.example.example_id for item in first.items}
                & {item.example.example_id for item in second.items})
    rejected = await service.list_admissions(
        CONTEXT, statuses=(MemoryAdmissionStatus.REJECTED,), limit=100, cursor=None,
        field_path="invoice_number",
    )
    assert rejected.items and all(item.admission.status is MemoryAdmissionStatus.REJECTED
                                  for item in rejected.items)
    empty = await service.list_admissions(CONTEXT, statuses=STATUSES, limit=10, cursor=None,
                                          field_path="buyer_name")
    assert empty.items == () and empty.next_cursor is None


@pytest.mark.asyncio
async def test_missing_foreign_example_still_404_and_permission_precedes_reads(database):
    service = service_for(database)
    with Session(database) as session, session.begin():
        session.execute(update(MemoryAdmissionRecordRow).where(
            MemoryAdmissionRecordRow.example_id == "case-205"
        ).values(tenant_id="tenant-a"))
    with pytest.raises(ResourceNotFoundError, match="Reviewed example was not found"):
        await service.list_admissions(CONTEXT, statuses=STATUSES, limit=10, cursor=None)
    service._admissions = SimpleNamespace(list_by_status=AsyncMock())
    with pytest.raises(ForbiddenError):
        await service.list_admissions(TrustedTenantContext("tenant-a", "actor", frozenset()),
                                      statuses=STATUSES, limit=10, cursor=None)
    service._admissions.list_by_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_filter_batches_examples_but_keeps_individual_summary(database):
    service = service_for(database)
    service._source_evidence = SimpleNamespace(
        summarize_status=AsyncMock(return_value=SimpleNamespace(
            status="eligible", admission_gate=None, source_precheck=None,
        ))
    )
    with count_sql(database) as statements:
        page = await service.list_admissions(CONTEXT, statuses=STATUSES, limit=10, cursor=None,
                                             source_evidence_status="eligible")
    assert len(page.items) == 10 and page.next_cursor == "case-195"
    assert len(statements) == 2
    assert service._source_evidence.summarize_status.await_count == 20
    assert all(item.source_evidence_status == "eligible" for item in page.items)


@pytest.mark.asyncio
async def test_batch_does_not_silently_normalize_identifiers(database):
    repository = SQLAlchemyExampleRepository(database)
    assert await repository.get_for_governance("tenant-a", "case-000 ") is None
    assert await repository.get_many_for_governance("tenant-a", ("case-000 ",)) == ()
    assert await repository.get_many_for_governance(" tenant-a", ("case-000",)) == ()


@pytest.mark.asyncio
async def test_empty_page_does_not_hydrate_examples(database):
    service = service_for(database)
    service._examples = SimpleNamespace(get_many_for_governance=AsyncMock())
    with count_sql(database) as statements:
        page = await service.list_admissions(
            CONTEXT, statuses=STATUSES, limit=10, cursor=None, field_path="buyer_name"
        )
    assert page.items == () and page.next_cursor is None and len(statements) == 1
    service._examples.get_many_for_governance.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_database_failure_has_no_partial_result(database):
    repository = SQLAlchemyExampleRepository(database)
    ReviewedExampleRow.__table__.drop(database)
    with pytest.raises(WorkflowPersistenceError, match="Unable to retrieve governed examples"):
        await repository.get_many_for_governance("tenant-a", ("case-000",))


@pytest.mark.asyncio
async def test_missing_lookahead_example_does_not_break_current_page(database):
    service = service_for(database)
    with Session(database) as session, session.begin():
        session.execute(update(ReviewedExampleRow).where(
            ReviewedExampleRow.example_id == "case-203"
        ).values(tenant_id="tenant-b"))
    first = await service.list_admissions(CONTEXT, statuses=STATUSES, limit=1, cursor=None)
    assert first.items[0].example.example_id == "case-204"
    with pytest.raises(ResourceNotFoundError):
        await service.list_admissions(CONTEXT, statuses=STATUSES, limit=1, cursor=first.next_cursor)
