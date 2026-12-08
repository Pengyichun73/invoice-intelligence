"""配对切换的签发校验、单写入者、防重及补偿，全部使用Mock。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.paired_index_publication import (
    PairedIndexPublicationService,
)
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


def harness():
    old_ref = {"object_id": "old", "checksum": "a" * 64}
    new_ref = {"object_id": "new", "checksum": "b" * 64}
    bindings = {
        "old": {
            "semantic_index_version": "old-semantic",
            "index_version": "old-case",
            "tenant_id": "tenant",
            "runtime_versions": {"schema_version": "synthetic"},
        },
        "new": {
            "semantic_index_version": "new-semantic",
            "index_version": "new-case",
            "paired_catalog_acceptance": {"object_id": "signed"},
            "tenant_id": "tenant",
            "runtime_versions": {"schema_version": "synthetic"},
        },
    }
    current = {key: bindings["old"][key] for key in ("semantic_index_version", "index_version")}

    async def require(
        tenant, reference, kind, require_active=False, allow_released_model_migration=False
    ):
        binding = bindings[reference["object_id"]]
        if require_active and any(current[k] != binding[k] for k in current):
            raise ResourceConflictError("Active pair changed")
        return {"binding": binding, "document_id": "synthetic-doc"}

    async def semantic(tenant, version, **kwargs):
        current["semantic_index_version"] = version.value

    async def pattern(tenant, version):
        current["index_version"] = version.value

    accuracy = SimpleNamespace(require_record=AsyncMock(side_effect=require))
    accuracy.read_active_memory_binding = AsyncMock(return_value=dict(bindings["old"]))
    semantics = SimpleNamespace(activate_index_version=AsyncMock(side_effect=semantic))
    patterns = SimpleNamespace(
        activate_index_version=AsyncMock(side_effect=pattern), clear_active_version=AsyncMock()
    )
    idem = SimpleNamespace(
        get_idempotency=AsyncMock(return_value=None),
        claim_idempotency=AsyncMock(
            side_effect=lambda op, key, fingerprint, owner: SimpleNamespace(resource_id=owner)
        ),
        complete_idempotency=AsyncMock(),
        release_idempotency=AsyncMock(return_value=True),
    )
    artifacts = SimpleNamespace(
        store_pattern_acceptance=AsyncMock(return_value=("audit", "digest"))
    )
    service = PairedIndexPublicationService(accuracy, semantics, patterns, idem, artifacts)
    context = TrustedTenantContext(
        "tenant", "operator", frozenset({MemoryPermission.REBUILD_INDEX})
    )
    return service, context, old_ref, new_ref, current


@pytest.mark.asyncio
async def test_governance_cold_start_switches_only_fields_and_can_restore_empty_state():
    service, context, old_ref, new_ref, current = harness()
    old = (await service._accuracy.require_record("tenant", old_ref, "memory"))["binding"]
    new = (await service._accuracy.require_record("tenant", new_ref, "memory"))["binding"]
    old.update(semantic_index_version=None, index_version=None)
    new["index_version"] = None
    current.update(semantic_index_version=None, index_version=None)
    service._accuracy.read_active_memory_binding.return_value = dict(old)
    original = service._accuracy.require_record.side_effect

    async def verify(tenant, reference, kind, **kwargs):
        record = await original(tenant, reference, kind, **kwargs)
        if reference == new_ref:
            record["validation_mode"] = "governance"
        return record

    service._accuracy.require_record.side_effect = verify

    async def clear(*args):
        current["semantic_index_version"] = None

    service._semantics.clear_active_version = AsyncMock(side_effect=clear)
    await service.activate(context, None, new_ref)
    assert current == {"semantic_index_version": "new-semantic", "index_version": None}
    service._patterns.activate_index_version.assert_not_awaited()
    # 模拟已完成的发布记录以执行显式回滚，不重放切换。
    completed = service._idempotency.complete_idempotency.await_args.args[3]
    service._idempotency.get_idempotency.side_effect = lambda op, key: (
        SimpleNamespace(response_payload=completed)
        if op.startswith("paired-publication:")
        else None
    )
    await service.rollback(context, new_ref)
    assert current == {"semantic_index_version": None, "index_version": None}


@pytest.mark.asyncio
async def test_governance_field_only_cannot_downgrade_existing_case_memory():
    service, context, old_ref, new_ref, current = harness()
    new = (await service._accuracy.require_record("tenant", new_ref, "memory"))["binding"]
    new["index_version"] = None
    original = service._accuracy.require_record.side_effect

    async def verify(tenant, reference, kind, **kwargs):
        return {
            **await original(tenant, reference, kind, **kwargs),
            "validation_mode": "governance",
        }

    service._accuracy.require_record.side_effect = verify
    with pytest.raises(ResourceConflictError, match="cannot disable"):
        await service.activate(context, old_ref, new_ref)
    service._semantics.activate_index_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_publication_and_compensation_use_distinct_catalog_modes():
    service, context, old, new, _ = harness()
    await service.activate(context, old, new)
    assert (
        service._semantics.activate_index_version.await_args.kwargs["restore_published_catalog"]
        is False
    )
    service, context, old, new, _ = harness()
    service._patterns.activate_index_version.side_effect = [RuntimeError("failure"), None]
    with pytest.raises(RuntimeError, match="failure"):
        await service.activate(context, old, new)
    calls = service._semantics.activate_index_version.await_args_list
    assert [call.kwargs["restore_published_catalog"] for call in calls] == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["models", "prompt", "schema", "policy"])
async def test_old_pair_model_migration_does_not_weaken_target_contract(changed):
    service, context, old, new, current = harness()
    require = service._accuracy.require_record.side_effect
    previous = (await require("tenant", old, "memory"))["binding"]
    target = (await require("tenant", new, "memory"))["binding"]
    previous["runtime_versions"].update(
        vision_model="old", matching_model="old", matching_prompt="v1", binding_policy="v1"
    )
    target["runtime_versions"] = {
        **previous["runtime_versions"],
        "vision_model": "new",
        "matching_model": "new",
    }
    if changed != "models":
        key = {"prompt": "matching_prompt", "schema": "schema_version", "policy": "binding_policy"}[
            changed
        ]
        target["runtime_versions"][key] = "changed"
        with pytest.raises(ResourceConflictError, match="binding mismatch"):
            await service.activate(context, old, new)
        service._semantics.activate_index_version.assert_not_awaited()
    else:
        await service.activate(context, old, new)
        calls = service._accuracy.require_record.await_args_list
        assert all(
            call.kwargs.get("allow_released_model_migration") is True
            for call in calls
            if call.args[1] == old
        )
        assert all(
            not call.kwargs.get("allow_released_model_migration", False)
            for call in calls
            if call.args[1] == new
        )
        assert current["index_version"] == "new-case"


@pytest.mark.asyncio
async def test_rollback_without_previous_reference_uses_target_document_and_saved_binding():
    service, context, _, new, current = harness()
    published = await service.activate(context, None, new)
    service._idempotency.get_idempotency.side_effect = lambda operation, key: (
        SimpleNamespace(response_payload=published)
        if operation.startswith("paired-publication:")
        else None
    )
    service._accuracy.read_active_memory_binding.return_value = published["previous_binding"]
    result = await service.rollback(context, new)
    assert result["restored_reference"] is None
    assert current == {"semantic_index_version": "old-semantic", "index_version": "old-case"}
    args = service._artifacts.store_pattern_acceptance.await_args.args
    assert args[1] == "synthetic-doc"


@pytest.mark.asyncio
async def test_pair_switch_and_cached_read_do_not_repeat_mutations():
    service, context, old, new, current = harness()
    result = await service.activate(context, old, new)
    assert current == {"semantic_index_version": "new-semantic", "index_version": "new-case"}
    service._idempotency.get_idempotency.return_value = SimpleNamespace(response_payload=result)
    assert await service.activate(context, old, new) == result
    service._semantics.activate_index_version.assert_awaited_once()
    service._patterns.activate_index_version.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["semantic", "pattern", "verify", "complete"])
async def test_failure_restores_entire_old_pair(stage):
    service, context, old, new, current = harness()
    dependency = {
        "semantic": service._semantics.activate_index_version,
        "pattern": service._patterns.activate_index_version,
        "verify": service._accuracy.require_record,
        "complete": service._idempotency.complete_idempotency,
    }[stage]
    original = dependency.side_effect
    failed = False

    async def fail_once(*args, **kwargs):
        nonlocal failed
        should_fail = stage != "verify" or args[1] == new and kwargs.get("require_active")
        if not failed and should_fail:
            failed = True
            raise RuntimeError("synthetic failure")
        if original:
            return await original(*args, **kwargs)

    dependency.side_effect = fail_once
    with pytest.raises(RuntimeError):
        await service.activate(context, old, new)
    assert current == {"semantic_index_version": "old-semantic", "index_version": "old-case"}
    service._idempotency.release_idempotency.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_claim_cannot_switch_or_compensate_other_owner():
    service, context, old, new, _ = harness()
    service._idempotency.claim_idempotency.side_effect = None
    service._idempotency.claim_idempotency.return_value = SimpleNamespace(resource_id="other-owner")
    with pytest.raises(ResourceConflictError):
        await service.activate(context, old, new)
    service._semantics.activate_index_version.assert_not_awaited()
    service._idempotency.release_idempotency.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_rollback_uses_completed_publication_and_is_idempotent():
    service, context, old, new, current = harness()
    published = await service.activate(context, old, new)
    records = {"paired-publication:": SimpleNamespace(response_payload=published)}
    service._idempotency.get_idempotency.side_effect = lambda operation, key: next(
        (value for prefix, value in records.items() if operation.startswith(prefix)), None
    )
    restored = await service.rollback(context, new)
    assert restored["restored_reference"] == old
    assert current == {"semantic_index_version": "old-semantic", "index_version": "old-case"}
    calls = service._patterns.activate_index_version.await_count
    records["paired-publication-rollback:"] = SimpleNamespace(response_payload=restored)
    assert await service.rollback(context, new) == restored
    assert service._patterns.activate_index_version.await_count == calls


@pytest.mark.asyncio
async def test_rollback_without_completed_publication_cannot_mutate():
    service, context, _, new, _ = harness()
    with pytest.raises(ResourceConflictError):
        await service.rollback(context, new)
    service._semantics.activate_index_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_retry_after_compensation_has_independent_switch_and_rollback_receipts():
    service, context, old, new, current = harness()
    records = {}

    async def complete(operation, key, request_hash, payload):
        records[operation, key] = SimpleNamespace(response_payload=payload)

    service._idempotency.get_idempotency.side_effect = lambda operation, key: records.get(
        (operation, key)
    )
    service._idempotency.complete_idempotency.side_effect = complete
    first = await service.activate(context, old, new)
    await service.rollback(context, new)
    original_receipts = dict(records)
    service._semantics.get_index_version = AsyncMock(
        return_value=SimpleNamespace(activated_at=object())
    )
    retried = await service.activate(context, old, new, attempt_id="activate_attempt_2")
    assert service._semantics.activate_index_version.await_args.kwargs[
        "restore_published_catalog"
    ] is True
    assert current == {"semantic_index_version": "new-semantic", "index_version": "new-case"}
    assert first["acceptance_reference"] == retried["acceptance_reference"]
    assert all(records[key] == receipt for key, receipt in original_receipts.items())
    writes = service._patterns.activate_index_version.await_count
    assert await service.activate(context, old, new, attempt_id="activate_attempt_2") == retried
    assert service._patterns.activate_index_version.await_count == writes
    await service.rollback(context, new, attempt_id="activate_attempt_2")
    assert current == {"semantic_index_version": "old-semantic", "index_version": "old-case"}
    assert len(records) == 4
    assert all(records[key] == receipt for key, receipt in original_receipts.items())


@pytest.mark.asyncio
async def test_retry_before_target_was_published_keeps_first_publication_mode():
    service, context, old, new, _ = harness()
    service._semantics.get_index_version = AsyncMock(
        return_value=SimpleNamespace(activated_at=None)
    )
    await service.activate(context, old, new, attempt_id="activate_attempt_2")
    assert service._semantics.activate_index_version.await_args.kwargs[
        "restore_published_catalog"
    ] is False


@pytest.mark.asyncio
async def test_rollback_failure_retains_lock_for_inspection():
    service, context, old, new, _ = harness()
    published = await service.activate(context, old, new)
    service._idempotency.get_idempotency.side_effect = lambda operation, key: (
        SimpleNamespace(response_payload=published)
        if operation.startswith("paired-publication:")
        else None
    )
    service._idempotency.release_idempotency.reset_mock()
    service._patterns.activate_index_version.side_effect = RuntimeError("synthetic restore failure")
    with pytest.raises(RuntimeError):
        await service.rollback(context, new)
    service._idempotency.release_idempotency.assert_not_awaited()


@pytest.mark.asyncio
async def test_restore_field_only_binding_clears_case_activation():
    service, context, _, _, current = harness()
    service._patterns.clear_active_version = AsyncMock()
    await service._switch(
        context,
        {
            "semantic_index_version": "old-semantic",
            "index_version": None,
        },
        "restore",
        restore_published_catalog=True,
    )
    service._patterns.clear_active_version.assert_awaited_once_with(context.tenant_id)
