"""重新审核事务；历史结果和封存投影保持只读。"""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import Engine, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.errors import ResourceConflictError, ResourceNotFoundError
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    ExampleFeedbackRow,
    ExampleIndexProjectionRow,
    ExtractionResultRow,
    ExtractionRunRow,
    ExtractionWorkItemRow,
    FieldAliasCandidateRow,
    FieldAliasCandidateSourceRow,
    HumanCorrectionRow,
    MemoryAdmissionDecisionRow,
    MemoryAdmissionRecordRow,
    MemoryReviewRecoveryRow,
    ReviewedExampleRow,
    ReviewRevisionRow,
    ReviewRevisionSourceRow,
)


def checksum(value: Any) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()


class SQLAlchemyReviewRevisionRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(engine, expire_on_commit=False)

    async def context(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._context_sync, tenant_id, run_id)

    def _context_sync(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        with self._sessions() as session:
            return self._context(session, tenant_id, run_id)

    @staticmethod
    def _record(row: ReviewRevisionRow) -> dict[str, Any]:
        return {
            "task_id": row.task_id,
            "run_id": row.run_id,
            "actor_id": row.actor_id,
            "status": row.status,
            "revision": row.revision,
            "fields": row.fields_json,
            "reason": row.reason,
            "snapshot": row.snapshot,
            "impact": row.impact_json,
            "baseline": row.baseline_json,
            "submission": row.submission_json,
            "recovery_id": row.recovery_id,
            "example_ids": row.example_ids_json,
            "created_at": row.created_at.replace(tzinfo=UTC).isoformat(),
            "updated_at": row.updated_at.replace(tzinfo=UTC).isoformat(),
        }

    def _context(self, session: Session, tenant: str, run_id: str) -> dict[str, Any]:
        run = session.scalar(
            select(ExtractionRunRow)
            .where(
                ExtractionRunRow.tenant_id == tenant,
                ExtractionRunRow.run_id == run_id,
            )
            .with_for_update()
        )
        if run is None:
            raise ResourceNotFoundError("Run was not found")
        result = session.get(ExtractionResultRow, run_id)
        document = session.scalar(
            select(DocumentRow).where(
                DocumentRow.tenant_id == tenant,
                DocumentRow.document_id == run.document_id,
            )
        )
        if result is None or document is None or result.document_id != run.document_id:
            raise ResourceConflictError("Completed review result is unavailable")
        history = session.scalars(
            select(ReviewRevisionRow)
            .where(
                ReviewRevisionRow.tenant_id == tenant,
                ReviewRevisionRow.run_id == run_id,
            )
            .order_by(ReviewRevisionRow.created_at, ReviewRevisionRow.task_id)
        ).all()
        completed = [row for row in history if row.status == "completed"]
        baseline = deepcopy(
            completed[-1].submission_json["result"] if completed else result.result_json
        )
        recoveries = session.scalars(
            select(MemoryReviewRecoveryRow)
            .where(
                MemoryReviewRecoveryRow.tenant_id == tenant,
                MemoryReviewRecoveryRow.run_id == run_id,
                MemoryReviewRecoveryRow.document_id == run.document_id,
                MemoryReviewRecoveryRow.status == "completed",
            )
            .order_by(MemoryReviewRecoveryRow.created_at, MemoryReviewRecoveryRow.recovery_id)
        ).all()
        extracted = result.result_json
        if recoveries:
            extracted = recoveries[0].original_result_json
        # 独立单字段更正可能仍以原结果为底稿，只覆盖其明确审核的字段，不能回退其他更正。
        for recovery in recoveries:
            correction = session.get(HumanCorrectionRow, recovery.correction_id)
            if correction is None:
                raise ResourceConflictError("Review source facts are unavailable")
            paths = {f["field_path"] for f in correction.correction_json.get("fields", [])}
            reviewed = recovery.reviewed_result_json
            if isinstance(baseline.get("invoice"), dict) and isinstance(
                reviewed.get("invoice"), dict
            ):
                baseline["invoice"].update(
                    {p: reviewed["invoice"][p] for p in paths if p in reviewed["invoice"]}
                )
            evidence = {e["field_path"]: e for e in baseline.get("field_evidence", [])}
            evidence.update(
                {
                    e["field_path"]: e
                    for e in reviewed.get("field_evidence", [])
                    if e["field_path"] in paths
                }
            )
            baseline["field_evidence"] = list(evidence.values())
            ids = {b["evidence_id"] for b in correction.correction_json.get("field_bindings", [])}
            bindings = {e["evidence_id"]: e for e in baseline.get("field_binding_evidence", [])}
            bindings.update(
                {
                    e["evidence_id"]: e
                    for e in reviewed.get("field_binding_evidence", [])
                    if e["evidence_id"] in ids
                }
            )
            baseline["field_binding_evidence"] = list(bindings.values())
        # 语义合并案例可能以其他 Run 为主记录，必须同时追踪本 Run 的反馈来源。
        fingerprints = select(ExampleFeedbackRow.semantic_fingerprint).where(
            ExampleFeedbackRow.tenant_id == tenant,
            ExampleFeedbackRow.run_id == run_id,
        )
        examples = session.scalars(
            select(ReviewedExampleRow)
            .where(
                ReviewedExampleRow.tenant_id == tenant,
                or_(
                    ReviewedExampleRow.run_id == run_id,
                    ReviewedExampleRow.semantic_fingerprint.in_(fingerprints),
                ),
            )
            .order_by(ReviewedExampleRow.example_id)
        ).all()
        sources = []
        for example in examples:
            admission = session.scalar(
                select(MemoryAdmissionRecordRow).where(
                    MemoryAdmissionRecordRow.tenant_id == tenant,
                    MemoryAdmissionRecordRow.example_id == example.example_id,
                )
            )
            sources.append(
                {
                    "example_id": example.example_id,
                    "field_path": example.field_path,
                    "admission_status": admission.status if admission else None,
                    "admission_revision": admission.revision if admission else None,
                }
            )
        ids = [item["example_id"] for item in sources]
        projections = session.scalars(
            select(ExampleIndexProjectionRow).where(
                ExampleIndexProjectionRow.tenant_id == tenant,
                ExampleIndexProjectionRow.example_id.in_(ids),
            )
        ).all()
        aliases = session.scalars(
            select(FieldAliasCandidateRow).where(
                FieldAliasCandidateRow.tenant_id == tenant,
                FieldAliasCandidateRow.candidate_id.in_(
                    select(FieldAliasCandidateSourceRow.candidate_id).where(
                        FieldAliasCandidateSourceRow.tenant_id == tenant,
                        FieldAliasCandidateSourceRow.run_id == run_id,
                    )
                ),
            )
        ).all()
        reviewed = (
            session.scalar(
                select(HumanCorrectionRow.correction_id)
                .where(
                    HumanCorrectionRow.run_id == run_id,
                )
                .limit(1)
            )
            is not None
        )
        processing = (
            session.scalar(
                select(ExtractionWorkItemRow.task_id)
                .where(
                    ExtractionWorkItemRow.tenant_id == tenant,
                    ExtractionWorkItemRow.run_id == run_id,
                    ExtractionWorkItemRow.status.in_(("pending", "leased", "processing")),
                )
                .limit(1)
            )
            is not None
        )
        recovery_pending = (
            session.scalar(
                select(MemoryReviewRecoveryRow.recovery_id)
                .where(
                    MemoryReviewRecoveryRow.tenant_id == tenant,
                    MemoryReviewRecoveryRow.run_id == run_id,
                    MemoryReviewRecoveryRow.status != "completed",
                )
                .limit(1)
            )
            is not None
        )
        state = {
            "document_checksum": document.checksum,
            "baseline": baseline,
            "head": completed[-1].task_id if completed else None,
            "sources": sources,
        }
        return {
            "run_id": run_id,
            "document_id": run.document_id,
            "document_checksum": document.checksum,
            "snapshot": checksum(state),
            "original": result.result_json,
            "extracted": extracted,
            "baseline": baseline,
            "sources": sources,
            "index_members": [
                {
                    "example_id": p.example_id,
                    "index_version_id": p.index_version_id,
                    "status": p.status,
                }
                for p in projections
            ],
            "alias_candidates": [
                {
                    "candidate_id": a.candidate_id,
                    "field_path": a.canonical_field_path,
                    "status": a.status,
                }
                for a in aliases
            ],
            "history": [self._record(row) for row in history],
            "review_history": [
                {
                    "correction_id": correction.correction_id,
                    "reviewer_id": correction.correction_json.get("reviewer_id"),
                    "fields": correction.correction_json.get("fields", []),
                    "created_at": correction.created_at.replace(tzinfo=UTC).isoformat(),
                    "review_revision_id": correction.correction_json.get("review_revision_id"),
                }
                for correction in session.scalars(
                    select(HumanCorrectionRow)
                    .where(HumanCorrectionRow.run_id == run_id)
                    .order_by(HumanCorrectionRow.created_at, HumanCorrectionRow.correction_id)
                ).all()
            ],
            "can_reopen": run.status == "completed"
            and reviewed
            and not processing
            and not recovery_pending
            and not any(r.active_run_id for r in history),
        }

    async def begin(self, tenant_id: str, run_id: str, **request: Any) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(self._begin_sync, tenant_id, run_id, request)
        except IntegrityError as exc:
            raise ResourceConflictError(
                "Review revision is already being changed; refresh"
            ) from exc

    def _begin_sync(self, tenant: str, run_id: str, request: dict[str, Any]) -> dict[str, Any]:
        with self._sessions.begin() as session:
            context = self._context(session, tenant, run_id)
            old = session.scalar(
                select(ReviewRevisionRow).where(
                    ReviewRevisionRow.tenant_id == tenant,
                    ReviewRevisionRow.key_hash == request["key_hash"],
                )
            )
            if old:
                if (
                    old.run_id != run_id
                    or old.snapshot != request["snapshot"]
                    or old.fields_json != list(request["fields"])
                    or old.reason != request["reason"]
                    or old.actor_id != request["actor_id"]
                ):
                    raise ResourceConflictError(
                        "Idempotency key is bound to another review revision"
                    )
                return self._record(old)
            if not context["can_reopen"]:
                raise ResourceConflictError("Review or recovery is in progress; read latest state")
            if context["snapshot"] != request["snapshot"]:
                raise ResourceConflictError("Review source snapshot changed; refresh")
            now = datetime.now(UTC)
            task_id = checksum([tenant, run_id, request["key_hash"]])
            selected = set(request["fields"])
            impact = {
                "sources": [s for s in context["sources"] if s["field_path"] in selected],
                "index_members": [
                    p
                    for p in context["index_members"]
                    if any(
                        s["example_id"] == p["example_id"] and s["field_path"] in selected
                        for s in context["sources"]
                    )
                ],
                "alias_candidates": [
                    a for a in context["alias_candidates"] if a["field_path"] in selected
                ],
            }
            row = ReviewRevisionRow(
                task_id=task_id,
                tenant_id=tenant,
                run_id=run_id,
                active_run_id=run_id,
                actor_id=request["actor_id"],
                trace_id=request["trace_id"],
                status="pending_review",
                revision=1,
                key_hash=request["key_hash"],
                snapshot=request["snapshot"],
                fields_json=list(request["fields"]),
                reason=request["reason"],
                baseline_json=context["baseline"],
                impact_json=impact,
                example_ids_json=[],
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            session.flush()
            for source in impact["sources"]:
                admission = session.scalar(
                    select(MemoryAdmissionRecordRow)
                    .where(
                        MemoryAdmissionRecordRow.tenant_id == tenant,
                        MemoryAdmissionRecordRow.example_id == source["example_id"],
                    )
                    .with_for_update()
                )
                if admission is None or admission.revision != source["admission_revision"]:
                    raise ResourceConflictError("Memory admission changed; refresh")
                if (
                    admission.lease_expires_at is not None
                    and (
                        admission.lease_expires_at.replace(tzinfo=UTC)
                        if admission.lease_expires_at.tzinfo is None
                        else admission.lease_expires_at
                    )
                    > now
                ):
                    raise ResourceConflictError(
                        "Memory admission is being processed; retry after completion"
                    )
                session.add(
                    ReviewRevisionSourceRow(
                        task_id=task_id,
                        tenant_id=tenant,
                        example_id=admission.example_id,
                        admission_revision=admission.revision,
                    )
                )
                decision_id = checksum([task_id, admission.example_id, "suspend"])
                session.add(
                    MemoryAdmissionDecisionRow(
                        decision_id=decision_id,
                        tenant_id=tenant,
                        example_id=admission.example_id,
                        previous_status=admission.status,
                        status="suspended",
                        authority="human_governor",
                        decided_by=request["actor_id"],
                        reason=request["reason"],
                        reason_codes_json=["review_revision.source_withdrawn"],
                        assessment_ids_json=[],
                        conflict_ids_json=[],
                        policy_version="review-revision-v1",
                        idempotency_key_hash=decision_id,
                        revision=admission.revision + 1,
                        decided_at=now,
                    )
                )
                session.flush()
                admission.status = "suspended"
                admission.current_decision_id = decision_id
                admission.revision += 1
                admission.policy_version = "review-revision-v1"
                admission.worker_id = admission.lease_token = admission.lease_expires_at = None
                admission.next_attempt_at = None
                admission.updated_at = now
            session.flush()
            return self._record(row)

    async def submit(
        self, tenant_id: str, run_id: str, task_id: str, **request: Any
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._submit_sync, tenant_id, run_id, task_id, request)

    def _submit_sync(
        self, tenant: str, run_id: str, task_id: str, request: dict[str, Any]
    ) -> dict[str, Any]:
        with self._sessions.begin() as session:
            context = self._context(session, tenant, run_id)
            row = session.scalar(
                select(ReviewRevisionRow)
                .where(
                    ReviewRevisionRow.tenant_id == tenant,
                    ReviewRevisionRow.run_id == run_id,
                    ReviewRevisionRow.task_id == task_id,
                )
                .with_for_update()
            )
            if row is None:
                raise ResourceNotFoundError("Review revision was not found")
            if row.actor_id != request["actor_id"]:
                raise ResourceConflictError("Review revision belongs to another reviewer")
            if row.submission_hash:
                if row.submission_hash != request["request_hash"]:
                    raise ResourceConflictError("A different review revision was already submitted")
                return self._record(row)
            if row.revision != request["revision"] or row.status != "pending_review":
                raise ResourceConflictError("Review revision changed; refresh")
            if checksum(context["baseline"]) != checksum(row.baseline_json):
                raise ResourceConflictError("Reviewed values changed; refresh")
            if context["document_checksum"] != request["payload"]["document_checksum"]:
                raise ResourceConflictError("Source document checksum changed")
            row.status = "submitted"
            row.revision += 1
            row.submission_hash = request["request_hash"]
            row.submission_json = request["payload"]
            row.updated_at = datetime.now(UTC)
            return self._record(row)

    async def complete(
        self, tenant_id: str, task_id: str, recovery_id: str, example_ids: tuple[str, ...]
    ) -> None:
        await asyncio.to_thread(self._complete_sync, tenant_id, task_id, recovery_id, example_ids)

    def _complete_sync(
        self, tenant: str, task_id: str, recovery_id: str, example_ids: tuple[str, ...]
    ) -> None:
        with self._sessions.begin() as session:
            row = session.scalar(
                select(ReviewRevisionRow)
                .where(
                    ReviewRevisionRow.tenant_id == tenant,
                    ReviewRevisionRow.task_id == task_id,
                )
                .with_for_update()
            )
            if row is None or row.status not in {"submitted", "completed"}:
                raise ResourceConflictError("Review revision is not submitted")
            if row.status == "completed":
                if row.recovery_id != recovery_id or row.example_ids_json != list(example_ids):
                    raise ResourceConflictError("Review revision recovery changed")
                return
            row.recovery_id = recovery_id
            row.example_ids_json = list(example_ids)
            row.status = "completed"
            row.active_run_id = None
            row.revision += 1
            row.updated_at = datetime.now(UTC)
