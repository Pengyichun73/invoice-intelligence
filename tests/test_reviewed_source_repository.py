from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryReviewRecoveryRow,
    StoredObjectRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_stored_objects import (
    SQLAlchemyStoredObjectRepository,
)


@pytest.mark.asyncio
async def test_review_source_query_enforces_tenant_run_document_and_unique_example(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    MemoryReviewRecoveryRow.__table__.create(engine)
    now = datetime.now(UTC)
    with Session(engine) as session:
        for key, tenant, run, document in [
            ("source", "tenant", "run", "document"),
            ("other-tenant", "other", "run", "document"),
            ("other-run", "tenant", "other", "document"),
            ("other-document", "tenant", "run", "other"),
        ]:
            session.add(
                MemoryReviewRecoveryRow(
                    recovery_id=key,
                    tenant_id=tenant,
                    run_id=run,
                    document_id=document,
                    correction_id=key,
                    trace_id=key,
                    status="completed",
                    correction_event_ids_json=[],
                    original_result_json={},
                    reviewed_result_json={},
                    example_ids_json=["example"],
                    attempt_count=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
    repository = object.__new__(SQLAlchemyBusinessRepository)
    repository._sessions = sessionmaker(engine)
    repository._memory_recovery_from_row = lambda session, row: SimpleNamespace(
        recovery_id=row.recovery_id,
    )
    history = await repository.list_run_review_recoveries("tenant", "run", "document")
    assert [r.recovery_id for r in history] == ["source"]
    assert (
        await repository.get_source_review_recovery(
            "tenant",
            "run",
            "document",
            "example",
        )
    ).recovery_id == "source"
    assert (
        await repository.get_source_review_recovery("tenant", "run", "document", "absent") is None
    )
    engine.dispose()


@pytest.mark.asyncio
async def test_ocr_object_listing_is_scoped_and_cannot_use_post_review_artifacts(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'objects.db'}")
    StoredObjectRow.__table__.create(engine)
    now = datetime.now(UTC)
    with Session(engine) as session:
        for key, tenant, document, created in [
            ("before", "tenant", "document", now - timedelta(seconds=1)),
            ("after", "tenant", "document", now + timedelta(seconds=1)),
            ("other-tenant", "other", "document", now),
            ("other-document", "tenant", "other", now),
        ]:
            session.add(
                StoredObjectRow(
                    object_id=key,
                    tenant_id=tenant,
                    parent_document_id=document,
                    object_kind="derived_text",
                    stable_key=key,
                    storage_uri="memory://" + key,
                    checksum="a" * 64,
                    media_type="application/json",
                    size_bytes=10,
                    status="available",
                    revision=1,
                    retention_until=now + timedelta(days=1),
                    created_at=created,
                    updated_at=created,
                    attempt_count=0,
                )
            )
        session.commit()
    repository = SQLAlchemyStoredObjectRepository(engine)
    records = await repository.list_for_document("tenant", "document", limit=64, created_before=now)
    assert [r.object_id for r in records] == ["before"]
    engine.dispose()
