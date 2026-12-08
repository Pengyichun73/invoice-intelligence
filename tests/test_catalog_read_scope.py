"""目录快照仅供一次只读复核，退出前治理漂移必须拒绝。"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.domain.field_semantics import (
    FieldSemanticCatalogVersion,
    FieldSemanticDefinition,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction


def catalog():
    version = FieldSemanticCatalogVersion("catalog")
    definition = FieldSemanticDefinition(
        "5.0.0",
        "InvoiceExtraction",
        "invoice_number",
        "invoice number",
        "number",
        "string",
        (),
        (),
        (),
        version,
        None,
        True,
    )
    reader = SimpleNamespace(read_field_semantics=Mock(return_value=(definition,)))
    aliases = SimpleNamespace(
        get_active_catalog_version=AsyncMock(return_value=version),
        is_catalog_version_valid=AsyncMock(return_value=True),
        list_approved_aliases=AsyncMock(return_value=()),
    )
    service = FieldSemanticCatalog(
        schema_reader=reader,
        alias_repository=aliases,
        output_schema=InvoiceExtraction,
        schema_version="5.0.0",
        base_catalog_version=version,
    )
    return service, reader, aliases, definition


@pytest.mark.asyncio
async def test_catalog_scope_shares_reads_and_rechecks_snapshot_afterwards():
    service, reader, aliases, _ = catalog()
    async with service.read_scope():
        results = await asyncio.gather(*(service.list_definitions("tenant") for _ in range(8)))
        assert all(value == results[0] for value in results)
        assert aliases.list_approved_aliases.await_count == 1
    assert aliases.list_approved_aliases.await_count == 2
    await service.list_definitions("tenant")
    assert aliases.list_approved_aliases.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["content", "active", "invalid"])
async def test_catalog_scope_rejects_governance_drift(change):
    service, reader, aliases, definition = catalog()
    with pytest.raises(ResourceConflictError):
        async with service.read_scope():
            await service.list_definitions("tenant")
            if change == "content":
                reader.read_field_semantics.return_value = (replace(definition, is_valid=False),)
            elif change == "active":
                aliases.get_active_catalog_version.return_value = FieldSemanticCatalogVersion(
                    "other"
                )
            else:
                reader.read_field_semantics.side_effect = ValueError("invalidated")
    assert service._read_snapshots.get() is None


@pytest.mark.asyncio
async def test_catalog_scope_never_shares_between_tenants():
    service, _, aliases, _ = catalog()
    async with service.read_scope():
        first = await service.list_definitions("tenant")
        other = await service.list_definitions("other")
        assert first[0].tenant_scope == "tenant"
        assert other[0].tenant_scope == "other"
        assert aliases.list_approved_aliases.await_count == 2
    assert aliases.list_approved_aliases.await_count == 4
