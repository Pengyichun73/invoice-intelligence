"""草稿作废仅改变治理状态，审核及派生引用均保留。"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import ResourceConflictError, ResourceNotFoundError
from invoice_intelligence.application.services.catalog_publication import CatalogPublicationService
from invoice_intelligence.domain.governance import (
    GovernanceAction,
    GovernanceAuditEvent,
    TrustedTenantContext,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_field_semantics import (
    SQLAlchemyFieldAliasRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    FieldSemanticCatalogVersionRow,
    FieldSemanticIndexVersionRow,
    IdempotencyRequestRow,
    MemoryGovernanceAuditRow,
    ModelVersionRow,
)

NOW = datetime(2026, 10, 19, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"tenant_id": "other"},
        {"action": GovernanceAction.REBUILD_INDEX},
        {"resource_type": "other"},
        {"resource_id": "other"},
        {"resource_version": "other"},
    ],
)
async def test_discard_rejects_mismatched_audit(changes):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        audit = GovernanceAuditEvent(
            "b" * 64,
            "tenant",
            GovernanceAction.DISCARD_FIELD_CATALOG,
            "field_catalog",
            "draft",
            "operator",
            "synthetic",
            "draft",
            None,
            "b" * 64,
            NOW,
        )
        repository = SQLAlchemyFieldAliasRepository(engine)
        with pytest.raises(ResourceConflictError, match="audit scope"):
            await repository.discard_unused_catalog(
                "tenant",
                "5.0.0",
                "draft",
                "synthetic",
                NOW,
                replace(audit, **changes),
            )
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", [None, "history", "index", "publication", "other_tenant"])
async def test_discard_checks_references_and_preserves_audit(blocker):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session, session.begin():
            session.add(
                FieldSemanticCatalogVersionRow(
                    catalog_version_id="draft",
                    tenant_id="tenant",
                    schema_version="5.0.0",
                    catalog_version="draft",
                    is_active=False,
                    is_valid=True,
                    created_by="operator",
                    created_at=NOW,
                    activated_at=NOW if blocker == "history" else None,
                )
            )
            if blocker == "index":
                session.add(
                    ModelVersionRow(
                        model_version_id="model", tenant_id="tenant", version="mock", created_at=NOW
                    )
                )
                session.flush()
                session.add(
                    FieldSemanticIndexVersionRow(
                        index_version_id="index",
                        tenant_id="tenant",
                        version="index",
                        schema_version="5.0.0",
                        catalog_version="draft",
                        dense_model_version_id="model",
                        is_active=False,
                        is_valid=True,
                        created_at=NOW,
                    )
                )
            if blocker == "publication":
                scope = CatalogPublicationService._scope(
                    TrustedTenantContext("tenant", "operator", frozenset()), "snapshots"
                )
                session.add(
                    IdempotencyRequestRow(
                        operation=scope,
                        idempotency_key="publication",
                        request_hash="a" * 64,
                        resource_id="publication",
                        status="completed",
                        response_json={"preview": {"source_versions": ["draft"]}},
                        created_at=NOW,
                        updated_at=NOW,
                    )
                )
        repository = SQLAlchemyFieldAliasRepository(engine)
        tenant = "other" if blocker == "other_tenant" else "tenant"
        audit = GovernanceAuditEvent(
            "b" * 64,
            tenant,
            GovernanceAction.DISCARD_FIELD_CATALOG,
            "field_catalog",
            "draft",
            "operator",
            "synthetic",
            "draft",
            None,
            "b" * 64,
            NOW,
        )
        if blocker:
            with pytest.raises(
                ResourceNotFoundError if blocker == "other_tenant" else ResourceConflictError
            ):
                await repository.discard_unused_catalog(
                    tenant, "5.0.0", "draft", "synthetic", NOW, audit
                )
        else:
            assert await repository.discard_unused_catalog(
                tenant, "5.0.0", "draft", "synthetic", NOW, audit
            )
            assert not await repository.discard_unused_catalog(
                tenant, "5.0.0", "draft", "synthetic", NOW, audit
            )
        with Session(engine) as session:
            row = session.get(FieldSemanticCatalogVersionRow, "draft")
            assert row is not None
            assert row.is_valid is bool(blocker)
            audits = session.scalars(select(MemoryGovernanceAuditRow)).all()
            assert len(audits) == (0 if blocker else 1)
    finally:
        engine.dispose()
