"""版本浏览不能触发完整资格扫描，旧调用仍保留完整校验。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceNotFoundError
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


@pytest.mark.asyncio
async def test_summary_skips_release_and_source_report():
    service = object.__new__(MemoryGovernanceService)
    index = SimpleNamespace(index_version=IndexVersion("case-summary"))
    service._examples = SimpleNamespace(get_index_governance=AsyncMock(return_value=index))
    service._telemetry = SimpleNamespace(summarize=AsyncMock(return_value=None))
    service._projection_service = SimpleNamespace(source_report=AsyncMock())
    service._accuracy_publication = SimpleNamespace(require_record=AsyncMock())
    service._accuracy_release_objects = {"tenant": ("reference", "a" * 64)}
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))

    result = await service.get_index(context, "case-summary", summary_only=True)

    assert result.index is index
    assert result.effective_memory_mode is None
    assert result.memory_release_status == "not_checked"
    service._examples.get_index_governance.assert_awaited_once_with(
        "tenant", IndexVersion("case-summary")
    )
    service._accuracy_publication.require_record.assert_not_awaited()
    service._projection_service.source_report.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_detail_retains_complete_release_validation():
    service = object.__new__(MemoryGovernanceService)
    service._examples = SimpleNamespace(get_index_governance=AsyncMock(return_value=object()))
    service._telemetry = SimpleNamespace(summarize=AsyncMock(return_value=None))
    service._projection_service = SimpleNamespace(
        source_report=AsyncMock(return_value={"items": []})
    )
    service._accuracy_publication = SimpleNamespace(
        require_record=AsyncMock(
            return_value={"binding": {"index_version": "case-summary"}},
        )
    )
    service._accuracy_release_objects = {"tenant": ("reference", "a" * 64)}
    service._accuracy_pattern_mode = "apply"
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))

    result = await service.get_index(context, "case-summary")

    assert result.effective_memory_mode == "apply"
    assert result.memory_release_status == "valid"
    service._accuracy_publication.require_record.assert_awaited_once_with(
        "tenant",
        {"object_id": "reference", "checksum": "a" * 64},
        "memory",
        require_active=True,
        allow_released_model_migration=True,
    )
    service._projection_service.source_report.assert_awaited_once()


@pytest.mark.asyncio
async def test_summary_missing_tenant_resource_stops_before_other_reads():
    service = object.__new__(MemoryGovernanceService)
    service._examples = SimpleNamespace(get_index_governance=AsyncMock(return_value=None))
    service._telemetry = SimpleNamespace(summarize=AsyncMock())
    context = TrustedTenantContext("other-tenant", "actor", frozenset(MemoryPermission))
    with pytest.raises(ResourceNotFoundError):
        await service.get_index(context, "case-summary", summary_only=True)
    service._examples.get_index_governance.assert_awaited_once_with(
        "other-tenant", IndexVersion("case-summary")
    )
    service._telemetry.summarize.assert_not_awaited()
