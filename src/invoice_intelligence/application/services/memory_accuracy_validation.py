"""案例模式验收：固定已封存成员与活动字段目录，不自动构建或发布。"""

from hashlib import sha256
from typing import Any

from invoice_intelligence.application.errors import (
    BadRequestError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from invoice_intelligence.application.ports.business_persistence import IdempotencyStatus
from invoice_intelligence.application.services.catalog_accuracy_validation import (
    CatalogAccuracyValidationService,
)
from invoice_intelligence.application.services.ocr_readiness import optional_ocr_available
from invoice_intelligence.application.services.validation_recovery import (
    REPAIR_CONTRACT,
    repaired_recovery_plan,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.field_patterns import PATTERN_RANKING_POLICY_VERSION
from invoice_intelligence.domain.governance import GovernanceAction, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import ValidationRoute


class MemoryAccuracyValidationService(CatalogAccuracyValidationService):
    validation_version = "memory-validation-v1"
    validation_kind = "memory"
    binding_index_key = "index_version"
    marker_key = "memory_validation_version"
    create_action = GovernanceAction.CREATE_MEMORY_VALIDATION
    issue_action = GovernanceAction.ISSUE_MEMORY_ACCEPTANCE

    def __init__(self, *, manifests: Any, semantics: Any, **dependencies: Any) -> None:
        super().__init__(**dependencies)
        self._manifests = manifests
        self._semantics = semantics

    async def _index(self, context: TrustedTenantContext, index_version: str) -> Any:
        self._require(context)
        if self._projection is None or self._semantics is None:
            raise ServiceUnavailableError("Memory validation index services are not configured")
        index = await self._projection.get_index_governance(
            context.tenant_id,
            IndexVersion(index_version),
        )
        if index is None:
            raise ResourceNotFoundError("Case index version was not found")
        return index

    async def _sources(self, tenant_id: str, binding: dict[str, Any]) -> list[dict[str, Any]]:
        report = await self._manifests.source_report(
            tenant_id,
            IndexVersion(binding["index_version"]),
        )
        if not report or not isinstance(report.get("items"), list):
            raise ResourceConflictError("Memory validation source report missing")
        ids = tuple(
            sorted(
                item["example_id"] for item in report["items"] if item.get("status") == "eligible"
            )
        )
        if not ids or len(ids) != len(set(ids)):
            raise ResourceConflictError("Memory validation source membership invalid")
        facts = []
        for offset in range(0, len(ids), 100):
            facts.extend(
                await self._accuracy.source_facts(
                    tenant_id,
                    binding,
                    ids[offset : offset + 100],
                )
            )
        return facts

    async def preview(
        self,
        context: TrustedTenantContext,
        index_version: str,
        gold_document_id: str,
        targets: tuple[str, ...],
        *,
        catalog_acceptance: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        index = await self._index(context, index_version)
        if self._gold is None:
            raise ServiceUnavailableError("Frozen Gold service is not configured")
        if (
            not targets
            or len(targets) != len(set(targets))
            or not set(targets) <= set(InvoiceExtraction.model_fields)
        ):
            raise BadRequestError("Memory validation target fields invalid")
        targets = tuple(path for path in InvoiceExtraction.model_fields if path in targets)
        gold = await self._gold.frozen_detail(context, gold_document_id)
        document = await self._queries.get_document(gold_document_id, context.tenant_id)
        if document is None:
            raise ResourceNotFoundError("Document was not found")
        runtime = self._accuracy.runtime_versions
        semantic = await self._semantics.get_active_index_version(
            context.tenant_id,
            runtime["schema_version"],
        )
        if catalog_acceptance is not None:
            accepted = await self._accuracy.require_record(
                context.tenant_id,
                catalog_acceptance,
                "catalog",
            )
            semantic = await self._semantics.get_index_version(
                context.tenant_id,
                IndexVersion(accepted["binding"]["semantic_index_version"]),
            )
        fixed, ready = None, None
        try:
            fixed = await self._manifests.require_ready(
                context.tenant_id,
                IndexVersion(index_version),
                runtime["schema_version"],
                "InvoiceExtraction",
            )
            ready = await self._artifacts.load_pattern_index_manifest(
                context.tenant_id,
                index_version,
                stage="ready",
            )
        except ResourceConflictError:
            pass
        catalog = semantic.catalog_version.value if semantic else ""
        semantic_version = semantic.index_version.value if semantic else ""
        digest = (
            (
                await self._semantics.verified_index_digest(
                    context.tenant_id,
                    IndexVersion(semantic_version),
                    catalog_version=catalog,
                    schema_version=runtime["schema_version"],
                )
            )
            if semantic
            else None
        )
        binding = {
            "version": "formal_extraction_binding_v1",
            "purpose": "accuracy_validation",
            "memory_validation_version": self.validation_version,
            "tenant_id": context.tenant_id,
            "validation_kind": "memory",
            "index_version": index_version,
            "catalog_version": catalog,
            "manifest_checksum": fixed.manifest_checksum if fixed else "",
            "projection_checksum": ready[0].get("projection_checksum", "") if ready else "",
            "semantic_index_version": semantic_version,
            "semantic_checksum": digest or "",
            "validation_targets": ",".join(targets),
            "runtime_versions": runtime,
            "pattern_ranking_policy": PATTERN_RANKING_POLICY_VERSION,
        }
        if catalog_acceptance is not None:
            binding["paired_catalog_acceptance"] = dict(catalog_acceptance)
        sources, qualified = [], False
        if fixed and ready and fixed.version == catalog and digest:
            try:
                sources = await self._sources(context.tenant_id, binding)
                qualified = True
            except ResourceConflictError:
                pass
        ocr_available = await optional_ocr_available(self._ocr_readiness)
        checks = [
            {"code": "ocr_optional", "passed": True, "available": ocr_available},
            {"code": "case_index_ready", "passed": bool(fixed and ready and index.is_valid)},
            {"code": "index_inactive", "passed": not index.is_active},
            {
                "code": "active_semantic_complete",
                "passed": bool(
                    semantic
                    and semantic.is_valid
                    and digest
                    and (semantic.is_active or catalog_acceptance is not None)
                ),
            },
            {"code": "case_catalog_matches", "passed": bool(fixed and fixed.version == catalog)},
            {"code": "sources_qualified", "passed": qualified},
            {
                "code": "schema_matches",
                "passed": bool(
                    gold["versions"].get("schema_version") == runtime["schema_version"]
                    and index.schema_version == runtime["schema_version"]
                ),
            },
            {
                "code": "targets_gold_supported",
                "passed": all(
                    gold.get("fields", {}).get(path, {}).get("state") == "present"
                    and gold["fields"][path].get("value") is not None
                    for path in targets
                ),
            },
            {
                "code": "original_matches",
                "passed": bool(
                    gold["document_checksum"] == document.checksum
                    and await self._artifacts.verify_original_content(
                        document.storage_uri, document.checksum
                    )
                ),
            },
        ]
        payload = {
            "version": self.validation_version,
            "tenant_id": context.tenant_id,
            "status": "ready" if all(check["passed"] for check in checks) else "blocked",
            "checks": checks,
            "binding": binding,
            "targets": list(targets),
            "source_facts": sources,
            "gold": {
                "document_id": gold_document_id,
                "document_checksum": document.checksum,
                "gold_checksum": gold["gold_checksum"],
                "schema_version": gold["versions"].get("schema_version"),
            },
        }
        reference = None
        if payload["status"] == "ready":
            # 成员已完整读取；重新核对版本与原件，避免同次预检再扫描全部成员。
            await self._verify_status(context, payload)
            object_id, checksum = await self._artifacts.store_pattern_acceptance(
                context.tenant_id,
                document.document_id,
                payload,
            )
            reference = {"object_id": object_id, "checksum": checksum}
            operation = self._scope(context, index_version, "preview")
            await self._idempotency.claim_idempotency(operation, checksum, checksum, object_id)
            await self._idempotency.complete_idempotency(
                operation, checksum, checksum, {"preview_reference": reference}
            )
        if (
            reference is not None
            and await self._idempotency.get_idempotency(
                self._scope(context, index_version, "run"),
                reference["checksum"],
            )
            is not None
        ):
            return await self.status(context, index_version, reference)
        return {**payload, "preview_reference": reference, "fields": self._fields()}

    async def _verify_status(self, context: TrustedTenantContext, payload: dict[str, Any]) -> None:
        binding = payload["binding"]
        await self._accuracy.verify_pins(context.tenant_id, binding, kind="memory")
        await self._accuracy.verify_memory_semantic_binding(context.tenant_id, binding)
        await self._accuracy.verify_catalog_preview_source(context.tenant_id, payload)
        document = await self._queries.get_document(
            payload["gold"]["document_id"],
            context.tenant_id,
        )
        if document is None or not await self._artifacts.verify_original_content(
            document.storage_uri,
            payload["gold"]["document_checksum"],
        ):
            raise ResourceConflictError("Memory validation original changed")

    async def _verify(self, context: TrustedTenantContext, payload: dict[str, Any]) -> None:
        await self._verify_status(context, payload)
        if payload.get("source_facts") != await self._sources(
            context.tenant_id, payload["binding"]
        ):
            raise ResourceConflictError("Memory validation source qualification changed")

    async def authorize_repaired_preview(
        self,
        context: TrustedTenantContext,
        index_version: str,
        previous_run_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """仅供可信运维调用；人工明确授权一次契约修复复验，不开放客户端自动重试。"""
        index = await self._index(context, index_version)
        if index.is_active or not reason.strip() or self._retry_queue is None:
            raise ResourceConflictError("Repaired validation authorization is not permitted")
        run = await self._queries.get_run(previous_run_id, context.tenant_id)
        if run is None:
            raise ResourceNotFoundError("Previous validation Run was not found")
        saved = await self._artifacts.load_run_binding(
            context.tenant_id,
            run.identity.document_id,
            previous_run_id,
        )
        reference = saved.get("binding", {}).get("validation_preview_reference") if saved else None
        if not isinstance(reference, dict):
            raise ResourceNotFoundError("Previous validation binding was not found")
        prior = await self._load(context, index_version, reference)
        operation = self._scope(
            context, index_version, "repair-authorize", snapshot_checksum=reference["checksum"]
        )
        key = sha256(previous_run_id.encode()).hexdigest()
        existing = await self._idempotency.get_idempotency(operation, key)
        if existing is not None and existing.status is IdempotencyStatus.COMPLETED:
            return await self.status(
                context, index_version, existing.response_payload["preview_reference"]
            )
        claim = await self._idempotency.get_idempotency(
            self._scope(context, index_version, "run"),
            reference["checksum"],
        )
        if (
            claim is None
            or claim.resource_id != previous_run_id
            or prior.get("attempt_number") != 3
            or prior["binding"].get("validation_repair_authorization") is not None
        ):
            raise ResourceConflictError("Repaired validation parent is not eligible")
        await self._verify(context, prior)
        recovery = await repaired_recovery_plan(
            artifacts=self._artifacts,
            queue=self._retry_queue,
            codec=self._codec,
            tenant_id=context.tenant_id,
            document_id=run.identity.document_id,
            run_id=previous_run_id,
            prior=prior,
            reference=reference,
        )
        baseline = await self._artifacts.load_isolated_run_stage(
            context.tenant_id,
            run.identity.document_id,
            previous_run_id,
            "baseline",
        )
        outcome = self._validator.validate(
            self._codec.load(baseline["extraction"], InvoiceExtraction)
        )
        if outcome.route is not ValidationRoute.ACCEPTED:
            raise ResourceConflictError("Repaired validation baseline is not accepted")
        authorization = await self._idempotency.claim_idempotency(
            operation, key, key, context.actor_id
        )
        permit = {
            "contract": REPAIR_CONTRACT,
            "previous_run_id": previous_run_id,
            "previous_preview_reference": reference,
            "actor_id": authorization.resource_id,
            "max_additional_attempts": 1,
        }
        payload = {
            **prior,
            "previous_run_id": previous_run_id,
            "previous_preview_reference": reference,
            "attempt_number": 4,
            "recovery": recovery,
            "repair_authorization": permit,
            "binding": {
                **prior["binding"],
                "validation_recovery": recovery,
                "validation_repair_authorization": permit,
            },
            "checks": [
                {"code": "saved_ocr_reusable", "passed": True}
                if check["code"] in {"ocr_ready", "ocr_optional", "saved_ocr_reusable"}
                else check
                for check in prior["checks"]
            ],
        }
        object_id, checksum = await self._artifacts.store_pattern_acceptance(
            context.tenant_id,
            run.identity.document_id,
            payload,
        )
        repaired_reference = {"object_id": object_id, "checksum": checksum}
        preview_operation = self._scope(context, index_version, "preview")
        await self._idempotency.claim_idempotency(preview_operation, checksum, checksum, object_id)
        await self._idempotency.complete_idempotency(
            preview_operation,
            checksum,
            checksum,
            {"preview_reference": repaired_reference},
        )
        await self._record_audit(
            context, index_version, "repair_" + key[:32], reason, checksum, self.create_action
        )
        await self._idempotency.complete_idempotency(
            operation,
            key,
            key,
            {"preview_reference": repaired_reference},
        )
        return await self.status(context, index_version, repaired_reference)

    async def create_completed_repair_preview(
        self,
        context: TrustedTenantContext,
        index_version: str,
        previous_run_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """为已完成但受旧门禁影响的验收创建一次新的、独立的预览。"""
        index = await self._index(context, index_version)
        if index.is_active or not reason.strip() or self._retry_queue is None:
            raise ResourceConflictError("Completed validation repair is not permitted")
        run = await self._queries.get_run(previous_run_id, context.tenant_id)
        if run is None or run.status.value != "completed":
            raise ResourceConflictError("Completed validation Run is required")
        saved = await self._artifacts.load_run_binding(
            context.tenant_id,
            run.identity.document_id,
            previous_run_id,
        )
        reference = saved.get("binding", {}).get("validation_preview_reference") if saved else None
        if not isinstance(reference, dict):
            raise ResourceNotFoundError("Previous validation binding was not found")
        prior = await self._load(context, index_version, reference)
        await self._verify(context, prior)
        for stage in ("baseline", "suggestion", "memory"):
            evidence = await self._artifacts.load_isolated_run_stage(
                context.tenant_id,
                run.identity.document_id,
                previous_run_id,
                stage,
            )
            if (
                evidence.get("run_id") != previous_run_id
                or evidence.get("document_id") != run.identity.document_id
                or evidence.get("binding") != saved.get("binding")
            ):
                raise ResourceConflictError("Completed validation evidence changed")
        operation = self._scope(
            context,
            index_version,
            "completed-repair-preview",
            snapshot_checksum=reference["checksum"],
        )
        key = sha256(f"{previous_run_id}:{reason.strip()}".encode()).hexdigest()
        existing = await self._idempotency.get_idempotency(operation, key)
        if existing is not None and existing.status is IdempotencyStatus.COMPLETED:
            return await self.status(
                context,
                index_version,
                existing.response_payload["preview_reference"],
            )
        payload = {
            **prior,
            "attempt_number": int(prior.get("attempt_number", 1)) + 1,
            "repair_parent_run_id": previous_run_id,
            "repair_reason_code": "memory_application_gate_contract_fix",
        }
        object_id, checksum = await self._artifacts.store_pattern_acceptance(
            context.tenant_id,
            run.identity.document_id,
            payload,
        )
        repaired_reference = {"object_id": object_id, "checksum": checksum}
        await self._idempotency.claim_idempotency(operation, key, key, context.actor_id)
        await self._idempotency.complete_idempotency(
            operation,
            key,
            key,
            {"preview_reference": repaired_reference},
        )
        return await self.status(context, index_version, repaired_reference)
