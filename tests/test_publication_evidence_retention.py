"""真实保留 Service 与隔离 SQLite 的依赖核验、CAS、权限及幂等验证。"""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from invoice_intelligence.application.errors import ResourceConflictError, WorkflowPersistenceError
from invoice_intelligence.application.services.accuracy_publication import (
    AccuracyPublicationService,
)
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.storage import ObjectKind, StoredObjectRecord, StoredObjectStatus
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    IdempotencyRequestRow,
    StoredObjectRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_stored_objects import (
    SQLAlchemyStoredObjectRepository,
)


@pytest.fixture
async def retention(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'retention.sqlite'}")
    for row in (StoredObjectRow, IdempotencyRequestRow):
        row.__table__.create(engine)
    repository = SQLAlchemyStoredObjectRepository(engine)
    content = {}
    records = []
    for name in ("acceptance", "dependency"):
        body = json.dumps({"synthetic": name}).encode()
        record = StoredObjectRecord(
            name,
            "tenant",
            None,
            ObjectKind.DERIVED_TEXT,
            f"synthetic://{name}",
            sha256(body).hexdigest(),
            "application/json",
            len(body),
            StoredObjectStatus.AVAILABLE,
            1,
            retention_until=datetime.now(UTC) + timedelta(days=1),
        )
        content[record.storage_uri] = body
        records.append(record)
        await repository.register_available(record)
    storage = SimpleNamespace(read=AsyncMock(side_effect=lambda uri: content[uri]))
    artifacts = DocumentArtifactService(storage, repository, 1, 1)
    service = object.__new__(AccuracyPublicationService)
    service._artifacts = artifacts

    async def verify(tenant, reference, kind, **kwargs):
        assert tenant == "tenant" and kind == "memory"
        assert reference == {"object_id": records[0].object_id, "checksum": records[0].checksum}
        for record in records:
            value = await artifacts.load_pattern_acceptance(
                tenant, record.object_id, record.checksum
            )
            if value is None:
                raise ResourceConflictError("Synthetic dependency validation failed")

    service.require_record = AsyncMock(side_effect=verify)
    h = SimpleNamespace(
        engine=engine,
        repository=repository,
        service=service,
        content=content,
        records=tuple(records),
        context=TrustedTenantContext(
            "tenant", "reviewer", frozenset({MemoryPermission.REBUILD_INDEX})
        ),
        reference={"object_id": records[0].object_id, "checksum": records[0].checksum},
    )
    yield h
    engine.dispose()


@pytest.mark.asyncio
async def test_retention_validates_dependencies_and_replay_preserves_revision_and_audit(retention):
    h = retention
    assert await h.service.retain_record_evidence(h.context, h.reference, "memory") == 2
    await h.repository.retain_publication_evidence(
        "tenant", h.records, h.reference, "reviewer", "same verified dependency snapshot"
    )
    for record in h.records:
        saved = await h.repository.get("tenant", record.object_id)
        assert saved.revision == 2
        assert saved.retention_until.year == 9999
        assert saved.checksum == record.checksum
    with Session(h.engine) as session:
        audits = list(session.scalars(select(IdempotencyRequestRow)))
        assert len(audits) == 1
        assert audits[0].response_json["actor_id"] == "reviewer"
        assert len(audits[0].response_json["objects"]) == 2
    h.service.require_record.assert_awaited_once_with(
        "tenant",
        h.reference,
        "memory",
        require_active=False,
        allow_released_model_migration=False,
    )


@pytest.mark.asyncio
async def test_retention_permission_denied_before_dependency_reads(retention):
    h = retention
    with pytest.raises(ResourceConflictError, match="permission"):
        await h.service.retain_record_evidence(
            replace(h.context, permissions=frozenset()), h.reference, "memory"
        )
    h.service.require_record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["content", "content_after_read", "revision", "explicit_delete", "write_failure"]
)
async def test_dependency_failures_never_leave_partial_retention(retention, damage, monkeypatch):
    h = retention
    dependency = h.records[1]
    if damage == "content":
        h.content[dependency.storage_uri] = b'{"synthetic":"changed"}'
    elif damage in {"revision", "content_after_read"}:
        verify = h.service.require_record.side_effect

        async def change_after_read(*args, **kwargs):
            await verify(*args, **kwargs)
            if damage == "content_after_read":
                h.content[dependency.storage_uri] = b'{"synthetic":"changed"}'
            else:
                with Session(h.engine) as session, session.begin():
                    session.get(StoredObjectRow, dependency.object_id).revision += 1

        h.service.require_record.side_effect = change_after_read
    elif damage == "explicit_delete":
        with Session(h.engine) as session, session.begin():
            row = session.get(StoredObjectRow, dependency.object_id)
            row.delete_after = datetime.now(UTC)
    else:
        monkeypatch.setattr(
            h.repository,
            "retain_publication_evidence",
            AsyncMock(side_effect=WorkflowPersistenceError("synthetic persistence failure")),
        )
    with pytest.raises((ResourceConflictError, WorkflowPersistenceError)):
        await h.service.retain_record_evidence(h.context, h.reference, "memory")
    root = await h.repository.get("tenant", h.records[0].object_id)
    assert root.revision == 1
    assert root.retention_until.year != 9999
    with Session(h.engine) as session:
        assert session.scalar(select(func.count()).select_from(IdempotencyRequestRow)) == 0


@pytest.mark.asyncio
async def test_expired_evidence_only_readable_in_explicit_recovery_scope(retention):
    h = retention
    with Session(h.engine) as session, session.begin():
        for record in h.records:
            row = session.get(StoredObjectRow, record.object_id)
            row.retention_until = datetime.now(UTC) - timedelta(days=1)
            row.status = "delete_pending"
    with pytest.raises(ResourceConflictError):
        await h.service.retain_record_evidence(h.context, h.reference, "memory")
    assert (
        await h.service.retain_record_evidence(
            h.context, h.reference, "memory", recover_expired=True
        )
        == 2
    )
    assert (
        await h.repository.get("tenant", h.records[0].object_id)
    ).status is StoredObjectStatus.AVAILABLE
