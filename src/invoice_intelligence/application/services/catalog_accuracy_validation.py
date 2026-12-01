"""单Run目录验收编排；预检和读取不触发模型或发布。"""

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from invoice_intelligence.application.ports.business_persistence import IdempotencyStatus
from invoice_intelligence.application.ports.extraction_queue import (
    ExtractionQueueRepository,
    FailedExtractionStart,
)
from invoice_intelligence.application.ports.validation import OCRReadinessProbe
from invoice_intelligence.application.services.idempotency import normalize_idempotency_key
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.application.services.validation_recovery import (
    load_recovery_baseline,
    recovery_plan,
    validation_attempt_limit,
)
from invoice_intelligence.application.vision_failure_codes import saved_vision_failure_details
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.extraction import EvidenceSource
from invoice_intelligence.domain.governance import (
    GovernanceAction,
    GovernanceAuditEvent,
    MemoryPermission,
    TrustedTenantContext,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import WorkflowIdentity

VERSION = "catalog-validation-v1"


class CatalogAccuracyValidationService:
    validation_version = VERSION
    validation_kind = "catalog"
    binding_index_key = "semantic_index_version"
    marker_key = "catalog_validation_version"
    create_action = GovernanceAction.CREATE_CATALOG_VALIDATION
    issue_action = GovernanceAction.ISSUE_CATALOG_ACCEPTANCE

    def __init__(
        self,
        *,
        gold: Any,
        projection: Any,
        aliases: Any,
        artifacts: Any,
        queries: Any,
        idempotency: Any,
        extraction: Any,
        accuracy: Any,
        validator: Any,
        codec: Any,
        audit: Any,
        model_calls: Any,
        ocr_readiness: OCRReadinessProbe | None = None,
        retry_queue: ExtractionQueueRepository | None = None,
    ) -> None:
        self._gold, self._projection, self._aliases = gold, projection, aliases
        self._artifacts, self._queries, self._idempotency = artifacts, queries, idempotency
        self._extraction, self._accuracy = extraction, accuracy
        self._validator, self._codec, self._audit = validator, codec, audit
        self._model_calls = model_calls
        self._ocr_readiness = ocr_readiness
        self._retry_queue = retry_queue

    @staticmethod
    def _require(context: TrustedTenantContext) -> None:
        if (
            not {
                MemoryPermission.REBUILD_INDEX,
                MemoryPermission.READ,
                MemoryPermission.READ_EVALUATION,
            }
            <= context.permissions
        ):
            raise ForbiddenError("Catalog validation operator permission required")

    @classmethod
    def _scope(
        cls,
        context: TrustedTenantContext,
        index_version: str,
        stage: str,
        *,
        snapshot_checksum: str | None = None,
    ) -> str:
        identity = f"{context.tenant_id}\0{index_version}"
        if snapshot_checksum is not None:
            identity += f"\0{snapshot_checksum}"
        digest = sha256(identity.encode()).hexdigest()
        return f"{cls.validation_kind}-validation-{stage}:{digest}"

    async def _index(self, context: TrustedTenantContext, index_version: str) -> Any:
        self._require(context)
        index = await self._projection.get_index_version(
            context.tenant_id,
            IndexVersion(index_version),
        )
        if index is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        return index

    async def preview(
        self,
        context: TrustedTenantContext,
        index_version: str,
        gold_document_id: str,
        targets: tuple[str, ...],
    ) -> dict[str, Any]:
        index = await self._index(context, index_version)
        if self._gold is None:
            raise ServiceUnavailableError("Frozen Gold service is not configured")
        if (
            not targets
            or len(targets) != len(set(targets))
            or not set(targets) <= set(InvoiceExtraction.model_fields)
        ):
            raise BadRequestError("Catalog validation target fields invalid")
        targets = tuple(field for field in InvoiceExtraction.model_fields if field in targets)
        gold = await self._gold.frozen_detail(context, gold_document_id)
        document = await self._queries.get_document(gold_document_id, context.tenant_id)
        if document is None:
            raise ResourceNotFoundError("Document was not found")
        runtime = self._accuracy.runtime_versions
        digest = await self._projection.verified_index_digest(
            context.tenant_id,
            IndexVersion(index_version),
            catalog_version=index.catalog_version.value,
            schema_version=runtime["schema_version"],
        )
        merge = await self._aliases.get_catalog_merge(context, index.catalog_version.value)
        catalogs = await self._aliases.list_catalog_versions(context)
        governed = next(
            (item for item in catalogs if item.catalog_version == index.catalog_version.value), None
        )
        checks = [
            {
                "code": "ocr_ready",
                "passed": bool(self._ocr_readiness and await self._ocr_readiness.check_ready()),
            },
            {"code": "index_complete", "passed": bool(index.is_valid and digest)},
            {"code": "index_inactive", "passed": not index.is_active},
            {
                "code": "catalog_governed",
                "passed": bool(
                    governed and governed.is_valid and (merge is None or merge.status == "ready")
                ),
            },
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
                    gold.get("fields", {}).get(field, {}).get("state") == "present"
                    and gold["fields"][field].get("value") is not None
                    for field in targets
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
        binding = {
            "version": "formal_extraction_binding_v1",
            "purpose": "accuracy_validation",
            "catalog_validation_version": VERSION,
            "tenant_id": context.tenant_id,
            "validation_kind": "catalog",
            "index_version": "catalog-only",
            "manifest_checksum": "catalog-only",
            "projection_checksum": "catalog-only",
            "catalog_version": index.catalog_version.value,
            "semantic_index_version": index_version,
            "semantic_checksum": digest or "",
            "runtime_versions": runtime,
        }
        result = {
            "version": VERSION,
            "tenant_id": context.tenant_id,
            "status": "ready" if all(item["passed"] for item in checks) else "blocked",
            "binding": binding,
            "checks": checks,
            "targets": list(targets),
            "gold": {
                "document_id": gold_document_id,
                "document_checksum": document.checksum,
                "gold_checksum": gold["gold_checksum"],
                "schema_version": gold["versions"].get("schema_version"),
            },
        }
        reference = None
        if result["status"] == "ready":
            await self._accuracy.verify_pins(context.tenant_id, binding, kind="catalog")
            object_id, checksum = await self._artifacts.store_pattern_acceptance(
                context.tenant_id,
                document.document_id,
                result,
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
        return {
            **result,
            "preview_reference": reference,
            "run_id": None,
            "acceptance_reference": None,
            "fields": self._fields(),
        }

    @staticmethod
    def _fields() -> list[dict[str, str]]:
        return [
            {"field_path": path, "display_name": field.title or path}
            for path, field in InvoiceExtraction.model_fields.items()
        ]

    async def _load(
        self, context: TrustedTenantContext, index_version: str, reference: dict[str, str]
    ) -> dict[str, Any]:
        payload = await self._artifacts.load_pattern_acceptance(
            context.tenant_id,
            reference["object_id"],
            reference["checksum"],
        )
        if (
            payload is None
            or payload.get("version") != self.validation_version
            or payload.get("tenant_id") != context.tenant_id
            or payload.get("status") != "ready"
            or payload.get("binding", {}).get(self.binding_index_key) != index_version
        ):
            raise ResourceNotFoundError("Catalog validation preview was not found")
        return payload

    async def _verify(self, context: TrustedTenantContext, payload: dict[str, Any]) -> None:
        binding, expected = payload["binding"], payload["gold"]
        await self._accuracy.verify_pins(context.tenant_id, binding, kind="catalog")
        gold = await self._gold.frozen_detail(context, expected["document_id"])
        document = await self._queries.get_document(expected["document_id"], context.tenant_id)
        if (
            gold["gold_checksum"] != expected["gold_checksum"]
            or document is None
            or gold["document_checksum"] != expected["document_checksum"]
            or document.checksum != expected["document_checksum"]
            or not await self._artifacts.verify_original_content(
                document.storage_uri, document.checksum
            )
        ):
            raise ResourceConflictError("Catalog validation source snapshot changed")
        merge = await self._aliases.get_catalog_merge(context, binding["catalog_version"])
        catalogs = await self._aliases.list_catalog_versions(context)
        if (
            not any(
                item.catalog_version == binding["catalog_version"] and item.is_valid
                for item in catalogs
            )
            or merge is not None
            and merge.status != "ready"
        ):
            raise ResourceConflictError("Catalog validation governance changed")

    async def _verify_status(self, context: TrustedTenantContext, payload: dict[str, Any]) -> None:
        await self._verify(context, payload)

    async def new_attempt_preview(
        self,
        context: TrustedTenantContext,
        index_version: str,
        gold_document_id: str,
        targets: tuple[str, ...],
        previous_run_id: str,
        *,
        additional_attempts: int = 0,
        reason: str = "",
        manual_submission: str | None = None,
        fresh_execution: bool = False,
    ) -> dict[str, Any]:
        index = await self._index(context, index_version)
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
        claim = await self._idempotency.get_idempotency(
            self._scope(context, index_version, "run"),
            reference["checksum"],
        )
        if claim is None or claim.resource_id != previous_run_id:
            raise ResourceNotFoundError("Previous validation Run was not found")
        limit = validation_attempt_limit(prior)
        extending = additional_attempts != 0
        if manual_submission is not None and (not reason.strip() or extending):
            raise BadRequestError("Manual validation submission requires a reason")
        if fresh_execution and manual_submission is None:
            raise BadRequestError("Fresh validation requires explicit submission identity")
        if extending and (
            type(additional_attempts) is not int
            or not 1 <= additional_attempts <= 3
            or self.validation_kind != "memory"
            or prior.get("attempt_number") != limit
            or (prior.get("retry_authorization") or {}).get("previous_authorization") is not None
            or limit + additional_attempts > 6
            or not reason.strip()
        ):
            raise ResourceConflictError("Explicit text retry authorization is not permitted")
        if (
            index.is_active
            or prior["gold"]["document_id"] != gold_document_id
            or set(prior["targets"]) != set(targets)
            or len(targets) != len(set(targets))
            or not extending
            and manual_submission is None
            and int(prior.get("attempt_number", 1)) >= limit
            or self._retry_queue is None
        ):
            raise ResourceConflictError("Independent validation attempt is not permitted")
        await self._verify(context, prior)
        if fresh_execution:
            await self._require_fresh_predecessor(context, index_version, prior, previous_run_id)
        recovery = (
            None
            if fresh_execution
            else await recovery_plan(
                artifacts=self._artifacts,
                queue=self._retry_queue,
                codec=self._codec,
                tenant_id=context.tenant_id,
                document_id=run.identity.document_id,
                run_id=previous_run_id,
                prior=prior,
                reference=reference,
            )
        )
        if extending and (
            recovery is None or recovery.get("reason_code") != "reused_visual_text_request_failure"
        ):
            raise ResourceConflictError(
                "Explicit retries require verified inherited visual evidence"
            )
        if manual_submission is not None and not fresh_execution:
            if recovery is None:
                raise ResourceConflictError(
                    "Manual text submission requires verified saved visual evidence"
                )
            # 已完整核验前序链；新执行直接引用根视觉，避免人工重提不断加深恢复链。
            visited = set()
            while True:
                root_reference = recovery["previous_preview_reference"]
                key = (root_reference["object_id"], root_reference["checksum"])
                if key in visited:
                    raise ResourceConflictError("Validation recovery ancestry is cyclic")
                visited.add(key)
                ancestor = await self._artifacts.load_pattern_acceptance(
                    context.tenant_id,
                    root_reference["object_id"],
                    root_reference["checksum"],
                )
                parent = (
                    ancestor.get("binding", {}).get("validation_recovery") if ancestor else None
                )
                if parent is None:
                    break
                recovery = parent
        if (
            recovery is None
            and not fresh_execution
            and not await self._retry_queue.failed_transient_execution(
                context.tenant_id,
                previous_run_id,
            )
        ):
            raise ResourceConflictError("Independent validation attempt is not permitted")
        if recovery is None and (
            self._ocr_readiness is None or not await self._ocr_readiness.check_ready()
        ):
            raise ServiceUnavailableError("Validation OCR dependency unavailable")
        payload = {
            **prior,
            "previous_run_id": previous_run_id,
            "previous_preview_reference": reference,
            "attempt_number": int(prior.get("attempt_number", 1)) + 1,
        }
        if extending:
            payload["retry_authorization"] = {
                "version": "explicit-text-retries-v1",
                "actor_id": context.actor_id,
                "reason": reason.strip(),
                "previous_run_id": previous_run_id,
                "previous_preview_reference": reference,
                "additional_attempts": additional_attempts,
                "max_attempts": limit + additional_attempts,
                **(
                    {"previous_authorization": prior["retry_authorization"]}
                    if prior.get("retry_authorization") is not None
                    else {}
                ),
            }
        if manual_submission is not None:
            payload["retry_authorization"] = {
                "version": "manual-validation-resubmission-v1",
                "actor_id": context.actor_id,
                "reason": reason.strip(),
                "previous_run_id": previous_run_id,
                "previous_preview_reference": reference,
                "submission_id": manual_submission,
                **({"execution_mode": "fresh"} if fresh_execution else {}),
            }
        if fresh_execution:
            binding = dict(prior["binding"])
            binding.pop("validation_recovery", None)
            binding.pop("validation_repair_authorization", None)
            payload["binding"] = binding
            payload.pop("recovery", None)
        if recovery is not None:
            payload = {
                **payload,
                "binding": {**prior["binding"], "validation_recovery": recovery},
                "recovery": recovery,
                "checks": [
                    {"code": "saved_ocr_reusable", "passed": True}
                    if check["code"] == "ocr_ready"
                    else check
                    for check in prior["checks"]
                ],
            }
        object_id, checksum = await self._artifacts.store_pattern_acceptance(
            context.tenant_id,
            gold_document_id,
            payload,
        )
        operation = self._scope(context, index_version, "preview")
        await self._idempotency.claim_idempotency(operation, checksum, checksum, object_id)
        await self._idempotency.complete_idempotency(
            operation,
            checksum,
            checksum,
            {"preview_reference": {"object_id": object_id, "checksum": checksum}},
        )
        return await self.status(
            context, index_version, {"object_id": object_id, "checksum": checksum}
        )

    async def _require_fresh_predecessor(
        self,
        context: TrustedTenantContext,
        index_version: str,
        payload: dict[str, Any],
        run_id: str,
    ) -> None:
        run = await self._queries.get_run(run_id, context.tenant_id)
        if (
            run is not None
            and run.status.value == "failed"
            and self._retry_queue is not None
            and (
                await self._retry_queue.failed_transient_execution(context.tenant_id, run_id)
                or await self._retry_queue.failed_access_execution(context.tenant_id, run_id)
            )
        ):
            return
        if run is not None and run.status.value == "pending_review":
            stages = (
                ("baseline", "suggestion", "memory")
                if self.validation_kind == "memory"
                else (
                    "baseline",
                    "suggestion",
                )
            )
            for name in stages:
                stage = await self._artifacts.load_isolated_run_stage(
                    context.tenant_id,
                    run.identity.document_id,
                    run_id,
                    name,
                )
                if (
                    not isinstance(stage, dict)
                    or stage.get("run_id") != run_id
                    or stage.get("document_id") != run.identity.document_id
                    or {
                        key: value
                        for key, value in stage.get("binding", {}).items()
                        if key != "validation_preview_reference"
                    }
                    != payload["binding"]
                ):
                    raise ResourceConflictError("Pending validation stage binding mismatch")
                result = self._codec.load(stage["extraction"], InvoiceExtraction)
                if result.invoice is None or any(
                    item.source is EvidenceSource.HUMAN_CORRECTION for item in result.field_evidence
                ):
                    raise ResourceConflictError("Pending validation automatic evidence required")
            if self._validator.validate(result).route.value != "review_required":
                raise ResourceConflictError("Pending validation review evidence changed")
            return
        if run is None or run.status.value != "completed":
            raise ResourceConflictError("Fresh validation requires a verified terminal predecessor")
        try:
            await self._assess(context, index_version, payload, run_id, persist=False)
        except ResourceConflictError as exc:
            if str(exc) == "Accuracy publication automatic target missing":
                return
            raise
        raise ResourceConflictError("Passing predecessor must be issued instead of rerun")

    async def start(
        self,
        context: TrustedTenantContext,
        index_version: str,
        reference: dict[str, str],
        reason: str,
        idempotency_key: str | None,
        *,
        publication_budget: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        index = await self._index(context, index_version)
        if not reason.strip() or not idempotency_key:
            raise BadRequestError("Catalog validation requires reason and Idempotency-Key")
        if index.is_active:
            raise ResourceConflictError("Catalog validation index already active")
        payload = await self._load(context, index_version, reference)
        if payload.get("previous_run_id"):
            inherited = await self._model_calls.publication_budget_for_run(
                context.tenant_id,
                payload["previous_run_id"],
            )
            if inherited is not None:
                expected_budget = {key: inherited[key] for key in ("publication_id", "limit")}
                if (
                    inherited["phase"] != self.validation_kind
                    or publication_budget is not None
                    and publication_budget != expected_budget
                ):
                    raise ResourceConflictError("Validation recovery publication budget changed")
                publication_budget = expected_budget
        operation = self._scope(context, index_version, "run")
        checksum = reference["checksum"]
        existing = await self._idempotency.get_idempotency(operation, checksum)
        # 已登记请求仅恢复状态；不得再次执行完整成员预检或收费启动。
        if existing is None or existing.status is not IdempotencyStatus.COMPLETED:
            await self._verify(context, payload)
        recovering = bool(payload.get("binding", {}).get("validation_recovery"))
        if (existing is None or existing.status is not IdempotencyStatus.COMPLETED) and recovering:
            await load_recovery_baseline(
                artifacts=self._artifacts,
                queue=self._retry_queue,
                codec=self._codec,
                tenant_id=context.tenant_id,
                document_id=payload["gold"]["document_id"],
                binding=payload["binding"],
            )
        elif (
            existing is None
            and (payload.get("retry_authorization") or {}).get("execution_mode") == "fresh"
        ):
            parent_reference = payload["previous_preview_reference"]
            parent = await self._load(context, index_version, parent_reference)
            await self._require_fresh_predecessor(
                context,
                index_version,
                parent,
                payload["previous_run_id"],
            )
        elif (
            existing is None
            and payload.get("previous_run_id")
            and (
                self._retry_queue is None
                or not await self._retry_queue.failed_transient_execution(
                    context.tenant_id,
                    payload["previous_run_id"],
                )
            )
        ):
            raise ResourceConflictError("Previous validation execution evidence changed")
        if (
            not recovering
            and (existing is None or existing.status is not IdempotencyStatus.COMPLETED)
            and (self._ocr_readiness is None or not await self._ocr_readiness.check_ready())
        ):
            raise ServiceUnavailableError("Catalog validation OCR dependency unavailable")
        candidate_run_id = "run_" + uuid5(NAMESPACE_URL, f"{operation}:{checksum}").hex
        request_operation = self._scope(context, index_version, "request")
        request_key = sha256(normalize_idempotency_key(idempotency_key).encode()).hexdigest()
        await self._idempotency.claim_idempotency(
            request_operation,
            request_key,
            checksum,
            candidate_run_id,
        )
        claim = await self._idempotency.claim_idempotency(
            operation,
            checksum,
            checksum,
            candidate_run_id,
        )
        run_id = claim.resource_id
        if publication_budget is not None:
            budget_options = (
                {"previous_run_id": payload["previous_run_id"]}
                if payload.get("previous_run_id")
                else {}
            )
            if payload.get("retry_authorization") is not None:
                validation_attempt_limit(payload)
                budget_options["retry_authorization"] = payload["retry_authorization"]
            await self._model_calls.register_publication_budget(
                context.tenant_id,
                run_id,
                publication_budget["publication_id"],
                self.validation_kind,
                publication_budget["limit"],
                **budget_options,
            )
        if claim.status is IdempotencyStatus.COMPLETED:
            await self._idempotency.complete_idempotency(
                request_operation, request_key, checksum, {"run_id": run_id}
            )
            return await self.status(context, index_version, reference)
        audit_checksum = (
            sha256(f"repair-start:{checksum}".encode()).hexdigest()
            if payload["binding"].get("validation_repair_authorization")
            else checksum
        )
        await self._record_audit(
            context, index_version, run_id, reason, audit_checksum, self.create_action
        )
        enqueue = (
            self._extraction.start_catalog_validation
            if self.validation_kind == "catalog"
            else self._extraction.start_memory_validation
        )
        await enqueue(
            WorkflowIdentity(
                run_id=run_id,
                thread_id="thread_" + run_id[4:],
                document_id=payload["gold"]["document_id"],
            ),
            context.tenant_id,
            {**payload["binding"], "validation_preview_reference": reference},
            actor_id=context.actor_id,
            trace_id=context.trace_id,
        )
        await self._idempotency.complete_idempotency(
            operation, checksum, checksum, {"run_id": run_id}
        )
        await self._idempotency.complete_idempotency(
            request_operation, request_key, checksum, {"run_id": run_id}
        )
        return await self.status(context, index_version, reference)

    async def _record_audit(
        self,
        context: TrustedTenantContext,
        index_version: str,
        run_id: str,
        reason: str,
        checksum: str,
        action: GovernanceAction,
    ) -> None:
        digest = sha256(
            f"{context.tenant_id}:{run_id}:{action}:{context.actor_id}".encode()
        ).hexdigest()
        await self._audit.save_audit(
            GovernanceAuditEvent(
                audit_id=digest,
                tenant_id=context.tenant_id,
                action=action,
                resource_type=f"{self.validation_kind}_accuracy_validation",
                resource_id=run_id,
                reviewer_id=context.actor_id,
                reason=MemoryGovernanceService._sanitize_audit_reason(reason.strip()),
                resource_version=index_version,
                trace_id=context.trace_id,
                idempotency_key_hash=checksum,
                created_at=datetime.now(UTC),
            )
        )

    @staticmethod
    def _retry_token(snapshot: FailedExtractionStart) -> str:
        return sha256(
            json.dumps(
                {
                    "task_id": snapshot.task_id,
                    "run_id": snapshot.run_id,
                    "attempt_count": snapshot.attempt_count,
                    "updated_at": snapshot.updated_at.isoformat(),
                    "error_code": snapshot.error_code,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()

    async def retry(
        self,
        context: TrustedTenantContext,
        index_version: str,
        reference: dict[str, str],
        run_id: str,
        retry_token: str,
        reason: str,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        index = await self._index(context, index_version)
        if index.is_active or not reason.strip() or not idempotency_key:
            raise BadRequestError(
                "Validation retry requires inactive index, reason and Idempotency-Key"
            )
        if self._retry_queue is None:
            raise ServiceUnavailableError("Validation retry queue unavailable")
        payload = await self._load(context, index_version, reference)
        claim = await self._idempotency.get_idempotency(
            self._scope(context, index_version, "run"),
            reference["checksum"],
        )
        if claim is None or claim.resource_id != run_id:
            raise ResourceNotFoundError("Validation retry Run was not found")
        operation = self._scope(
            context, index_version, "retry", snapshot_checksum=reference["checksum"]
        )
        request_operation = self._scope(context, index_version, "retry-request")
        request_key = sha256(normalize_idempotency_key(idempotency_key).encode()).hexdigest()
        fingerprint = sha256(
            json.dumps(
                {
                    "reference": reference,
                    "run_id": run_id,
                    "retry_token": retry_token,
                    "reason": reason.strip(),
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        previous = await self._idempotency.get_idempotency(operation, retry_token)
        if previous is not None and previous.status is IdempotencyStatus.COMPLETED:
            await self._idempotency.claim_idempotency(
                request_operation, request_key, fingerprint, run_id
            )
            await self._idempotency.complete_idempotency(
                request_operation, request_key, fingerprint, {"run_id": run_id}
            )
            return await self.status(context, index_version, reference)
        state = await self.status(context, index_version, reference)
        if previous is not None and state.get("run_status") not in {None, "failed"}:
            await self._idempotency.complete_idempotency(
                operation, retry_token, retry_token, {"run_id": run_id}
            )
            await self._idempotency.claim_idempotency(
                request_operation, request_key, fingerprint, run_id
            )
            await self._idempotency.complete_idempotency(
                request_operation, request_key, fingerprint, {"run_id": run_id}
            )
            return state
        if not state.get("retry_allowed") or state.get("retry_token") != retry_token:
            raise ResourceConflictError("Validation retry state changed or is not recoverable")
        await self._verify(context, payload)
        if self._ocr_readiness is None or not await self._ocr_readiness.check_ready():
            raise ServiceUnavailableError("Validation retry OCR dependency unavailable")
        run = await self._queries.get_run(run_id, context.tenant_id)
        snapshot = await self._retry_queue.failed_start(context.tenant_id, run_id)
        if run is None or snapshot is None or self._retry_token(snapshot) != retry_token:
            raise ResourceConflictError("Validation retry failure snapshot changed")
        binding = await self._artifacts.load_run_binding(
            context.tenant_id, run.identity.document_id, run_id
        )
        if binding is None or binding.get("binding") != {
            **payload["binding"],
            "validation_preview_reference": reference,
        }:
            raise ResourceConflictError("Validation retry persisted binding changed")
        await self._idempotency.claim_idempotency(
            request_operation, request_key, fingerprint, run_id
        )
        await self._idempotency.claim_idempotency(operation, retry_token, retry_token, run_id)
        audit_id = sha256(f"{context.tenant_id}:{run_id}:retry:{retry_token}".encode()).hexdigest()
        artifact = {
            "version": "formal-validation-retry-v1",
            "tenant_id": context.tenant_id,
            "run_id": run_id,
            "index_version": index_version,
            "preview_reference": reference,
            "retry_token": retry_token,
            "task_id": snapshot.task_id,
            "prior_status": "failed",
            "prior_attempt_count": snapshot.attempt_count,
            "prior_error_code": snapshot.error_code,
            "prior_updated_at": snapshot.updated_at.isoformat(),
            "actor_id": context.actor_id,
            "reason": MemoryGovernanceService._sanitize_audit_reason(reason.strip()),
        }
        audit_reference = await self._artifacts.store_pattern_acceptance(
            context.tenant_id,
            run.identity.document_id,
            artifact,
        )
        await self._audit.save_audit(
            GovernanceAuditEvent(
                audit_id,
                context.tenant_id,
                self.create_action,
                f"{self.validation_kind}_accuracy_retry",
                run_id,
                context.actor_id,
                f"retry_failure_snapshot:{audit_reference[0]}",
                index_version,
                context.trace_id,
                retry_token,
                snapshot.updated_at,
            )
        )
        if not await self._retry_queue.requeue_failed_start(
            context.tenant_id, snapshot, trace_id=context.trace_id
        ):
            raise ResourceConflictError("Validation retry queue changed")
        await self._idempotency.complete_idempotency(
            operation, retry_token, retry_token, {"run_id": run_id}
        )
        await self._idempotency.complete_idempotency(
            request_operation, request_key, fingerprint, {"run_id": run_id}
        )
        return await self.status(context, index_version, reference)

    async def read_status(
        self, context: TrustedTenantContext, index_version: str, reference: dict[str, str]
    ) -> dict[str, Any]:
        """返回保存的执行进度；签发资格必须在 issue 中重新核验。"""
        index = await self._index(context, index_version)
        payload = await self._load(context, index_version, reference)
        result = {
            **payload,
            "fields": self._fields(),
            "preview_reference": reference,
            "run_id": None,
            "acceptance_reference": None,
            "failure_code": None,
            "fresh_submission_allowed": False,
            "verification_scope": "saved_metadata",
            "trace_id": context.trace_id,
        }
        claim = await self._idempotency.get_idempotency(
            self._scope(context, index_version, "run"),
            reference["checksum"],
        )
        if claim is None:
            return result
        result["run_id"] = claim.resource_id
        run = await self._queries.get_run(claim.resource_id, context.tenant_id)
        if run is None:
            return {**result, "status": "blocked", "failure_code": "enqueue_incomplete"}
        state = run.status.value
        result["run_status"] = state
        if state == "failed":
            result.update(saved_vision_failure_details(getattr(run, "failure_message", None)))
            result["failure_code"] = "validation_run_failed"
            if (
                result.get("provider_failure_code") == "vision.remote.access_denied"
                and not index.is_active
                and index.is_valid
                and self._retry_queue is not None
            ):
                result[
                    "fresh_submission_allowed"
                ] = await self._retry_queue.failed_access_execution(
                    context.tenant_id,
                    claim.resource_id,
                )
            elif (
                result.get("provider_failure_code")
                in {
                    "vision.remote.unavailable",
                    "vision.remote.error",
                    "vision.remote.circuit_open",
                }
                and not index.is_active
                and index.is_valid
                and self._retry_queue is not None
            ):
                result[
                    "fresh_submission_allowed"
                ] = await self._retry_queue.failed_transient_execution(
                    context.tenant_id,
                    claim.resource_id,
                )
            elif (
                not result.get("provider_failure_code")
                and not index.is_active
                and index.is_valid
                and self._retry_queue is not None
            ):
                # 文本复核的暂时性失败不一定带视觉错误码；队列仅在严格保存证据
                # （视觉成功、文本 transient_error、无结果/审核/租约）成立时放行。
                result[
                    "fresh_submission_allowed"
                ] = await self._retry_queue.failed_transient_execution(
                    context.tenant_id,
                    claim.resource_id,
                )
        if state != "completed":
            return {
                **result,
                "status": {"failed": "failed", "pending_review": "review_required"}.get(
                    state, "running"
                ),
            }
        issued = await self._idempotency.get_idempotency(
            self._scope(context, index_version, "issue"),
            reference["checksum"],
        )
        if issued and issued.response_payload:
            return {
                **result,
                "status": "issued",
                "acceptance_reference": issued.response_payload["acceptance_reference"],
            }
        return {**result, "status": "awaiting_issue_check"}

    async def status(
        self,
        context: TrustedTenantContext,
        index_version: str,
        reference: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        index = await self._index(context, index_version)
        if reference is None:
            latest = await self._idempotency.list_idempotency(
                self._scope(context, index_version, "preview"),
                limit=1,
            )
            if not latest:
                return {"status": "idle", "fields": self._fields(), "checks": []}
            reference = latest[0].response_payload["preview_reference"]
        payload = await self._load(context, index_version, reference)
        result = {
            **payload,
            "fields": self._fields(),
            "preview_reference": reference,
            "run_id": None,
            "acceptance_reference": None,
            "failure_code": None,
            "trace_id": context.trace_id,
        }
        try:
            await self._verify_status(context, payload)
        except ResourceConflictError:
            return {**result, "status": "blocked", "failure_code": "snapshot_changed"}
        claim = await self._idempotency.get_idempotency(
            self._scope(context, index_version, "run"),
            reference["checksum"],
        )
        if claim is None:
            return result
        result["run_id"] = claim.resource_id
        run = await self._queries.get_run(claim.resource_id, context.tenant_id)
        if run is None:
            return {**result, "status": "ready", "failure_code": "enqueue_incomplete"}
        result["run_status"] = run.status.value
        summary = await self._model_calls.summarize(
            context.tenant_id,
            since=run.created_at.replace(tzinfo=UTC),
            until=datetime.now(UTC),
            source_type=None,
            source_id=None,
            run_id=claim.resource_id,
            batch_id=None,
            model_version=None,
            outcome=None,
        )
        result["send_count"] = sum(int(item["attempt_count"]) for item in summary)
        if run.status.value == "failed":
            result.update(saved_vision_failure_details(getattr(run, "failure_message", None)))
            recovery = None
            recovery_error = None
            if not index.is_active and int(
                payload.get("attempt_number", 1)
            ) < validation_attempt_limit(payload):
                try:
                    recovery = await recovery_plan(
                        artifacts=self._artifacts,
                        queue=self._retry_queue,
                        codec=self._codec,
                        tenant_id=context.tenant_id,
                        document_id=run.identity.document_id,
                        run_id=claim.resource_id,
                        prior=payload,
                        reference=reference,
                    )
                except ResourceConflictError:
                    recovery_error = "saved_stage_evidence_invalid"
            new_attempt_allowed = (
                not index.is_active
                and int(payload.get("attempt_number", 1)) < validation_attempt_limit(payload)
                and self._retry_queue is not None
                and (
                    recovery is not None
                    or (
                        recovery_error is None
                        and await self._retry_queue.failed_transient_execution(
                            context.tenant_id, claim.resource_id
                        )
                    )
                )
            )
            snapshot = (
                await self._retry_queue.failed_start(context.tenant_id, claim.resource_id)
                if self._retry_queue is not None and result["send_count"] == 0
                else None
            )
            operation = self._scope(
                context, index_version, "retry", snapshot_checksum=reference["checksum"]
            )
            attempts = await self._idempotency.list_idempotency(operation, limit=4)
            exhausted = (
                len([entry for entry in attempts if entry.status is IdempotencyStatus.COMPLETED])
                >= 3
            )
            return {
                **result,
                "status": "failed",
                "failure_code": "validation_run_failed",
                "recovery": recovery,
                "recovery_block_reason": recovery_error,
                "new_attempt_allowed": new_attempt_allowed,
                "retry_allowed": snapshot is not None and not exhausted and not index.is_active,
                "retry_token": self._retry_token(snapshot) if snapshot is not None else None,
                "retry_block_reason": (
                    "retry_limit_exhausted"
                    if exhausted
                    else "existing_execution_evidence"
                    if snapshot is None
                    else "index_active"
                    if index.is_active
                    else None
                ),
                "retry_failure_code": snapshot.error_code if snapshot else None,
            }
        if run.status.value == "pending_review":
            return {**result, "status": "review_required"}
        if run.status.value != "completed":
            return {**result, "status": "running"}
        try:
            issued = await self._idempotency.get_idempotency(
                self._scope(context, index_version, "issue"),
                reference["checksum"],
            )
            if issued and issued.response_payload:
                acceptance = issued.response_payload["acceptance_reference"]
                await self._accuracy.require_record(
                    context.tenant_id, acceptance, self.validation_kind, index_version=index_version
                )
                return {
                    **result,
                    "status": "active" if index.is_active else "issued",
                    "acceptance_reference": acceptance,
                }
            await self._assess(context, index_version, payload, claim.resource_id, persist=False)
        except ResourceConflictError as exc:
            code = "accuracy_gate_failed"
            message = str(exc)
            if "stage" in message.lower() and (
                "missing" in message.lower() or "unavailable" in message.lower()
            ):
                code = "stage_evidence_missing"
            elif "regressed" in message.lower():
                code = "target_or_baseline_regressed"
            elif "automatic target missing" in message.lower():
                code = "target_not_automatic"
            elif "no actual memory application" in message.lower():
                code = "memory_application_missing"
            elif "ocr evidence unavailable" in message.lower():
                code = "ocr_evidence_unavailable"
            elif "changed" in message.lower() or "mismatch" in message.lower():
                code = "validation_evidence_changed"
            if message.startswith("Accuracy publication wrong automatic field: "):
                field = message.rsplit(": ", 1)[-1]
                if field in InvoiceExtraction.model_fields:
                    code = f"wrong_automatic_field.{field}"
            return {**result, "status": "acceptance_failed", "failure_code": code}
        return {**result, "status": "ready_to_issue"}

    async def _assess(
        self,
        context: TrustedTenantContext,
        index_version: str,
        payload: dict[str, Any],
        run_id: str,
        *,
        persist: bool,
    ) -> dict[str, str]:
        return await self._accuracy.issue(
            context,
            run_id=run_id,
            gold_document_id=payload["gold"]["document_id"],
            targets=tuple(payload["targets"]),
            kind=self.validation_kind,
            gold_service=self._gold,
            validator=self._validator,
            codec=self._codec,
            expected_semantic_index_version=(
                index_version if self.validation_kind == "catalog" else None
            ),
            persist=persist,
        )

    async def issue(
        self,
        context: TrustedTenantContext,
        index_version: str,
        *,
        run_id: str,
        gold_document_id: str,
        targets: tuple[str, ...],
    ) -> dict[str, str]:
        await self._index(context, index_version)
        run = await self._queries.get_run(run_id, context.tenant_id)
        if run is None:
            raise ResourceNotFoundError("Accuracy validation Run was not found")
        snapshot = await self._artifacts.load_run_binding(
            context.tenant_id,
            run.identity.document_id,
            run_id,
        )
        reference = (snapshot or {}).get("binding", {}).get("validation_preview_reference")
        if self.validation_kind == "memory" and (
            (snapshot or {}).get("binding", {}).get(self.marker_key) != self.validation_version
            or (snapshot or {}).get("binding", {}).get(self.binding_index_key) != index_version
        ):
            raise ResourceConflictError("Memory validation Run binding mismatch")
        if reference is None:
            return await self._accuracy.issue(
                context,
                run_id=run_id,
                gold_document_id=gold_document_id,
                targets=targets,
                kind="catalog",
                gold_service=self._gold,
                validator=self._validator,
                codec=self._codec,
                expected_semantic_index_version=index_version,
            )
        payload = await self._load(context, index_version, reference)
        if (
            gold_document_id != payload["gold"]["document_id"]
            or set(targets) != set(payload["targets"])
            or len(targets) != len(set(targets))
        ):
            raise ResourceConflictError("Catalog validation targets or Gold changed")
        await self._verify(context, payload)
        acceptance = await self._assess(context, index_version, payload, run_id, persist=True)
        operation, checksum = self._scope(context, index_version, "issue"), reference["checksum"]
        await self._idempotency.claim_idempotency(
            operation,
            checksum,
            checksum,
            acceptance["object_id"],
        )
        await self._record_audit(
            context, index_version, run_id, "准确性验收通过并签发", checksum, self.issue_action
        )
        await self._idempotency.complete_idempotency(
            operation, checksum, checksum, {"acceptance_reference": acceptance}
        )
        return acceptance
