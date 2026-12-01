"""目录发布与案例应用的独立准确性记录；所有资格从可信持久化事实读取。"""

import asyncio
import json
import logging
from contextlib import nullcontext
from copy import copy
from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256
from time import perf_counter
from typing import Any, cast

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.execution_optimization import (
    execution_timer,
    optimization_enabled,
    verification_batch,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    SUPPORTED_PINNED_VISION_PROMPTS,
    isolated_binding_scope,
    model_alias_runtime_versions_compatible,
    pinned_release_runtime_supported,
    released_runtime_versions_compatible,
)
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.extraction import EvidenceSource
from invoice_intelligence.domain.field_patterns import PATTERN_RANKING_POLICY_VERSION
from invoice_intelligence.domain.governance import (
    GovernanceAction,
    GovernanceAuditEvent,
    MemoryPermission,
    TrustedTenantContext,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name

POLICY_VERSION = "accuracy-publication-v2-order-or-score"
CATALOG_POLICY_VERSION = "catalog-accuracy-v3-final-result"
MEMORY_POLICY_VERSION = "memory-accuracy-v3-final-result"
PIN_KEYS = (
    "index_version",
    "catalog_version",
    "manifest_checksum",
    "projection_checksum",
    "semantic_index_version",
    "semantic_checksum",
    "runtime_versions",
)

logger = logging.getLogger(__name__)


class AccuracyPublicationService:
    def __init__(
        self,
        *,
        artifacts: Any,
        semantics: Any,
        manifests: Any,
        examples: Any,
        admissions: Any,
        pattern_source: Any,
        queries: Any,
        runtime_versions: dict[str, str],
        gold_service: Any = None,
    ) -> None:
        self._artifacts = artifacts
        self._semantics = semantics
        self._manifests = manifests
        self._examples = examples
        self._admissions = admissions
        self._source = pattern_source
        self._queries = queries
        self._runtime_versions = runtime_versions
        self._gold_service = gold_service

    @property
    def runtime_versions(self) -> dict[str, str]:
        return dict(self._runtime_versions)

    async def retain_record_evidence(
        self, context: TrustedTenantContext, reference: dict[str, str], kind: str,
        *, recover_expired: bool = False, require_active: bool = False,
    ) -> int:
        if not context.permits(MemoryPermission.REBUILD_INDEX):
            raise ResourceConflictError("Publication retention permission required")
        with self._artifacts.publication_evidence_scope(
            context.tenant_id, recover_expired=recover_expired,
        ) as scope:
            await self.require_record(
                context.tenant_id, reference, kind, require_active=require_active,
                allow_released_model_migration=require_active,
            )
        return await self._artifacts.retain_publication_evidence(
            scope, reference, context.actor_id,
            "Restore verified published evidence" if recover_expired
            else "Retain signed publication dependency evidence",
        )

    async def verify_catalog_preview_source(
        self, tenant_id: str, preview: dict[str, Any],
    ) -> None:
        if self._gold_service is None:
            raise ResourceConflictError("Catalog validation Gold verifier unavailable")
        expected = preview.get("gold", {})
        context = TrustedTenantContext(
            tenant_id, "accuracy-record-reader", frozenset({MemoryPermission.READ_EVALUATION}),
        )
        gold = await self._gold_service.frozen_detail(context, expected["document_id"])
        document = await self._queries.get_document(expected["document_id"], tenant_id)
        if (gold["gold_checksum"] != expected["gold_checksum"] or document is None
                or gold["document_checksum"] != expected["document_checksum"]
                or document.checksum != expected["document_checksum"]):
            raise ResourceConflictError("Catalog validation source snapshot changed")

    async def _catalog_final_evidence(self, tenant_id: str, run_id: str,
                                      document_id: str, binding: dict[str, Any]) -> dict[str, Any]:
        result = await self._queries.get_result(run_id, tenant_id)
        snapshot = await self._artifacts.load_run_binding(tenant_id, document_id, run_id)
        if (result is None or result.document_id != document_id or snapshot is None
                or snapshot.get("run_id") != run_id or snapshot.get("document_id") != document_id
                or snapshot.get("binding") != binding
                or binding.get("purpose") != "accuracy_validation"
                or binding.get("validation_kind") not in {"catalog", "memory"}):
            raise ResourceConflictError("Catalog accuracy final result or binding unavailable")
        document = await self._queries.get_document(document_id, tenant_id)
        if document is None or snapshot.get("document_checksum") != document.checksum:
            raise ResourceConflictError("Catalog accuracy final source changed")
        return {"run_id": run_id, "document_id": document_id, "binding": binding,
                "extraction": result.payload}

    async def verify_memory_preview_source(
        self, tenant_id: str, preview: dict[str, Any], *,
        allow_released_model_migration: bool = False,
    ) -> None:
        await self.verify_catalog_preview_source(tenant_id, preview)
        binding = preview["binding"]
        await self.verify_memory_semantic_binding(
            tenant_id, binding,
            allow_released_model_migration=allow_released_model_migration,
        )
        report = await self._manifests.source_report(
            tenant_id, IndexVersion(binding["index_version"]),
        )
        if not report or not isinstance(report.get("items"), list):
            raise ResourceConflictError("Memory validation source report missing")
        ids = tuple(sorted(item["example_id"] for item in report["items"]
                           if item.get("status") == "eligible"))
        if not ids or len(ids) != len(set(ids)):
            raise ResourceConflictError("Memory validation source membership invalid")
        facts = []
        for offset in range(0, len(ids), 100):
            facts.extend(await self.source_facts(tenant_id, binding, ids[offset:offset + 100]))
        if facts != preview.get("source_facts"):
            raise ResourceConflictError("Memory validation source qualification changed")

    async def verify_memory_semantic_binding(
        self, tenant_id: str, binding: dict[str, Any], *,
        allow_released_model_migration: bool = False,
    ) -> None:
        reference = binding.get("paired_catalog_acceptance")
        if reference is not None:
            accepted = await self.require_record(
                tenant_id, reference, "catalog",
                allow_released_model_migration=allow_released_model_migration,
            )
            if any(accepted["binding"].get(key) != binding.get(key) for key in (
                "catalog_version", "semantic_index_version", "semantic_checksum",
            )):
                raise ResourceConflictError("Paired catalog acceptance changed")
            if not (
                model_alias_runtime_versions_compatible(
                    accepted["binding"].get("runtime_versions"), binding.get("runtime_versions"),
                )
                or allow_released_model_migration
                and released_runtime_versions_compatible(
                    accepted["binding"].get("runtime_versions", {}),
                    binding.get("runtime_versions", {}),
                )
            ):
                raise ResourceConflictError("Paired catalog acceptance changed")
            return
        active = await self._semantics.get_active_index_version(
            tenant_id, binding["runtime_versions"]["schema_version"],
        )
        if (active is None or active.index_version.value != binding["semantic_index_version"]
                or active.catalog_version.value != binding["catalog_version"]):
            raise ResourceConflictError("Memory validation active catalog changed")

    async def verify_pins(
        self, tenant_id: str, binding: dict[str, Any], *, kind: str = "memory",
        allow_released_model_migration: bool = False,
    ) -> None:
        published_runtime = binding.get("runtime_versions")
        runtime_matches = model_alias_runtime_versions_compatible(
            published_runtime, self._runtime_versions,
        )
        if allow_released_model_migration and isinstance(published_runtime, dict):
            runtime_matches = released_runtime_versions_compatible(
                published_runtime, self._runtime_versions,
            )
        if (
            not isinstance(binding, dict)
            or not set(PIN_KEYS) <= set(binding)
            or binding.get("tenant_id") != tenant_id
            or not runtime_matches
            or ("pattern_ranking_policy" in binding
                and binding["pattern_ranking_policy"] != PATTERN_RANKING_POLICY_VERSION)
        ):
            raise ResourceConflictError("Accuracy publication runtime changed")
        schema = self._runtime_versions["schema_version"]
        semantic = await self._semantics.verified_index_digest(
            tenant_id,
            IndexVersion(binding["semantic_index_version"]),
            catalog_version=binding["catalog_version"],
            schema_version=schema,
        )
        if not semantic or semantic != binding["semantic_checksum"]:
            raise ResourceConflictError("Accuracy publication semantic index changed")
        if kind == "catalog":
            return
        fixed = await self._manifests.require_ready(
            tenant_id,
            IndexVersion(binding["index_version"]),
            schema,
            "InvoiceExtraction",
        )
        ready = await self._artifacts.load_pattern_index_manifest(
            tenant_id,
            binding["index_version"],
            stage="ready",
        )
        if (
            fixed is None
            or ready is None
            or fixed.version != binding["catalog_version"]
            or fixed.manifest_checksum != binding["manifest_checksum"]
            or ready[0].get("projection_checksum") != binding["projection_checksum"]
        ):
            raise ResourceConflictError("Accuracy publication pattern index changed")

    async def source_facts(
        self, tenant_id: str, binding: dict[str, Any], ids: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        scope = getattr(self._artifacts, "saved_ocr_read_scope", None)
        catalog_scope = getattr(getattr(self._source, "_catalog", None), "read_scope", None)
        started = perf_counter()
        with isolated_binding_scope(binding), scope() if scope is not None else nullcontext():
            async with catalog_scope() if catalog_scope is not None else nullcontext():
                async with verification_batch(tenant_id):
                    facts = await self._source_facts(tenant_id, binding, ids)
        logger.info("accuracy_source_scan_completed", extra={
            "tenant_id": tenant_id, "stage": "accuracy_source_scan", "outcome": "success",
            "duration_ms": (perf_counter() - started) * 1000, "candidate_count": len(ids),
        })
        return facts

    async def _source_facts(
        self, tenant_id: str, binding: dict[str, Any], ids: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        if not ids or len(ids) != len(set(ids)) or len(ids) > 100:
            raise ResourceConflictError("Accuracy publication sources missing")
        examples = await self._examples.get_eligible_by_ids(
            tenant_id,
            self._runtime_versions["schema_version"],
            ids,
        )
        if {e.example_id for e in examples} != set(ids):
            raise ResourceConflictError("Accuracy publication source invalidated")
        admissions = None
        if optimization_enabled(tenant_id):
            with execution_timer(tenant_id, "source_database"):
                admissions = {
                    a.example_id: a for a in await self._admissions.get_many(tenant_id, ids)
                }
        async def source_fact(example: Any) -> dict[str, Any]:
            admission = (admissions.get(example.example_id) if admissions is not None
                         else await self._admissions.get(tenant_id, example.example_id))
            with execution_timer(tenant_id, "source_resolution"):
                pattern = await self._source.resolve_pattern(
                    example,
                    index_version=IndexVersion(binding["index_version"]),
                )
            if (
                admission is None
                or admission.status.value != "approved"
                or pattern is None
                or example.label_type.value not in {"confirmed_correct", "corrected"}
            ):
                raise ResourceConflictError("Accuracy publication source not qualified")
            return {
                "example_id": example.example_id,
                "run_id": example.run_id,
                "field_path": example.field_path,
                "source_event_id": example.source_event_id,
                "admission_revision": admission.revision,
                "pattern_checksum": sha256(
                    json.dumps(
                        asdict(pattern), sort_keys=True, separators=(",", ":"), default=str
                    ).encode()
                ).hexdigest(),
            }
        # 有界并发仅读取来源，不跨请求缓存；全部读取完成后才返回完整快照。
        ordered = sorted(examples, key=lambda e: e.example_id)
        facts = []
        for offset in range(0, len(ordered), 4):
            results = await asyncio.gather(
                *(source_fact(example) for example in ordered[offset:offset + 4]),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
                facts.append(result)
        return facts

    async def require_record(
        self,
        tenant_id: str,
        reference: dict[str, str],
        kind: str,
        *,
        index_version: str | None = None,
        require_active: bool = False,
        allow_released_model_migration: bool = False,
    ) -> dict[str, Any]:
        if (allow_released_model_migration
                and self._runtime_versions.get("vision_prompt") in SUPPORTED_PINNED_VISION_PROMPTS):
            saved = await self._load_record_metadata(tenant_id, reference, kind)
            published = saved["binding"].get("runtime_versions")
            if (isinstance(published, dict)
                    and published.get("vision_prompt")
                    != self._runtime_versions.get("vision_prompt")
                    and pinned_release_runtime_supported(published, self._runtime_versions)):
                # 使用原签发契约重做全部来源、证据及活动状态校验，不能将旧验收当作新验收。
                verifier = copy(self)
                verifier._runtime_versions = {
                    **self._runtime_versions, "vision_prompt": published["vision_prompt"],
                }
                return await verifier._read_record(
                    tenant_id, reference, kind, index_version=index_version,
                    require_active=require_active, allow_released_model_migration=True,
                )
        return await self._read_record(
            tenant_id, reference, kind, index_version=index_version, require_active=require_active,
            allow_released_model_migration=allow_released_model_migration,
        )

    async def read_active_memory_binding(self, tenant_id: str) -> dict[str, Any]:
        """构造并核验当前活动的字段／案例组合快照。

        该快照只用于旧发布 Artifact 不可读取时的受控恢复边界；它不会被当作
        历史验收记录，也不会替代目标 acceptance 的完整校验。
        """
        schema = self._runtime_versions["schema_version"]
        semantic = await self._semantics.get_active_index_version(tenant_id, schema)
        pattern = await self._examples.get_active_version(tenant_id)
        if semantic is None or pattern is None:
            raise ResourceConflictError("Current active memory pair unavailable")
        semantic_checksum = await self._semantics.verified_index_digest(
            tenant_id,
            semantic.index_version,
            catalog_version=semantic.catalog_version.value,
            schema_version=schema,
        )
        fixed = await self._manifests.require_ready(
            tenant_id, pattern, schema, "InvoiceExtraction",
        )
        ready = await self._artifacts.load_pattern_index_manifest(
            tenant_id, pattern.value, stage="ready",
        )
        if (
            semantic_checksum is None
            or fixed is None
            or ready is None
            or ready[0].get("index_version") != pattern.value
            or ready[0].get("manifest_checksum") != fixed.manifest_checksum
            or not ready[0].get("projection_checksum")
        ):
            raise ResourceConflictError("Current active memory pair integrity unavailable")
        return {
            "version": "formal_extraction_binding_v1",
            "tenant_id": tenant_id,
            "catalog_version": semantic.catalog_version.value,
            "semantic_index_version": semantic.index_version.value,
            "semantic_checksum": semantic_checksum,
            "index_version": pattern.value,
            "manifest_checksum": fixed.manifest_checksum,
            "projection_checksum": ready[0]["projection_checksum"],
            "runtime_versions": dict(self._runtime_versions),
            "purpose": "formal_extraction_binding_v1",
            "source": "verified_current_active_pair",
        }

    async def describe_record(
        self, tenant_id: str, reference: dict[str, str], kind: str,
    ) -> dict[str, Any]:
        """只读取签发元数据，不提供当前来源资格或操作授权。"""
        return await self._load_record_metadata(tenant_id, reference, kind)

    async def _load_record_metadata(
        self, tenant_id: str, reference: dict[str, str], kind: str,
    ) -> dict[str, Any]:
        payload = await self._artifacts.load_pattern_acceptance(
            tenant_id, reference["object_id"], reference["checksum"],
        )
        return self._validate_record_metadata(tenant_id, payload, kind)

    @staticmethod
    def _validate_record_metadata(
        tenant_id: str, payload: dict[str, Any] | None, kind: str,
    ) -> dict[str, Any]:
        keys = {
            "version",
            "kind",
            "tenant_id",
            "binding",
            "run_id",
            "document_id",
            "document_checksum",
            "gold_document_id",
            "gold_checksum",
            "targets",
            "sources",
            "evidence_checksums",
            "passed",
            "incorrect_auto_passes",
            "actual_mode",
            "pattern_scoring_applications",
            "pattern_ranking_applications",
        }
        if (
            not payload
            or set(payload) != keys
            or payload["version"] not in (
                {POLICY_VERSION, CATALOG_POLICY_VERSION} if kind == "catalog"
                else {POLICY_VERSION, MEMORY_POLICY_VERSION})
            or payload["kind"] != kind
            or payload["tenant_id"] != tenant_id
            or payload["passed"] is not True
            or type(payload["incorrect_auto_passes"]) is not int
            or payload["incorrect_auto_passes"] != 0
        ):
            raise ResourceConflictError("Accuracy publication acceptance required")
        binding = payload["binding"]
        if (not isinstance(binding, dict) or not set(PIN_KEYS) <= set(binding)
                or binding.get("tenant_id") != tenant_id):
            raise ResourceConflictError("Accuracy publication binding invalid")
        if payload["version"] == MEMORY_POLICY_VERSION and (
            binding.get("memory_validation_version") != "memory-validation-v1"
            or binding.get("validation_kind") != "memory"
            or binding.get("purpose") != "accuracy_validation"
        ):
            raise ResourceConflictError("Memory validation binding invalid")
        evidence_sets = ({frozenset({"baseline", "final"}),
                          frozenset({"baseline", "suggestion", "final"})}
                         if payload["version"] == CATALOG_POLICY_VERSION
                         else {frozenset({"baseline", "memory", "suggestion", "final"})}
                         if payload["version"] == MEMORY_POLICY_VERSION
                         else {frozenset({"baseline", "memory", "suggestion"})})
        if not isinstance(payload["evidence_checksums"], dict) or frozenset(
            payload["evidence_checksums"]
        ) not in evidence_sets:
            raise ResourceConflictError("Accuracy publication evidence set incomplete")
        return payload

    async def _read_record(
        self, tenant_id: str, reference: dict[str, str], kind: str, *,
        index_version: str | None = None, require_active: bool = False,
        projection_recovery: bool = False,
        allow_released_model_migration: bool = False,
    ) -> dict[str, Any]:
        payload = await self._load_record_metadata(tenant_id, reference, kind)
        binding = payload["binding"]
        final_contract = payload["version"] in {CATALOG_POLICY_VERSION, MEMORY_POLICY_VERSION}
        await self.verify_pins(
            tenant_id,
            binding,
            kind="catalog" if projection_recovery else kind,
            # 正式发布读取可能递归核验配套 catalog；兼容边界由调用方显式传入，
            # 不因内部记录类型或 require_active 默认值丢失该授权。
            allow_released_model_migration=allow_released_model_migration,
        )
        index_key = "semantic_index_version" if kind == "catalog" else "index_version"
        if index_version is not None and binding[index_key] != index_version:
            raise ResourceConflictError("Accuracy publication index mismatch")
        document = await self._queries.get_document(payload["document_id"], tenant_id)
        run = await self._queries.get_run(payload["run_id"], tenant_id)
        if (
            document is None
            or document.checksum != payload["document_checksum"]
            or run is None
            or run.identity.document_id != document.document_id
            or run.status.value not in {"pending_review", "completed"}
        ):
            raise ResourceConflictError("Accuracy publication evidence unavailable")
        if (binding.get("catalog_validation_version") == "catalog-validation-v1"
                or binding.get("memory_validation_version") == "memory-validation-v1"):
            reference = binding.get("validation_preview_reference")
            if not isinstance(reference, dict) or run.status.value != "completed":
                raise ResourceConflictError("Catalog validation Run not completed")
            preview = await self._artifacts.load_pattern_acceptance(
                tenant_id, reference["object_id"], reference["checksum"],
            )
            if (preview is None or preview.get("targets") != payload["targets"]
                    or preview.get("gold", {}).get("document_id") != payload["gold_document_id"]
                    or preview.get("gold", {}).get("gold_checksum") != payload["gold_checksum"]
                    or preview.get("binding") != {
                        k: v for k, v in binding.items() if k != "validation_preview_reference"
                    }):
                raise ResourceConflictError("Catalog validation targets or Gold changed")
            if kind == "memory":
                await self.verify_memory_preview_source(
                    tenant_id, preview,
                    allow_released_model_migration=allow_released_model_migration,
                )
        if self._gold_service is not None:
            context = TrustedTenantContext(
                tenant_id, "accuracy-record-reader", frozenset({MemoryPermission.READ_EVALUATION})
            )
            gold = await self._gold_service.frozen_detail(context, payload["gold_document_id"])
            if (
                gold["gold_checksum"] != payload["gold_checksum"]
                or gold["document_checksum"] != document.checksum
                or not isinstance(gold.get("versions"), dict)
                or gold["versions"].get("schema_version")
                != self._runtime_versions["schema_version"]
            ):
                raise ResourceConflictError("Accuracy publication Gold changed")
        for stage, checksum in payload["evidence_checksums"].items():
            if stage == "final" and final_contract:
                evidence = await self._catalog_final_evidence(
                    tenant_id, run.identity.run_id, document.document_id, binding,
                )
            else:
                evidence = await self._artifacts.load_isolated_run_stage(
                    tenant_id, document.document_id, run.identity.run_id, stage,
                )
            digest = sha256(
                json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if digest != checksum:
                raise ResourceConflictError("Accuracy publication evidence changed")
        if kind == "memory":
            if (
                type(payload["pattern_scoring_applications"]) is not int
                or type(payload["pattern_ranking_applications"]) is not int
                or min(
                    payload["pattern_scoring_applications"], payload["pattern_ranking_applications"]
                )
                < 0
                or payload["pattern_scoring_applications"] + payload["pattern_ranking_applications"]
                < 1
                or payload["sources"]
                != await self.source_facts(
                    tenant_id, binding, tuple(s["example_id"] for s in payload["sources"])
                )
            ):
                raise ResourceConflictError("Accuracy publication memory sources changed")
        if require_active:
            semantic = await self._semantics.get_active_index_version(
                tenant_id,
                self._runtime_versions["schema_version"],
            )
            pattern = await self._examples.get_active_version(tenant_id)
            if (
                semantic is None
                or semantic.index_version.value != binding["semantic_index_version"]
                or pattern is None
                or pattern.value != binding["index_version"]
            ):
                raise ResourceConflictError("Accuracy publication active versions changed")
        return cast(dict[str, Any], payload)

    async def compensate_sealed_projection(
        self, context: TrustedTenantContext, reference: dict[str, str], index_store: Any,
    ) -> tuple[str, ...]:
        if not context.permits(MemoryPermission.REBUILD_INDEX):
            raise ResourceConflictError("Accuracy publication operator permission required")
        tenant = context.tenant_id
        record = await self._read_record(
            tenant, reference, "memory", require_active=True, projection_recovery=True,
        )
        binding = record["binding"]
        index = IndexVersion(binding["index_version"])
        fixed = await self._manifests.resolve(
            tenant, index, binding["runtime_versions"]["schema_version"], "InvoiceExtraction",
        )
        ready = await self._artifacts.load_pattern_index_manifest(
            tenant, index.value, stage="ready",
        )
        if (fixed is None or ready is None
                or fixed.manifest_checksum != binding["manifest_checksum"]
                or fixed.version != binding["catalog_version"]
                or ready[0].get("manifest_checksum") != binding["manifest_checksum"]
                or ready[0].get("projection_checksum") != binding["projection_checksum"]):
            raise ResourceConflictError("Sealed compensation manifest changed")
        retained = {}
        for source in record["sources"]:
            projections = await self._examples.list_example_projections(
                tenant, source["example_id"], index_version=index, status=None, limit=2,
            )
            if (len(projections) != 1 or projections[0].status.value != "indexed"
                    or not projections[0].projection_checksum):
                raise ResourceConflictError("Sealed compensation original source unavailable")
            retained[source["example_id"]] = projections[0].projection_checksum
        extras, snapshot = await self._examples.compensate_projection_membership(
            tenant, index, retained, binding["projection_checksum"],
        )
        actual = await index_store.projection_manifest(tenant, index)
        if ({key: actual.get(key) for key in retained} != retained
                or set(actual) - set(retained) - set(extras)):
            raise ResourceConflictError("Sealed compensation derived members changed")
        if not extras:
            await self.require_record(tenant, reference, "memory", require_active=True)
            return ()
        removed_states = []
        for example_id in extras:
            rows = await self._examples.list_example_projections(
                tenant, example_id, index_version=index, status=None, limit=2,
            )
            if len(rows) != 1:
                raise ResourceConflictError("Sealed compensation projections changed")
            row = rows[0]
            removed_states.append({
                "example_id": example_id, "status": row.status.value,
                "projection_checksum": row.projection_checksum,
                "last_error_code": row.last_error_code, "attempt_count": row.attempt_count,
            })
        audit_reference = await self._artifacts.store_pattern_acceptance(
            tenant, record["document_id"], {
            "version": "sealed_projection_compensation_v1", "tenant_id": tenant,
            "index_version": index.value, "acceptance_reference": reference,
            "snapshot": snapshot, "retained": retained, "removed_example_ids": list(extras),
            "removed_projection_states": removed_states,
            "actor_id": context.actor_id,
        })
        identity = sha256(
            f"sealed-compensation\0{tenant}\0{index.value}\0{snapshot}".encode(),
        ).hexdigest()
        audit = GovernanceAuditEvent(
            identity, tenant, GovernanceAction.REBUILD_INDEX, "index_version", index.value,
            context.actor_id, f"sealed_projection_compensation:{audit_reference[0]}",
            index.value, context.trace_id, identity, datetime.now(UTC),
        )
        await index_store.delete(tenant, extras, index)
        if await index_store.projection_manifest(tenant, index) != retained:
            raise ResourceConflictError("Sealed compensation derived rollback incomplete")
        await self._examples.compensate_projection_membership(
            tenant, index, retained, binding["projection_checksum"], snapshot=snapshot, audit=audit,
        )
        await self.require_record(tenant, reference, "memory", require_active=True)
        return extras

    async def issue(
        self,
        context: TrustedTenantContext,
        *,
        run_id: str,
        gold_document_id: str,
        targets: tuple[str, ...],
        kind: str,
        gold_service: Any,
        validator: Any,
        codec: Any,
        expected_semantic_index_version: str | None = None,
        persist: bool = True,
    ) -> dict[str, str]:
        if MemoryPermission.REBUILD_INDEX not in context.permissions:
            raise ResourceConflictError("Accuracy publication operator permission required")
        if (
            kind not in {"catalog", "memory"}
            or not targets
            or not set(targets) <= set(InvoiceExtraction.model_fields)
        ):
            raise ResourceConflictError("Accuracy publication target fields invalid")
        tenant = context.tenant_id
        run = await self._queries.get_run(run_id, tenant)
        if run is None or run.status.value not in {"pending_review", "completed"}:
            raise ResourceConflictError("Accuracy publication Run not ready")
        document = await self._queries.get_document(run.identity.document_id, tenant)
        gold = await gold_service.frozen_detail(context, gold_document_id)
        if (not isinstance(gold.get("versions"), dict)
                or gold["versions"].get("schema_version")
                != self._runtime_versions["schema_version"]):
            raise ResourceConflictError("Accuracy publication Gold Schema mismatch")
        if document is None or gold["document_checksum"] != document.checksum:
            raise ResourceConflictError("Accuracy publication Gold source mismatch")
        stages = {}
        stage_names = ("baseline", "suggestion", "memory")
        if kind == "catalog":
            has_suggestion = await self._artifacts.has_isolated_run_stage(
                tenant, document.document_id, run_id, "suggestion",
            )
            stage_names = ("baseline", "suggestion") if has_suggestion else ("baseline",)
        for stage in stage_names:
            stages[stage] = await self._artifacts.load_isolated_run_stage(
                tenant,
                document.document_id,
                run_id,
                stage,
            )
        binding = stages["baseline"]["binding"]
        if expected_semantic_index_version is not None and (
            kind != "catalog"
            or binding.get("semantic_index_version") != expected_semantic_index_version
        ):
            raise ResourceConflictError("Catalog accuracy Run index binding mismatch")
        formal = (binding.get("catalog_validation_version") == "catalog-validation-v1"
                  or binding.get("memory_validation_version") == "memory-validation-v1")
        if formal and binding.get("validation_kind") != kind:
            raise ResourceConflictError("Accuracy validation kind mismatch")
        if formal:
            if run.status.value != "completed":
                raise ResourceConflictError("Catalog validation Run not completed")
            reference = binding.get("validation_preview_reference")
            if not isinstance(reference, dict):
                raise ResourceConflictError("Catalog validation preview missing")
            preview = await self._artifacts.load_pattern_acceptance(
                tenant, reference["object_id"], reference["checksum"],
            )
            if (preview is None or preview.get("tenant_id") != tenant
                    or preview.get("gold", {}).get("document_id") != gold_document_id
                    or preview.get("gold", {}).get("gold_checksum") != gold["gold_checksum"]
                    or preview.get("targets") != list(targets)
                    or preview.get("binding") != {
                        k: v for k, v in binding.items() if k != "validation_preview_reference"
                    }):
                raise ResourceConflictError("Catalog validation targets or Gold changed")
            if kind == "memory":
                await self.verify_memory_preview_source(tenant, preview)
        if kind == "catalog" or formal:
            stages["final"] = await self._catalog_final_evidence(
                tenant, run_id, document.document_id, binding,
            )
            stage_names = (*stage_names, "final")
        if any(
            e["binding"] != binding
            or e["run_id"] != run_id
            or e["document_id"] != document.document_id
            for e in stages.values()
        ):
            raise ResourceConflictError("Accuracy publication stage binding mismatch")
        await self.verify_pins(tenant, binding, kind=kind)
        accepted_sets = []
        results = []
        for stage in stage_names:
            result = codec.load(stages[stage]["extraction"], InvoiceExtraction)
            if result.invoice is None:
                raise ResourceConflictError("Accuracy publication invoice missing")
            accepted = {
                d.field_path
                for d in validator.validate(result).field_decisions
                if d.route.value == "accepted"
            }
            if formal:
                accepted -= {
                    evidence.field_path for evidence in result.field_evidence
                    if evidence.source is EvidenceSource.HUMAN_CORRECTION
                }
            values = result.invoice.model_dump(mode="json")
            for field in accepted:
                actual, expected = values[field], gold["fields"][field]["value"]
                if field in AMOUNT_FIELDS and actual is not None and expected is not None:
                    equal = parse_amount(str(actual)) == parse_amount(str(expected))
                elif (
                    field in PARTY_NAME_FIELDS
                    and isinstance(actual, str)
                    and isinstance(expected, str)
                ):
                    equal = comparable_party_name(actual) == comparable_party_name(expected)
                else:
                    equal = actual == expected
                if not equal:
                    raise ResourceConflictError(
                        f"Accuracy publication wrong automatic field: {field}"
                    )
            accepted_sets.append(accepted)
            results.append(result)
        if formal:
            if any(not accepted_sets[0] <= accepted for accepted in accepted_sets[1:]):
                raise ResourceConflictError("Accuracy publication baseline regressed")
            if any(not set(targets) <= accepted for accepted in accepted_sets[1:]):
                if not results[0].raw_ocr_observations and not results[0].ocr_observations:
                    raise ResourceConflictError("Accuracy publication OCR evidence unavailable")
                raise ResourceConflictError("Accuracy publication automatic target missing")
        if not accepted_sets[0] <= accepted_sets[1] or not set(targets) <= accepted_sets[1]:
            raise ResourceConflictError("Accuracy publication target or baseline regressed")
        if kind == "catalog" and (
            not accepted_sets[0] <= accepted_sets[-1]
            or not set(targets) <= accepted_sets[-1]
        ):
            raise ResourceConflictError("Accuracy publication final target or baseline regressed")
        matches = [
            m
            for link in results[1].field_binding_evidence
            for m in link.pattern_matches
            if m.field_path in targets
            and (m.applied_to_scoring or getattr(m, "applied_to_ranking", False))
            and m.relation == "equivalent"
        ]
        source_ids = tuple(sorted({e for m in matches for e in m.supporting_example_ids}))
        sources = (
            await self.source_facts(tenant, binding, source_ids)
            if kind == "memory" and source_ids
            else []
        )
        if kind == "memory" and not matches:
            raise ResourceConflictError("Accuracy publication has no actual memory application")
        for source in sources:
            example_run = await self._queries.get_run(source["run_id"], tenant)
            admission = await self._admissions.get(tenant, source["example_id"])
            if (
                example_run is None
                or example_run.created_at >= run.created_at
                or admission.updated_at >= run.created_at
            ):
                raise ResourceConflictError("Accuracy publication source does not precede Run")
        payload = {
            "version": (CATALOG_POLICY_VERSION if kind == "catalog" else
                        MEMORY_POLICY_VERSION if formal else POLICY_VERSION),
            "kind": kind,
            "tenant_id": tenant,
            "binding": binding,
            "run_id": run_id,
            "document_id": document.document_id,
            "document_checksum": document.checksum,
            "gold_document_id": gold_document_id,
            "gold_checksum": gold["gold_checksum"],
            "targets": list(targets),
            "sources": sources,
            "evidence_checksums": {
                stage: sha256(
                    json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                for stage, evidence in stages.items()
            },
            "passed": True,
            "incorrect_auto_passes": 0,
            "actual_mode": "shadow" if binding.get("purpose") == "accuracy_validation" else "apply",
            "pattern_scoring_applications": sum(m.applied_to_scoring for m in matches),
            "pattern_ranking_applications": sum(
                getattr(m, "applied_to_ranking", False) for m in matches
            ),
        }
        if not persist:
            return {"passed": "true"}
        object_id, checksum = await self._artifacts.store_pattern_acceptance(
            tenant,
            document.document_id,
            payload,
        )
        reference = {"object_id": object_id, "checksum": checksum}
        await self.retain_record_evidence(context, reference, kind)
        return reference
