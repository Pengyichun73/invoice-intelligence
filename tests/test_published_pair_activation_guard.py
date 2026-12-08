"""已发布组合禁止从单索引入口拆分切换，尚无发布的租户保留原流程。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        {"semantic_index": "other"},
        {"case_index": "other"},
        {"semantic_index": "semantic", "case_index": "other"},
    ],
)
async def test_single_index_target_cannot_break_signed_pair(target):
    service = object.__new__(MemoryGovernanceService)
    service._accuracy_release_objects = {"tenant": ("signed", "digest")}
    service._accuracy_publication = SimpleNamespace(
        require_record=AsyncMock(
            return_value={
                "binding": {"semantic_index_version": "semantic", "index_version": "case"},
            }
        )
    )
    with pytest.raises(ResourceConflictError, match="Paired publication required"):
        await service._require_published_pair_target(SimpleNamespace(tenant_id="tenant"), **target)
    service._accuracy_publication.require_record.assert_awaited_once_with(
        "tenant",
        {"object_id": "signed", "checksum": "digest"},
        "memory",
        require_active=True,
        allow_released_model_migration=True,
    )


@pytest.mark.asyncio
async def test_pair_target_is_idempotent_and_isolated_by_tenant():
    service = object.__new__(MemoryGovernanceService)
    service._accuracy_release_objects = {"tenant": ("signed", "digest")}
    service._accuracy_publication = SimpleNamespace(
        require_record=AsyncMock(
            return_value={
                "binding": {"semantic_index_version": "semantic", "index_version": "case"},
            }
        )
    )
    await service._require_published_pair_target(
        SimpleNamespace(tenant_id="tenant"),
        semantic_index="semantic",
        case_index="case",
    )
    service._accuracy_publication.require_record.reset_mock()
    await service._require_published_pair_target(
        SimpleNamespace(tenant_id="other-tenant"),
        case_index="other-case",
    )
    service._accuracy_publication.require_record.assert_not_awaited()
    service._accuracy_publication.require_record.side_effect = ResourceConflictError("stale")
    with pytest.raises(ResourceConflictError, match="stale"):
        await service._require_published_pair_target(
            SimpleNamespace(tenant_id="tenant"),
            case_index="case",
        )


@pytest.mark.asyncio
async def test_prior_release_compatibility_never_authorizes_new_pair_or_suppresses_failure():
    service = object.__new__(MemoryGovernanceService)
    service._release_reader = SimpleNamespace(
        resolve_release=AsyncMock(
            return_value=("signed", "digest"),
        )
    )

    async def require(tenant, reference, kind, **kwargs):
        assert kwargs == {"require_active": True, "allow_released_model_migration": True}
        return {"binding": {"semantic_index_version": "old-semantic", "index_version": "old-case"}}

    service._accuracy_publication = SimpleNamespace(require_record=AsyncMock(side_effect=require))
    with pytest.raises(ResourceConflictError, match="Paired publication required"):
        await service._require_published_pair_target(
            SimpleNamespace(tenant_id="tenant"),
            semantic_index="new-semantic",
        )
    await service._require_published_pair_target(
        SimpleNamespace(tenant_id="tenant"),
        semantic_index="old-semantic",
    )
    service._accuracy_publication.require_record.side_effect = ResourceConflictError(
        "source invalidated"
    )
    with pytest.raises(ResourceConflictError, match="source invalidated"):
        await service._require_published_pair_target(
            SimpleNamespace(tenant_id="tenant"),
            semantic_index="old-semantic",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry",
    [
        "activate_field_semantic_index",
        "rollback_field_semantic_index",
        "activate_index",
        "rollback_index",
    ],
)
async def test_public_entry_rejects_split_before_projection_write(entry):
    service = object.__new__(MemoryGovernanceService)
    service._require = lambda *_args: None
    service._accuracy_release_objects = {"tenant": ("signed", "digest")}
    service._accuracy_publication = SimpleNamespace(
        require_record=AsyncMock(
            return_value={
                "binding": {"semantic_index_version": "semantic", "index_version": "case"},
            }
        )
    )
    projection = SimpleNamespace(
        get_index_version=AsyncMock(return_value=SimpleNamespace()),
        activate_index_version=AsyncMock(),
    )
    service._field_semantic_projection = projection
    service._projection_service = projection
    kwargs = {"acceptance_reference": {"object_id": "signed", "checksum": "digest"}}
    if entry.startswith("rollback"):
        kwargs = {}
    with pytest.raises(ResourceConflictError, match="Paired publication required"):
        await getattr(service, entry)(SimpleNamespace(tenant_id="tenant"), "other", **kwargs)
    projection.activate_index_version.assert_not_awaited()
