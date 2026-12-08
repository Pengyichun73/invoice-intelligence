"""启用外键验证父子写入顺序及跨控制面登记的原子性。"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.training_jobs import (
    CreateTrainingJobCommand,
    TrainingJobService,
)
from invoice_intelligence.application.services.transaction_analysis import (
    TransactionAnalysisService,
)
from invoice_intelligence.application.services.transaction_rules import MockTransactionRuleEngine
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.training import TrainingTargetType
from invoice_intelligence.infrastructure.persistence.sqlalchemy_accounting import (
    SQLAlchemyAccountingRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_model_training import (
    SQLAlchemyModelTrainingRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    AccountingAuditRow,
    Base,
    DocumentRow,
    ExtractionResultRow,
    ExtractionRunRow,
    TrainingDatasetRecordRow,
    TrainingDatasetVersionRow,
    TrainingJobRow,
    TrainingRunRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_training_registry import (
    SQLAlchemyTrainingRegistryRepository,
    _dataset_key,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_transactions import (
    SQLAlchemyTransactionAnalysisRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


@pytest.fixture
def database():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    invoice = {path: None for path in InvoiceExtraction.model_fields}
    invoice.update(invoice_number="synthetic", invoice_total_tax_price="110", currency="CNY")
    with Session(engine) as session, session.begin():
        session.add(
            DocumentRow(
                document_id="doc",
                tenant_id="tenant",
                storage_uri="synthetic://doc",
                mime_type="image/png",
                checksum="a" * 64,
                created_at=now,
            )
        )
        session.flush()
        session.add(
            ExtractionRunRow(
                run_id="run",
                tenant_id="tenant",
                thread_id="thread",
                document_id="doc",
                status="completed",
                validation_route="accepted",
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        session.add(
            ExtractionResultRow(
                run_id="run", document_id="doc", result_json={"invoice": invoice}, created_at=now
            )
        )
    yield engine
    engine.dispose()


@pytest.mark.asyncio
async def test_accounting_parent_is_inserted_before_audit_with_foreign_keys(database):
    repository = SQLAlchemyAccountingRepository(database)
    first = await repository.create_candidate(
        tenant_id="tenant", run_id="run", actor_id="actor", trace_id=None
    )
    second = await repository.create_candidate(
        tenant_id="tenant", run_id="run", actor_id="actor", trace_id=None
    )
    assert first.candidate_id == second.candidate_id
    with database.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(AccountingAuditRow)) == 1


@pytest.mark.asyncio
async def test_transaction_parent_is_inserted_before_analysis_with_foreign_keys(database):
    business = SQLAlchemyBusinessRepository(database, PydanticExtractionStateCodec())
    service = TransactionAnalysisService(
        SQLAlchemyTransactionAnalysisRepository(database),
        MockTransactionRuleEngine(),
        business,
        business,
        schema_version="5.0.0",
    )
    result = await service.analyze(
        TrustedTenantContext("tenant", "actor", frozenset()),
        run_id="run",
        idempotency_key="synthetic-key",
    )
    assert result.candidate_transaction_id


@pytest.mark.asyncio
async def test_training_run_and_job_roll_back_together_when_audit_fails(database, monkeypatch):
    now = datetime.now(UTC)
    key = _dataset_key("tenant", "dataset", "v1")
    with Session(database) as session, session.begin():
        session.add(
            TrainingDatasetVersionRow(
                dataset_key=key,
                tenant_scope="tenant",
                dataset_id="dataset",
                dataset_version="v1",
                source_tenant_ids_json=["tenant"],
                schema_version="5.0.0",
                generation_rule_version="synthetic",
                redaction_policy_version="synthetic",
                split_rule_version="synthetic",
                split_salt_version="synthetic",
                created_by="actor",
                cross_tenant=False,
                status="exported",
                record_count=1,
                fingerprint="d" * 64,
                dataset_json={},
                created_at=now,
                completed_at=now,
            )
        )
        session.flush()
        session.add(
            TrainingDatasetRecordRow(
                record_id="record",
                dataset_key=key,
                source_tenant_id="tenant",
                split="train",
                source_document_ids_json=["doc"],
                candidate_ids_json=[],
                group_fingerprint="g" * 64,
                fingerprint="r" * 64,
                record_json={
                    "record": {"query": "synthetic", "positive": "synthetic", "hard_negatives": []}
                },
                created_at=now,
            )
        )
    registry = SQLAlchemyTrainingRegistryRepository(database)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(registry, "_audit", fail)
    service = TrainingJobService(
        registry=registry,
        run_repository=SQLAlchemyModelTrainingRepository(database),
        provider_name="stub",
    )
    command = CreateTrainingJobCommand(
        "export",
        "tenant",
        "dataset",
        "v1",
        "5.0.0",
        "index",
        "model",
        "prompt",
        TrainingTargetType.RERANKER,
        "base",
        "v1",
        "synthetic",
        "s3://synthetic/manifest",
        "a" * 64,
        1,
        1,
        0,
    )
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        await service.create(
            TrustedTenantContext("tenant", "actor", frozenset()), command, idempotency_key="request"
        )
    with database.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(TrainingRunRow)) == 0
        assert connection.scalar(select(func.count()).select_from(TrainingJobRow)) == 0
    monkeypatch.undo()
    context = TrustedTenantContext("tenant", "actor", frozenset())
    await service.create(context, command, idempotency_key="valid-request")
    next_job = await service.create(
        context,
        replace(command, model_version="second-model"),
        idempotency_key="different-model-request",
    )
    assert next_job.dataset_export_id == command.dataset_export_id
    with pytest.raises(ResourceConflictError, match="Candidate model version"):
        await service.create(context, command, idempotency_key="duplicate-model-request")
    with database.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(TrainingRunRow)) == 2
        assert connection.scalar(select(func.count()).select_from(TrainingJobRow)) == 2
