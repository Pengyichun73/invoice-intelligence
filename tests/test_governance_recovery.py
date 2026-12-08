"""字段先行恢复仅撤销目标租户活动指针，派生构建和其他租户保持。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, insert, select
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.services.example_index_projection import (
    ExampleIndexProjectionService,
)
from invoice_intelligence.application.services.example_retrieval import (
    HybridExampleRetrievalService,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.isolated_extraction_binding import (
    IsolatedExtractionBindingService,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.infrastructure.persistence.sqlalchemy_examples import (
    SQLAlchemyExampleRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import IndexVersionRow


@pytest.mark.asyncio
async def test_clear_active_case_index_is_tenant_scoped_and_idempotent():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    IndexVersionRow.__table__.create(engine)
    with engine.begin() as connection:
        for tenant in ("target", "other"):
            connection.execute(
                insert(IndexVersionRow).values(
                    index_version_id=tenant,
                    tenant_id=tenant,
                    version="cases",
                    schema_version="5.0.0",
                    dense_model_version_id="synthetic",
                    prompt_version_id="synthetic",
                    is_active=True,
                    is_valid=True,
                    created_at=datetime.now(UTC),
                )
            )
    repository = SQLAlchemyExampleRepository(engine)
    await repository.clear_active_version("target")
    await repository.clear_active_version("target")
    assert await repository.get_active_version("target") is None
    assert await repository.get_active_version("other") == IndexVersion("cases")
    with engine.connect() as connection:
        assert len(connection.execute(select(IndexVersionRow.index_version_id)).all()) == 2
    engine.dispose()


@pytest.mark.asyncio
async def test_case_alias_is_restored_when_clear_database_fails():
    repository = AsyncMock()
    repository.get_active_version.return_value = IndexVersion("previous")
    repository.clear_active_version.side_effect = RuntimeError("synthetic")
    store = AsyncMock()
    service = ExampleIndexProjectionService(
        projection_repository=repository,
        admission_repository=object(),
        redactor=object(),
        index_store=store,
        dense_embedding_provider=object(),
        sparse_embedding_provider=None,
        redaction_policy_version="synthetic",
    )
    with pytest.raises(RuntimeError, match="synthetic"):
        await service.clear_active_version("target")
    store.clear_alias.assert_awaited_once_with("target")
    store.switch_alias.assert_awaited_once_with("target", IndexVersion("previous"))


@pytest.mark.asyncio
async def test_no_active_case_does_not_touch_derived_alias():
    repository, store = AsyncMock(), AsyncMock()
    repository.get_active_version.return_value = None
    service = ExampleIndexProjectionService(
        projection_repository=repository,
        admission_repository=object(),
        redactor=object(),
        index_store=store,
        dense_embedding_provider=object(),
        sparse_embedding_provider=None,
        redaction_policy_version="synthetic",
    )
    await service.clear_active_version("target")
    store.clear_alias.assert_not_awaited()
    repository.clear_active_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_field_only_snapshot_disables_memory_before_any_provider_or_repository_access():
    binding = {
        "tenant_id": "tenant",
        "catalog_version": "catalog",
        "semantic_index_version": "semantics",
        "semantic_checksum": "s" * 64,
        "index_version": None,
        "manifest_checksum": None,
        "projection_checksum": None,
        "runtime_versions": {"schema_version": "5.0.0"},
    }
    verifier = SimpleNamespace(require_record=AsyncMock(return_value={"binding": binding}))
    service = IsolatedExtractionBindingService(
        object(),
        None,
        {},
        (),
        binding["runtime_versions"],
        accuracy_publication=verifier,
        release_objects={"tenant": ("release", "c" * 64)},
    )
    snapshot = await service.snapshot("tenant")
    assert snapshot["memory_enabled"] is False
    assert snapshot["purpose"] == "released_memory"
    # 未组装任何Provider或Repository，若短路失效会立即失败。
    retrieval = object.__new__(HybridExampleRetrievalService)
    with isolated_binding_scope(snapshot):
        assert await retrieval.retrieve_for_extraction("tenant", None, ()) is None
