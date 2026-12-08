"""训练来源缺失是确定性门禁，不得伪装成可重试的数据库不可用。"""

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.training_jobs import (
    CreateTrainingJobCommand,
    TrainingJobService,
)
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.domain.training import TrainingTargetType
from invoice_intelligence.infrastructure.persistence.sqlalchemy_model_training import (
    SQLAlchemyModelTrainingRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    TrainingJobRow,
    TrainingRunRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_training_registry import (
    SQLAlchemyTrainingRegistryRepository,
)


@pytest.mark.asyncio
async def test_missing_dataset_conflict_precedes_any_training_intent_write():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    service = TrainingJobService(
        registry=SQLAlchemyTrainingRegistryRepository(engine),
        run_repository=SQLAlchemyModelTrainingRepository(engine),
        provider_name="stub",
    )
    command = CreateTrainingJobCommand(
        dataset_export_id="synthetic",
        tenant_scope="synthetic-a",
        dataset_id="missing",
        dataset_version="v1",
        schema_version="5.0.0",
        index_version="synthetic",
        model_version="synthetic",
        prompt_version="synthetic",
        target_type=TrainingTargetType.RERANKER,
        base_model="synthetic",
        base_model_version="synthetic",
        code_version="synthetic",
        manifest_uri="s3://synthetic-only/fixture",
        manifest_checksum_sha256="a" * 64,
        record_count=1,
        positive_count=1,
        hard_negative_count=0,
    )
    with pytest.raises(ResourceConflictError):
        await service.create(
            TrustedTenantContext("synthetic-a", "actor", frozenset()),
            command,
            idempotency_key="synthetic-request",
        )
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(TrainingRunRow)) == 0
        assert connection.scalar(select(func.count()).select_from(TrainingJobRow)) == 0
    engine.dispose()
