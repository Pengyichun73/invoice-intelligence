"""受控保存人工确认的当前来源值框，不修改审核事实。"""

import json
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, ValidationError

from invoice_intelligence.application.errors import (
    BadRequestError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.ports.admission import MemoryAdmissionRepository
from invoice_intelligence.application.ports.business_persistence import BusinessQueryRepository
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.field_semantics import FieldAliasCandidateRepository
from invoice_intelligence.application.ports.memory import ReviewFactSourceGuard
from invoice_intelligence.application.ports.workflow import ExtractionStateCodec
from invoice_intelligence.application.services.current_layout import reference, scope
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.field_patterns import (
    CurrentEvidencePatternSource,
    alias_context_reasons,
)
from invoice_intelligence.application.services.reviewed_source_validation import (
    POLICY_VERSION as VALIDATION_POLICY_VERSION,
)
from invoice_intelligence.application.services.reviewed_source_validation import (
    ReviewedSourceValidationService,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    approved_source_label,
    belongs_to_field,
    normalized_source_value,
    observation_kind,
    reviewed_value_matches,
    saved_semantic_context,
    select_revision_source,
    select_saved_source,
    source_diagnostics,
    source_snapshot_checksum,
    trace_source_conflicts,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import ReviewedExample
from invoice_intelligence.domain.extraction import RawOCRObservation
from invoice_intelligence.domain.field_semantics import FieldAliasStatus, compact_field_label
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.workflow import (
    CorrectionEvent,
    FieldReviewDecision,
    HumanCorrection,
    HumanReviewAction,
)

if TYPE_CHECKING:
    from invoice_intelligence.application.services.memory_admission import MemoryAdmissionService

type SavedOCRSnapshot = tuple[tuple[RawOCRObservation, ...], tuple[dict[str, JsonValue], ...]]
_STATUS_OCR_READS: ContextVar[dict[tuple[int, str, str, datetime], SavedOCRSnapshot] | None] = (
    ContextVar("source_status_ocr_reads", default=None)
)


@dataclass(frozen=True, slots=True)
class SourceEvidenceSummary:
    status: str
    reason_codes: tuple[str, ...]
    run_id: str
    document_id: str
    document_checksum: str | None
    evidence_id: str | None
    evidence: dict[str, Any] | None
    revision_checksum: str | None = None
    revision_reference: dict[str, Any] | None = None
    source_catalog_version: str | None = None
    validation_catalog_version: str | None = None
    diagnostics: dict[str, Any] | None = None
    observations: tuple[dict[str, Any], ...] = ()
    revision_options: dict[str, Any] | None = None
    source_snapshot_checksum: str | None = None
    revalidation_reference: dict[str, Any] | None = None
    publication_status: dict[str, Any] | None = None
    qualification_reference: dict[str, Any] | None = None
    value_revision_reference: dict[str, Any] | None = None
    admission_gate: dict[str, Any] | None = None
    source_precheck: dict[str, Any] | None = None


class SourceEvidenceRevisionService:
    """Expose only saved evidence and persist a human box reference as an artifact."""

    def __init__(
        self,
        queries: BusinessQueryRepository,
        documents: DocumentReferenceRepository,
        admissions: MemoryAdmissionRepository,
        artifacts: DocumentArtifactService,
        validator: ReviewedSourceValidationService,
        pattern_source: CurrentEvidencePatternSource,
        revalidation: Any = None,
        alias_candidates: FieldAliasCandidateRepository | None = None,
        value_revision_codec: ExtractionStateCodec | None = None,
        value_revision_schema: type[BaseModel] | None = None,
        value_revision_admissions: "MemoryAdmissionService[BaseModel] | None" = None,
        value_revision_schema_version: str | None = None,
    ) -> None:
        self._queries = queries
        self._documents = documents
        self._admissions = admissions
        self._artifacts = artifacts
        self._validator = validator
        self._pattern_source = pattern_source
        self._revalidation = revalidation
        self._alias_candidates = alias_candidates
        self._value_revision_codec = value_revision_codec
        self._value_revision_schema = value_revision_schema
        self._value_revision_admissions = value_revision_admissions
        self._value_revision_schema_version = value_revision_schema_version

    async def revalidate(
        self, context: TrustedTenantContext, example: ReviewedExample, **request: Any
    ) -> SourceEvidenceSummary:
        if context.tenant_id != example.tenant_id:
            raise ResourceNotFoundError("Reviewed example was not found")
        if self._revalidation is None:
            raise ResourceConflictError("Source revalidation is not configured")
        await self._revalidation.revalidate(context, example, **request)
        summary = await self.summarize(context, example)
        if summary.admission_gate and summary.admission_gate.get("stage") == "pre_admission":
            payload = {
                **self._qualification_payload(example, summary),
                "purpose": "admission_source_precheck",
            }
            reference = await self._artifacts.store_reviewed_source_validation(
                example.tenant_id, example.document_id, source_snapshot_checksum(payload), payload
            )
            return replace(
                summary,
                source_precheck={
                    **(summary.source_precheck or {}),
                    "qualification_reference": reference,
                },
            )
        if summary.status == "eligible":
            await self._pattern_source.resolve_pattern(
                example,
                persist_validation=True,
                validation_catalog_version=summary.validation_catalog_version,
            )
        payload = self._qualification_payload(example, summary)
        reference = await self._artifacts.store_reviewed_source_validation(
            example.tenant_id, example.document_id, source_snapshot_checksum(payload), payload
        )
        return replace(summary, qualification_reference=reference)

    async def _precheck_revision(
        self, example: ReviewedExample, admission: Any, checksum: str | None, snapshot: str
    ) -> dict[str, Any] | None:
        key = source_snapshot_checksum(
            {
                "purpose": "admission_source_revision",
                "example_id": example.example_id,
                "revision": admission.revision,
                "document_checksum": checksum,
                "source_snapshot_checksum": snapshot,
            }
        )
        revision = await self._artifacts.load_reviewed_source_validation(
            example.tenant_id, example.document_id, key
        )
        if revision is not None and (
            revision.get("purpose") != "admission_source_revision"
            or revision.get("example_id") != example.example_id
            or revision.get("admission_revision") != admission.revision
            or revision.get("document_checksum") != checksum
            or revision.get("source_snapshot_checksum") != snapshot
        ):
            raise ResourceConflictError("Source precheck revision snapshot changed")
        return revision

    async def revise_value(
        self, context: TrustedTenantContext, example: ReviewedExample, **request: Any
    ) -> SourceEvidenceSummary:
        """保存独立值更正事实；历史审核、准入和 Run 均保持只读。"""
        if context.tenant_id != example.tenant_id:
            raise ResourceNotFoundError("Reviewed example was not found")
        if (
            self._value_revision_schema is None
            or self._value_revision_admissions is None
            or self._value_revision_codec is None
        ):
            raise ResourceConflictError("Value revision is not configured")
        if (
            self._value_revision_schema_version is not None
            and example.schema_version != self._value_revision_schema_version
        ):
            raise ResourceConflictError("Value revision source Schema is not current")
        admission = await self._admissions.get(context.tenant_id, example.example_id)
        if admission is None or admission.status is not MemoryAdmissionStatus.APPROVED:
            raise ResourceConflictError("Memory admission must be approved before value revision")
        if request["expected_revision"] != admission.revision:
            raise ResourceConflictError("Memory admission revision is stale")
        checksum = await self._document_checksum(context.tenant_id, example.document_id)
        if checksum is None or checksum != request["document_checksum"]:
            raise ResourceConflictError("Source document checksum changed")
        document = await self._documents.get_document(example.document_id, context.tenant_id)
        if document is None or not await self._artifacts.verify_original_content(
            document.storage_uri, checksum
        ):
            raise ResourceConflictError("Source original is unavailable or damaged")
        result = await self._queries.get_result(example.run_id, context.tenant_id)
        if result is None or result.document_id != example.document_id:
            raise ResourceNotFoundError("Saved extraction result was not found")
        run = await self._queries.get_run(example.run_id, context.tenant_id)
        if (
            run is None
            or run.status.value != "completed"
            or run.identity.document_id != example.document_id
        ):
            raise ResourceConflictError("Source Run must be completed before value revision")
        links = result.payload.get("field_binding_evidence", [])
        snapshot = source_snapshot_checksum(links)
        if snapshot != request["source_snapshot_checksum"]:
            raise ResourceConflictError("Source evidence snapshot changed")
        if example.field_path not in self._value_revision_schema.model_fields:
            raise BadRequestError("Correction field is outside the current Schema")
        original = self._value_revision_codec.load(result.payload, self._value_revision_schema)
        if original.invoice is None:
            raise ResourceConflictError("Saved invoice is unavailable")
        values = original.invoice.model_dump(mode="json")
        try:
            old_invoice = self._value_revision_schema.model_validate(
                {**values, example.field_path: example.reviewed_value}
            )
            invoice = self._value_revision_schema.model_validate(
                {**values, example.field_path: request["corrected_value"]}
            )
        except ValidationError as exc:
            raise BadRequestError("Corrected value does not match the Schema field") from exc
        value = invoice.model_dump(mode="json")[example.field_path]
        if value == old_invoice.model_dump(mode="json")[example.field_path]:
            raise BadRequestError("Corrected value must change the reviewed value")
        reason = request["reason"].strip()
        if not reason:
            raise BadRequestError("Value revision reason must not be blank")
        evidence_id = request.get("evidence_id")
        ocr_reference = request.get("ocr_reference")
        if (evidence_id is None) != (ocr_reference is None):
            raise BadRequestError("Evidence ID and OCR reference must be supplied together")
        evidence = None
        if evidence_id is not None:
            evidence = next(
                (
                    item
                    for item in links
                    if isinstance(item, dict) and item.get("evidence_id") == evidence_id
                ),
                None,
            )
            if evidence is None:
                raise BadRequestError("Evidence observation was not saved for this Run")
            boxes = await self._saved_boxes_for_link(example, evidence)
            box = next((item for item in boxes if item.get("reference_id") == ocr_reference), None)
            if (
                box is None
                or value is None
                or normalized_source_value(example.field_path, box.get("text"))
                != normalized_source_value(example.field_path, str(value))
            ):
                raise BadRequestError("Selected OCR value box does not match the corrected value")
        payload: dict[str, Any] = {
            "version": "value_revision_v1",
            "policy_version": "value-revision-v1",
            "tenant_id": context.tenant_id,
            "example_id": example.example_id,
            "run_id": example.run_id,
            "document_id": example.document_id,
            "document_checksum": checksum,
            "source_snapshot_checksum": snapshot,
            "field_path": example.field_path,
            "schema_version": example.schema_version,
            "admission_revision": admission.revision,
            "actor_id": context.actor_id,
            "old_value": example.reviewed_value,
            "corrected_value": value,
            "evidence_id": evidence_id,
            "ocr_reference": ocr_reference,
            "reason": reason,
            "requires_re_admission": True,
        }
        fingerprint = sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        saved = await self._artifacts.load_value_revision(
            context.tenant_id,
            example.document_id,
            example.example_id,
            admission.revision,
        )
        if saved is not None:
            if saved.get("request_fingerprint") != fingerprint:
                raise ResourceConflictError("A different immutable value revision already exists")
            payload = {key: item for key, item in saved.items() if key != "artifact_reference"}
        else:
            payload.update(
                request_fingerprint=fingerprint, created_at=datetime.now(UTC).isoformat()
            )
        if (
            await self._admissions.get(context.tenant_id, example.example_id) != admission
            or await self._document_checksum(context.tenant_id, example.document_id) != checksum
        ):
            raise ResourceConflictError("Source evidence snapshot changed")
        reference = await self._artifacts.store_value_revision(
            context.tenant_id,
            example.document_id,
            example.example_id,
            admission.revision,
            payload,
        )
        review = HumanCorrection(
            corrected_invoice=invoice.model_dump(mode="json"),
            fields=(
                FieldReviewDecision(example.field_path, HumanReviewAction.CORRECT, reason, None),
            ),
            reviewer_id=context.actor_id,
            document_type=example.document_type,
        )
        event = CorrectionEvent(
            document_type=example.document_type,
            field_path=example.field_path,
            model_value=example.reviewed_value,
            corrected_value=value,
            correction_reason=reason,
            vendor_features={},
            template_features={},
            document_reference=document.storage_uri,
            image_reference=None,
            schema_version=example.schema_version,
            created_at=datetime.fromisoformat(payload["created_at"]),
            is_reviewed=True,
            is_valid=True,
        )
        facts = await self._value_revision_admissions.record_review_facts(
            identity=run.identity,
            tenant_id=context.tenant_id,
            document=document,
            original_result=replace(original, invoice=old_invoice),
            reviewed_result=replace(original, invoice=invoice),
            review=review,
            correction_events=(event,),
            source_guard=ReviewFactSourceGuard(
                example.example_id, admission.revision, checksum, snapshot
            ),
        )
        outcome = await self._value_revision_admissions.materialize_review_candidates(
            tenant_id=context.tenant_id,
            recovery_id=facts.recovery_id,
            worker_id="value-revision-api",
        )
        completion = {
            "version": "value-revision-completion-v1",
            "recovery_id": facts.recovery_id,
            "example_ids": list(outcome.example_ids),
            "status": "pending_re_admission" if outcome.example_ids else "pending_materialization",
        }
        if outcome.example_ids:
            await self._artifacts.store_reviewed_source_validation(
                context.tenant_id,
                example.document_id,
                f"value-revision:{reference['checksum']}",
                completion,
            )
        summary = await self.summarize(context, example)
        return replace(
            summary,
            value_revision_reference={
                **reference,
                **completion,
            },
        )

    @staticmethod
    def _qualification_payload(
        example: ReviewedExample, summary: SourceEvidenceSummary
    ) -> dict[str, Any]:
        return {
            "version": "source-qualification-v1",
            "policy_version": VALIDATION_POLICY_VERSION,
            "tenant_id": example.tenant_id,
            "example_id": example.example_id,
            "run_id": example.run_id,
            "document_id": example.document_id,
            "document_checksum": summary.document_checksum,
            "source_snapshot_checksum": summary.source_snapshot_checksum,
            "validation_catalog_version": summary.validation_catalog_version,
            "source_revalidation_reference": summary.revalidation_reference,
            "evidence_id": summary.evidence_id,
            "status": summary.status,
            "reason_codes": list(summary.reason_codes),
            "qualification_source": (summary.evidence or {}).get("source_qualification"),
            "diagnostics": summary.diagnostics,
        }

    @staticmethod
    def _belongs(link: dict[str, Any], field_path: str) -> bool:
        return belongs_to_field(link, field_path)

    @staticmethod
    def _matches(example: ReviewedExample, value: object) -> bool:
        return reviewed_value_matches(example, value)

    @staticmethod
    def _anchor_signature(source: Any) -> tuple[tuple[str, str, int | None, bool], ...]:
        return tuple(
            sorted(
                (
                    (
                        anchor.normalized_text,
                        anchor.relation.value,
                        anchor.max_distance,
                        anchor.is_negative,
                    )
                    for anchor in getattr(source, "context_anchors", ())
                ),
                key=lambda item: (item[0], item[1], -1 if item[2] is None else item[2], item[3]),
            )
        )

    async def summarize(
        self, context: TrustedTenantContext, example: ReviewedExample
    ) -> SourceEvidenceSummary:
        summary = await self._summarize(context, example)
        if self._value_revision_admissions is not None:
            admission = await self._admissions.get(context.tenant_id, example.example_id)
            saved_value = (
                await self._artifacts.load_value_revision(
                    context.tenant_id,
                    example.document_id,
                    example.example_id,
                    admission.revision,
                )
                if admission
                else None
            )
            if saved_value is not None:
                completion = await self._artifacts.load_reviewed_source_validation(
                    context.tenant_id,
                    example.document_id,
                    f"value-revision:{saved_value['artifact_reference']['checksum']}",
                )
                summary = replace(
                    summary,
                    value_revision_reference={
                        **saved_value["artifact_reference"],
                        **(
                            {
                                key: value
                                for key, value in completion.items()
                                if key != "artifact_reference"
                            }
                            if completion
                            else {"status": "pending_materialization"}
                        ),
                    },
                )
        loader = getattr(self._artifacts, "load_reviewed_source_validation", None)
        if loader is None:
            return summary
        payload = self._qualification_payload(example, summary)
        if summary.admission_gate and summary.admission_gate.get("stage") == "pre_admission":
            payload["purpose"] = "admission_source_precheck"
        saved = await loader(
            example.tenant_id, example.document_id, source_snapshot_checksum(payload)
        )
        if saved is None:
            return summary
        if {key: value for key, value in saved.items() if key != "artifact_reference"} != payload:
            raise ResourceConflictError("Source qualification snapshot changed")
        if summary.admission_gate and summary.admission_gate.get("stage") == "pre_admission":
            return replace(
                summary,
                source_precheck={
                    **(summary.source_precheck or {}),
                    "qualification_reference": saved.get("artifact_reference"),
                },
            )
        return replace(summary, qualification_reference=saved.get("artifact_reference"))

    async def summarize_status(
        self,
        context: TrustedTenantContext,
        example: ReviewedExample,
    ) -> SourceEvidenceSummary:
        """列表仅判定当前状态，不生成观察详情或加载资格展示记录。"""
        token = _STATUS_OCR_READS.set({})
        try:
            return await self._summarize(context, example, include_details=False)
        finally:
            _STATUS_OCR_READS.reset(token)

    async def _summarize(
        self,
        context: TrustedTenantContext,
        example: ReviewedExample,
        *,
        include_details: bool = True,
    ) -> SourceEvidenceSummary:
        if context.tenant_id != example.tenant_id:
            raise ResourceNotFoundError("Reviewed example was not found")
        result = await self._queries.get_result(example.run_id, context.tenant_id)
        run = await self._queries.get_run(example.run_id, context.tenant_id)
        checksum = await self._document_checksum(context.tenant_id, example.document_id)
        admission = await self._admissions.get(context.tenant_id, example.example_id)
        pre_admission = admission is not None and admission.status in {
            MemoryAdmissionStatus.PENDING,
            MemoryAdmissionStatus.QUARANTINED,
        }
        if result is None or run is None or run.identity.document_id != example.document_id:
            return SourceEvidenceSummary(
                "blocked",
                ("source.result_missing",),
                example.run_id,
                example.document_id,
                checksum,
                None,
                None,
            )
        links = result.payload.get("field_binding_evidence")
        original_snapshot = source_snapshot_checksum(links if isinstance(links, list) else [])
        revalidation = (
            await self._revalidation.load_precheck(example)
            if pre_admission and self._revalidation is not None
            else await self._validator.revalidation(example)
        )
        effective = (
            revalidation["result"]
            if revalidation is not None
            else await self._validator.effective_payload(example, result.payload)
        )
        if effective is not result.payload:
            result = replace(result, payload=effective)
            links = effective.get("field_binding_evidence")
        if not isinstance(links, list):
            return SourceEvidenceSummary(
                "blocked",
                ("source.binding_evidence_missing",),
                example.run_id,
                example.document_id,
                checksum,
                None,
                None,
            )
        definition = await self._pattern_source.approved_definition(example)
        validation_catalog = definition.catalog_version.value if definition else None
        labels = (
            {
                compact_field_label(definition.display_name),
                *(
                    compact_field_label(a.alias_text)
                    for a in definition.aliases
                    if a.eligible_for_binding
                ),
            }
            if definition is not None
            else set()
        )
        try:
            revision = (
                await self._precheck_revision(example, admission, checksum, original_snapshot)
                if pre_admission
                else await self._validator.source_revision(example)
            )
        except ResourceConflictError:
            return SourceEvidenceSummary(
                "blocked",
                ("source.revision_unavailable_or_damaged",),
                example.run_id,
                example.document_id,
                checksum,
                None,
                None,
            )
        selection = select_revision_source(example, links, revision, labels)
        pending = []
        if include_details and self._alias_candidates is not None:
            candidates = await self._alias_candidates.list_for_governance(
                example.tenant_id,
                (FieldAliasStatus.APPROVED,),
                schema_version=example.schema_version,
                document_type=example.document_type,
                canonical_field_path=example.field_path,
                limit=100,
                after_candidate_id=None,
            )
            pending = [
                candidate
                for candidate in candidates
                if candidate.promoted_catalog_version is not None
                and not any(
                    compact_field_label(alias.alias_text)
                    == compact_field_label(candidate.alias_text)
                    and self._anchor_signature(alias) == self._anchor_signature(candidate)
                    for alias in (definition.aliases if definition is not None else ())
                )
                and compact_field_label(candidate.alias_text)
                != (compact_field_label(definition.display_name) if definition is not None else "")
            ]
        publication_status = {
            "state": "approved_not_published"
            if pending
            else "revalidated"
            if revalidation
            else "revalidation_required"
            if example.catalog_version != validation_catalog
            else "current_catalog",
            "active_catalog_version": validation_catalog,
            "source_catalog_version": example.catalog_version,
            "pending_aliases": [
                {
                    "alias_text": item.alias_text,
                    "revision": item.revision,
                    "catalog_version": item.promoted_catalog_version.value,
                    "candidate_id": item.candidate_id,
                }
                for item in pending
            ],
        }
        # 待发布标签仅补充展示观察，不改变选定来源或人工修订资格。
        display = select_saved_source(
            example,
            links,
            approved_labels=labels | {compact_field_label(item.alias_text) for item in pending},
        )
        selection = replace(selection, observations=display.observations)
        link = selection.link
        observations = tuple(
            {
                key: item.get(key)
                for key in (
                    "evidence_id",
                    "observed_label",
                    "page_number",
                    "bounding_box",
                    "current_value_text",
                    "current_value_box",
                    "source_scope",
                    "candidate_field_paths",
                    "association_candidates",
                    "binding_decision",
                    "association_verified",
                    "human_association_confirmed",
                    "current_value_unique",
                    "source_qualification",
                    "review_ocr_boxes",
                    "context_observations",
                    "semantic_context",
                    "role_support",
                    "role_conflicts",
                )
                if key in item
            }
            for item in (selection.observations if include_details else ())
        )
        revision_options = {
            "target_field_path": example.field_path,
            "evidence_ids": [item.get("evidence_id") for item in selection.observations],
            "requires_saved_label_reference": True,
            "requires_saved_value_reference": True,
        }
        feasible = []
        for observation in observations:
            saved = next(
                item
                for item in selection.observations
                if item.get("evidence_id") == observation.get("evidence_id")
            )
            observation["observation_kind"] = observation_kind(saved, example.field_path)
            observation["semantic_context"] = saved_semantic_context(saved, example.field_path)
            observation["structure_verified"] = saved.get("local_region_verified") is True
            observation["structure_references"] = saved.get("local_region_anchor_ids", [])
            observation["review_ocr_boxes"] = await self._saved_boxes_for_link(example, saved)
            anchors = [
                box
                for box in observation["review_ocr_boxes"]
                if box.get("bounding_box") == observation.get("bounding_box")
            ]
            observation["original_ocr_label"] = (
                anchors[0].get("text") if len(anchors) == 1 else None
            )
            repairable, revision_reasons, value_references = (
                await self._revision_assessment(context, example, saved, links, checksum, labels)
                if example.reviewed_value is not None
                and checksum is not None
                and run.status.value == "completed"
                else (False, ("source.document_or_value_unavailable",), ())
            )
            observation["revision_eligible"] = repairable
            observation["revision_value_references"] = list(value_references)
            observation["qualification_status"] = (
                "needs_source_revision" if repairable else "blocked"
            )
            missing = []
            if not saved.get("bounding_box"):
                missing.append("source.label_box_missing")
            if not observation["review_ocr_boxes"]:
                missing.append("source.saved_ocr_missing")
            if approved_source_label(saved, labels) is None:
                missing.append("reviewed_source.label_not_approved")
            if saved.get("role_conflicts"):
                missing.append("reviewed_source.role_conflict")
            observation["reason_codes"] = sorted(set((*missing, *revision_reasons)))
            observation["missing_items"] = [code for code in missing if "missing" in code]
            if repairable:
                feasible.append(observation.get("evidence_id"))
        revision_options["evidence_ids"] = feasible
        revision_options["label_required"] = True
        snapshot = original_snapshot
        if link is None:
            if (
                not include_details
                and revision is None
                and checksum is not None
                and example.reviewed_value is not None
                and run.status.value == "completed"
            ):
                for observation in selection.observations:
                    if await self._revision_feasible(
                        context, example, observation, links, checksum, labels
                    ):
                        feasible.append(observation.get("evidence_id"))
                        break
            if feasible and revision is None:
                status = "needs_source_revision"
                revision_options["evidence_ids"] = feasible
                revision_options["label_required"] = True
                reasons = tuple(
                    sorted(set((*selection.reason_codes, "source.human_confirmation_required")))
                )
            else:
                status = "blocked"
                reasons = selection.reason_codes
            return SourceEvidenceSummary(
                status,
                reasons,
                example.run_id,
                example.document_id,
                checksum,
                None,
                None,
                source_catalog_version=example.catalog_version,
                validation_catalog_version=validation_catalog,
                diagnostics=source_diagnostics(example, selection, reasons, labels),
                observations=observations,
                revision_options=revision_options,
                source_snapshot_checksum=snapshot,
                revalidation_reference=revalidation.get("artifact_reference")
                if revalidation
                else None,
                publication_status=publication_status,
                admission_gate={
                    "stage": "pre_admission" if pre_admission else "formal",
                    "status": admission.status.value if admission else None,
                    "requires_human_decision": pre_admission,
                },
                source_precheck={"status": status, "passed": False, "reason_codes": list(reasons)}
                if pre_admission
                else None,
            )
        safe = {
            key: link.get(key)
            for key in (
                "evidence_id",
                "observed_label",
                "page_number",
                "bounding_box",
                "current_value_text",
                "current_value_box",
                "association_verified",
                "human_association_confirmed",
                "current_value_unique",
                "source_scope",
                "role_support",
                "role_conflicts",
                "association_candidates",
                "review_ocr_boxes",
                "context_observations",
            )
            if key in link
        }
        safe["source_qualification"] = "unqualified"
        safe["original_ocr_label"] = next(
            (
                observation.get("original_ocr_label")
                for observation in observations
                if observation.get("evidence_id") == link.get("evidence_id")
            ),
            None,
        )
        safe["semantic_context"] = saved_semantic_context(link, example.field_path)
        if include_details and not safe.get("review_ocr_boxes"):
            try:
                safe["review_ocr_boxes"] = await self._saved_boxes(example, link)
            except ResourceConflictError:
                return SourceEvidenceSummary(
                    "blocked",
                    ("source.saved_ocr_unavailable_or_damaged",),
                    example.run_id,
                    example.document_id,
                    checksum,
                    cast(str | None, safe.get("evidence_id")),
                    safe,
                )
        if revision is not None:
            safe["source_revision"] = {
                "value_box": revision.get("value_box"),
                "value_text": revision.get("value_text"),
                "ocr_reference": revision.get("ocr_reference"),
            }
        reasons: list[str] = []
        if checksum is None or run.status.value != "completed":
            reasons.append("source.document_or_run_unavailable")
        if example.reviewed_value is None:
            reasons.append("source.null_value")
        if not safe.get("current_value_box") and revision is None:
            reasons.append("source.value_box_review_missing")
        pattern = (
            None
            if pre_admission
            else await self._pattern_source.resolve_pattern(
                example,
                persist_validation=False,
                validation_catalog_version=validation_catalog,
            )
        )
        status = "eligible" if pattern is not None else "needs_source_revision"
        if pattern is not None:
            reasons = []
            safe["source_qualification"] = (
                "human_source_revision"
                if revision
                else "automatic_deterministic_binding"
                if link.get("association_verified") is True
                else "human_review_binding"
            )
            for observation in observations:
                if observation.get("evidence_id") == safe.get("evidence_id"):
                    observation["qualification_status"] = "eligible"
                    observation["reason_codes"] = []
                    observation["missing_items"] = []
        if pattern is None:
            reasons.append("source.pattern_unverified")
            label = approved_source_label(link, labels)
            context_reasons = (
                alias_context_reasons(
                    definition,
                    label,
                    link.get("context_observations", []),
                )
                if definition is not None and label is not None
                else ()
            )
            reasons.extend(context_reasons)
            if checksum is not None:
                labels = (
                    {
                        compact_field_label(definition.display_name),
                        *(
                            compact_field_label(a.alias_text)
                            for a in definition.aliases
                            if a.eligible_for_binding
                        ),
                    }
                    if definition is not None
                    else set()
                )
                validation = await self._validator.validate(
                    example,
                    link,
                    links,
                    checksum,
                    labels,
                    lambda v: self._matches(example, v),
                    persist=False,
                    validation_catalog_version=validation_catalog,
                    source_revision=revision,
                    admission_precheck=pre_admission,
                    revalidation_snapshot=revalidation,
                )
                reasons.extend(validation.reason_codes)
                if pre_admission and validation.verified and not context_reasons:
                    status = "precheck_passed"
                    reasons = []
                    safe["source_qualification"] = "admission_source_precheck"
                    for observation in observations:
                        if observation.get("evidence_id") == safe.get("evidence_id"):
                            observation.update(
                                qualification_status="precheck_passed",
                                revision_eligible=False,
                                reason_codes=[],
                                missing_items=[],
                            )
                elif validation.verified and not context_reasons:
                    reasons.append("source.catalog_or_pattern_contract_blocked")
                repairable = {
                    "reviewed_source.explicit_box_review_missing",
                    "source.value_box_review_missing",
                    "source.pattern_unverified",
                }
                if status != "precheck_passed" and any(
                    reason not in repairable for reason in reasons
                ):
                    status = "blocked"
                if (
                    status == "blocked"
                    and example.reviewed_value is not None
                    and not context_reasons
                ):
                    if await self._revision_feasible(
                        context, example, link, links, checksum, labels
                    ):
                        status = "needs_source_revision"
                        reasons.append("source.human_confirmation_required")
            if context_reasons:
                status = "blocked"
                revision_options = None
                for observation in observations:
                    observation["revision_eligible"] = False
        if example.reviewed_value is None or checksum is None or run.status.value != "completed":
            status = "blocked"
        diagnostics = source_diagnostics(example, selection, tuple(sorted(set(reasons))), labels)
        recovery_repository = getattr(self._validator, "_recoveries", None)
        recoveries = (
            await recovery_repository.list_run_review_recoveries(
                example.tenant_id, example.run_id, example.document_id
            )
            if include_details and recovery_repository
            else ()
        )
        matching_recoveries = [
            record for record in recoveries if example.example_id in record.example_ids
        ]
        if len(matching_recoveries) == 1:
            _, diagnostics["conflict_trace"] = trace_source_conflicts(
                matching_recoveries[0].original_result_payload, result.payload, example.field_path
            )
        diagnostics["context_governance"] = {
            "state": "revision_required"
            if "reviewed_source.alias_context_missing" in reasons
            else "unchanged",
            "distance_constraints": [
                {
                    "alias_id": alias.alias_id,
                    "anchor_id": anchor.anchor_id,
                    "max_distance": anchor.max_distance,
                    "relation": anchor.relation.value,
                    "origin": "approved_catalog",
                }
                for alias in (definition.aliases if definition else ())
                if compact_field_label(alias.alias_text)
                == compact_field_label(link.get("observed_label", ""))
                for anchor in alias.context_anchors
                if anchor.max_distance is not None
            ],
        }
        comparisons = result.payload.get("ocr_comparisons", [])
        diagnostics["comparisons"] = [
            {
                key: comparison.get(key)
                for key in (
                    "canonical_field_path",
                    "conflicting_sources",
                    "unresolved_reasons",
                    "status",
                    "evidence_ids",
                )
            }
            for comparison in (comparisons if isinstance(comparisons, list) else [])
            if isinstance(comparison, dict)
            and comparison.get("canonical_field_path") == example.field_path
        ]
        return SourceEvidenceSummary(
            status,
            tuple(sorted(set(reasons))),
            example.run_id,
            example.document_id,
            checksum,
            cast(str | None, safe.get("evidence_id")),
            safe,
            cast(dict[str, Any], revision.get("artifact_reference", {})).get("checksum")
            if revision
            else None,
            cast(dict[str, Any], revision.get("artifact_reference", {})) if revision else None,
            example.catalog_version,
            validation_catalog,
            diagnostics,
            observations,
            revision_options,
            snapshot,
            revalidation.get("artifact_reference") if revalidation else None,
            publication_status,
            admission_gate={
                "stage": "pre_admission" if pre_admission else "formal",
                "status": admission.status.value if admission else None,
                "requires_human_decision": pre_admission,
            },
            source_precheck={
                "status": status,
                "passed": status == "precheck_passed",
                "reason_codes": list(sorted(set(reasons))),
                "artifact_reference": revalidation.get("artifact_reference")
                if revalidation
                else None,
            }
            if pre_admission
            else None,
        )

    async def revise(
        self,
        context: TrustedTenantContext,
        example: ReviewedExample,
        *,
        expected_revision: int,
        document_checksum: str,
        evidence_id: str,
        ocr_reference: str,
        reason: str,
        target_field_path: str | None = None,
        label_ocr_reference: str | None = None,
        source_snapshot_checksum: str | None = None,
    ) -> SourceEvidenceSummary:
        if context.tenant_id != example.tenant_id:
            raise ResourceNotFoundError("Reviewed example was not found")
        if not reason.strip():
            raise BadRequestError("Source revision reason is required")
        admission = await self._admissions.get(context.tenant_id, example.example_id)
        if (
            admission is None
            or not example.is_reviewed
            or not example.is_valid
            or admission.status
            not in {
                MemoryAdmissionStatus.APPROVED,
                MemoryAdmissionStatus.PENDING,
                MemoryAdmissionStatus.QUARANTINED,
            }
        ):
            raise ResourceConflictError("Memory admission is not eligible for source revision")
        pre_admission = admission.status is not MemoryAdmissionStatus.APPROVED
        if expected_revision != admission.revision:
            raise ResourceConflictError("Memory admission revision is stale")
        actual_checksum = await self._document_checksum(context.tenant_id, example.document_id)
        if actual_checksum is None or actual_checksum != document_checksum:
            raise ResourceConflictError("Source document checksum changed")
        document = await self._documents.get_document(example.document_id, context.tenant_id)
        if document is None or not await self._artifacts.verify_original_content(
            document.storage_uri, document_checksum
        ):
            raise ResourceConflictError("Source original is unavailable or damaged")
        result = await self._queries.get_result(example.run_id, context.tenant_id)
        if result is None or result.document_id != example.document_id:
            raise ResourceNotFoundError("Saved extraction result was not found")
        links = result.payload.get("field_binding_evidence")
        if not isinstance(links, list):
            raise ResourceConflictError("Saved field binding evidence is unavailable")
        from invoice_intelligence.application.services.source_evidence_resolution import (
            source_snapshot_checksum as snapshot_checksum,
        )

        snapshot = snapshot_checksum(links)
        revalidation = (
            await self._revalidation.load_precheck(example)
            if pre_admission and self._revalidation is not None
            else await self._validator.revalidation(example)
        )
        effective = (
            revalidation["result"]
            if revalidation
            else await self._validator.effective_payload(example, result.payload)
        )
        links = effective.get("field_binding_evidence", links)
        binding_catalog = (
            str(revalidation["scope"]["catalog_version"])
            if revalidation
            else example.catalog_version
        )
        if source_snapshot_checksum is not None and source_snapshot_checksum != snapshot:
            raise ResourceConflictError("Source evidence snapshot changed")
        target_field_path = target_field_path or example.field_path
        if target_field_path != example.field_path:
            raise BadRequestError("Source revision target field does not match the reviewed field")
        link = next(
            (
                item
                for item in links
                if isinstance(item, dict) and item.get("evidence_id") == evidence_id
            ),
            None,
        )
        if link is None:
            raise BadRequestError("Evidence observation was not saved for this Run")
        if label_ocr_reference is not None:
            label_boxes = await self._saved_boxes_for_link(example, link)
            label = next(
                (box for box in label_boxes if box.get("reference_id") == label_ocr_reference), None
            )
            if label is None or label.get("bounding_box") != link.get("bounding_box"):
                raise BadRequestError("Selected label reference is not the saved label box")
        boxes = await self._saved_boxes(example, link)
        if not boxes:
            boxes = await self._saved_boxes_for_link(example, link)
        if not boxes:
            raise ResourceConflictError("Saved OCR value boxes are unavailable")
        box = next(
            (
                item
                for item in boxes
                if isinstance(item, dict) and item.get("reference_id") == ocr_reference
            ),
            None,
        )
        # 与可修订预检一致：旧观察无匹配值时，核对完整保存 OCR 的真实引用。
        if box is None and not any(self._matches(example, item.get("text")) for item in boxes):
            saved_boxes = await self._saved_boxes_for_link(example, link)
            box = next(
                (item for item in saved_boxes if item.get("reference_id") == ocr_reference), None
            )
        if box is None or not isinstance(box.get("bounding_box"), list):
            raise BadRequestError("Selected OCR value box is not part of the saved evidence")
        value = box.get("text")
        if example.reviewed_value is None or not isinstance(value, str) or not value.strip():
            raise BadRequestError("A non-empty reviewed value and OCR value box are required")
        if not self._matches(example, value):
            raise BadRequestError("Selected OCR value does not match the reviewed value")
        candidates = [
            c
            for c in cast(list[Any], link.get("association_candidates", []))
            if isinstance(c, dict)
            and c.get("field_path") == example.field_path
            and c.get("value_box") == box["bounding_box"]
            and c.get("source_scope") == box.get("source_scope")
            and self._matches(example, c.get("value_text"))
        ]
        if not candidates:
            candidates = [
                {
                    "field_path": example.field_path,
                    "value_box": box["bounding_box"],
                    "value_text": value,
                    "source_scope": box.get("source_scope"),
                    "relation": "inline"
                    if box["bounding_box"] == link.get("bounding_box")
                    else "adjacent",
                }
            ]
        if len(candidates) != 1:
            raise ResourceConflictError("Selected OCR box lacks a unique current field association")
        # 缺少机器目标决定时，人工选择仍必须落在已保存的目标候选上。
        link = {
            **link,
            "binding_decision": {
                **(
                    link.get("binding_decision")
                    if isinstance(link.get("binding_decision"), dict)
                    else {}
                ),
                "status": "accepted",
                "selected_canonical_field_path": example.field_path,
                "schema_version": example.schema_version,
                "catalog_version": binding_catalog,
            },
            "current_value_box": box["bounding_box"],
            "current_value_text": value,
            "human_association_confirmed": True,
            "current_value_unique": True,
            "association_candidates": [
                *link.get("association_candidates", []),
                *(
                    candidates
                    if candidates[0] not in link.get("association_candidates", [])
                    else []
                ),
            ],
        }
        payload: dict[str, Any] = {
            "version": "source_evidence_revision_v2",
            "policy_version": "source-evidence-revision-v2",
            "source_snapshot_checksum": snapshot,
            "tenant_id": context.tenant_id,
            "example_id": example.example_id,
            "run_id": example.run_id,
            "document_id": example.document_id,
            "document_checksum": document_checksum,
            "field_path": example.field_path,
            "schema_version": example.schema_version,
            "catalog_version": example.catalog_version,
            "evidence_id": evidence_id,
            "ocr_reference": ocr_reference,
            "label_ocr_reference": label_ocr_reference,
            "value_text": value,
            "value_box": box["bounding_box"],
            "reason": reason.strip(),
            "actor_id": context.actor_id,
            "admission_revision": admission.revision,
            "example_fingerprint": example.fingerprint,
            "association_candidate": candidates[0],
        }
        definition = await self._pattern_source.approved_definition(example)
        if definition is None or not definition.is_valid:
            raise ResourceConflictError("Source catalog is unavailable")
        payload["validation_catalog_version"] = definition.catalog_version.value
        payload["binding_catalog_version"] = binding_catalog
        if revalidation is not None:
            payload["revalidation_scope_checksum"] = snapshot_checksum(revalidation["scope"])
        labels = {
            compact_field_label(definition.display_name),
            *(
                compact_field_label(a.alias_text)
                for a in definition.aliases
                if a.eligible_for_binding
            ),
        }
        validated = await self._validator.validate(
            example,
            link,
            links,
            document_checksum,
            labels,
            lambda v: self._matches(example, v),
            source_revision=payload,
            persist=False,
            validation_catalog_version=definition.catalog_version.value,
            admission_precheck=pre_admission,
            revalidation_snapshot=revalidation,
        )
        if not validated.verified:
            raise ResourceConflictError(
                "Source evidence validation blocked: " + ",".join(validated.reason_codes)
            )
        current = await self._admissions.get(context.tenant_id, example.example_id)
        latest_result = await self._queries.get_result(example.run_id, context.tenant_id)
        if (
            current != admission
            or latest_result is None
            or snapshot_checksum(latest_result.payload.get("field_binding_evidence", []))
            != snapshot
            or await self._document_checksum(context.tenant_id, example.document_id)
            != document_checksum
            or await self._pattern_source.approved_definition(example) != definition
        ):
            raise ResourceConflictError("Source evidence snapshot changed")
        fingerprint = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        if pre_admission:
            payload["purpose"] = "admission_source_revision"
            key = snapshot_checksum(
                {
                    "purpose": "admission_source_revision",
                    "example_id": example.example_id,
                    "revision": admission.revision,
                    "document_checksum": document_checksum,
                    "source_snapshot_checksum": snapshot,
                }
            )
            await self._artifacts.store_reviewed_source_validation(
                context.tenant_id, example.document_id, key, payload
            )
        else:
            await self._artifacts.store_source_evidence_revision(
                context.tenant_id, example.document_id, example.example_id, fingerprint, payload
            )
        return await self.summarize(context, example)

    async def _revision_feasible(
        self,
        context: TrustedTenantContext,
        example: ReviewedExample,
        link: dict[str, Any],
        links: list[Any],
        checksum: str,
        labels: set[str],
    ) -> bool:
        feasible, _, _ = await self._revision_assessment(
            context, example, link, links, checksum, labels
        )
        return feasible

    async def _revision_assessment(
        self,
        context: TrustedTenantContext,
        example: ReviewedExample,
        link: dict[str, Any],
        links: list[Any],
        checksum: str,
        labels: set[str],
    ) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
        """只计算人工确认的可行性，不存储确认、不赋予模式资格。"""
        if approved_source_label(link, labels) is None:
            return False, ("reviewed_source.label_not_approved",), ()
        admission = await self._admissions.get(context.tenant_id, example.example_id)
        if (
            admission is None
            or not example.is_reviewed
            or not example.is_valid
            or admission.status
            not in {
                MemoryAdmissionStatus.APPROVED,
                MemoryAdmissionStatus.PENDING,
                MemoryAdmissionStatus.QUARANTINED,
            }
        ):
            return False, ("reviewed_source.not_eligible",), ()
        pre_admission = admission.status is not MemoryAdmissionStatus.APPROVED
        boxes = [
            box
            for box in await self._saved_boxes(example, link)
            if self._matches(example, box.get("text"))
        ]
        if not boxes:
            boxes = [
                box
                for box in await self._saved_boxes_for_link(example, link)
                if self._matches(example, box.get("text"))
            ]
        if len(boxes) > 24:
            return False, ("source.revision_candidate_limit_exceeded",), ()
        if not boxes:
            return False, ("reviewed_source.value_reference_missing",), ()
        valid: set[str] = set()
        definition = await self._pattern_source.approved_definition(example)
        revalidation = (
            await self._revalidation.load_precheck(example)
            if pre_admission and self._revalidation is not None
            else await self._validator.revalidation(example)
        )
        reasons: set[str] = set()
        for box in boxes:
            candidates = [
                c
                for c in link.get("association_candidates", [])
                if isinstance(c, dict)
                and c.get("field_path") == example.field_path
                and c.get("value_box") == box.get("bounding_box")
                and c.get("source_scope") == box.get("source_scope")
            ]
            if len(candidates) > 1:
                reasons.add("reviewed_source.multiple_value_claims")
                continue
            if not candidates:
                candidates = [
                    {
                        "field_path": example.field_path,
                        "value_box": box.get("bounding_box"),
                        "value_text": box.get("text"),
                        "source_scope": box.get("source_scope"),
                        "relation": "inline"
                        if box.get("bounding_box") == link.get("bounding_box")
                        else "adjacent",
                    }
                ]
            proposed = {
                "tenant_id": example.tenant_id,
                "example_id": example.example_id,
                "document_id": example.document_id,
                "document_checksum": checksum,
                "field_path": example.field_path,
                "evidence_id": link.get("evidence_id"),
                "run_id": example.run_id,
                "schema_version": example.schema_version,
                "catalog_version": example.catalog_version,
                "admission_revision": admission.revision,
                "example_fingerprint": example.fingerprint,
                "value_text": box.get("text"),
                "value_box": box.get("bounding_box"),
                "ocr_reference": box.get("reference_id"),
                "association_candidate": candidates[0],
                "binding_catalog_version": str(revalidation["scope"]["catalog_version"])
                if revalidation
                else example.catalog_version,
            }
            result = await self._validator.validate(
                example,
                link,
                links,
                checksum,
                labels,
                lambda value: self._matches(example, value),
                source_revision=proposed,
                persist=False,
                validation_catalog_version=definition.catalog_version.value if definition else None,
                admission_precheck=pre_admission,
                revalidation_snapshot=revalidation,
            )
            if result.verified and isinstance(box.get("reference_id"), str):
                valid.add(box["reference_id"])
            else:
                reasons.update(result.reason_codes)
        return bool(valid), () if valid else tuple(sorted(reasons)), tuple(sorted(valid))

    async def _document_checksum(self, tenant_id: str, document_id: str) -> str | None:
        document = await self._documents.get_document(document_id, tenant_id)
        if document is None or document.storage_status != "available":
            return None
        expiry = getattr(document, "retention_until", None)
        if expiry is not None:
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            if expiry <= datetime.now(UTC):
                return None
        return document.checksum

    async def _saved_boxes(
        self, example: ReviewedExample, link: dict[str, Any]
    ) -> list[dict[str, Any]]:
        saved = link.get("review_ocr_boxes")
        if isinstance(saved, list) and saved:
            return [box for box in saved if isinstance(box, dict)]
        scopes = {
            c.get("source_scope")
            for c in link.get("association_candidates", [])
            if isinstance(c, dict) and c.get("field_path") == example.field_path
        }
        if len(scopes) != 1 or None in scopes:
            return []
        observations, _ = await self._status_saved_ocr(example)
        current = [
            o
            for o in observations
            if o.page_number == link.get("page_number")
            and scope(o) in scopes
            and o.bounding_box is not None
        ]
        if len(current) > 256:
            return []
        return [
            {
                "reference_id": reference(o),
                "text": o.observed_text.strip(),
                "bounding_box": list(o.bounding_box or ()),
                "source_scope": scope(o),
            }
            for o in current
        ]

    async def _saved_boxes_for_link(
        self, example: ReviewedExample, link: dict[str, Any]
    ) -> list[dict[str, Any]]:
        observations, _ = await self._status_saved_ocr(example)
        return [
            {
                "reference_id": reference(item),
                "text": item.observed_text.strip(),
                "bounding_box": list(item.bounding_box or ()),
                "source_scope": scope(item),
            }
            for item in observations
            if item.page_number == link.get("page_number")
            and (link.get("source_scope") is None or scope(item) == link.get("source_scope"))
            and item.bounding_box is not None
        ]

    async def _status_saved_ocr(self, example: ReviewedExample) -> SavedOCRSnapshot:
        cache = _STATUS_OCR_READS.get()
        key = (id(self._artifacts), example.tenant_id, example.document_id, example.created_at)
        if cache is not None and key in cache:
            return cache[key]
        result = await self._artifacts.load_saved_ocr(
            example.tenant_id,
            example.document_id,
            created_before=example.created_at,
        )
        if cache is not None:
            cache[key] = result
        return result
