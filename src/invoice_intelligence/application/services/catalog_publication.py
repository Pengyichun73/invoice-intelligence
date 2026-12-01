"""字段目录集中发布；阶段结果不可变，读取和恢复状态不触发收费任务。"""

import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from hashlib import sha256
from typing import Any
from uuid import uuid4

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.ports.business_persistence import IdempotencyRepository
from invoice_intelligence.application.ports.catalog_publication import (
    CatalogPublicationControl,
    CatalogPublicationRuntime,
    catalog_publication_scope,
)
from invoice_intelligence.application.services.catalog_governance import CatalogGovernanceMixin
from invoice_intelligence.application.services.catalog_rules import alias_signature
from invoice_intelligence.application.services.execution_optimization import (
    ExecutionOptimizationService,
    verification_batch,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    MODEL_ALIAS_POLICY_VERSION,
    isolated_binding_scope,
    model_alias_runtime_versions_compatible,
)
from invoice_intelligence.application.services.idempotency import normalize_idempotency_key
from invoice_intelligence.application.services.validation_recovery import validation_attempt_limit
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.json_types import JsonValue

VERSION = "catalog-publication-v2-runtime-budget"
_SNAPSHOT_KEYS = (
    "version",
    "source_versions",
    "source_digest",
    "previous",
    "runtime_versions",
    "request_limits",
)
_LOGGER = logging.getLogger(__name__)


def digest(value: Any) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


class CatalogPublicationService(CatalogGovernanceMixin):
    def __init__(
        self,
        *,
        learning: Any,
        semantics: Any,
        accuracy: Any,
        validation: Any,
        paired: Any,
        idempotency: IdempotencyRepository,
        release_objects: dict[str, tuple[str, str]],
        runtime: CatalogPublicationRuntime | None = None,
        patterns: Any = None,
        manifests: Any = None,
        memory_validation: Any = None,
        cost_limits: dict[str, int] | None = None,
        budget_repository: Any = None,
        source_revalidation: Any = None,
        execution_optimization: ExecutionOptimizationService | None = None,
        release_verifier: Any = None,
        index_models: Any = None,
    ) -> None:
        self._learning, self._semantics, self._accuracy = learning, semantics, accuracy
        self._validation, self._paired, self._idempotency = validation, paired, idempotency
        self._releases, self._runtime = release_objects, runtime
        self._patterns, self._manifests, self._memory_validation = (
            patterns,
            manifests,
            memory_validation,
        )
        self._cost_limits = (
            {"publication_total_requests": 24, **cost_limits} if cost_limits else None
        )
        self._budget_repository = budget_repository
        self._source_revalidation = source_revalidation
        self._execution_optimization = execution_optimization
        self._release_verifier = release_verifier or accuracy
        self._index_models = index_models

    @staticmethod
    def _require(context: TrustedTenantContext, *permissions: MemoryPermission) -> None:
        if not {MemoryPermission.READ, *permissions} <= context.permissions:
            raise ForbiddenError("Catalog publication permission required")

    @staticmethod
    def _scope(context: TrustedTenantContext, suffix: str) -> str:
        return catalog_publication_scope(context.tenant_id, suffix)

    def _release(self, tenant_id: str) -> dict[str, str] | None:
        raw = self._releases.get(tenant_id)
        return {"object_id": raw[0], "checksum": raw[1]} if raw else None

    async def overview(self, context: TrustedTenantContext) -> dict[str, Any]:
        return await self._overview(context, display_only=False)

    async def read_overview(self, context: TrustedTenantContext) -> dict[str, Any]:
        """页面读取不扫描来源；写操作仍使用 overview 的完整核验。"""
        return await self._overview(context, display_only=True)

    async def _overview(
        self,
        context: TrustedTenantContext,
        *,
        display_only: bool,
    ) -> dict[str, Any]:
        self._require(context)
        catalogs = await self._learning.list_catalog_versions(context)
        active = next((c for c in catalogs if c.is_active and c.is_valid), None)
        reference = self._release(context.tenant_id)
        binding, status = None, "not_published"
        if self._runtime is not None:
            try:
                runtime = await self._runtime.inspect(context.tenant_id)
                reference = runtime.get("release_reference")
                if runtime.get("services_consistent") is not True:
                    status = "check_failed"
            except Exception:
                reference, status = None, "check_failed"
        if reference and status != "check_failed":
            try:
                if display_only:
                    record = await self._release_verifier.describe_record(
                        context.tenant_id,
                        reference,
                        "memory",
                    )
                else:
                    record = await self._release_verifier.require_record(
                        context.tenant_id,
                        reference,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=True,
                    )
                binding = record["binding"]
                status = (
                    "consistent"
                    if active
                    and (
                        binding["catalog_version"] == active.catalog_version
                        and binding["semantic_index_version"] == active.active_index_version
                    )
                    else "mismatch"
                )
                if display_only and status == "consistent":
                    semantic = await self._semantics.get_index_version(
                        context.tenant_id,
                        IndexVersion(binding["semantic_index_version"]),
                    )
                    pattern = (
                        await self._patterns.get_index_governance(
                            context.tenant_id,
                            IndexVersion(binding["index_version"]),
                        )
                        if binding.get("index_version")
                        else None
                    )
                    if not (
                        semantic
                        and semantic.is_valid
                        and semantic.is_active
                        and semantic.catalog_version.value == binding["catalog_version"]
                        and semantic.schema_version
                        == self._accuracy.runtime_versions["schema_version"]
                        and (
                            not binding.get("index_version")
                            or pattern
                            and pattern.is_valid
                            and pattern.is_active
                            and pattern.schema_version == semantic.schema_version
                        )
                    ):
                        status = "mismatch"
            except ResourceConflictError:
                status = "mismatch"
            except Exception:
                status = "check_failed"
        definitions = await self._learning.publication_definitions(context)
        included = {
            alias_signature(a) for d in definitions for a in (*d.aliases, *d.negative_aliases)
        }
        sources = await self._learning.publication_sources(
            context,
            tuple(c.catalog_version for c in catalogs if c.is_valid),
        )
        alias_publication = [
            {
                "catalog_version": s.alias.catalog_version.value,
                "field_path": s.alias.canonical_field_path,
                "normalized_alias": s.alias.normalized_alias,
                "is_negative": s.alias.is_negative,
                "publication_status": ("released" if status == "consistent" else "blocked")
                if alias_signature(s.alias) in included
                else "pending",
                "effective_catalog_version": active.catalog_version
                if status == "consistent" and alias_signature(s.alias) in included and active
                else None,
            }
            for s in sources
        ]
        return {
            "active_catalog_version": active.catalog_version if active else None,
            "active_index_version": active.active_index_version if active else None,
            "release_reference": reference,
            "released_binding": binding,
            "release_status": status,
            "runtime_available": self._runtime is not None,
            "alias_publication": alias_publication,
            **(
                {"verification_scope": "saved_metadata", "source_eligibility_rechecked": False}
                if display_only
                else {}
            ),
        }

    async def preview_latest(
        self,
        context: TrustedTenantContext,
        *,
        validation_mode: str = "accuracy",
        release_scope: str = "paired",
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        catalogs = await self._learning.list_catalog_versions(context)
        selected = tuple(
            sorted(
                c.catalog_version
                for c in catalogs
                if c.is_valid
                and c.approved_alias_count > 0
                and (c.is_active or c.publication_status in {"pending", "partial", "unknown"})
            )
        )
        return await self.preview(
            context, selected, validation_mode=validation_mode, release_scope=release_scope
        )

    async def preview(
        self,
        context: TrustedTenantContext,
        source_versions: tuple[str, ...],
        *,
        validation_mode: str = "accuracy",
        release_scope: str = "paired",
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        if validation_mode not in {"accuracy", "governance"} or release_scope not in {
            "field_only",
            "paired",
        }:
            raise BadRequestError("Invalid publication mode or scope")
        if validation_mode == "accuracy" and release_scope == "field_only":
            raise BadRequestError("Legacy accuracy publication requires paired scope")
        if len(source_versions) != len(set(source_versions)) or len(source_versions) > 99:
            raise BadRequestError("Select at most 99 distinct source catalogs")
        versions = await self._learning.list_catalog_versions(context)
        available = {c.catalog_version: c for c in versions if c.is_valid}
        if any(v not in available for v in source_versions):
            raise ResourceNotFoundError("Catalog source was not found")
        state = await self.overview(context)
        active = state["active_catalog_version"]
        selected = tuple(sorted(set(source_versions) | ({active} if active else set())))
        if not selected:
            raise BadRequestError("Select an approved catalog source")
        merge = await self._learning.preview_catalog_merge(context, selected)
        definitions = await self._learning.publication_definitions(context)
        current = {
            alias_signature(a): a for d in definitions for a in (*d.aliases, *d.negative_aliases)
        }
        proposed = {
            alias_signature(s.alias): s.alias for s in (merge.effective_sources or merge.sources)
        }

        def rules(keys: set[str], values: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {
                    "rule_id": digest(key),
                    "field_path": values[key].canonical_field_path,
                    "alias_text": values[key].alias_text,
                    "is_negative": values[key].is_negative,
                }
                for key in sorted(keys)
            ]

        added, retained, removed = (
            set(proposed) - set(current),
            set(proposed) & set(current),
            set(current) - set(proposed),
        )
        snapshot = {
            "version": VERSION,
            "source_versions": list(selected),
            "source_digest": merge.digest,
            "previous": {
                k: v
                for k, v in state.items()
                if k not in {"runtime_available", "alias_publication"}
            },
            "runtime_versions": self._accuracy.runtime_versions,
            "request_limits": self._cost_limits,
        }
        if validation_mode != "accuracy" or release_scope != "paired":
            snapshot.update(validation_mode=validation_mode, release_scope=release_scope)
        conflicts = list(merge.conflicts)
        if state["release_status"] in {"mismatch", "check_failed"}:
            conflicts.append("formal_release_inconsistent")
        if removed:
            conflicts.append("existing_rules_removed")
        if release_scope == "field_only" and (state.get("released_binding") or {}).get(
            "index_version"
        ):
            conflicts.append("field_only_cannot_disable_active_case_memory")
        source_rows = [
            {
                "alias_id": s.alias.alias_id,
                "decision_id": s.decision_id,
                "catalog_version": s.alias.catalog_version.value,
                "document_type": s.alias.document_type,
                "canonical_field_path": s.alias.canonical_field_path,
                "alias_text": s.alias.alias_text,
                "normalized_alias": s.alias.normalized_alias,
                "is_negative": s.alias.is_negative,
                "context_anchors": [
                    {
                        "anchor_id": a.anchor_id,
                        "text": a.text,
                        "normalized_text": a.normalized_text,
                        "relation": a.relation.value,
                        "is_negative": a.is_negative,
                        "max_distance": a.max_distance,
                    }
                    for a in s.alias.context_anchors
                ],
            }
            for s in merge.sources
        ]
        effective_ids = {s.alias.alias_id for s in merge.effective_sources}
        return {
            **snapshot,
            "digest": digest(snapshot),
            "conflicts": conflicts,
            "added": rules(added, proposed),
            "retained": rules(retained, proposed),
            "removed": rules(removed, current),
            "has_changes": bool(
                added
                or removed
                or validation_mode == "governance"
                and (
                    not state["active_index_version"]
                    or release_scope == "paired"
                    and not (state.get("released_binding") or {}).get("index_version")
                )
            ),
            "source_count": len(merge.sources),
            "rule_count": len(proposed),
            "sources": source_rows,
            "effective_sources": [s for s in source_rows if s["alias_id"] in effective_ids],
            "projected_alias_count": merge.projected_alias_count,
        }

    async def _load(self, context: TrustedTenantContext, publication_id: str) -> dict[str, Any]:
        self._require(context)
        record = await self._idempotency.get_idempotency(
            self._scope(context, "snapshots"),
            publication_id,
        )
        if record is None or not record.response_payload:
            raise ResourceNotFoundError("Catalog publication was not found")
        return record.response_payload

    async def _load_accuracy(
        self, context: TrustedTenantContext, publication_id: str
    ) -> dict[str, Any]:
        snapshot = await self._load(context, publication_id)
        if snapshot["preview"].get("validation_mode", "accuracy") != "accuracy":
            raise BadRequestError("Accuracy actions require a separate accuracy publication")
        return snapshot

    async def _stage(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        name: str,
        fingerprint: str,
        action: Callable[[], Awaitable[dict[str, Any]]],
        *,
        recoverable: bool = True,
    ) -> dict[str, Any]:
        operation = self._scope(context, publication_id + ":" + name)
        existing = await self._idempotency.get_idempotency(operation, "stage")
        if existing and existing.request_hash != fingerprint:
            raise ResourceConflictError("Publication stage input changed")
        if existing and existing.response_payload:
            return existing.response_payload
        owner = uuid4().hex
        claim = await self._idempotency.claim_idempotency(operation, "stage", fingerprint, owner)
        if claim.resource_id != owner:
            raise ResourceConflictError("Publication stage in progress; read saved status")
        completed = False
        try:
            result = await action()
            result = {
                **result,
                "execution": {
                    "actor_id": context.actor_id,
                    "stage": name,
                    "trace_id": context.trace_id,
                },
            }
            await self._idempotency.complete_idempotency(operation, "stage", fingerprint, result)
            completed = True
            return dict(result)
        except Exception as exc:
            errors = self._scope(context, publication_id + ":" + name + ":errors")
            await self._idempotency.claim_idempotency(errors, owner, fingerprint, owner)
            await self._idempotency.complete_idempotency(
                errors,
                owner,
                fingerprint,
                {
                    "stage": name,
                    "error_code": type(exc).__name__,
                    "actor_id": context.actor_id,
                    "trace_id": context.trace_id,
                },
            )
            raise
        finally:
            # 收费和跨系统切换结果不明时保留锁；仅可重入的本地准备允许重试。
            if completed or recoverable:
                await self._idempotency.release_idempotency(
                    operation,
                    "stage",
                    fingerprint,
                    owner,
                )

    async def create(
        self,
        context: TrustedTenantContext,
        source_versions: tuple[str, ...],
        expected_digest: str,
        reason: str,
        idempotency_key: str,
        *,
        validation_mode: str = "accuracy",
        release_scope: str = "paired",
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        key = digest(normalize_idempotency_key(idempotency_key))
        request_hash = digest(
            [source_versions, expected_digest, reason.strip()]
            + (
                [validation_mode, release_scope]
                if validation_mode != "accuracy" or release_scope != "paired"
                else []
            )
        )
        request_op = self._scope(context, "requests")
        previous = await self._idempotency.get_idempotency(request_op, key)
        if previous:
            if previous.request_hash != request_hash:
                raise ResourceConflictError("Publication idempotency input changed")
            try:
                return await self.read_status(context, previous.resource_id)
            except ResourceNotFoundError:
                pass
        if not reason.strip():
            raise BadRequestError("Publication reason required")
        preview = await self.preview(
            context, source_versions, validation_mode=validation_mode, release_scope=release_scope
        )
        if preview["digest"] != expected_digest:
            raise ResourceConflictError("Catalog source snapshot changed; refresh preview")
        if preview["conflicts"] or not preview["has_changes"]:
            raise ResourceConflictError("Publication has conflicts or no effective changes")
        publication_id = digest([context.tenant_id, VERSION, expected_digest])
        await self._idempotency.claim_idempotency(request_op, key, request_hash, publication_id)
        snapshot: dict[str, JsonValue] = {
            "publication_id": publication_id,
            "preview": preview,
            "actor_id": context.actor_id,
            "reason": reason.strip(),
        }
        operation = self._scope(context, "snapshots")
        claim = await self._idempotency.claim_idempotency(
            operation,
            publication_id,
            expected_digest,
            publication_id,
        )
        if not claim.response_payload:
            await self._idempotency.complete_idempotency(
                operation,
                publication_id,
                expected_digest,
                snapshot,
            )
        await self._idempotency.complete_idempotency(
            request_op,
            key,
            request_hash,
            {"publication_id": publication_id},
        )
        return await self.read_status(context, publication_id)

    async def _verify(self, context: TrustedTenantContext, snapshot: dict[str, Any]) -> None:
        preview = await self.preview(
            context,
            tuple(snapshot["preview"]["source_versions"]),
            validation_mode=snapshot["preview"].get("validation_mode", "accuracy"),
            release_scope=snapshot["preview"].get("release_scope", "paired"),
        )
        fixed = snapshot["preview"]
        if preview["digest"] == fixed["digest"]:
            return
        if model_alias_runtime_versions_compatible(
            fixed["runtime_versions"],
            preview["runtime_versions"],
        ):
            # 仅在临时比较视图还原模型名；持久化快照、签发及预算身份保持不变。
            comparable = {
                key: preview[key]
                for key in (*_SNAPSHOT_KEYS, "validation_mode", "release_scope")
                if key in preview
            }
            comparable["runtime_versions"] = fixed["runtime_versions"]
            if digest(comparable) == fixed["digest"]:
                _LOGGER.info(
                    "catalog_publication_model_alias_compatible",
                    extra={
                        "event": "catalog_publication_model_alias_compatible",
                        "policy_version": MODEL_ALIAS_POLICY_VERSION,
                        "trace_id": context.trace_id,
                    },
                )
                return
        raise ResourceConflictError("Publication snapshot or active combination changed")

    async def prepare(self, context: TrustedTenantContext, publication_id: str) -> dict[str, Any]:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS, MemoryPermission.REBUILD_INDEX)
        snapshot = await self._load(context, publication_id)
        await self._verify(context, snapshot)

        async def action() -> dict[str, Any]:
            p = snapshot["preview"]
            previous = p["previous"].get("released_binding") or {}
            if (
                p.get("validation_mode") == "governance"
                and previous
                and not p["added"]
                and not p["removed"]
            ):
                checksum = await self._semantics.verified_index_digest(
                    context.tenant_id,
                    IndexVersion(previous["semantic_index_version"]),
                    catalog_version=previous["catalog_version"],
                    schema_version=self._accuracy.runtime_versions["schema_version"],
                )
                if not checksum:
                    raise ResourceConflictError("Published field projection unavailable")
                return {
                    "catalog_version": previous["catalog_version"],
                    "index_version": previous["semantic_index_version"],
                }
            merge = await self._learning.merge_approved_catalogs(
                context,
                tuple(p["source_versions"]),
                p["source_digest"],
                snapshot["reason"],
                publication_id,
            )
            active = p["previous"]["active_index_version"]
            model = (
                await self._semantics.get_index_version(context.tenant_id, IndexVersion(active))
                if active
                else None
            )
            model = model or self._index_models
            if model is None or model.dense_model_version is None:
                raise ResourceConflictError("Active embedding model versions unavailable")
            # 相同目录和模型的已有构建优先复用，不按点击次数创建版本。
            index = None
            for version in await self._semantics.list_index_versions(context.tenant_id):
                item = await self._semantics.get_index_version(context.tenant_id, version)
                if (
                    item
                    and item.is_valid
                    and item.catalog_version.value == merge.catalog_version
                    and item.dense_model_version == model.dense_model_version
                    and item.sparse_model_version == model.sparse_model_version
                ):
                    index = version
                    break
            if index is None:
                index = IndexVersion("semantics-publication-" + publication_id[:32])
                await self._semantics.register_index_version(
                    context.tenant_id,
                    index,
                    model.schema_version,
                    FieldSemanticCatalogVersion(merge.catalog_version),
                    model.dense_model_version,
                    model.sparse_model_version,
                )
            return {"catalog_version": merge.catalog_version, "index_version": index.value}

        await self._stage(context, publication_id, "prepare", publication_id, action)
        return await self.read_status(context, publication_id)

    async def project(self, context: TrustedTenantContext, publication_id: str) -> dict[str, Any]:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        snapshot = await self._load(context, publication_id)
        await self._verify(context, snapshot)
        prepared = await self._result(context, publication_id, "prepare")
        if not prepared:
            raise ResourceConflictError("Publication index preparation required")
        # 复用现有任务 claim、租约及批次上限，不持有 SQLAlchemy Session。
        await self._semantics.project_pending(
            context.tenant_id,
            IndexVersion(prepared["index_version"]),
            limit=32,
        )
        return await self.read_status(context, publication_id)

    async def validation_preview(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        gold_document_id: str,
        targets: tuple[str, ...],
        *,
        kind: str = "catalog",
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.REBUILD_INDEX, MemoryPermission.READ_EVALUATION)
        snapshot = await self._load_accuracy(context, publication_id)
        await self._verify(context, snapshot)
        prepared = await self._result(
            context, publication_id, "prepare" if kind == "catalog" else "case_prepare"
        )
        if not prepared:
            raise ResourceConflictError("Publication index preparation required")
        driver = self._validation_driver(kind)

        async def action() -> dict[str, Any]:
            kwargs = {}
            if kind == "memory":
                issued = await self._result(context, publication_id, "catalog_issue")
                if not issued:
                    raise ResourceConflictError("Signed catalog acceptance required")
                kwargs["catalog_acceptance"] = issued["acceptance_reference"]
            result = await driver.preview(
                context, prepared["index_version"], gold_document_id, targets, **kwargs
            )
            if result["status"] not in {"ready", "issued", "ready_to_issue", "running"}:
                raise ResourceConflictError("Publication Gold or index validation blocked")
            return dict(result)

        await self._stage(
            context,
            publication_id,
            "validation" if kind == "catalog" else "memory_validation",
            digest([gold_document_id, targets]),
            action,
        )
        return await self.read_status(context, publication_id)

    async def recovery_preview(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        previous_run_id: str,
        expected_reference: dict[str, str],
        *,
        kind: str = "catalog",
        additional_attempts: int = 0,
        reason: str = "",
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.REBUILD_INDEX, MemoryPermission.READ_EVALUATION)
        snapshot = await self._load_accuracy(context, publication_id)
        await self._verify(context, snapshot)
        driver = self._validation_driver(kind)
        preview_name = "validation" if kind == "catalog" else "memory_validation"
        preview = await self._result(context, publication_id, preview_name)
        prepared = await self._result(
            context,
            publication_id,
            "prepare" if kind == "catalog" else "case_prepare",
        )
        if not preview or not prepared:
            raise ResourceConflictError("Validation preparation required")
        extending = additional_attempts != 0
        if (
            preview.get("previous_run_id") == previous_run_id
            and preview.get("previous_preview_reference") == expected_reference
        ):
            permit = preview.get("retry_authorization") or {}
            if extending and (
                permit.get("additional_attempts") != additional_attempts
                or permit.get("reason") != reason.strip()
            ):
                raise ResourceConflictError("Explicit text retry authorization changed")
            return await self.read_status(context, publication_id)
        if extending and (
            type(additional_attempts) is not int
            or not 1 <= additional_attempts <= 3
            or kind != "memory"
            or preview.get("attempt_number") != validation_attempt_limit(preview)
            or (preview.get("retry_authorization") or {}).get("previous_authorization") is not None
            or validation_attempt_limit(preview) + additional_attempts > 6
            or not reason.strip()
        ):
            raise ResourceConflictError("Explicit text retry authorization is not permitted")
        if (
            preview.get("preview_reference") != expected_reference
            or not extending
            and int(preview.get("attempt_number", 1)) >= validation_attempt_limit(preview)
            or await self._result(context, publication_id, kind + "_issue")
            or await self._result(context, publication_id, "acceptance")
        ):
            raise ResourceConflictError("Validation recovery snapshot changed")
        current = await driver.status(context, prepared["index_version"], expected_reference)
        if (
            current.get("run_id") != previous_run_id
            or current.get("status") != "failed"
            or not extending
            and current.get("new_attempt_allowed") is not True
        ):
            raise ResourceConflictError("Validation recovery is not permitted")
        number = int(preview.get("attempt_number", 1)) + 1

        async def action() -> dict[str, Any]:
            return dict(
                await driver.new_attempt_preview(
                    context,
                    prepared["index_version"],
                    preview["gold"]["document_id"],
                    tuple(preview["targets"]),
                    previous_run_id,
                    **(
                        {"additional_attempts": additional_attempts, "reason": reason}
                        if extending
                        else {}
                    ),
                )
            )

        await self._stage(
            context,
            publication_id,
            f"{preview_name}_attempt_{number}",
            digest(
                [previous_run_id, expected_reference, additional_attempts, reason]
                if extending
                else [previous_run_id, expected_reference]
            ),
            action,
        )
        return await self.read_status(context, publication_id)

    async def confirm_cost(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        expected_reference: dict[str, str],
        reason: str,
        *,
        kind: str = "catalog",
        resubmission_id: str | None = None,
        fresh_execution: bool = False,
    ) -> dict[str, Any]:
        if fresh_execution and resubmission_id is None:
            raise BadRequestError("Fresh validation requires explicit submission identity")
        if resubmission_id is not None:
            return await self._resubmit_validation(
                context,
                publication_id,
                expected_reference,
                reason,
                kind,
                resubmission_id,
                **({"fresh_execution": True} if fresh_execution else {}),
            )
        self._require(context, MemoryPermission.REBUILD_INDEX, MemoryPermission.READ_EVALUATION)
        snapshot = await self._load_accuracy(context, publication_id)
        await self._verify(context, snapshot)
        prepared = await self._result(
            context, publication_id, "prepare" if kind == "catalog" else "case_prepare"
        )
        preview = await self._result(
            context, publication_id, "validation" if kind == "catalog" else "memory_validation"
        )
        if not prepared or not preview or preview.get("preview_reference") != expected_reference:
            raise ResourceConflictError("Publication cost preview changed")
        if not reason.strip():
            raise BadRequestError("Cost confirmation reason required")
        if not self._cost_limits:
            raise ResourceConflictError("Verified Provider request budget unavailable")
        driver = self._validation_driver(kind)
        stage = await self._attempt_stage_name(
            context,
            publication_id,
            "cost" if kind == "catalog" else "memory_cost",
        )
        pending = await self._idempotency.get_idempotency(
            self._scope(context, publication_id + ":" + stage),
            "stage",
        )
        if pending and pending.response_payload:
            return await self.read_status(context, publication_id)
        if pending:
            saved = await driver.status(context, prepared["index_version"], expected_reference)
            if (
                pending.request_hash != digest(expected_reference)
                or saved.get("failure_code") != "enqueue_incomplete"
                or saved.get("run_status") is not None
                or not saved.get("run_id")
            ):
                return await self.read_status(context, publication_id)

        async def action() -> dict[str, Any]:
            result = await driver.start(
                context,
                prepared["index_version"],
                expected_reference,
                reason.strip(),
                "publication-"
                + kind
                + "-"
                + publication_id
                + (
                    "-attempt-" + str(preview["attempt_number"])
                    if int(preview.get("attempt_number", 1)) > 1
                    else ""
                ),
                publication_budget={
                    "publication_id": publication_id,
                    "limit": (self._cost_limits or {})["publication_total_requests"],
                },
            )
            return {
                "run_id": result["run_id"],
                "actor_id": context.actor_id,
                "preview_reference": expected_reference,
                "request_limits": self._cost_limits,
            }

        if pending:
            # 显式再次确认才恢复已分配但尚无Run的同一入队，不接管未知执行。
            result = await action()
            await self._idempotency.complete_idempotency(
                self._scope(context, publication_id + ":" + stage),
                "stage",
                pending.request_hash,
                {**result, "recovered_enqueue": True},
            )
        else:
            await self._stage(
                context,
                publication_id,
                stage,
                digest(expected_reference),
                action,
                recoverable=False,
            )
        return await self.read_status(context, publication_id)

    async def _resubmit_validation(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        expected_reference: dict[str, str],
        reason: str,
        kind: str,
        submission_id: str,
        *,
        fresh_execution: bool = False,
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.REBUILD_INDEX, MemoryPermission.READ_EVALUATION)
        if (
            len(submission_id) != 32
            or any(c not in "0123456789abcdef" for c in submission_id)
            or not reason.strip()
        ):
            raise BadRequestError("Manual validation submission requires identity and reason")
        driver = self._validation_driver(kind)
        preview_name = "validation" if kind == "catalog" else "memory_validation"

        async def action() -> dict[str, Any]:
            snapshot = await self._load(context, publication_id)
            await self._verify(context, snapshot)
            preview = await self._result(context, publication_id, preview_name)
            prepared = await self._result(
                context, publication_id, "prepare" if kind == "catalog" else "case_prepare"
            )
            cost = await self._result(
                context, publication_id, "cost" if kind == "catalog" else "memory_cost"
            )
            known_reference = (
                preview is not None and preview.get("preview_reference") == expected_reference
            )
            if preview and not known_reference:
                for number in range(1, int(preview.get("attempt_number", 1))):
                    name = preview_name if number == 1 else f"{preview_name}_attempt_{number}"
                    record = await self._idempotency.get_idempotency(
                        self._scope(context, publication_id + ":" + name),
                        "stage",
                    )
                    if (
                        record
                        and (record.response_payload or {}).get("preview_reference")
                        == expected_reference
                    ):
                        known_reference = True
                        break
            if (
                not preview
                or not prepared
                or not cost
                or not known_reference
                or await self._result(context, publication_id, kind + "_issue")
                or await self._result(context, publication_id, "acceptance")
            ):
                raise ResourceConflictError("Manual validation submission snapshot changed")
            number = int(preview.get("attempt_number", 1)) + 1

            async def prepare() -> dict[str, Any]:
                return dict(
                    await driver.new_attempt_preview(
                        context,
                        prepared["index_version"],
                        preview["gold"]["document_id"],
                        tuple(preview["targets"]),
                        cost["run_id"],
                        manual_submission=submission_id,
                        reason=reason,
                        **({"fresh_execution": True} if fresh_execution else {}),
                    )
                )

            result = await self._stage(
                context,
                publication_id,
                f"{preview_name}_attempt_{number}",
                digest([expected_reference, submission_id]),
                prepare,
            )
            return {"preview_reference": result["preview_reference"]}

        result = await self._stage(
            context,
            publication_id,
            "manual_submission_" + submission_id,
            digest(
                [expected_reference, reason, kind, "fresh"]
                if fresh_execution
                else [expected_reference, reason, kind]
            ),
            action,
        )
        return await self.confirm_cost(
            context,
            publication_id,
            result["preview_reference"],
            reason,
            kind=kind,
        )

    def _validation_driver(self, kind: str) -> Any:
        if kind not in {"catalog", "memory"}:
            raise BadRequestError("Unknown validation kind")
        driver = self._validation if kind == "catalog" else self._memory_validation
        if driver is None:
            raise ResourceConflictError("Validation service unavailable")
        return driver

    async def issue(
        self, context: TrustedTenantContext, publication_id: str, *, kind: str = "catalog"
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.REBUILD_INDEX, MemoryPermission.READ_EVALUATION)
        snapshot = await self._load_accuracy(context, publication_id)
        await self._verify(context, snapshot)
        preview = await self._result(
            context, publication_id, "validation" if kind == "catalog" else "memory_validation"
        )
        prepared = await self._result(
            context, publication_id, "prepare" if kind == "catalog" else "case_prepare"
        )
        if not preview or not prepared:
            raise ResourceConflictError("Validation preview required")
        driver = self._validation_driver(kind)
        current = await driver.status(
            context, prepared["index_version"], preview["preview_reference"]
        )
        if not current.get("run_id") or current["status"] not in {"ready_to_issue", "issued"}:
            raise ResourceConflictError("Passing validation required")

        async def action() -> dict[str, Any]:
            reference = current.get("acceptance_reference") or await driver.issue(
                context,
                prepared["index_version"],
                run_id=current["run_id"],
                gold_document_id=preview["gold"]["document_id"],
                targets=tuple(preview["targets"]),
            )
            return {"acceptance_reference": reference}

        result = await self._stage(
            context, publication_id, kind + "_issue", digest(preview["preview_reference"]), action
        )
        if kind == "memory":
            return await self.attach_acceptance(
                context, publication_id, result["acceptance_reference"]
            )
        return await self.read_status(context, publication_id)

    async def prepare_cases(
        self, context: TrustedTenantContext, publication_id: str
    ) -> dict[str, Any]:
        scope = (
            self._execution_optimization.scope(
                context.tenant_id,
                f"case-prepare:{publication_id}",
            )
            if self._execution_optimization is not None
            else nullcontext()
        )
        async with scope:
            return await self._prepare_cases(context, publication_id)

    async def _prepare_cases(
        self, context: TrustedTenantContext, publication_id: str
    ) -> dict[str, Any]:
        snapshot = await self._load(context, publication_id)
        if snapshot["preview"].get("validation_mode") == "governance":
            return await self._prepare_governance_cases(context, publication_id, snapshot)
        self._require(context, MemoryPermission.REBUILD_INDEX, MemoryPermission.READ_EVALUATION)
        await self._verify(context, snapshot)
        prepared = await self._result(context, publication_id, "prepare")
        issued = await self._result(context, publication_id, "catalog_issue")
        preview = await self._result(context, publication_id, "validation")
        if not prepared or not issued or not preview or not self._patterns or not self._manifests:
            raise ResourceConflictError("Signed catalog and case preparation services required")
        signed = await self._accuracy.require_record(
            context.tenant_id, issued["acceptance_reference"], "catalog"
        )
        stage = "case_prepare_v2" if self._source_revalidation is not None else "case_prepare"
        if await self._result(context, publication_id, stage):
            return await self.read_status(context, publication_id)
        if stage == "case_prepare_v2" and await self._result(
            context, publication_id, "case_prepare"
        ):
            for name in (
                "memory_validation",
                "memory_cost",
                "memory_issue",
                "acceptance",
                "activate",
            ):
                if await self._result(context, publication_id, name):
                    raise ResourceConflictError(
                        "Case preparation cannot change after memory validation starts"
                    )

        async def action() -> dict[str, Any]:
            bound = snapshot["preview"]["previous"]["released_binding"]
            if not bound:
                raise ResourceConflictError("Published case index binding required")
            old = await self._patterns.get_index_governance(
                context.tenant_id,
                IndexVersion(bound["index_version"]),
            )
            if old is None or not old.is_valid:
                raise ResourceConflictError("Published case index model versions unavailable")
            version = IndexVersion(
                "cases-publication-"
                + publication_id[:32]
                + ("-v2" if stage == "case_prepare_v2" else "")
            )
            await self._patterns.register_index_version(
                context.tenant_id,
                version,
                old.schema_version,
                old.dense_model_version,
                old.sparse_model_version,
                old.rerank_model_version,
                old.prompt_version,
                schedule_existing=False,
            )
            await self._manifests.register(
                context.tenant_id,
                preview["gold"]["document_id"],
                version,
                old.schema_version,
                "InvoiceExtraction",
                prepared["catalog_version"],
            )
            if self._source_revalidation is not None:
                from invoice_intelligence.application.services.extraction_binding_context import (
                    isolated_binding_scope,
                )

                previous = await self._manifests.source_report(
                    context.tenant_id, IndexVersion(bound["index_version"])
                )
                if previous is None:
                    raise ResourceConflictError("Previous sealed source membership required")
                members = {
                    item["example_id"] for item in previous["items"] if item["status"] == "eligible"
                }
                binding = signed["binding"]
                publication = {
                    key: binding[key]
                    for key in (
                        "tenant_id",
                        "catalog_version",
                        "semantic_index_version",
                        "semantic_checksum",
                    )
                }
                publication["schema_version"] = old.schema_version

                async def revalidate(example: Any) -> None:
                    if example.example_id in members:
                        await self._source_revalidation.preview_publication(
                            context, example, publication
                        )

                with isolated_binding_scope({**binding, **publication}):
                    async with verification_batch(context.tenant_id):
                        report = await self._patterns.prepare_sources(
                            context.tenant_id,
                            version,
                            old.schema_version,
                            revalidate_source=revalidate,
                        )
            else:
                report = await self._patterns.prepare_sources(
                    context.tenant_id, version, old.schema_version
                )
            if not report["eligible_count"]:
                raise ResourceConflictError("No qualified case sources for candidate catalog")
            return {
                "index_version": version.value,
                "catalog_version": prepared["catalog_version"],
                "source_report": report,
            }

        await self._stage(context, publication_id, stage, publication_id, action)
        return await self.read_status(context, publication_id)

    async def project_cases(
        self, context: TrustedTenantContext, publication_id: str
    ) -> dict[str, Any]:
        prepared, binding = await self._case_projection_binding(context, publication_id)
        with isolated_binding_scope(binding):
            await self._patterns.project_pending(
                context.tenant_id,
                IndexVersion(prepared["index_version"]),
                limit=32,
                trace_id=context.trace_id,
            )
        return await self.read_status(context, publication_id)

    async def _case_projection_binding(
        self,
        context: TrustedTenantContext,
        publication_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        snapshot = await self._load(context, publication_id)
        await self._verify(context, snapshot)
        if snapshot["preview"].get("validation_mode") == "governance":
            prepared = await self._result(context, publication_id, "case_prepare")
            if not prepared:
                raise ResourceConflictError("Case index preparation required")
            binding = await self._governance_binding(context, publication_id, cases=False)
            return prepared, {**binding, "index_version": prepared["index_version"]}
        prepared = await self._result(context, publication_id, "case_prepare")
        catalog = await self._result(context, publication_id, "prepare")
        issued = await self._result(context, publication_id, "catalog_issue")
        if not prepared or not catalog or not issued or self._patterns is None:
            raise ResourceConflictError("Signed catalog and case index preparation required")
        signed = await self._accuracy.require_record(
            context.tenant_id,
            issued["acceptance_reference"],
            "catalog",
        )
        binding = signed["binding"]
        if (
            binding.get("tenant_id") != context.tenant_id
            or binding.get("catalog_version") != catalog["catalog_version"]
            or prepared.get("catalog_version") != catalog["catalog_version"]
            or binding.get("semantic_index_version") != catalog["index_version"]
        ):
            raise ResourceConflictError("Projection signed catalog binding changed")
        return prepared, binding

    async def preview_case_recovery(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        after_projection_id: str | None = None,
    ) -> dict[str, Any]:
        prepared, binding = await self._case_projection_binding(context, publication_id)
        with isolated_binding_scope(binding):
            return await self._patterns.preview_failed_recovery(
                context.tenant_id,
                IndexVersion(prepared["index_version"]),
                after_projection_id,
            )

    async def recover_case_projections(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        expected_digest: str,
        reason: str,
        after_projection_id: str | None = None,
    ) -> dict[str, Any]:
        prepared, binding = await self._case_projection_binding(context, publication_id)
        with isolated_binding_scope(binding):
            result = await self._patterns.recover_failed_projections(
                context.tenant_id,
                IndexVersion(prepared["index_version"]),
                expected_digest,
                context.actor_id,
                reason,
                context.trace_id,
                after_projection_id,
            )
        return {**await self.read_status(context, publication_id), "case_recovery_result": result}

    async def attach_acceptance(
        self, context: TrustedTenantContext, publication_id: str, reference: dict[str, str]
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.REBUILD_INDEX, MemoryPermission.READ_EVALUATION)
        snapshot = await self._load_accuracy(context, publication_id)
        await self._verify(context, snapshot)
        prepared = await self._result(context, publication_id, "prepare")
        accepted = await self._accuracy.require_record(context.tenant_id, reference, "memory")
        if not prepared or (
            accepted["binding"]["catalog_version"] != prepared["catalog_version"]
            or accepted["binding"]["semantic_index_version"] != prepared["index_version"]
            or not accepted["binding"].get("paired_catalog_acceptance")
        ):
            raise ResourceConflictError("Publication paired acceptance mismatch")

        async def action() -> dict[str, Any]:
            return {"acceptance_reference": reference}

        await self._stage(context, publication_id, "acceptance", digest(reference), action)
        return await self.read_status(context, publication_id)

    async def activate(self, context: TrustedTenantContext, publication_id: str) -> dict[str, Any]:
        self._require(
            context,
            MemoryPermission.GOVERN_FIELD_ALIAS,
            MemoryPermission.REBUILD_INDEX,
        )
        snapshot = await self._load(context, publication_id)
        if snapshot["preview"].get("validation_mode", "accuracy") == "accuracy":
            self._require(context, MemoryPermission.READ_EVALUATION)
        accepted = await self._result(context, publication_id, "acceptance")
        if not accepted or self._runtime is None:
            raise ResourceConflictError(
                "Trusted publication runtime and paired acceptance required"
            )
        runtime = self._runtime
        target, previous = (
            accepted["acceptance_reference"],
            snapshot["preview"]["previous"]["release_reference"],
        )
        activation_stage = await self._activation_stage(context, publication_id)
        record = await self._idempotency.get_idempotency(
            self._scope(context, publication_id + ":" + activation_stage),
            "stage",
        )
        if record:
            if record.response_payload and isinstance(runtime, CatalogPublicationControl):
                current = await runtime.inspect(context.tenant_id)
                if current.get("paused") is True:
                    reference = record.response_payload["acceptance_reference"]
                    await self._release_verifier.require_record(
                        context.tenant_id,
                        reference,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=(
                            record.response_payload.get("status") == "rolled_back"
                        ),
                    )
                    await runtime.resume(context.tenant_id, publication_id)
            if (
                not record.response_payload
                or record.response_payload.get("status") != "rolled_back"
            ):
                return await self.status(context, publication_id)
            if record.response_payload.get("acceptance_reference") != previous:
                raise ResourceConflictError("Previous publication recovery binding changed")
            # 显式再次切换另建阶段，原回退事实及该次证明保持只读。
            number = (
                int(activation_stage.rsplit("_attempt_", 1)[1]) + 1
                if "_attempt_" in activation_stage
                else 2
            )
            activation_stage = f"activate_attempt_{number}"
        # 确定性前置阻断不占用执行锁，运维完成排空后仍能恢复同一发布。
        await self._verify(context, snapshot)
        if isinstance(runtime, CatalogPublicationControl):
            await runtime.pause(context.tenant_id, publication_id)
        before = await runtime.inspect(context.tenant_id)
        if (
            before.get("paused") is not True
            or before.get("in_flight") != 0
            or before.get("services_consistent") is not True
            or before.get("release_reference") != previous
        ):
            raise ResourceConflictError("Publication requires drained and paused services")

        async def action() -> dict[str, Any]:
            await self._verify(context, snapshot)
            before = await runtime.inspect(context.tenant_id)
            if (
                before.get("paused") is not True
                or before.get("in_flight") != 0
                or before.get("services_consistent") is not True
                or before.get("release_reference") != previous
            ):
                raise ResourceConflictError("Publication requires drained and paused services")
            switched = False
            attempt = {"attempt_id": activation_stage} if activation_stage != "activate" else {}
            try:
                await self._paired.activate(context, previous, target, **attempt)
                switched = True
                await runtime.set_release_reference(context.tenant_id, target, publication_id)
                after = await runtime.inspect(context.tenant_id)
                if (
                    after.get("services_consistent") is not True
                    or after.get("release_reference") != target
                    or after.get("paused") is not True
                ):
                    raise ResourceConflictError("Publication runtime verification failed")
                await self._release_verifier.require_record(
                    context.tenant_id, target, "memory", require_active=True
                )
                overview = await self.overview(context)
                if (
                    overview["release_status"] != "consistent"
                    or overview["release_reference"] != target
                ):
                    raise ResourceConflictError("Publication database and runtime binding mismatch")
                await self._switch_proof(context, publication_id, "switch_verified", target)
                return {"acceptance_reference": target, "status": "completed"}
            except Exception:
                if switched:
                    await self._paired.rollback(context, target, **attempt)
                    await runtime.set_release_reference(
                        context.tenant_id, previous, publication_id + ":rollback"
                    )
                    restored = await runtime.inspect(context.tenant_id)
                    if (
                        restored.get("services_consistent") is not True
                        or restored.get("release_reference") != previous
                    ):
                        raise ResourceConflictError("Publication rollback incomplete") from None
                restored = await runtime.inspect(context.tenant_id)
                if (
                    previous is not None
                    and restored.get("services_consistent") is True
                    and restored.get("release_reference") == previous
                ):
                    await self._release_verifier.require_record(
                        context.tenant_id,
                        previous,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=True,
                    )
                    await self._switch_proof(context, publication_id, "switch_restored", previous)
                raise

        await self._stage(
            context, publication_id, activation_stage, digest(target), action, recoverable=False
        )
        if isinstance(runtime, CatalogPublicationControl):
            await runtime.resume(context.tenant_id, publication_id)
        return await self.status(context, publication_id)

    async def _switch_proof(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        stage: str,
        reference: dict[str, str],
    ) -> None:
        async def saved() -> dict[str, Any]:
            return {"acceptance_reference": reference}

        activation = await self._activation_stage(context, publication_id)
        if activation != "activate":
            stage = activation + "_" + stage
        await self._stage(context, publication_id, stage, digest(reference), saved)

    async def _activation_stage(
        self,
        context: TrustedTenantContext,
        publication_id: str,
    ) -> str:
        latest, number = "activate", 2
        while await self._idempotency.get_idempotency(
            self._scope(context, f"{publication_id}:activate_attempt_{number}"),
            "stage",
        ):
            latest = f"activate_attempt_{number}"
            number += 1
        return latest

    async def _attempt_stage_name(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        name: str,
    ) -> str:
        preview_name = "memory_validation" if name.startswith("memory_") else "validation"
        number = 2
        latest = name
        while True:
            record = await self._idempotency.get_idempotency(
                self._scope(context, f"{publication_id}:{preview_name}_attempt_{number}"),
                "stage",
            )
            if record is None:
                return latest
            latest = f"{name}_attempt_{number}"
            number += 1

    async def _result(
        self, context: TrustedTenantContext, publication_id: str, name: str
    ) -> dict[str, Any] | None:
        if name in {"activate", "switch_verified", "switch_restored"}:
            activation = await self._activation_stage(context, publication_id)
            name = (
                activation
                if name == "activate"
                else activation + "_" + name
                if activation != "activate"
                else name
            )
        if name in {"validation", "cost", "memory_validation", "memory_cost"}:
            name = await self._attempt_stage_name(context, publication_id, name)
        if name == "case_prepare":
            revised = await self._idempotency.get_idempotency(
                self._scope(context, publication_id + ":case_prepare_v2"), "stage"
            )
            if revised:
                return revised.response_payload
        record = await self._idempotency.get_idempotency(
            self._scope(context, publication_id + ":" + name),
            "stage",
        )
        return record.response_payload if record else None

    async def recover(self, context: TrustedTenantContext, publication_id: str) -> dict[str, Any]:
        """只从持久化事实补齐阶段，不接管未知执行者、不重新发送模型。"""
        self._require(context, MemoryPermission.REBUILD_INDEX)
        snapshot = await self._load(context, publication_id)
        if snapshot["preview"].get("validation_mode", "accuracy") == "accuracy":
            self._require(context, MemoryPermission.READ_EVALUATION)
        if isinstance(self._runtime, CatalogPublicationControl):
            self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        for kind, name, preview_name, prepared_name in (
            ("catalog", "cost", "validation", "prepare"),
            ("memory", "memory_cost", "memory_validation", "case_prepare"),
        ):
            name = await self._attempt_stage_name(context, publication_id, name)
            operation = self._scope(context, publication_id + ":" + name)
            record = await self._idempotency.get_idempotency(operation, "stage")
            if record is None or record.response_payload:
                continue
            preview = await self._result(context, publication_id, preview_name)
            prepared = await self._result(context, publication_id, prepared_name)
            if preview and prepared:
                state = await self._validation_driver(kind).status(
                    context,
                    prepared["index_version"],
                    preview["preview_reference"],
                )
                if state.get("run_id"):
                    await self._idempotency.complete_idempotency(
                        operation,
                        "stage",
                        record.request_hash,
                        {
                            "run_id": state["run_id"],
                            "preview_reference": preview["preview_reference"],
                            "recovered_from_persistence": True,
                            "actor_id": context.actor_id,
                        },
                    )
        activation_stage = await self._activation_stage(context, publication_id)
        operation = self._scope(context, publication_id + ":" + activation_stage)
        record = await self._idempotency.get_idempotency(operation, "stage")
        accepted = await self._result(context, publication_id, "acceptance")
        if record and not record.response_payload and accepted and self._runtime:
            reference = accepted["acceptance_reference"]
            state = await self._runtime.inspect(context.tenant_id)
            verified = await self._result(context, publication_id, "switch_verified")
            restored = await self._result(context, publication_id, "switch_restored")
            if (
                verified
                and verified["acceptance_reference"] == reference
                and state.get("services_consistent") is True
                and state.get("release_reference") == reference
                and state.get("paused") is True
                and state.get("in_flight") == 0
            ):
                await self._release_verifier.require_record(
                    context.tenant_id, reference, "memory", require_active=True
                )
                await self._idempotency.complete_idempotency(
                    operation,
                    "stage",
                    record.request_hash,
                    {
                        "acceptance_reference": reference,
                        "status": "completed",
                        "recovered_from_persistence": True,
                        "actor_id": context.actor_id,
                    },
                )
            elif (
                isinstance(self._runtime, CatalogPublicationControl)
                and restored is not None
                and restored["acceptance_reference"]
                == snapshot["preview"]["previous"]["release_reference"]
                and state.get("services_consistent") is True
                and state.get("paused") is True
                and state.get("in_flight") == 0
                and state.get("owner") == publication_id
                and state.get("release_reference")
                == snapshot["preview"]["previous"]["release_reference"]
            ):
                previous = snapshot["preview"]["previous"]["release_reference"]
                if previous is not None:
                    await self._release_verifier.require_record(
                        context.tenant_id,
                        previous,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=True,
                    )
                    await self._idempotency.complete_idempotency(
                        operation,
                        "stage",
                        record.request_hash,
                        {
                            "acceptance_reference": previous,
                            "status": "rolled_back",
                            "recovered_from_persistence": True,
                            "actor_id": context.actor_id,
                        },
                    )
        completed = await self._result(context, publication_id, "activate")
        if completed and isinstance(self._runtime, CatalogPublicationControl):
            state = await self._runtime.inspect(context.tenant_id)
            if state.get("paused") is True:
                await self._release_verifier.require_record(
                    context.tenant_id,
                    completed["acceptance_reference"],
                    "memory",
                    require_active=True,
                    allow_released_model_migration=completed.get("status") == "rolled_back",
                )
                await self._runtime.resume(context.tenant_id, publication_id)
        return await self.status(context, publication_id)

    async def status(self, context: TrustedTenantContext, publication_id: str) -> dict[str, Any]:
        return await self._status(context, publication_id, display_only=False)

    async def read_status(
        self,
        context: TrustedTenantContext,
        publication_id: str,
    ) -> dict[str, Any]:
        return await self._status(context, publication_id, display_only=True)

    async def _status(
        self,
        context: TrustedTenantContext,
        publication_id: str,
        *,
        display_only: bool,
    ) -> dict[str, Any]:
        snapshot = await self._load(context, publication_id)
        stages = {
            name: await self._result(context, publication_id, name)
            for name in (
                "prepare",
                "validation",
                "cost",
                "catalog_issue",
                "case_prepare",
                "memory_validation",
                "memory_cost",
                "memory_issue",
                "acceptance",
                "activate",
                "governance_check",
            )
        }
        state, reason, validation = "snapshot", "prepare_catalog_and_index", None
        if stages["prepare"]:
            prepared = stages["prepare"]
            if display_only:
                index = await self._semantics.get_index_version(
                    context.tenant_id,
                    IndexVersion(prepared["index_version"]),
                )
                checksum = bool(index and index.is_valid and index.ready_for_activation)
            else:
                checksum = await self._semantics.verified_index_digest(
                    context.tenant_id,
                    IndexVersion(prepared["index_version"]),
                    catalog_version=prepared["catalog_version"],
                )
            state, reason = (
                ("index_ready", "prepare_validation")
                if checksum
                else ("index_pending", "project_index")
            )
        if stages["validation"] and stages["prepare"]:
            reader = self._validation.read_status if display_only else self._validation.status
            validation = await reader(
                context,
                stages["prepare"]["index_version"],
                stages["validation"]["preview_reference"],
            )
            state, reason = "waiting_cost_confirmation", "confirm_cost_separately"
            if validation.get("status") != "ready":
                state, reason = "validation", "inspect_validation"
        memory_validation = None
        case_projection_counts = None
        if stages["catalog_issue"]:
            reader = (
                self._accuracy.describe_record if display_only else self._accuracy.require_record
            )
            await reader(
                context.tenant_id, stages["catalog_issue"]["acceptance_reference"], "catalog"
            )
            state, reason = "catalog_issued", "prepare_paired_case_index"
        if stages["case_prepare"]:
            case_index = IndexVersion(stages["case_prepare"]["index_version"])
            if display_only:
                index = await self._patterns.get_index_governance(context.tenant_id, case_index)
                counts = index.projection_counts if index else None
                case_projection_counts = counts.as_dict() if counts is not None else None
                ready = bool(
                    index
                    and index.is_valid
                    and counts
                    and counts.indexed > 0
                    and not (
                        counts.pending or counts.processing or counts.failed or counts.invalidated
                    )
                    and await self._manifests.is_sealed(context.tenant_id, case_index)
                )
            else:
                ready = await self._patterns.verify_index_version(context.tenant_id, case_index)
            state, reason = (
                ("case_index_ready", "prepare_pair_validation")
                if ready
                else ("case_index_pending", "project_case_index")
            )
        if stages["memory_validation"] and stages["case_prepare"]:
            reader = (
                self._memory_validation.read_status
                if display_only
                else self._memory_validation.status
            )
            memory_validation = await reader(
                context,
                stages["case_prepare"]["index_version"],
                stages["memory_validation"]["preview_reference"],
            )
            state, reason = "waiting_memory_cost_confirmation", "confirm_pair_cost_separately"
            if memory_validation["status"] != "ready":
                state, reason = "memory_validation", "inspect_pair_validation"
        if stages["acceptance"]:
            state, reason = "waiting_switch", "operations_pause_and_drain_required"
        governance = snapshot["preview"].get("validation_mode") == "governance"
        if governance and not stages["acceptance"]:
            if snapshot["preview"]["release_scope"] == "paired" and state == "index_ready":
                state, reason = "catalog_issued", "prepare_case_index"
            elif state in {"index_ready", "case_index_ready"}:
                reason = "governance_check_required"
        if stages["activate"]:
            reference = stages["activate"]["acceptance_reference"]
            try:
                if not display_only:
                    await self._release_verifier.require_record(
                        context.tenant_id,
                        reference,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=stages["activate"].get("status")
                        == "rolled_back",
                    )
                runtime = await self._runtime.inspect(context.tenant_id) if self._runtime else None
                if not runtime or (
                    runtime.get("services_consistent") is not True
                    or runtime.get("release_reference") != reference
                ):
                    state, reason = "publication_changed", "runtime_release_not_verified"
                else:
                    state, reason = (
                        ("waiting_resume", "resume_admission_required")
                        if (
                            runtime.get("paused") is True
                            and isinstance(self._runtime, CatalogPublicationControl)
                        )
                        else ("completed", "verified_publication")
                    )
                    if (
                        stages["activate"].get("status") == "rolled_back"
                        and state != "waiting_resume"
                    ):
                        state, reason = "rolled_back", "previous_combination_verified"
            except Exception:
                state, reason = "publication_changed", "published_combination_not_verified"
        elif not display_only:
            try:
                await self._verify(context, snapshot)
            except ResourceConflictError:
                state, reason = "snapshot_changed", "refresh_and_compare_publication_inputs"
        attempt_stages = []
        for name in ("validation", "cost", "memory_validation", "memory_cost"):
            latest = await self._attempt_stage_name(context, publication_id, name)
            last = int(latest.rsplit("_attempt_", 1)[1]) if "_attempt_" in latest else 1
            attempt_stages.extend(f"{name}_attempt_{number}" for number in range(2, last + 1))
        activation_stage = await self._activation_stage(context, publication_id)
        for name in (*stages, "case_prepare_v2", *attempt_stages, activation_stage):
            record = await self._idempotency.get_idempotency(
                self._scope(context, publication_id + ":" + name),
                "stage",
            )
            if record and not record.response_payload:
                state, reason = "in_progress_or_unknown", name + "_inspect_saved_state"
                break
        overview = (
            await self.read_overview(context) if display_only else await self.overview(context)
        )
        if state in {"completed", "rolled_back", "waiting_resume"} and (
            overview["release_status"] != "consistent"
            or overview["release_reference"]
            != (stages["activate"] or {}).get("acceptance_reference")
        ):
            state, reason = "publication_changed", "published_combination_not_verified"
        return {
            "publication_id": publication_id,
            "validation_mode": snapshot["preview"].get("validation_mode", "accuracy"),
            "release_scope": snapshot["preview"].get("release_scope", "paired"),
            "governance_check": stages["governance_check"],
            "release_reference": (stages["acceptance"] or {}).get("acceptance_reference"),
            "accuracy_status": "not_run" if governance else "legacy_accuracy_workflow",
            "status": state,
            "reason_code": reason,
            "snapshot": snapshot,
            "stages": stages,
            "validation": validation,
            "memory_validation": memory_validation,
            "case_projection_counts": case_projection_counts,
            "new_request_required": (
                snapshot["preview"]["runtime_versions"] != self._accuracy.runtime_versions
                and not model_alias_runtime_versions_compatible(
                    snapshot["preview"]["runtime_versions"],
                    self._accuracy.runtime_versions,
                )
            ),
            "request_limits": self._cost_limits,
            "manual_resubmission_unlimited": True,
            "cumulative_budget": await self._budget_repository.publication_budget_status(
                context.tenant_id,
                publication_id,
            )
            if self._budget_repository is not None
            else None,
            "overview": overview,
            **(
                {"verification_scope": "saved_metadata", "source_eligibility_rechecked": False}
                if display_only
                else {}
            ),
        }

    async def list_publications(self, context: TrustedTenantContext) -> list[dict[str, Any]]:
        self._require(context)
        records = await self._idempotency.list_idempotency(
            self._scope(context, "snapshots"), limit=100
        )
        return [{"publication_id": r.resource_id, "snapshot": r.response_payload} for r in records]

    async def catalog_impact(
        self, context: TrustedTenantContext, catalog_version: str
    ) -> dict[str, Any]:
        self._require(context)
        catalogs = await self._learning.list_catalog_versions(context)
        catalog = next((c for c in catalogs if c.catalog_version == catalog_version), None)
        if catalog is None:
            raise ResourceNotFoundError("Catalog was not found")
        indexes = []
        for version in await self._semantics.list_index_versions(context.tenant_id):
            item = await self._semantics.get_index_version(context.tenant_id, version)
            if item and item.catalog_version.value == catalog_version:
                indexes.append(
                    {
                        "index_version": version.value,
                        "is_active": item.is_active,
                        "is_valid": item.is_valid,
                    }
                )
        overview = await self.overview(context)
        result = {
            "catalog_version": catalog_version,
            "is_valid": catalog.is_valid,
            "is_active": catalog.is_active,
            "was_published": catalog.activated_at is not None,
            "indexes": indexes,
            "overview": overview,
            "discard_requires_unreferenced_draft": True,
        }
        return {**result, "digest": digest(result)}

    async def discard_catalog(
        self, context: TrustedTenantContext, catalog_version: str, expected_digest: str, reason: str
    ) -> dict[str, Any]:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)

        async def action() -> dict[str, Any]:
            impact = await self.catalog_impact(context, catalog_version)
            if impact["digest"] != expected_digest:
                raise ResourceConflictError("Catalog impact changed; read latest state")
            if (
                impact["is_active"]
                or impact["was_published"]
                or impact["indexes"]
                or impact["overview"]["release_status"] in {"mismatch", "check_failed"}
            ):
                raise ResourceConflictError("Referenced or published catalog cannot be discarded")
            await self._learning.discard_unused_catalog(context, catalog_version, reason)
            return {"catalog_version": catalog_version, "status": "invalidated"}

        return await self._stage(
            context,
            digest(catalog_version),
            "discard",
            digest([expected_digest, reason.strip()]),
            action,
        )
