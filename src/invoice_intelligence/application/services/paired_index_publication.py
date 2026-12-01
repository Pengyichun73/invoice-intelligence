"""配对发布的单写入者与补偿；运维调用方负责暂停入口及同步发布配置。"""

from hashlib import sha256
from typing import Any
from uuid import uuid4

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.extraction_binding_context import (
    pinned_release_runtime_supported,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


def _attempt_key(reference: dict[str, str], attempt_id: str | None) -> str:
    # 首次切换沿用历史键；显式重试与对应补偿共享新的阶段身份，不覆盖旧凭证。
    checksum = reference["checksum"]
    if attempt_id is None:
        return checksum
    return sha256((checksum + ":" + attempt_id).encode()).hexdigest()


class PairedIndexPublicationService:
    def __init__(
        self, accuracy: Any, semantics: Any, patterns: Any, idempotency: Any, artifacts: Any
    ) -> None:
        self._accuracy = accuracy
        self._semantics = semantics
        self._patterns = patterns
        self._idempotency = idempotency
        self._artifacts = artifacts

    async def activate(
        self,
        context: TrustedTenantContext,
        previous_reference: dict[str, str] | None,
        target_reference: dict[str, str],
        *,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        if MemoryPermission.REBUILD_INDEX not in context.permissions:
            raise ResourceConflictError("Paired publication permission required")
        tenant = context.tenant_id
        key = _attempt_key(target_reference, attempt_id)
        namespace = sha256(tenant.encode()).hexdigest()
        operation = "paired-publication:" + namespace
        completed = await self._idempotency.get_idempotency(operation, key)
        if completed is not None and completed.response_payload:
            await self._accuracy.require_record(
                tenant, target_reference, "memory", require_active=True
            )
            return completed.response_payload
        owner = uuid4().hex
        lock_operation = "paired-publication-lock:" + namespace
        lock = await self._idempotency.claim_idempotency(lock_operation, "active", key, owner)
        if lock.resource_id != owner:
            raise ResourceConflictError(
                "Paired publication already in progress; inspect saved intent"
            )
        releasable = True
        try:
            target = await self._accuracy.require_record(tenant, target_reference, "memory")
            previous_reference_unavailable = False
            if previous_reference is not None:
                try:
                    previous = await self._accuracy.require_record(
                        tenant,
                        previous_reference,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=True,
                    )
                except ResourceConflictError as exc:
                    if str(exc) != "Accuracy publication acceptance required":
                        raise
                    previous_reference_unavailable = True
                    previous = {
                        "binding": await self._accuracy.read_active_memory_binding(tenant),
                        "document_id": target["document_id"],
                    }
            else:
                previous_reference_unavailable = True
                previous = {
                    "binding": await self._accuracy.read_active_memory_binding(tenant),
                    "document_id": target["document_id"],
                }
            old, new = previous["binding"], target["binding"]
            if old["tenant_id"] != tenant or not pinned_release_runtime_supported(
                old["runtime_versions"], new["runtime_versions"]
            ):
                raise ResourceConflictError("Current active memory binding mismatch")
            if (
                old["semantic_index_version"] == new["semantic_index_version"]
                and old["index_version"] == new["index_version"]
            ):
                raise ResourceConflictError("Target paired publication is already active")
            if old.get("index_version") and not new.get("index_version"):
                raise ResourceConflictError(
                    "Field-only publication cannot disable active case memory"
                )
            if target.get("validation_mode") != "governance" and not new.get(
                "paired_catalog_acceptance"
            ):
                raise ResourceConflictError("Signed paired catalog required")
            restore_target_catalog = False
            if attempt_id is not None and new.get("semantic_index_version"):
                semantic = await self._semantics.get_index_version(
                    tenant, IndexVersion(new["semantic_index_version"])
                )
                restore_target_catalog = semantic is not None and semantic.activated_at is not None
            intent = {
                "version": "paired-publication-intent-v1",
                "tenant_id": tenant,
                "actor_id": context.actor_id,
                "previous_reference": previous_reference,
                "previous_reference_unavailable": previous_reference_unavailable,
                "target_reference": target_reference,
                "previous_binding": old,
                "target_binding": new,
            }
            audit = await self._artifacts.store_pattern_acceptance(
                tenant, target["document_id"], intent
            )
            releasable = False
            try:
                await self._switch(
                    context, new, key, restore_published_catalog=restore_target_catalog
                )
                await self._accuracy.require_record(
                    tenant, target_reference, "memory", require_active=True
                )
                payload = {
                    "acceptance_reference": target_reference,
                    "previous_reference": previous_reference,
                    "previous_reference_unavailable": previous_reference_unavailable,
                    "previous_binding": old,
                    "intent_reference": list(audit),
                }
                await self._idempotency.claim_idempotency(operation, key, key, owner)
                await self._idempotency.complete_idempotency(operation, key, key, payload)
                releasable = True
                return payload
            except Exception:
                await self._switch(context, old, "rollback:" + key, restore_published_catalog=True)
                if previous_reference_unavailable:
                    current = await self._accuracy.read_active_memory_binding(tenant)
                    if current != old:
                        raise ResourceConflictError("Paired publication rollback binding changed")
                else:
                    await self._accuracy.require_record(
                        tenant,
                        previous_reference,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=True,
                    )
                releasable = True
                raise
        finally:
            if releasable:
                await self._idempotency.release_idempotency(lock_operation, "active", key, owner)

    async def _switch(
        self,
        context: TrustedTenantContext,
        binding: dict[str, Any],
        key: str,
        *,
        restore_published_catalog: bool = False,
    ) -> None:
        if not binding.get("semantic_index_version"):
            await self._patterns.clear_active_version(context.tenant_id)
            await self._semantics.clear_active_version(
                context.tenant_id,
                binding["runtime_versions"]["schema_version"],
            )
            return
        await self._semantics.activate_index_version(
            context.tenant_id,
            IndexVersion(binding["semantic_index_version"]),
            catalog_actor=context.actor_id,
            reason="配对发布及受控恢复",
            idempotency_key="paired:" + sha256(key.encode()).hexdigest(),
            restore_published_catalog=restore_published_catalog,
        )
        if binding.get("index_version"):
            await self._patterns.activate_index_version(
                context.tenant_id,
                IndexVersion(binding["index_version"]),
            )
        else:
            await self._patterns.clear_active_version(context.tenant_id)

    async def rollback(
        self,
        context: TrustedTenantContext,
        target_reference: dict[str, str],
        *,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        """仅恢复本服务已完成的发布；调用方须暂停入口，不能夺取未完成发布锁。"""
        if MemoryPermission.REBUILD_INDEX not in context.permissions:
            raise ResourceConflictError("Paired publication permission required")
        tenant = context.tenant_id
        namespace = sha256(tenant.encode()).hexdigest()
        key = _attempt_key(target_reference, attempt_id)
        completed = await self._idempotency.get_idempotency("paired-publication:" + namespace, key)
        payload = completed.response_payload if completed else None
        if not payload or payload.get("acceptance_reference") != target_reference:
            raise ResourceConflictError("Completed paired publication required")
        previous_reference = payload.get("previous_reference")
        previous_binding = payload.get("previous_binding")
        operation = "paired-publication-rollback:" + namespace
        restored = await self._idempotency.get_idempotency(operation, key)
        if restored is not None and restored.response_payload:
            if previous_reference is not None:
                await self._accuracy.require_record(
                    tenant,
                    previous_reference,
                    "memory",
                    require_active=True,
                    allow_released_model_migration=True,
                )
            elif not isinstance(previous_binding, dict):
                raise ResourceConflictError("Previous active binding recovery unavailable")
            return restored.response_payload
        owner = uuid4().hex
        lock_operation = "paired-publication-lock:" + namespace
        lock = await self._idempotency.claim_idempotency(lock_operation, "active", key, owner)
        if lock.resource_id != owner:
            raise ResourceConflictError("Paired publication still owned by another operation")
        releasable = True
        try:
            await self._accuracy.require_record(
                tenant, target_reference, "memory", require_active=True
            )
            previous = (
                await self._accuracy.require_record(
                    tenant, previous_reference, "memory", allow_released_model_migration=True
                )
                if previous_reference is not None
                else {
                    "binding": previous_binding,
                    "document_id": (
                        await self._accuracy.require_record(tenant, target_reference, "memory")
                    )["document_id"],
                }
            )
            if not isinstance(previous["binding"], dict):
                raise ResourceConflictError("Previous active binding recovery unavailable")
            audit = await self._artifacts.store_pattern_acceptance(
                tenant,
                previous["document_id"],
                {
                    "version": "paired-publication-rollback-v1",
                    "tenant_id": tenant,
                    "actor_id": context.actor_id,
                    "completed_publication": payload,
                },
            )
            releasable = False
            await self._switch(
                context,
                previous["binding"],
                "rollback:" + key,
                restore_published_catalog=True,
            )
            if previous_reference is not None:
                await self._accuracy.require_record(
                    tenant,
                    previous_reference,
                    "memory",
                    require_active=True,
                    allow_released_model_migration=True,
                )
            else:
                current = await self._accuracy.read_active_memory_binding(tenant)
                if current != previous["binding"]:
                    raise ResourceConflictError("Paired publication rollback binding changed")
            result = {
                "restored_reference": previous_reference,
                "restored_binding": previous["binding"],
                "audit_reference": list(audit),
            }
            await self._idempotency.claim_idempotency(operation, key, key, owner)
            await self._idempotency.complete_idempotency(operation, key, key, result)
            releasable = True
            return result
        finally:
            if releasable:
                await self._idempotency.release_idempotency(lock_operation, "active", key, owner)
