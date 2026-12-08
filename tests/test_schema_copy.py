"""Schema副本事务、独立准入及原审核来源追溯。"""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from test_field_patterns import example

from invoice_intelligence.application.errors import WorkflowPersistenceError
from invoice_intelligence.application.services.reviewed_source_validation import (
    ReviewedSourceValidationService,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.infrastructure.persistence.sqlalchemy_examples import (
    SQLAlchemyExampleRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    ExampleFeedbackRow,
    ExampleSchemaMigrationRow,
    ExtractionRunRow,
    MemoryAdmissionDecisionRow,
    MemoryAdmissionRecordRow,
    ModelVersionRow,
    PromptVersionRow,
    ReviewedExampleRow,
)


@pytest.mark.asyncio
async def test_copy_is_atomic_pending_and_idempotent_with_original_source(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'copy.db'}")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    tables = {m.__table__ for m in (
              DocumentRow, ExtractionRunRow, ModelVersionRow, PromptVersionRow,
              ExampleFeedbackRow, ReviewedExampleRow, MemoryAdmissionDecisionRow,
              MemoryAdmissionRecordRow, ExampleSchemaMigrationRow)}
    while True:
        required = {fk.column.table for table in tables for fk in table.foreign_keys}
        if required <= tables:
            break
        tables.update(required)
    DocumentRow.metadata.create_all(engine, tables=list(tables))
    now = datetime.now(UTC)
    with Session(engine) as session:
        session.add(DocumentRow(document_id="document-1", tenant_id="tenant-1",
                                storage_uri="isolated://source", mime_type="image/png",
                                checksum="a"*64, created_at=now))
        session.flush()
        session.add(ExtractionRunRow(run_id="run-1", tenant_id="tenant-1", thread_id="thread",
                                     document_id="document-1", status="completed",
                                     created_at=now, updated_at=now))
        session.commit()
    repo = SQLAlchemyExampleRepository(engine)
    source = await repo.upsert(example("is_seal", "SYNTHETIC"))
    with Session(engine) as session:
        session.add(MemoryAdmissionDecisionRow(
            decision_id="source-decision", tenant_id="tenant-1", example_id=source.example_id,
            previous_status=None, status="approved", authority="human_governor",
            decided_by="reviewer-1", reason="synthetic", reason_codes_json=[],
            assessment_ids_json=[], conflict_ids_json=[], policy_version="test-policy",
            idempotency_key_hash="a"*64, revision=1, decided_at=now,
        ))
        session.flush()
        session.add(MemoryAdmissionRecordRow(
            example_id=source.example_id, tenant_id="tenant-1", schema_version="4.0.0",
            status="approved", current_decision_id="source-decision", policy_version="test-policy",
            revision=1, attempt_count=0, created_at=now, updated_at=now,
        ))
        session.commit()
    target = replace(source, example_id="target", source_feedback_id="target-feedback",
                     fingerprint="target-fingerprint", schema_version="5.0.0",
                     catalog_version="field-semantics-base-v5", created_at=now,
                     last_seen_at=now, occurrence_count=1)
    saved = await repo.stage_schema_copy(source, target, "b"*64)
    assert await repo.stage_schema_copy(source, target, "b"*64) == saved
    assert await repo.schema_copy_source("tenant-1", "target") == source
    assert await repo.schema_copy_source("other-tenant", "target") is None
    assert await repo.get_for_governance("tenant-1", source.example_id) == source
    with Session(engine) as session:
        admission = session.get(MemoryAdmissionRecordRow, "target")
        assert admission.status == "pending" and admission.attempt_count == 0
        assert len(session.scalars(select(ExampleFeedbackRow)).all()) == 2
        assert len(session.scalars(select(ExampleSchemaMigrationRow)).all()) == 1
    with pytest.raises(WorkflowPersistenceError):
        await repo.stage_schema_copy(source, target, "c"*64)
    with pytest.raises(WorkflowPersistenceError):
        await repo.stage_schema_copy(source, replace(target, model_value="WRONG",
                                                     reviewed_value="WRONG"), "b"*64)
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["approved", "pending", "invalid_snapshot", "source_revoked"])
async def test_copy_eligibility_requires_both_admissions_and_controlled_snapshot(state):
    from dataclasses import asdict
    from json import dumps, loads

    source = example("is_seal", "SYNTHETIC")
    target = replace(source, example_id="target", schema_version="5.0.0",
                     catalog_version="field-semantics-base-v5")
    async def admission(tenant, identifier):
        status = MemoryAdmissionStatus.APPROVED
        if (state == "pending" and identifier == "target"
                or state == "source_revoked" and identifier == source.example_id):
            status = MemoryAdmissionStatus.PENDING
        return SimpleNamespace(tenant_id=tenant, status=status)
    snapshot = {
        "version": "schema-copy-v1", "source": loads(dumps(asdict(source), default=str)),
        "target_schema_version": "5.0.0", "target_catalog_version": target.catalog_version,
    }
    artifacts = SimpleNamespace(load_schema_copy_snapshot=AsyncMock(
        return_value=None if state == "invalid_snapshot" else snapshot))
    validator = ReviewedSourceValidationService(None, None,
        SimpleNamespace(get=admission), artifacts)
    assert await validator.schema_copy_eligible(target, source, "b"*64) == (state == "approved")
