"""单目录发布在事务内核验治理并同时激活目录和语义索引。"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, insert, select
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import WorkflowPersistenceError
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.infrastructure.persistence.sqlalchemy_field_semantic_index import (
    SQLAlchemyFieldSemanticProjectionRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    FieldSemanticAliasRow,
    FieldSemanticCatalogVersionRow,
    FieldSemanticIndexProjectionRow,
    FieldSemanticIndexVersionRow,
    ModelVersionRow,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("alias_state", ["approved", "pending", "suspended", "invalid"])
@pytest.mark.parametrize("publication_mode", ["new", "restore", "forbidden_republish"])
async def test_standalone_activation_is_atomic_and_rechecks_alias(alias_state, publication_mode):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(
            insert(ModelVersionRow),
            {
                "model_version_id": "model",
                "tenant_id": "tenant",
                "version": "mock",
                "created_at": now,
            },
        )
        connection.execute(
            insert(FieldSemanticCatalogVersionRow),
            {
                "catalog_version_id": "catalog-id",
                "tenant_id": "tenant",
                "schema_version": "5.0.0",
                "catalog_version": "catalog",
                "is_active": False,
                "is_valid": True,
                "created_by": "admin",
                "created_at": now,
                "activated_at": now if publication_mode != "new" else None,
                "activated_by": "original" if publication_mode != "new" else None,
                "activation_reason": "first publication" if publication_mode != "new" else None,
                "activation_idempotency_key_hash": "a" * 64 if publication_mode != "new" else None,
            },
        )
        connection.execute(
            insert(FieldSemanticAliasRow),
            {
                "alias_id": "alias",
                "tenant_id": "tenant",
                "catalog_version_id": "catalog-id",
                "schema_version": "5.0.0",
                "document_type": "InvoiceExtraction",
                "canonical_field_path": "is_seal",
                "alias_text": "synthetic label",
                "normalized_alias": "syntheticlabel",
                "is_negative": False,
                "status": "invalidated" if alias_state == "invalid" else alias_state,
                "is_valid": alias_state != "invalid",
                "submitted_by": "admin",
                "submitted_at": now,
                "reviewed_by": None if alias_state == "pending" else "admin",
                "reviewed_at": None if alias_state == "pending" else now,
                "review_reason": None if alias_state == "pending" else "synthetic",
            },
        )
        connection.execute(
            insert(FieldSemanticIndexVersionRow),
            {
                "index_version_id": "index-id",
                "tenant_id": "tenant",
                "version": "index",
                "schema_version": "5.0.0",
                "catalog_version": "catalog",
                "dense_model_version_id": "model",
                "is_active": False,
                "is_valid": True,
                "created_at": now,
                "activated_at": now if publication_mode != "new" else None,
            },
        )
        connection.execute(
            insert(FieldSemanticIndexProjectionRow),
            {
                "projection_id": "projection",
                "tenant_id": "tenant",
                "semantic_id": "semantic",
                "index_version_id": "index-id",
                "document_type": "InvoiceExtraction",
                "canonical_field_path": "is_seal",
                "schema_version": "5.0.0",
                "catalog_version": "catalog",
                "display_name": "synthetic",
                "description": "synthetic",
                "value_type": "string",
                "approved_aliases_json": ["synthetic label"],
                "negative_aliases_json": [],
                "context_anchors_json": [],
                "source_fingerprint": "digest",
                "status": "indexed",
                "attempt_count": 1,
                "created_at": now,
                "updated_at": now,
            },
        )
    repository = SQLAlchemyFieldSemanticProjectionRepository(engine)
    try:
        expected = alias_state == "approved" and publication_mode != "forbidden_republish"
        if not expected:
            with pytest.raises(WorkflowPersistenceError):
                await repository.activate_version(
                    "tenant",
                    IndexVersion("index"),
                    catalog_actor="admin",
                    reason="synthetic",
                    idempotency_key="key",
                    restore_published_catalog=publication_mode == "restore",
                )
        else:
            for _ in range(2):
                await repository.activate_version(
                    "tenant",
                    IndexVersion("index"),
                    catalog_actor="admin",
                    reason="synthetic",
                    idempotency_key="key",
                    restore_published_catalog=publication_mode == "restore",
                )
        with engine.connect() as connection:
            assert connection.scalar(select(FieldSemanticCatalogVersionRow.is_active)) == (expected)
            assert connection.scalar(select(FieldSemanticIndexVersionRow.is_active)) == (expected)
            if publication_mode != "new":
                assert (
                    connection.scalar(select(FieldSemanticCatalogVersionRow.activated_by))
                    == "original"
                )
                assert (
                    connection.scalar(select(FieldSemanticCatalogVersionRow.activation_reason))
                    == "first publication"
                )
                stored_activation = connection.scalar(
                    select(FieldSemanticIndexVersionRow.activated_at)
                )
                assert stored_activation.replace(tzinfo=UTC) == now
    finally:
        engine.dispose()
