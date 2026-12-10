"""PostgreSQL queue for invoice workflow execution."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_hex
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import Engine, and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.errors import (
    IdempotencyConflictError,
    ResourceConflictError,
    ResourceNotFoundError,
    WorkflowPersistenceError,
)
from invoice_intelligence.application.ports.business_persistence import ExtractionRunRecord
from invoice_intelligence.application.ports.extraction_queue import (
    CompletedPatternExecution,
    ExtractionWorkLease,
    FailedExtractionStart,
    FailedPostprocessingExecution,
)
from invoice_intelligence.domain.review_tasks import ReviewTaskStatus
from invoice_intelligence.domain.workflow import (
    HumanCorrection,
    ValidationRoute,
    WorkflowIdentity,
    WorkflowStatus,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_catalog_runtime import (
    require_admission,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    ExtractionResultRow,
    ExtractionRunRow,
    ExtractionWorkItemRow,
    ModelCallEventRow,
    ReviewTaskRow,
)
from invoice_intelligence.workflow.state import (
    human_correction_from_state,
    human_correction_to_state,
)


class SQLAlchemyExtractionQueueRepository:
    async def latest_work_status(self, tenant_id: str, run_id: str) -> str | None:
        def read() -> str | None:
            with self._sessions() as session:
                return session.scalar(
                    select(ExtractionWorkItemRow.status)
                    .where(ExtractionWorkItemRow.tenant_id == tenant_id,
                           ExtractionWorkItemRow.run_id == run_id)
                    .order_by(ExtractionWorkItemRow.created_at.desc(),
                              ExtractionWorkItemRow.task_id.desc()).limit(1)
                )

        return await asyncio.to_thread(read)

    async def completed_pattern_execution(
        self,
        tenant_id: str,
        run_id: str,
    ) -> CompletedPatternExecution | None:
        return await asyncio.to_thread(self._completed_pattern_execution_sync, tenant_id, run_id)

    def _completed_pattern_execution_sync(
        self,
        tenant_id: str,
        run_id: str,
    ) -> CompletedPatternExecution | None:
        with self._sessions() as session:
            run = session.scalar(
                select(ExtractionRunRow).where(
                    ExtractionRunRow.tenant_id == tenant_id,
                    ExtractionRunRow.run_id == run_id,
                    ExtractionRunRow.status == WorkflowStatus.COMPLETED.value,
                )
            )
            tasks = list(
                session.scalars(
                    select(ExtractionWorkItemRow).where(
                        ExtractionWorkItemRow.tenant_id == tenant_id,
                        ExtractionWorkItemRow.run_id == run_id,
                    )
                )
            )
            calls = list(
                session.scalars(
                    select(ModelCallEventRow)
                    .where(
                        ModelCallEventRow.tenant_id == tenant_id,
                        ModelCallEventRow.run_id == run_id,
                        ModelCallEventRow.operation != "request_budget",
                    )
                    .order_by(ModelCallEventRow.event_id)
                )
            )
            if (
                run is None
                or len(tasks) != 1
                or tasks[0].kind != "start"
                or tasks[0].status != "done"
                or tasks[0].claim_token is not None
                or tasks[0].lease_expires_at is not None
                or not calls
                or len(calls) > 3
                or any(
                    c.operation != "field_pattern_batch_matching" or c.outcome != "success"
                    for c in calls
                )
                or not session.scalar(
                    select(ExtractionResultRow.run_id)
                    .where(
                        ExtractionResultRow.run_id == run_id,
                    )
                    .limit(1)
                )
                or session.scalar(
                    select(ReviewTaskRow.review_id)
                    .where(
                        ReviewTaskRow.tenant_id == tenant_id,
                        ReviewTaskRow.run_id == run_id,
                    )
                    .limit(1)
                )
            ):
                return None
            facts = {
                "run_id": run_id,
                "run_updated_at": run.updated_at.isoformat(),
                "task_id": tasks[0].task_id,
                "task_updated_at": tasks[0].updated_at.isoformat(),
                "attempt_count": tasks[0].attempt_count,
                "calls": [
                    (
                        c.event_id,
                        c.operation,
                        c.outcome,
                        c.attempt_number,
                        c.execution_id,
                        c.call_number,
                    )
                    for c in calls
                ],
            }
            return CompletedPatternExecution(
                run_id,
                sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest(),
            )

    async def failed_postprocessing_execution(
        self,
        tenant_id: str,
        run_id: str,
    ) -> FailedPostprocessingExecution | None:
        return await asyncio.to_thread(
            self._failed_postprocessing_execution_sync, tenant_id, run_id
        )

    def _failed_postprocessing_execution_sync(
        self,
        tenant_id: str,
        run_id: str,
    ) -> FailedPostprocessingExecution | None:
        with self._sessions() as session:
            run = session.scalar(
                select(ExtractionRunRow).where(
                    ExtractionRunRow.tenant_id == tenant_id,
                    ExtractionRunRow.run_id == run_id,
                    ExtractionRunRow.status == WorkflowStatus.FAILED.value,
                )
            )
            tasks = list(
                session.scalars(
                    select(ExtractionWorkItemRow).where(
                        ExtractionWorkItemRow.tenant_id == tenant_id,
                        ExtractionWorkItemRow.run_id == run_id,
                    )
                )
            )
            calls = list(
                session.scalars(
                    select(ModelCallEventRow)
                    .where(
                        ModelCallEventRow.tenant_id == tenant_id,
                        ModelCallEventRow.run_id == run_id,
                        ModelCallEventRow.operation != "request_budget",
                    )
                    .order_by(ModelCallEventRow.event_id)
                )
            )
            local_failure = bool(
                run is not None
                and run.failure_message == "extract_invoice failed: ValueError"
                and len(calls) == 2
                and all(call.outcome == "success" for call in calls)
                and {call.operation for call in calls}
                == {
                    "vision_extraction",
                    "field_pattern_batch_matching",
                }
            )
            text_failure = bool(
                run is not None
                and run.failure_message == "extract_invoice failed: QwenRemoteRequestError"
                and len(calls) == 2
                and {(call.operation, call.outcome) for call in calls}
                == {
                    ("vision_extraction", "success"),
                    ("field_pattern_batch_matching", "request_error"),
                }
                and len({(call.execution_id, call.source_id) for call in calls}) == 1
                and all(call.attempt_number == 1 for call in calls)
                and len({call.call_number for call in calls}) == 2
            )
            retrieval_failure = bool(
                run is not None
                and run.failure_message == "retrieve_correction_context failed: ValueError"
                and len(calls) == 1
                and calls[0].operation == "vision_extraction"
                and calls[0].outcome == "success"
                and calls[0].attempt_number == 1
                and calls[0].call_number == 1
            )
            recovered_text_failure = bool(
                run is not None
                and run.failure_message == "extract_invoice failed: QwenRemoteRequestError"
                and len(calls) == 1
                and calls[0].operation == "field_pattern_batch_matching"
                and calls[0].outcome == "request_error"
                and calls[0].attempt_number == 1
                and calls[0].call_number == 1
            )
            transient_text_failure = bool(
                run is not None
                and run.failure_message == "extract_invoice failed: QwenRemoteUnavailableError"
                and len(calls) == 2
                and {(call.operation, call.outcome) for call in calls}
                == {
                    ("vision_extraction", "success"),
                    ("field_pattern_batch_matching", "transient_error"),
                }
                and len({(call.execution_id, call.source_id) for call in calls}) == 1
                and all(call.attempt_number == 1 for call in calls)
                and len({call.call_number for call in calls}) == 2
            )
            if (
                run is None
                or not (
                    local_failure
                    or text_failure
                    or retrieval_failure
                    or recovered_text_failure
                    or transient_text_failure
                )
                or len(tasks) != 1
                or tasks[0].kind != "start"
                or tasks[0].status not in {"failed", "done"}
                or tasks[0].claim_token is not None
                or tasks[0].lease_expires_at is not None
                or session.scalar(
                    select(ExtractionResultRow.run_id)
                    .where(
                        ExtractionResultRow.run_id == run_id,
                    )
                    .limit(1)
                )
                or session.scalar(
                    select(ReviewTaskRow.review_id)
                    .where(
                        ReviewTaskRow.tenant_id == tenant_id,
                        ReviewTaskRow.run_id == run_id,
                    )
                    .limit(1)
                )
            ):
                return None
            facts = {
                "run_id": run_id,
                "run_updated_at": run.updated_at.isoformat(),
                "task_id": tasks[0].task_id,
                "task_updated_at": tasks[0].updated_at.isoformat(),
                "attempt_count": tasks[0].attempt_count,
                "calls": [
                    (
                        c.event_id,
                        c.operation,
                        c.outcome,
                        c.attempt_number,
                        c.execution_id,
                        c.call_number,
                    )
                    for c in calls
                ],
            }
            if (
                text_failure
                or retrieval_failure
                or recovered_text_failure
                or transient_text_failure
            ):
                facts["failure_message"] = run.failure_message
            return FailedPostprocessingExecution(
                run_id,
                sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest(),
                (
                    "saved_visual_text_transient_failure"
                    if transient_text_failure
                    else "reused_visual_text_request_failure"
                    if recovered_text_failure
                    else "saved_visual_retrieval_failure"
                    if retrieval_failure
                    else "saved_visual_text_request_failure"
                    if text_failure
                    else "local_postprocessing_failure"
                ),
            )

    async def failed_transient_execution(self, tenant_id: str, run_id: str) -> bool:
        if await asyncio.to_thread(self._failed_transient_execution_sync, tenant_id, run_id):
            return True
        evidence = await self.failed_postprocessing_execution(tenant_id, run_id)
        return (
            evidence is not None and evidence.reason_code == "saved_visual_text_transient_failure"
        )

    def _failed_transient_execution_sync(self, tenant_id: str, run_id: str) -> bool:
        return self._failed_remote_execution_sync(tenant_id, run_id, access_failure=False)

    async def failed_access_execution(self, tenant_id: str, run_id: str) -> bool:
        return await asyncio.to_thread(
            self._failed_remote_execution_sync,
            tenant_id,
            run_id,
            access_failure=True,
        )

    def _failed_remote_execution_sync(
        self,
        tenant_id: str,
        run_id: str,
        *,
        access_failure: bool,
    ) -> bool:
        with self._sessions() as session:
            run = session.scalar(
                select(ExtractionRunRow).where(
                    ExtractionRunRow.tenant_id == tenant_id,
                    ExtractionRunRow.run_id == run_id,
                    ExtractionRunRow.status == WorkflowStatus.FAILED.value,
                )
            )
            tasks = list(
                session.scalars(
                    select(ExtractionWorkItemRow).where(
                        ExtractionWorkItemRow.tenant_id == tenant_id,
                        ExtractionWorkItemRow.run_id == run_id,
                    )
                )
            )
            calls = list(
                session.scalars(
                    select(ModelCallEventRow).where(
                        ModelCallEventRow.tenant_id == tenant_id,
                        ModelCallEventRow.run_id == run_id,
                        ModelCallEventRow.operation != "request_budget",
                    )
                )
            )
            if (
                run is None
                or len(tasks) != 1
                or tasks[0].kind != "start"
                or tasks[0].status not in {"failed", "done"}
                or tasks[0].claim_token is not None
                or tasks[0].lease_expires_at is not None
                or access_failure
                and (
                    "[vision.remote.access_denied]" not in (run.failure_message or "")
                    or len(calls) != 1
                )
                or not calls
                or any(
                    call.outcome != ("access_error" if access_failure else "transient_error")
                    or call.operation != "vision_extraction"
                    for call in calls
                )
                or len({(call.execution_id, call.call_number, call.source_id) for call in calls})
                != 1
                or {call.attempt_number for call in calls} != set(range(1, len(calls) + 1))
            ):
                return False
            return not (
                session.scalar(
                    select(ExtractionResultRow.run_id)
                    .where(
                        ExtractionResultRow.run_id == run_id,
                    )
                    .limit(1)
                )
                or session.scalar(
                    select(ReviewTaskRow.review_id)
                    .where(
                        ReviewTaskRow.tenant_id == tenant_id,
                        ReviewTaskRow.run_id == run_id,
                    )
                    .limit(1)
                )
            )

    async def failed_start(self, tenant_id: str, run_id: str) -> FailedExtractionStart | None:
        return await asyncio.to_thread(self._failed_start_sync, tenant_id, run_id)

    def _failed_start_sync(self, tenant_id: str, run_id: str) -> FailedExtractionStart | None:
        with self._sessions() as session:
            run = session.scalar(
                select(ExtractionRunRow).where(
                    ExtractionRunRow.tenant_id == tenant_id,
                    ExtractionRunRow.run_id == run_id,
                    ExtractionRunRow.status == WorkflowStatus.FAILED.value,
                )
            )
            tasks = list(
                session.scalars(
                    select(ExtractionWorkItemRow).where(
                        ExtractionWorkItemRow.tenant_id == tenant_id,
                        ExtractionWorkItemRow.run_id == run_id,
                        ExtractionWorkItemRow.kind == "start",
                        ExtractionWorkItemRow.status == "failed",
                    )
                )
            )
            if (
                run is None
                or len(tasks) != 1
                or not self._retry_without_outputs(session, tenant_id, run_id)
            ):
                return None
            task = tasks[0]
            if task.claim_token is not None or task.lease_expires_at is not None:
                return None
            return FailedExtractionStart(
                task.task_id,
                run_id,
                task.attempt_count,
                task.last_error_code,
                task.updated_at.replace(tzinfo=UTC),
            )

    @staticmethod
    def _retry_without_outputs(session: Session, tenant_id: str, run_id: str) -> bool:
        return not (
            session.scalar(
                select(ModelCallEventRow.event_id)
                .where(
                    ModelCallEventRow.tenant_id == tenant_id,
                    ModelCallEventRow.run_id == run_id,
                    ModelCallEventRow.attempt_number > 0,
                )
                .limit(1)
            )
            or session.scalar(
                select(ExtractionResultRow.run_id)
                .join(
                    ExtractionRunRow,
                    ExtractionRunRow.run_id == ExtractionResultRow.run_id,
                )
                .where(
                    ExtractionRunRow.tenant_id == tenant_id,
                    ExtractionResultRow.run_id == run_id,
                )
                .limit(1)
            )
            or session.scalar(
                select(ReviewTaskRow.review_id)
                .where(
                    ReviewTaskRow.tenant_id == tenant_id,
                    ReviewTaskRow.run_id == run_id,
                )
                .limit(1)
            )
        )

    async def requeue_failed_start(
        self,
        tenant_id: str,
        snapshot: FailedExtractionStart,
        *,
        trace_id: str | None,
    ) -> bool:
        return await asyncio.to_thread(
            self._requeue_failed_start_sync, tenant_id, snapshot, trace_id
        )

    def _requeue_failed_start_sync(
        self,
        tenant_id: str,
        snapshot: FailedExtractionStart,
        trace_id: str | None,
    ) -> bool:
        with self._sessions.begin() as session:
            run = session.scalar(
                select(ExtractionRunRow)
                .where(
                    ExtractionRunRow.tenant_id == tenant_id,
                    ExtractionRunRow.run_id == snapshot.run_id,
                )
                .with_for_update()
            )
            if (
                run is None
                or run.status != WorkflowStatus.FAILED.value
                or not self._retry_without_outputs(session, tenant_id, snapshot.run_id)
            ):
                return False
            require_admission(session, tenant_id)
            now = datetime.now(UTC)
            changed = session.execute(
                update(ExtractionWorkItemRow)
                .where(
                    ExtractionWorkItemRow.tenant_id == tenant_id,
                    ExtractionWorkItemRow.task_id == snapshot.task_id,
                    ExtractionWorkItemRow.run_id == snapshot.run_id,
                    ExtractionWorkItemRow.kind == "start",
                    ExtractionWorkItemRow.status == "failed",
                    ExtractionWorkItemRow.attempt_count == snapshot.attempt_count,
                    ExtractionWorkItemRow.updated_at == snapshot.updated_at,
                    ExtractionWorkItemRow.claim_token.is_(None),
                    ExtractionWorkItemRow.lease_expires_at.is_(None),
                )
                .values(
                    status="pending",
                    next_attempt_at=None,
                    worker_id=None,
                    trace_id=trace_id,
                    updated_at=now,
                )
            )
            if changed.rowcount != 1:
                return False
            run.status = WorkflowStatus.RECEIVED.value
            run.updated_at = now
            return True

    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

    async def enqueue_start(
        self,
        identity: WorkflowIdentity,
        tenant_id: str,
        *,
        idempotency_hash: str | None,
        request_hash: str,
        trace_id: str | None,
        actor_id: str | None = None,
    ) -> ExtractionRunRecord:
        return await asyncio.to_thread(
            self._enqueue_start_sync,
            identity,
            tenant_id,
            idempotency_hash,
            request_hash,
            trace_id,
            actor_id,
        )

    def _enqueue_start_sync(
        self,
        identity: WorkflowIdentity,
        tenant_id: str,
        idempotency_hash: str | None,
        request_hash: str,
        trace_id: str | None,
        actor_id: str | None,
    ) -> ExtractionRunRecord:
        try:
            with self._sessions.begin() as session:
                if idempotency_hash is not None:
                    existing = session.scalar(
                        select(ExtractionWorkItemRow).where(
                            ExtractionWorkItemRow.tenant_id == tenant_id,
                            ExtractionWorkItemRow.kind == "start",
                            ExtractionWorkItemRow.idempotency_hash == idempotency_hash,
                        )
                    )
                    if existing is not None:
                        if existing.request_hash != request_hash:
                            raise IdempotencyConflictError(
                                "Extraction key belongs to another request"
                            )
                        run = session.get(ExtractionRunRow, existing.run_id)
                        if run is None:
                            raise WorkflowPersistenceError("Queued extraction run is missing")
                        if actor_id is not None and run.created_by != actor_id:
                            raise IdempotencyConflictError(
                                "Extraction key belongs to another actor"
                            )
                        return self._run_record(run)
                require_admission(session, tenant_id)
                document = session.scalar(
                    select(DocumentRow).where(
                        DocumentRow.document_id == identity.document_id,
                        DocumentRow.tenant_id == tenant_id,
                    )
                )
                if document is None:
                    raise ResourceNotFoundError("Document was not found")
                now = datetime.now(UTC)
                run = ExtractionRunRow(
                    run_id=identity.run_id,
                    tenant_id=tenant_id,
                    created_by=actor_id,
                    thread_id=identity.thread_id,
                    document_id=identity.document_id,
                    status=WorkflowStatus.RECEIVED.value,
                    validation_route=None,
                    failure_message=None,
                    created_at=now,
                    updated_at=now,
                )
                session.add(run)
                session.add(
                    ExtractionWorkItemRow(
                        task_id=f"extract_{uuid4().hex}",
                        run_id=identity.run_id,
                        tenant_id=tenant_id,
                        kind="start",
                        status="pending",
                        correction_json=None,
                        idempotency_hash=idempotency_hash,
                        request_hash=request_hash,
                        trace_id=trace_id,
                        checkpoint_id=None,
                        worker_id=None,
                        claim_token=None,
                        lease_expires_at=None,
                        attempt_count=0,
                        next_attempt_at=None,
                        last_error_code=None,
                        created_at=now,
                        updated_at=now,
                    )
                )
                return self._run_record(run)
        except IntegrityError as exc:
            if idempotency_hash is not None:
                with self._sessions() as session:
                    existing = session.scalar(
                        select(ExtractionWorkItemRow).where(
                            ExtractionWorkItemRow.tenant_id == tenant_id,
                            ExtractionWorkItemRow.kind == "start",
                            ExtractionWorkItemRow.idempotency_hash == idempotency_hash,
                        )
                    )
                    if existing is not None:
                        if existing.request_hash != request_hash:
                            raise IdempotencyConflictError(
                                "Extraction key belongs to another request"
                            ) from exc
                        run = session.get(ExtractionRunRow, existing.run_id)
                        if run is not None:
                            if actor_id is not None and run.created_by != actor_id:
                                raise IdempotencyConflictError(
                                    "Extraction key belongs to another actor"
                                ) from exc
                            return self._run_record(run)
            raise WorkflowPersistenceError("Unable to enqueue extraction") from exc
        except SQLAlchemyError as exc:
            raise WorkflowPersistenceError("Unable to enqueue extraction") from exc

    async def enqueue_resume(
        self,
        identity: WorkflowIdentity,
        tenant_id: str,
        correction: HumanCorrection,
        *,
        idempotency_hash: str,
        request_hash: str,
        trace_id: str | None,
        checkpoint_id: str,
        review_id: str,
        expected_revision: int,
        lease_token: str,
    ) -> ExtractionRunRecord:
        return await asyncio.to_thread(
            self._enqueue_resume_sync,
            identity,
            tenant_id,
            correction,
            idempotency_hash,
            request_hash,
            trace_id,
            checkpoint_id,
            review_id,
            expected_revision,
            lease_token,
        )

    async def has_resume(
        self,
        run_id: str,
        tenant_id: str,
        *,
        idempotency_hash: str,
        request_hash: str,
    ) -> bool:
        return await asyncio.to_thread(
            self._has_resume_sync, run_id, tenant_id, idempotency_hash, request_hash
        )

    def _has_resume_sync(
        self,
        run_id: str,
        tenant_id: str,
        idempotency_hash: str,
        request_hash: str,
    ) -> bool:
        try:
            with self._sessions() as session:
                existing = session.scalar(
                    select(ExtractionWorkItemRow).where(
                        ExtractionWorkItemRow.tenant_id == tenant_id,
                        ExtractionWorkItemRow.kind == "resume",
                        ExtractionWorkItemRow.idempotency_hash == idempotency_hash,
                    )
                )
                if existing is None:
                    return False
                if existing.status == "failed":
                    return False
                if existing.run_id != run_id or existing.request_hash != request_hash:
                    raise ResourceConflictError("Review decision was already submitted")
                return True
        except SQLAlchemyError as exc:
            raise WorkflowPersistenceError("Unable to read queued review") from exc

    def _enqueue_resume_sync(
        self,
        identity: WorkflowIdentity,
        tenant_id: str,
        correction: HumanCorrection,
        idempotency_hash: str,
        request_hash: str,
        trace_id: str | None,
        checkpoint_id: str,
        review_id: str,
        expected_revision: int,
        lease_token: str,
    ) -> ExtractionRunRecord:
        try:
            with self._sessions.begin() as session:
                run = session.scalar(
                    select(ExtractionRunRow)
                    .where(
                        ExtractionRunRow.run_id == identity.run_id,
                        ExtractionRunRow.tenant_id == tenant_id,
                    )
                    .with_for_update()
                )
                if run is None:
                    raise ResourceNotFoundError("Extraction run was not found")
                review = session.scalar(
                    select(ReviewTaskRow)
                    .where(
                        ReviewTaskRow.review_id == review_id,
                        ReviewTaskRow.run_id == identity.run_id,
                        ReviewTaskRow.tenant_id == tenant_id,
                    )
                    .with_for_update()
                )
                if review is None:
                    raise ResourceNotFoundError("Review task was not found")
                existing = session.scalar(
                    select(ExtractionWorkItemRow).where(
                        ExtractionWorkItemRow.tenant_id == tenant_id,
                        ExtractionWorkItemRow.kind == "resume",
                        ExtractionWorkItemRow.idempotency_hash == idempotency_hash,
                    )
                )
                if existing is not None:
                    if existing.run_id != identity.run_id or existing.request_hash != request_hash:
                        raise ResourceConflictError("Review decision was already submitted")
                    if existing.status != "failed":
                        return self._run_record(run)
                    if run.status != WorkflowStatus.PENDING_REVIEW.value:
                        raise ResourceConflictError("Review cannot be retried in current run state")
                    require_admission(session, tenant_id)
                    existing.status = "pending"
                    existing.attempt_count = 0
                    existing.next_attempt_at = None
                    existing.last_error_code = None
                    existing.updated_at = datetime.now(UTC)
                    run.status = WorkflowStatus.PROCESSING.value
                    run.updated_at = existing.updated_at
                    return self._run_record(run)
                if run.status != WorkflowStatus.PENDING_REVIEW.value:
                    raise ResourceConflictError("Extraction run is not pending human review")
                require_admission(session, tenant_id)
                now = datetime.now(UTC)
                if (
                    review.revision != expected_revision
                    or review.status != ReviewTaskStatus.CLAIMED.value
                    or review.assigned_reviewer_id != correction.reviewer_id
                    or review.lease_token != lease_token
                    or review.lease_expires_at is None
                    or review.lease_expires_at <= now
                ):
                    raise ResourceConflictError("Review task lease changed")
                active = session.scalar(
                    select(ExtractionWorkItemRow.task_id).where(
                        ExtractionWorkItemRow.run_id == identity.run_id,
                        ExtractionWorkItemRow.kind == "resume",
                        ExtractionWorkItemRow.status.in_(("pending", "leased")),
                    )
                )
                if active is not None:
                    raise ResourceConflictError("Review decision is already processing")
                run.status = WorkflowStatus.PROCESSING.value
                run.updated_at = now
                session.add(
                    ExtractionWorkItemRow(
                        task_id=f"review_{uuid4().hex}",
                        run_id=identity.run_id,
                        tenant_id=tenant_id,
                        kind="resume",
                        status="pending",
                        correction_json=human_correction_to_state(correction),
                        idempotency_hash=idempotency_hash,
                        request_hash=request_hash,
                        trace_id=trace_id,
                        checkpoint_id=checkpoint_id,
                        worker_id=None,
                        claim_token=None,
                        lease_expires_at=None,
                        attempt_count=0,
                        next_attempt_at=None,
                        last_error_code=None,
                        created_at=now,
                        updated_at=now,
                    )
                )
                return self._run_record(run)
        except IntegrityError as exc:
            with self._sessions() as session:
                existing = session.scalar(
                    select(ExtractionWorkItemRow).where(
                        ExtractionWorkItemRow.tenant_id == tenant_id,
                        ExtractionWorkItemRow.kind == "resume",
                        ExtractionWorkItemRow.idempotency_hash == idempotency_hash,
                    )
                )
                if (
                    existing is not None
                    and existing.run_id == identity.run_id
                    and existing.request_hash == request_hash
                    and existing.status != "failed"
                ):
                    run = session.get(ExtractionRunRow, identity.run_id)
                    if run is not None and run.tenant_id == tenant_id:
                        return self._run_record(run)
            raise ResourceConflictError("Review decision was already submitted") from exc
        except SQLAlchemyError as exc:
            raise WorkflowPersistenceError("Unable to enqueue review resume") from exc

    async def claim(self, worker_id: str, lease_seconds: int) -> ExtractionWorkLease | None:
        return await asyncio.to_thread(self._claim_sync, worker_id, lease_seconds)

    def _claim_sync(self, worker_id: str, lease_seconds: int) -> ExtractionWorkLease | None:
        try:
            with self._sessions.begin() as session:
                now = datetime.now(UTC)
                row = session.scalar(
                    select(ExtractionWorkItemRow)
                    .where(
                        or_(
                            and_(
                                ExtractionWorkItemRow.status == "pending",
                                or_(
                                    ExtractionWorkItemRow.next_attempt_at.is_(None),
                                    ExtractionWorkItemRow.next_attempt_at <= now,
                                ),
                            ),
                            and_(
                                ExtractionWorkItemRow.status == "leased",
                                ExtractionWorkItemRow.lease_expires_at <= now,
                            ),
                        )
                    )
                    .order_by(ExtractionWorkItemRow.created_at, ExtractionWorkItemRow.task_id)
                    .with_for_update(skip_locked=True)
                    .limit(1)
                )
                if row is None:
                    return None
                run = session.get(ExtractionRunRow, row.run_id)
                if run is None or run.tenant_id != row.tenant_id:
                    raise WorkflowPersistenceError("Queued run ownership is invalid")
                row.status = "leased"
                row.worker_id = worker_id
                row.claim_token = token_hex(32)
                row.lease_expires_at = now + timedelta(seconds=lease_seconds)
                row.attempt_count += 1
                row.updated_at = now
                correction = (
                    human_correction_from_state(row.correction_json)
                    if row.correction_json is not None
                    else None
                )
                return ExtractionWorkLease(
                    task_id=row.task_id,
                    identity=WorkflowIdentity(
                        thread_id=run.thread_id, run_id=run.run_id, document_id=run.document_id
                    ),
                    tenant_id=row.tenant_id,
                    kind=row.kind,
                    correction=correction,
                    trace_id=row.trace_id,
                    checkpoint_id=row.checkpoint_id,
                    claim_token=row.claim_token,
                    lease_expires_at=row.lease_expires_at,
                    attempt_count=row.attempt_count,
                )
        except SQLAlchemyError as exc:
            raise WorkflowPersistenceError("Unable to claim extraction work") from exc

    async def renew(self, lease: ExtractionWorkLease, lease_seconds: int) -> bool:
        return await asyncio.to_thread(
            self._update_lease_sync, lease, "renew", lease_seconds, None, 0
        )

    async def finish(self, lease: ExtractionWorkLease) -> bool:
        return await asyncio.to_thread(self._update_lease_sync, lease, "finish", 0, None, 0)

    async def retry(
        self,
        lease: ExtractionWorkLease,
        *,
        error_code: str,
        max_attempts: int,
        delay_seconds: int,
    ) -> bool:
        return await asyncio.to_thread(
            self._update_lease_sync, lease, "retry", max_attempts, error_code, delay_seconds
        )

    def _update_lease_sync(
        self,
        lease: ExtractionWorkLease,
        action: str,
        value: int,
        error_code: str | None,
        delay_seconds: int,
    ) -> bool:
        try:
            with self._sessions.begin() as session:
                now = datetime.now(UTC)
                values: dict[str, object] = {"updated_at": now}
                if action == "renew":
                    values["lease_expires_at"] = now + timedelta(seconds=value)
                elif action == "finish":
                    values.update(
                        status="done", worker_id=None, claim_token=None, lease_expires_at=None
                    )
                else:
                    exhausted = lease.attempt_count >= value
                    values.update(
                        status="failed" if exhausted else "pending",
                        worker_id=None,
                        claim_token=None,
                        lease_expires_at=None,
                        next_attempt_at=(
                            None if exhausted else now + timedelta(seconds=delay_seconds)
                        ),
                        last_error_code=error_code,
                    )
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(ExtractionWorkItemRow)
                        .where(
                            ExtractionWorkItemRow.task_id == lease.task_id,
                            ExtractionWorkItemRow.tenant_id == lease.tenant_id,
                            ExtractionWorkItemRow.status == "leased",
                            ExtractionWorkItemRow.claim_token == lease.claim_token,
                            ExtractionWorkItemRow.lease_expires_at > now,
                        )
                        .values(**values)
                    ),
                )
                if result.rowcount == 1 and action == "retry" and lease.attempt_count >= value:
                    run = session.get(ExtractionRunRow, lease.identity.run_id)
                    if run is not None and run.status not in {
                        WorkflowStatus.COMPLETED.value,
                        WorkflowStatus.FAILED.value,
                    }:
                        run.status = (
                            WorkflowStatus.PENDING_REVIEW.value
                            if lease.kind == "resume"
                            else WorkflowStatus.FAILED.value
                        )
                        run.failure_message = (
                            (
                                "审核内容与字段绑定规则冲突，请核对映射后重新领取并提交"
                                if error_code == "human_correction_invalid"
                                else "审核处理未完成，请重新领取后重试"
                            )
                            if lease.kind == "resume"
                            else "后台处理多次失败，请按 run_id 联系管理员"
                        )
                        run.updated_at = now
                return result.rowcount == 1
        except SQLAlchemyError as exc:
            raise WorkflowPersistenceError("Unable to update extraction work lease") from exc

    @staticmethod
    def _run_record(run: ExtractionRunRow) -> ExtractionRunRecord:
        return ExtractionRunRecord(
            identity=WorkflowIdentity(
                thread_id=run.thread_id, run_id=run.run_id, document_id=run.document_id
            ),
            status=WorkflowStatus(run.status),
            validation_route=(
                ValidationRoute(run.validation_route) if run.validation_route is not None else None
            ),
            failure_message=run.failure_message,
            created_at=run.created_at,
            updated_at=run.updated_at,
        )
