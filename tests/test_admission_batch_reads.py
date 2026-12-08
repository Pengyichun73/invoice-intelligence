"""准入批量读取保持租户隔离、稳定顺序和实时状态。"""

from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from sqlalchemy import Engine, create_engine, event, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import WorkflowPersistenceError
from invoice_intelligence.application.ports.admission import MemoryAdmissionRepository
from invoice_intelligence.domain.admission import MemoryAdmissionRecord, MemoryAdmissionStatus
from invoice_intelligence.infrastructure.persistence.sqlalchemy_admission import (
    SQLAlchemyMemoryAdmissionRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryAdmissionRecordRow,
)


@pytest.fixture
def engine() -> Iterator[Engine]:
    database = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    MemoryAdmissionRecordRow.__table__.create(database)
    now = datetime(2026, 10, 17, tzinfo=UTC)
    with Session(database) as session, session.begin():
        for ordinal, status in enumerate(MemoryAdmissionStatus):
            example_id = f"example-{ordinal}"
            session.add(MemoryAdmissionRecordRow(
                example_id=example_id,
                tenant_id="tenant-a",
                schema_version="4.0.0",
                status=status.value,
                current_decision_id=f"decision-{ordinal}",
                policy_version="policy-1",
                revision=1,
                created_at=now,
                updated_at=now,
            ))
        session.add(MemoryAdmissionRecordRow(
            example_id="foreign-example",
            tenant_id="tenant-b",
            schema_version="4.0.0",
            status="approved",
            current_decision_id="foreign-decision",
            policy_version="policy-1",
            revision=1,
            created_at=now,
            updated_at=now,
        ))
    try:
        yield database
    finally:
        database.dispose()


@pytest.mark.asyncio
async def test_get_many_preserves_unique_input_order_and_tenant_scope(engine: Engine) -> None:
    repository: MemoryAdmissionRepository = SQLAlchemyMemoryAdmissionRepository(engine)
    ids = ["example-2", "foreign-example", "missing", "example-0", "example-2", "example-1"]
    expected = tuple([
        await repository.get("tenant-a", example_id)
        for example_id in ("example-2", "example-0", "example-1")
    ])
    statements: list[str] = []

    def listener(*args: object) -> None:
        statements.append(str(args[2]))

    event.listen(engine, "before_cursor_execute", listener)
    try:
        records = await repository.get_many("tenant-a", ids)
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert records == expected
    assert isinstance(records, tuple)
    assert all(isinstance(record, MemoryAdmissionRecord) for record in records)
    assert all(record.tenant_id == "tenant-a" for record in records)
    assert len(statements) == 1
    assert statements[0].lstrip().upper().startswith("SELECT")
    assert await repository.get_many("tenant-a", ("foreign-example", "missing")) == ()
    assert await repository.get_many("tenant-b", ("example-0",)) == ()


@pytest.mark.asyncio
async def test_get_many_empty_input_does_not_open_session(engine: Engine) -> None:
    repository = SQLAlchemyMemoryAdmissionRepository(engine)
    repository._sessions = Mock(side_effect=AssertionError("不应创建 Session"))

    assert await repository.get_many("tenant-a", ()) == ()
    assert await repository.get_many("tenant-a", []) == ()
    repository._sessions.assert_not_called()


@pytest.mark.asyncio
async def test_get_many_reads_all_statuses_without_mutation_or_cache(engine: Engine) -> None:
    repository = SQLAlchemyMemoryAdmissionRepository(engine)
    ids = tuple(f"example-{ordinal}" for ordinal, _ in enumerate(MemoryAdmissionStatus))
    with Session(engine) as session:
        before = tuple(session.execute(select(MemoryAdmissionRecordRow.__table__)).all())

    records = await repository.get_many("tenant-a", ids)

    assert tuple(record.status for record in records) == tuple(MemoryAdmissionStatus)
    assert all(record.revision == 1 for record in records)
    with Session(engine) as session:
        assert tuple(session.execute(select(MemoryAdmissionRecordRow.__table__)).all()) == before
    with Session(engine) as session, session.begin():
        session.execute(update(MemoryAdmissionRecordRow).where(
            MemoryAdmissionRecordRow.example_id == ids[0],
            MemoryAdmissionRecordRow.tenant_id == "tenant-a",
        ).values(status="suspended", revision=2, current_decision_id="decision-new"))

    refreshed = await repository.get_many("tenant-a", ids)

    assert refreshed[0].status is MemoryAdmissionStatus.SUSPENDED
    assert refreshed[0].revision == 2
    assert refreshed[0].current_decision_id == "decision-new"
    assert refreshed[1:] == records[1:]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tenant_id", "example_ids"),
    [("", ()), (" tenant-a", ()), ("tenant-a", ("",)), ("tenant-a", ("example-0 ",))],
)
async def test_get_many_rejects_invalid_identifiers_before_query(
    engine: Engine, tenant_id: str, example_ids: tuple[str, ...],
) -> None:
    repository = SQLAlchemyMemoryAdmissionRepository(engine)
    repository._sessions = Mock(side_effect=AssertionError("不应创建 Session"))

    with pytest.raises(ValueError):
        await repository.get_many(tenant_id, example_ids)
    repository._sessions.assert_not_called()


@pytest.mark.asyncio
async def test_get_many_wraps_database_errors(engine: Engine) -> None:
    repository = SQLAlchemyMemoryAdmissionRepository(engine)
    MemoryAdmissionRecordRow.__table__.drop(engine)

    with pytest.raises(WorkflowPersistenceError, match="Unable to read memory admissions") as error:
        await repository.get_many("tenant-a", ("example-0",))

    assert isinstance(error.value.__cause__, SQLAlchemyError)
