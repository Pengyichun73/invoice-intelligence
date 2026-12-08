"""SQLite 验证独立更正事务内的来源快照门禁。"""

from dataclasses import replace
from datetime import UTC, datetime
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import Session
from test_review_task_service import _engine

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.memory import ReviewFactSourceGuard
from invoice_intelligence.application.services.source_evidence_resolution import (
    source_snapshot_checksum,
)
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import (
    FieldReviewDecision,
    HumanCorrection,
    HumanReviewAction,
    WorkflowIdentity,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    CorrectionEventRow,
    DocumentRow,
    ExtractionRunRow,
    HumanCorrectionRow,
    MemoryAdmissionRecordRow,
    MemoryReviewRecoveryRow,
    ReviewedExampleRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", [None, "revision", "snapshot", "tenant", "run", "checksum", "status"]
)
async def test_review_source_guard_rejects_changed_source_before_writing_facts(change):
    engine = _engine()
    now = datetime.now(UTC)
    codec = PydanticExtractionStateCodec()
    repo = SQLAlchemyBusinessRepository(engine, codec)
    document = DocumentReference("document", "local://document", "image/png", "a" * 64)
    identity = WorkflowIdentity("thread", "run", "document")
    invoice = InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields))
    result = ExtractionResult(invoice, (), ())
    review = HumanCorrection(
        None,
        (FieldReviewDecision("invoice_number", HumanReviewAction.CONFIRM_CORRECT, None, None),),
        "reviewer",
        "InvoiceExtraction",
    )
    with Session(engine) as session, session.begin():
        session.add(
            DocumentRow(
                document_id="document",
                tenant_id="tenant",
                storage_uri=document.storage_uri,
                mime_type=document.mime_type,
                checksum=document.checksum,
                created_at=now,
            )
        )
        session.add(
            ExtractionRunRow(
                run_id="run",
                thread_id="thread",
                tenant_id="tenant",
                document_id="document",
                status="completed",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            ReviewedExampleRow(
                example_id="case",
                tenant_id="tenant",
                replay_key="case",
                semantic_fingerprint="case",
                source_feedback_id="feedback",
                document_id="document",
                run_id="run",
                document_type="InvoiceExtraction",
                field_path="invoice_number",
                schema_version="5.0.0",
                catalog_version="catalog",
                model_version_id="model",
                prompt_version_id="prompt",
                label_type="confirmed_correct",
                model_value_json=None,
                reviewed_value_json=None,
                evidence_reference_json={},
                reviewer_id="reviewer",
                is_reviewed=True,
                is_valid=True,
                created_at=now,
                updated_at=now,
                last_seen_at=now,
            )
        )
        session.add(
            MemoryAdmissionRecordRow(
                example_id="case",
                tenant_id="tenant",
                schema_version="5.0.0",
                status="approved",
                current_decision_id="decision",
                policy_version="policy",
                revision=2,
                created_at=now,
                updated_at=now,
            )
        )
    await repo.upsert_result(identity, result)
    guard = ReviewFactSourceGuard("case", 2, "a" * 64, source_snapshot_checksum([]))
    if change == "revision":
        guard = replace(guard, admission_revision=1)
    elif change == "snapshot":
        guard = replace(guard, source_snapshot_checksum="b" * 64)
    elif change == "tenant":
        with Session(engine) as session, session.begin():
            session.get(MemoryAdmissionRecordRow, "case").tenant_id = "other"
    elif change == "run":
        with Session(engine) as session, session.begin():
            session.get(ReviewedExampleRow, "case").run_id = "other"
    elif change == "status":
        with Session(engine) as session, session.begin():
            session.get(MemoryAdmissionRecordRow, "case").status = "quarantined"
    elif change == "checksum":
        guard = replace(guard, document_checksum="b" * 64)
    kwargs = dict(
        identity=identity,
        tenant_id="tenant",
        document=document,
        original_result=result,
        reviewed_result=result,
        review=review,
        correction_events=(),
        source_guard=guard,
    )
    if change is None:
        first = await repo.save_review_facts(**kwargs)
        assert (await repo.save_review_facts(**kwargs)).recovery_id == first.recovery_id
    else:
        with pytest.raises(ResourceConflictError):
            await repo.save_review_facts(**kwargs)
    with Session(engine) as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(HumanCorrectionRow)) == (
            1 if change is None else 0
        )
        assert session.scalar(sa.select(sa.func.count()).select_from(MemoryReviewRecoveryRow)) == (
            1 if change is None else 0
        )
        assert session.scalar(sa.select(sa.func.count()).select_from(CorrectionEventRow)) == 0
    engine.dispose()


def test_value_revision_audit_migration_preserves_old_audits():
    migration = import_module("migrations.versions.20261010_0064_value_revision_audit")
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE memory_governance_audits (audit_id TEXT PRIMARY KEY, action TEXT, "
            "CONSTRAINT ck_memory_governance_audits_action CHECK "
            f"(action IN ({migration._ACTIONS})))"
        )
        connection.exec_driver_sql(
            "INSERT INTO memory_governance_audits VALUES ('old', 'revise_source_evidence')"
        )
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        connection.exec_driver_sql(
            "INSERT INTO memory_governance_audits VALUES ('new', 'revise_reviewed_value')"
        )
        assert (
            connection.exec_driver_sql("SELECT count(*) FROM memory_governance_audits").scalar()
            == 2
        )
        with pytest.raises(RuntimeError, match="immutable"):
            migration.downgrade()
    engine.dispose()
