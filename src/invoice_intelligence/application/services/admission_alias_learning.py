"""确认正确并准入后提交别名候选；不授权映射或模式来源。"""

import logging
from dataclasses import asdict
from hashlib import sha256

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.business_persistence import BusinessQueryRepository
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.memory import (
    MemoryRecoveryRepository,
    MemoryRecoveryStatus,
)
from invoice_intelligence.application.ports.workflow import ExtractionStateCodec
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.field_alias_learning import FieldAliasLearningService
from invoice_intelligence.application.services.source_evidence_resolution import (
    reviewed_value_matches,
    source_snapshot_checksum,
)
from invoice_intelligence.domain.admission import MemoryAdmissionRecord, MemoryAdmissionStatus
from invoice_intelligence.domain.examples import ExampleLabelType, ReviewedExample
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.field_semantics import FieldBindingEvidence
from invoice_intelligence.domain.json_types import JsonValue

_LOGGER = logging.getLogger(__name__)


def confirmed_alias_source(
    example: ReviewedExample, links: tuple[FieldBindingEvidence, ...],
) -> FieldBindingEvidence | None:
    """低分允许送审；仅候选召回或值相同不能建立标签归属。"""
    return alias_source_diagnostic(example, links)[0]


def alias_source_diagnostic(
    example: ReviewedExample, links: tuple[FieldBindingEvidence, ...],
) -> tuple[FieldBindingEvidence | None, str]:
    """返回唯一人工绑定及可操作的跳过原因，避免把所有情况归为不唯一。"""
    sources = []
    labeled = []
    for link in links:
        decision = link.binding_decision
        if link.document_id != example.document_id or not link.observed_label.strip():
            continue
        selected = decision.selected_canonical_field_path if decision is not None else None
        # 未达到自动绑定阈值时，保存的唯一字段级关联仍可用于生成待审候选。
        potential = selected == example.field_path or any(
            item.field_path == example.field_path for item in link.association_candidates
        )
        if not potential:
            continue
        labeled.append(link)
        if decision is None:
            continue
        if (decision.schema_version != example.schema_version
                or decision.document_type != example.document_type):
            continue
        if link.current_value_box is None:
            continue
        associations = [item for item in link.association_candidates
                        if item.value_box == link.current_value_box
                        and item.value_text == link.current_value_text]
        mapped = selected == example.field_path or (
            selected is None and link.current_value_box is not None
            and sum(item.field_path == example.field_path for item in associations) == 1
        )
        if not mapped:
            continue
        if link.role_conflicts:
            continue
        if reviewed_value_matches(example, link.current_value_text):
            sources.append(link)
    # 不按审核值挑选多观察，也不将同值异框折叠。
    if len(sources) == 1:
        return sources[0], "unique_verified_binding"
    if len(sources) > 1:
        return None, "multiple_source_claims"
    if not labeled:
        return None, "label_observation_missing"
    if any(item.role_conflicts for item in labeled):
        return None, "role_conflict"
    if any(item.current_value_box is None for item in labeled):
        return None, "value_box_missing"
    if any(item.binding_decision is None for item in labeled):
        return None, "binding_decision_missing"
    return None, "reviewed_value_or_binding_mismatch"


class AdmissionAliasLearningService[InvoiceT]:
    def __init__(
        self, queries: BusinessQueryRepository, documents: DocumentReferenceRepository,
        codec: ExtractionStateCodec, schema: type[InvoiceT],
        learning: FieldAliasLearningService[InvoiceT], artifacts: DocumentArtifactService,
        recovery_repository: MemoryRecoveryRepository[InvoiceT] | None = None,
    ) -> None:
        self._queries, self._documents = queries, documents
        self._codec, self._schema = codec, schema
        self._learning, self._artifacts = learning, artifacts
        self._recoveries = recovery_repository

    async def _latest_reviewed_result(
        self, example: ReviewedExample, document_checksum: str,
    ) -> ExtractionResult[InvoiceT] | None:
        """读取当前 Run 最新完成的审核结果，避免只使用提交前的旧绑定。"""
        if self._recoveries is None:
            return None
        recoveries = await self._recoveries.list_run_review_recoveries(
            example.tenant_id, example.run_id, example.document_id,
        )
        for recovery in sorted(
            recoveries, key=lambda item: (item.created_at, item.recovery_id), reverse=True,
        ):
            if recovery.status is not MemoryRecoveryStatus.COMPLETED:
                continue
            if (
                recovery.tenant_id != example.tenant_id
                or recovery.identity.run_id != example.run_id
                or recovery.identity.document_id != example.document_id
                or recovery.document.document_id != example.document_id
                or recovery.document.checksum != document_checksum
            ):
                continue
            reviewed_fields = {item.field_path for item in recovery.review.fields}
            if (
                example.example_id not in recovery.example_ids
                and example.field_path not in reviewed_fields
            ):
                continue
            return self._codec.load(recovery.reviewed_result_payload, self._schema)
        return None

    @staticmethod
    def _key(example: ReviewedExample, admission: MemoryAdmissionRecord) -> str:
        return sha256(
            f"admission-alias-v1\0{example.source_feedback_id}\0{admission.current_decision_id}"
            .encode()
        ).hexdigest()

    @staticmethod
    def _excluded(example: ReviewedExample, admission: MemoryAdmissionRecord) -> str | None:
        if admission.tenant_id != example.tenant_id or admission.example_id != example.example_id:
            raise ResourceConflictError("Admission alias source scope mismatch")
        if admission.status is not MemoryAdmissionStatus.APPROVED:
            return "admission_not_approved"
        if (not example.is_reviewed or not example.is_valid
                or example.label_type is not ExampleLabelType.CONFIRMED_CORRECT):
            return "not_confirmed_correct"
        if example.field_path in {"invoice_date", "bookkeeping_datetime"}:
            return "date_field_excluded"
        if example.evidence_reference.readability in {"missing", "unreadable"}:
            return "unrecognized_value_excluded"
        if example.reviewed_value is None or (
            isinstance(example.reviewed_value, str)
            and example.reviewed_value.strip().casefold() in {"", "null", "none"}
        ):
            return "empty_value_excluded"
        return None

    async def read(
        self, example: ReviewedExample, admission: MemoryAdmissionRecord,
    ) -> dict[str, JsonValue]:
        reason = self._excluded(example, admission)
        if reason:
            return {"status": "skipped", "reason_code": reason}
        try:
            saved = await self._artifacts.load_admission_alias_outcome(
                example.tenant_id, example.document_id, self._key(example, admission),
            )
            if saved is None:
                saved = await self._artifacts.load_admission_alias_outcome(
                    example.tenant_id, example.document_id,
                    self._key(example, admission) + "-skipped",
                )
            return saved or {"status": "deferred", "reason_code": "not_recorded"}
        except Exception as exc:
            self._log_failure(example, exc)
            return {"status": "deferred", "reason_code": "outcome_unavailable"}

    async def reconcile(
        self, example: ReviewedExample, admission: MemoryAdmissionRecord,
    ) -> dict[str, JsonValue]:
        reason = self._excluded(example, admission)
        if reason:
            return {"status": "skipped", "reason_code": reason}
        try:
            key = self._key(example, admission)
            saved = await self._artifacts.load_admission_alias_outcome(
                example.tenant_id, example.document_id, key,
            )
            if saved:
                return saved
            record = await self._queries.get_result(example.run_id, example.tenant_id)
            run = await self._queries.get_run(example.run_id, example.tenant_id)
            document = await self._documents.get_document(example.document_id, example.tenant_id)
            if (record is None or run is None or document is None
                    or record.document_id != example.document_id
                    or run.identity.document_id != example.document_id):
                return {"status": "deferred", "reason_code": "saved_source_missing"}
            result = self._codec.load(record.payload, self._schema)
            reviewed_result = await self._latest_reviewed_result(example, document.checksum)
            source_result = reviewed_result or result
            source, diagnostic = alias_source_diagnostic(
                example, source_result.field_binding_evidence,
            )
            if source is None:
                return await self._remember_skip(example, key, diagnostic)
            assert source.binding_decision is not None
            try:
                learned = await self._learning.record_human_mapping(
                    tenant_id=example.tenant_id, identity=run.identity,
                    reviewer_id=example.reviewer_id, evidence=source,
                    binding_decision_id=source.binding_decision.decision_id,
                    document_type=example.document_type, canonical_field_path=example.field_path,
                    catalog_version=source.binding_decision.catalog_version,
                    reason="人工确认值正确且记忆准入成功；自动提交别名候选，标签仍需独立审批",
                    template_features={},
                    skip_canonical_label=True,
                )
            except ResourceConflictError as exc:
                # 已有／锁定候选不复活；其余拒绝仍明确记录，不能伪装为成功。
                reasons = {
                    "Alias already exists in the current field catalog": "already_in_catalog",
                    "Alias already has a governance candidate": "existing_governance_candidate",
                    "Alias is rejected, locked, or deleted": "alias_locked",
                    "Ambiguous alias requires verified structural context": "label_context_missing",
                    "Alias is already a canonical field label": "already_canonical_label",
                }
                code = reasons.get(str(exc))
                if code is None:
                    raise
                return await self._remember_skip(example, key, code)
            assert learned is not None
            payload: dict[str, JsonValue] = {
                "status": "submitted", "reason_code": "confirmed_correct_admission",
                "candidate_id": learned.candidate.candidate_id,
                "candidate_status": learned.candidate.status.value,
                "support_id": learned.support.support_id, "evidence_id": source.evidence_id,
                "source_feedback_id": example.source_feedback_id,
                "admission_decision_id": admission.current_decision_id,
                "source_snapshot_checksum": source_snapshot_checksum(asdict(source)),
                "document_checksum": document.checksum,
                "reviewer_id": example.reviewer_id,
            }
            await self._artifacts.store_admission_alias_outcome(
                example.tenant_id, example.document_id, key, payload,
            )
            return payload
        except Exception as exc:
            self._log_failure(example, exc)
            return {"status": "deferred", "reason_code": "candidate_submission_failed"}

    async def _remember_skip(
        self, example: ReviewedExample, key: str, reason: str,
    ) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {"status": "skipped", "reason_code": reason}
        # 保留首次跳过事实；成功补试写独立结果，读取时优先成功结果。
        saved = await self._artifacts.load_admission_alias_outcome(
            example.tenant_id, example.document_id, key + "-skipped",
        )
        if saved is None:
            await self._artifacts.store_admission_alias_outcome(
                example.tenant_id, example.document_id, key + "-skipped", payload,
            )
        return payload

    @staticmethod
    def _log_failure(example: ReviewedExample, exc: Exception) -> None:
        _LOGGER.warning("admission_alias_candidate_deferred", extra={
            "tenant_id": example.tenant_id, "example_id": example.example_id,
            "run_id": example.run_id, "error_type": type(exc).__name__,
        })
