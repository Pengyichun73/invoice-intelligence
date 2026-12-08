"""发布状态是只读来源比较，不修改目录或索引。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from invoice_intelligence.api.routes.field_semantics import list_catalog_versions
from invoice_intelligence.api.schemas.memory import CatalogVersionResponse
from invoice_intelligence.application.ports.field_semantics import (
    CatalogAliasSource,
    CatalogVersionSummary,
)
from invoice_intelligence.domain.field_semantics import FieldContextAnchor, FieldContextRelation
from invoice_intelligence.domain.governance import MemoryPermission
from invoice_intelligence.infrastructure.persistence.sqlalchemy_field_semantics import (
    SQLAlchemyFieldAliasRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    FieldSemanticCatalogVersionRow,
)
from tests.test_field_alias_lifecycle import NOW, make_service


@pytest.mark.asyncio
async def test_publication_uses_mapping_and_context_not_label_or_source_id_only():
    service, context, _, catalog, _ = make_service()
    context = replace(context, permissions=context.permissions | {MemoryPermission.READ})
    base = catalog.aliases[0]
    def source(version, identity, **changes):
        return CatalogAliasSource(replace(base, alias_id=identity,
            catalog_version=type(base.catalog_version)(version), **changes), 'decision')
    sources = (
        source('active', 'active-alias'), source('included', 'original'),
        source('partial', 'same'),
        source('partial', 'new', normalized_alias='new', alias_text='new'),
        source('context', 'changed-context', context_anchors=(FieldContextAnchor(
            'anchor', 'section', 'section', FieldContextRelation.SAME_BLOCK, 45),)),
        source('role', 'changed-role', canonical_field_path='seller_name'),
        source('negative', 'negative', is_negative=True),
        source('revised', 'old-source', context_anchors=(FieldContextAnchor(
            'old', 'section', 'section', FieldContextRelation.SAME_BLOCK, 45),)),
        source('historical', 'former', normalized_alias='former', alias_text='former'),
    )
    versions = tuple(CatalogVersionSummary(
        v, v == 'active', v != 'invalid', sum(s.alias.catalog_version.value == v for s in sources),
        NOW, ('old-source',) if v == 'active' else (),
        activated_at=NOW if v == 'historical' else None,
    ) for v in ('active', 'included', 'partial', 'context', 'role', 'negative',
                'revised', 'historical', 'empty', 'invalid'))
    service._aliases = SimpleNamespace(
        list_catalog_versions=AsyncMock(return_value=versions),
        list_catalog_sources=AsyncMock(return_value=sources),
    )
    service._index_projection = SimpleNamespace(get_active_index_version=AsyncMock(return_value=
        SimpleNamespace(index_version=SimpleNamespace(value='semantic'), is_valid=True,
                        catalog_version=SimpleNamespace(value='active'))))
    result = {x.catalog_version: x for x in await service.list_catalog_versions(context)}
    assert result['included'].publication_status == 'included'
    assert result['partial'].publication_status == 'partial'
    assert result['partial'].pending_alias_count == 1
    for v in ('context', 'role', 'negative'):
        assert result[v].publication_status == 'pending'
    for v in ('revised', 'historical'):
        assert result[v].publication_status == 'historical'
        assert result[v].pending_alias_count == 0
    assert result['empty'].publication_status == 'empty'
    assert result['invalid'].publication_status == 'invalid'
    assert result['active'].active_index_version == 'semantic'
    service._aliases.list_catalog_sources.assert_awaited_once()
    called = service._aliases.list_catalog_sources.call_args.args
    assert called[:2] == (context.tenant_id, service._schema_version)
    assert 'invalid' not in called[2]
    response = await list_catalog_versions(SimpleNamespace(
        list_field_catalog_versions=AsyncMock(return_value=tuple(result.values()))), context)
    assert response[0].active_index_version == 'semantic'


def test_old_catalog_response_is_compatible():
    result = CatalogVersionResponse(catalog_version='old', is_active=False, is_valid=True,
                                   approved_alias_count=1, created_at=NOW, source_alias_ids=())
    assert result.publication_status == 'unknown'
    assert result.active_catalog_version is None


@pytest.mark.asyncio
async def test_repository_keeps_activation_history_and_tenant_scope():
    engine = create_engine('sqlite://', poolclass=StaticPool,
                           connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as session:
        for tenant in ('tenant-a', 'tenant-b'):
            session.add(FieldSemanticCatalogVersionRow(
                catalog_version_id=tenant, tenant_id=tenant, schema_version='5.0.0',
                catalog_version='previous', is_active=False, is_valid=True,
                created_by='actor', created_at=NOW, activated_at=NOW, retired_at=NOW,
            ))
    try:
        rows = await SQLAlchemyFieldAliasRepository(engine).list_catalog_versions(
            'tenant-a', '5.0.0',
        )
        assert len(rows) == 1
        assert rows[0].activated_at is not None
        assert rows[0].catalog_version == 'previous'
    finally:
        engine.dispose()
