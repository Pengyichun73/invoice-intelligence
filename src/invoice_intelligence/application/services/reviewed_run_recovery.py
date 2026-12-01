"""从可信审核事实恢复旧提交错误；不制造新审核、模型请求或记忆授权。"""

from datetime import UTC, datetime
from typing import Any

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.business_persistence import BusinessQueryRepository
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.memory import MemoryRecoveryRepository
from invoice_intelligence.application.ports.review_tasks import ReviewTaskRepository
from invoice_intelligence.application.ports.workflow import WorkflowExecutionGateway
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.isolated_extraction_binding import (
    IsolatedExtractionBindingService,
)
from invoice_intelligence.application.services.review_tasks import ReviewTaskService
from invoice_intelligence.application.services.reviewed_revalidation_contract import (
    complete_review_confirmations,
    missing_review_confirmations,
    reviewed_revalidation_allowed,
)
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


class ReviewedRunRecoveryService:
    def __init__(
        self,
        *,
        runner: WorkflowExecutionGateway,
        queries: BusinessQueryRepository,
        documents: DocumentReferenceRepository,
        recoveries: MemoryRecoveryRepository[Any],
        review_tasks: ReviewTaskService,
        task_repository: ReviewTaskRepository,
        bindings: IsolatedExtractionBindingService,
        artifacts: DocumentArtifactService,
    ) -> None:
        self._runner = runner
        self._queries = queries
        self._documents = documents
        self._recoveries = recoveries
        self._tasks = review_tasks
        self._task_repository = task_repository
        self._bindings = bindings
        self._artifacts = artifacts

    async def revalidate(
        self,
        context: TrustedTenantContext,
        run_id: str,
        *,
        expected_revision: int,
    ) -> dict[str, object]:
        if not context.permits(MemoryPermission.REBUILD_INDEX):
            raise ResourceConflictError("Review recovery operator permission required")
        run = await self._queries.get_run(run_id, context.tenant_id)
        if run is not None and run.status.value == "completed":
            return {"run_id": run_id, "status": "completed", "already_completed": True}
        if run is None or run.status.value != "pending_review":
            raise ResourceConflictError("Review recovery Run unavailable")
        document = await self._documents.get_document(run.identity.document_id, context.tenant_id)
        if document is None:
            raise ResourceConflictError("Review recovery document unavailable")
        binding = await self._bindings.load(
            context.tenant_id,
            document.document_id,
            run_id,
            document.checksum,
        )
        with isolated_binding_scope(binding):
            state = await self._runner.get_state(run.identity)
            recovery_id = state.get("memory_recovery_id")
            if not isinstance(recovery_id, str):
                raise ResourceConflictError("Review recovery durable facts missing")
            recovery = await self._recoveries.get_memory_recovery(context.tenant_id, recovery_id)
            if (
                recovery is None
                or recovery.identity != run.identity
                or recovery.document.checksum != document.checksum
                or recovery.review.reviewer_id != context.actor_id
                or not recovery.review.fields
                or (not recovery.correction_events and not complete_review_confirmations(
                    recovery.review, recovery.reviewed_result_payload,
                ) and not missing_review_confirmations(
                    recovery.review, recovery.reviewed_result_payload,
                    recovery.original_result_payload,
                ))
                or state.get("extraction") != recovery.reviewed_result_payload
            ):
                raise ResourceConflictError("Review recovery durable snapshot mismatch")
            checkpoint = await self._runner.get_pending_checkpoint_id(run.identity)
            task = await self._tasks.get_task(context, run_id)
            fields = task.request_payload.get("fields")
            if (
                task.revision != expected_revision
                or task.request_payload != state.get("review_request")
                or not isinstance(fields, list)
            ):
                raise ResourceConflictError("Review recovery task changed or has unresolved fields")
            if not fields:
                raise ResourceConflictError("Review recovery requires submission errors only")
            if not reviewed_revalidation_allowed(
                task.request_payload, recovery.reviewed_result_payload,
            ):
                raise ResourceConflictError(
                    "Review recovery has unresolved fields or document issues",
                )
            reference = await self._artifacts.store_pattern_acceptance(
                context.tenant_id,
                document.document_id,
                {
                    "version": "reviewed_run_revalidation_v1",
                    "tenant_id": context.tenant_id,
                    "run_id": run_id,
                    "recovery_id": recovery_id,
                    "checkpoint_id": checkpoint,
                    "request_revision": expected_revision,
                    "document_checksum": document.checksum,
                    "actor_id": context.actor_id,
                },
            )
            if (
                task.status.value == "claimed"
                and task.lease_expires_at is not None
                and task.lease_expires_at > datetime.now(UTC)
            ):
                await self._tasks.resume(context, run_id, expected_revision=expected_revision)
            else:
                await self._tasks.claim(context, run_id, expected_revision=expected_revision)
            result = await self._runner.revalidate_reviewed(
                run.identity,
                checkpoint,
                recovery.reviewed_result_payload,
                recovery_id,
            )
            if result.get("status") == "completed":
                await self._task_repository.mark_review_submitted(
                    context.tenant_id,
                    run_id,
                    reviewer_id=context.actor_id,
                    now=datetime.now(UTC),
                    trace_id=context.trace_id,
                )
            return {
                "run_id": run_id,
                "status": result.get("status"),
                "audit_object_id": reference[0],
                "audit_checksum": reference[1],
            }
