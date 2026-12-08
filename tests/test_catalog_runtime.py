"""共享运维控制使用隔离SQLite，不接触部署环境。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.catalog_publication import admitted_batch_scope
from invoice_intelligence.infrastructure.persistence.sqlalchemy_catalog_runtime import (
    ROLES,
    SQLAlchemyCatalogPublicationRuntime,
    require_admission,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    IdempotencyRequestRow,
    InvoiceBatchRow,
)


@pytest.fixture
def runtime():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    adapter = SQLAlchemyCatalogPublicationRuntime(
        engine, {"tenant": ("old", "a" * 64)}, {"policy": "v1"}
    )
    yield engine, adapter
    engine.dispose()


@pytest.mark.asyncio
async def test_runtime_requires_all_roles_and_rejects_stale_or_mixed_capabilities(runtime):
    engine, adapter = runtime
    assert not (await adapter.inspect("tenant"))["services_consistent"]
    for role in ROLES:
        await adapter.heartbeat(role)
    assert (await adapter.inspect("tenant"))["services_consistent"]
    other = SQLAlchemyCatalogPublicationRuntime(engine, {}, {"policy": "other"})
    await other.heartbeat("extraction-worker")
    assert not (await adapter.inspect("tenant"))["services_consistent"]
    await adapter.heartbeat("extraction-worker")
    with Session(engine) as session, session.begin():
        row = session.scalar(
            select(IdempotencyRequestRow).where(
                IdempotencyRequestRow.idempotency_key.startswith("api:")
            )
        )
        row.updated_at = datetime.now(UTC) - timedelta(seconds=30)
    assert not (await adapter.inspect("tenant"))["services_consistent"]


@pytest.mark.asyncio
async def test_shared_reference_pause_ownership_and_resume(runtime):
    engine, adapter = runtime
    for role in ROLES:
        await adapter.heartbeat(role)
    await adapter.pause("tenant", "publication")
    with Session(engine) as session, session.begin(), pytest.raises(ResourceConflictError):
        require_admission(session, "tenant")
    with pytest.raises(ResourceConflictError):
        await adapter.pause("tenant", "other")
    target = {"object_id": "new", "checksum": "b" * 64}
    await adapter.set_release_reference("tenant", target, "publication")
    restarted = SQLAlchemyCatalogPublicationRuntime(
        engine, {"tenant": ("stale", "c" * 64)}, {"policy": "v1"}
    )
    assert await restarted.resolve_release("tenant") == ("new", "b" * 64)
    assert await restarted.resolve_release("other") is None
    with pytest.raises(ResourceConflictError):
        await adapter.resume("tenant", "other")
    await adapter.resume("tenant", "publication")
    with Session(engine) as session, session.begin():
        require_admission(session, "tenant")


@pytest.mark.asyncio
async def test_previously_admitted_batch_can_drain_but_forged_scope_cannot(runtime):
    engine, adapter = runtime
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(
            InvoiceBatchRow(
                batch_id="batch",
                tenant_id="tenant",
                created_by="operator",
                idempotency_hash="a" * 64,
                status="extracting",
                revision=1,
                created_at=now,
                updated_at=now,
            )
        )
    await adapter.pause("tenant", "publication")
    assert (await adapter.inspect("tenant"))["in_flight"] == 1
    with admitted_batch_scope("tenant", "batch"), Session(engine) as session, session.begin():
        require_admission(session, "tenant")
    for tenant, batch in (("other", "batch"), ("tenant", "missing")):
        with admitted_batch_scope(tenant, batch), Session(engine) as session, session.begin():
            with pytest.raises(ResourceConflictError):
                require_admission(session, "tenant")
