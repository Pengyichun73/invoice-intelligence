"""目录验收签发入口校验权限、租户及目标索引，拒绝时不写 Artifact。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ForbiddenError, ResourceNotFoundError
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["allowed", "forbidden", "missing"])
async def test_catalog_accuracy_entry(state):
    service = object.__new__(MemoryGovernanceService)
    service._accuracy_publication = SimpleNamespace(issue=AsyncMock(return_value={
        "object_id": "acceptance", "checksum": "a" * 64,
    }))
    service._accuracy_gold = object()
    service._accuracy_validator = object()
    service._accuracy_codec = object()
    service._field_semantic_projection = SimpleNamespace(get_index_version=AsyncMock(
        return_value=None if state == "missing" else object(),
    ))
    permissions = (
        frozenset() if state == "forbidden" else frozenset({MemoryPermission.REBUILD_INDEX})
    )
    context = TrustedTenantContext("tenant", "actor", permissions)
    args = dict(run_id="run", gold_document_id="gold", targets=("is_seal",))
    if state != "allowed":
        with pytest.raises(ForbiddenError if state == "forbidden" else ResourceNotFoundError):
            await service.issue_catalog_accuracy(context, "semantic", **args)
        service._accuracy_publication.issue.assert_not_awaited()
        return
    result = await service.issue_catalog_accuracy(context, "semantic", **args)
    assert result["object_id"] == "acceptance"
    lookup = service._field_semantic_projection.get_index_version.await_args
    assert lookup.args[0] == "tenant"
    issue = service._accuracy_publication.issue.await_args
    assert issue.args[0] is context
    assert issue.kwargs["expected_semantic_index_version"] == "semantic"
    assert issue.kwargs["kind"] == "catalog"
    assert issue.kwargs["targets"] == ("is_seal",)
