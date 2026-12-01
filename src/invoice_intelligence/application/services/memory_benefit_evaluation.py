"""Read-only paired extraction evaluation against independent invoice gold."""

import logging
import math
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, cast

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.index_integrity import IndexIntegrityVerifier
from invoice_intelligence.application.ports.workflow import ExtractionStateCodec
from invoice_intelligence.application.services.document_artifacts import (
    DocumentArtifactService,
    evaluation_extraction_payload,
)
from invoice_intelligence.application.services.example_retrieval import (
    HybridExampleRetrievalService,
)
from invoice_intelligence.application.services.extraction_validation import (
    EvidenceBasedExtractionValidator,
    current_field_link_status,
    current_reread_eligibility,
)
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.amounts import CURRENT_EVIDENCE_POLICY_VERSION
from invoice_intelligence.domain.collection_methods import COLLECTION_METHOD_POLICY_VERSION
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import (
    ExampleProjectionContract,
    IndexVersion,
    ReviewedExamplePromptContext,
    ReviewedExamplePromptReference,
)
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    OCRComparisonOutcome,
    Readability,
    VisionPromptContext,
)
from invoice_intelligence.domain.field_semantics import FieldBindingStatus
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.value_comparison import (
    NAME_COMPARISON_POLICY_VERSION,
    PARTY_NAME_FIELDS,
    comparable_party_name,
)
from invoice_intelligence.domain.workflow import SignalVerdict, ValidationRoute

FIELD_PATHS = frozenset(InvoiceExtraction.model_fields)
_SAFE_OCR_REASONS = frozenset(
    {
        "ocr_comparison.automatic_fill_forbidden",
        "ocr_comparison.corroborated",
        "ocr_comparison.field_binding_unavailable",
        "ocr_comparison.field_binding_unresolved",
        "ocr_comparison.field_risk_requires_review",
        "ocr_comparison.insufficient_comparable_evidence",
        "ocr_comparison.majority_vote_forbidden",
        "ocr_comparison.ocr_only",
        "ocr_comparison.ocr_unavailable",
        "ocr_comparison.positive_validation_only",
        "ocr_comparison.provider_partial_unavailable",
        "ocr_comparison.safe_degradation",
        "ocr_comparison.source_conflict",
        "ocr_comparison.value_normalization_unresolved",
        "ocr_comparison.value_position_unresolved",
        "ocr_comparison.vision_candidates_unresolved",
        "ocr_comparison.vision_field_binding_unavailable",
        "ocr_comparison.vision_only",
    }
)
_SAFE_BINDING_REASONS = frozenset(
    {
        "field_binding.active_index_unavailable",
        "field_binding.ambiguous_alias_requires_context",
        "field_binding.ambiguous_candidates",
        "field_binding.compact_label_conflict",
        "field_binding.current_context_missing",
        "field_binding.current_position_or_value_missing",
        "field_binding.detail_instance_ambiguous",
        "field_binding.detail_instance_unavailable",
        "field_binding.index_scope_mismatch",
        "field_binding.margin_below_acceptance",
        "field_binding.model_ambiguous",
        "field_binding.model_candidate_not_top",
        "field_binding.model_margin_below_acceptance",
        "field_binding.model_rerank_disagrees",
        "field_binding.model_retrieval_disagrees",
        "field_binding.model_score_below_acceptance",
        "field_binding.model_unavailable",
        "field_binding.model_unrelated",
        "field_binding.negative_alias_match",
        "field_binding.negative_context_anchor",
        "field_binding.no_candidate",
        "field_binding.no_qualified_candidate",
        "field_binding.normalized_label_empty",
        "field_binding.required_alias_context_missing",
        "field_binding.rerank_result_missing",
        "field_binding.rerank_score_below_threshold",
        "field_binding.retrieval_unavailable",
        "field_binding.score_below_acceptance",
        "field_binding.value_type_incompatible",
        "field_binding.value_type_unavailable",
    }
)
_LOGGER = logging.getLogger(__name__)
VERSION_KEYS = (
    "schema_version",
    "model_version",
    "prompt_version",
    "catalog_version",
)


class PairedEvaluationOCRUnavailableError(ValueError):
    """配对评估所需的 OCR 证据暂不可用。"""


@contextmanager
def _evaluation_stage(
    tenant_id: str,
    document_id: str,
    stage: str,
    *,
    job_id: str | None,
    variant: str | None = None,
) -> Iterator[None]:
    extra = {
        "tenant_id": tenant_id,
        "document_id": document_id,
        "job_id": job_id,
        "stage": stage,
        "variant": variant,
    }
    started = time.perf_counter()
    _LOGGER.info("evaluation_stage_started", extra=extra)
    try:
        yield
    except BaseException as exc:
        _LOGGER.warning(
            "evaluation_stage_finished",
            extra={
                **extra,
                "outcome": "failed",
                "error_type": type(exc).__name__,
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            },
        )
        raise
    else:
        _LOGGER.info(
            "evaluation_stage_finished",
            extra={
                **extra,
                "outcome": "completed",
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            },
        )


class MemoryBenefitLeakageRepository(Protocol):
    async def has_indexed_source(
        self, tenant_id: str, index_version: str, document_checksum: str
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class FrozenInvoiceGold:
    """Complete independent truth and an isolated reference to the same source bytes."""

    case_id: str
    document: DocumentReference
    template_group: str
    invoice: InvoiceExtraction
    versions: dict[str, str]
    unreadable_paths: frozenset[str] = frozenset()

    @classmethod
    def from_row(cls, row: dict[str, Any], document: DocumentReference) -> "FrozenInvoiceGold":
        if row.get("gold_complete") is not True:
            raise ValueError("Gold case must be independently complete")
        if row.get("document_checksum") != document.checksum:
            raise ValueError("Gold case document checksum does not match evidence")
        fields = row.get("fields")
        if not isinstance(fields, dict) or set(fields) != FIELD_PATHS:
            raise ValueError("Gold case must contain every current Schema field")
        case_id, template = row.get("case_id"), row.get("template_group")
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError("Gold case identifier is missing")
        if not isinstance(template, str) or not template.strip():
            raise ValueError("Gold case template group is missing")
        versions: dict[str, str] = {}
        for key in VERSION_KEYS:
            value = row.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Gold case has incomplete version bindings")
            versions[key] = value
        index_version = row.get("index_version", "")
        if not isinstance(index_version, str):
            raise ValueError("Gold case has an invalid legacy index binding")
        versions["index_version"] = index_version
        values: dict[str, object] = {}
        for path, item in fields.items():
            if not isinstance(item, dict) or item.get("state") not in {
                "present",
                "absent",
                "unreadable",
            }:
                raise ValueError(f"Gold field validation failed:{path}:invalid_state")
            value = item.get("value")
            if (item["state"] == "present") != (value is not None):
                raise ValueError(f"Gold field validation failed:{path}:state_value_conflict")
            if item["state"] == "present":
                page, box, observed = (
                    item.get("page_number"),
                    item.get("bounding_box"),
                    item.get("observed_text"),
                )
                if (
                    type(page) is not int
                    or page <= 0
                    or not isinstance(box, list)
                    or len(box) != 4
                    or any(type(number) not in {int, float} for number in box)
                    or any(not math.isfinite(number) for number in box)
                    or box[0] < 0
                    or box[1] < 0
                    or box[2] <= box[0]
                    or box[3] <= box[1]
                    or box[2] > 1
                    or box[3] > 1
                    or not isinstance(observed, str)
                    or not observed.strip()
                ):
                    raise ValueError(f"Gold field validation failed:{path}:evidence_missing")
            values[path] = value
        return cls(
            case_id=case_id,
            document=document,
            template_group=template,
            invoice=InvoiceExtraction.model_validate(values),
            versions=versions,
            unreadable_paths=frozenset(
                path for path, item in fields.items() if item["state"] == "unreadable"
            ),
        )


class MemoryBenefitEvaluationService:
    """Run three real extraction paths without persisting artifacts or retrieval traces."""

    def __init__(
        self,
        *,
        extraction_service: VisionExtractionService[InvoiceExtraction],
        validator: EvidenceBasedExtractionValidator,
        example_retrieval: HybridExampleRetrievalService,
        leakage_repository: MemoryBenefitLeakageRepository,
        field_semantic_catalog: FieldSemanticCatalog[InvoiceExtraction],
        runtime_versions: Mapping[str, str],
        artifacts: DocumentArtifactService | None = None,
        codec: ExtractionStateCodec | None = None,
        integrity_verifier: IndexIntegrityVerifier | None = None,
        runtime_policy_versions: Mapping[str, str] | None = None,
    ) -> None:
        if set(runtime_versions) != {"schema_version", "model_version", "prompt_version"} or any(
            not value.strip() for value in runtime_versions.values()
        ):
            raise ValueError("Evaluation requires configured runtime version bindings")
        self._extraction = extraction_service
        self._validator = validator
        self._retrieval = example_retrieval
        self._leakage_repository = leakage_repository
        self._catalog = field_semantic_catalog
        self._runtime_versions = dict(runtime_versions)
        if (artifacts is None) != (codec is None):
            raise ValueError("Evaluation evidence storage requires its codec")
        self._artifacts = artifacts
        self._codec = codec
        self._integrity_verifier = integrity_verifier
        self._runtime_policy_versions = dict(runtime_policy_versions or {})

    async def active_value_blind_index_version(self, tenant_id: str) -> str:
        active = await self._retrieval.active_index_governance(tenant_id)
        if (
            active is None
            or active.projection_contract is not ExampleProjectionContract.FIELD_PATTERN_V1
        ):
            raise ValueError("Paired evaluation requires an active value-blind index")
        return active.index_version.value

    async def index_content_digest(self, tenant_id: str, index_version: str) -> str:
        record = await self._retrieval.index_governance(tenant_id, IndexVersion(index_version))
        if (
            record is None
            or record.tenant_id != tenant_id
            or not record.is_valid
            or record.schema_version != self._runtime_versions["schema_version"]
            or record.projection_contract is not ExampleProjectionContract.FIELD_PATTERN_V1
            or record.projection_counts.indexed == 0
            or record.projection_counts.total != record.projection_counts.indexed
            or self._integrity_verifier is None
        ):
            raise ValueError("Isolated field-pattern index is not ready")
        digest = await self._integrity_verifier.verified_example_digest(
            tenant_id,
            record.index_version,
        )
        if digest is None:
            raise ValueError("Isolated field-pattern index integrity failed")
        return digest

    async def active_runtime_bindings(
        self,
        tenant_id: str,
        *,
        index_version: str | None = None,
    ) -> dict[str, str]:
        definitions = await self._catalog.list_definitions(tenant_id)
        if not definitions:
            raise ValueError("Paired evaluation requires an active field catalog")
        if index_version is not None:
            await self.index_content_digest(tenant_id, index_version)
        return {
            **self._runtime_versions,
            "catalog_version": definitions[0].catalog_version.value,
            "index_version": index_version
            or await self.active_value_blind_index_version(tenant_id),
        }

    def checkpoint_model_versions(self) -> dict[str, str]:
        return {
            **self._retrieval.evaluation_model_versions(),
            **self._runtime_policy_versions,
            "name_comparison_policy_version": NAME_COMPARISON_POLICY_VERSION,
            "current_evidence_policy_version": CURRENT_EVIDENCE_POLICY_VERSION,
            "collection_method_policy_version": COLLECTION_METHOD_POLICY_VERSION,
            "pattern_requalification_policy_version": (
                "field-pattern-requalification-v4-approved-variants"
            ),
            "pattern_response_contract_policy_version": "explicit-object-envelope-v1",
            "pattern_input_selection_policy_version": "whole-field-groups-review-first-v2",
            "table_form_discrimination_policy_version": "verified-label-value-columns-v3",
            "detail_column_exclusion_policy_version": "current-detail-column-exclusion-v1",
            "unresolved_value_conflict_policy_version": "accepted-source-conflict-v1",
            "current_candidate_retention_policy_version": "current-label-candidates-v1",
            "field_binding_acceptance_policy_version": "current-evidence-alias-support-v1",
            "amount_rendering_row_policy_version": "explicit-rendering-row-v2-ocr-whitespace",
            "semantic_context_policy_version": "semantic_context_v1",
            "baseline_recovery_policy_version": "paired-baseline-recovery-v1",
        }

    async def run_case(
        self,
        *,
        tenant_id: str,
        gold: FrozenInvoiceGold,
        job_id: str | None = None,
        index_version: str | None = None,
        index_content_digest: str | None = None,
        excluded_document_ids: tuple[str, ...] = (),
        excluded_checksums: tuple[str, ...] = (),
    ) -> tuple[dict[str, object], ...]:
        if not tenant_id.strip() or tenant_id != tenant_id.strip():
            raise ValueError("Evaluation requires a trusted tenant scope")
        if gold.versions["schema_version"] != self._runtime_versions["schema_version"]:
            raise ValueError("Gold case Schema version is not supported")
        if (
            job_id is not None
            and index_version is not None
            and (self._artifacts is None or self._codec is None)
        ):
            raise ResourceConflictError("Strict benefit evaluation requires baseline storage")
        definitions = await self._catalog.list_definitions(tenant_id)
        if not definitions:
            raise ValueError("Paired evaluation requires an active field catalog")
        if index_version is not None and (
            index_content_digest is None
            or await self.index_content_digest(tenant_id, index_version) != index_content_digest
        ):
            raise ValueError("Isolated index content changed")
        active = (
            await self._retrieval.index_governance(tenant_id, IndexVersion(index_version))
            if index_version is not None
            else await self._retrieval.active_index_governance(tenant_id)
        )
        if (
            active is None
            or active.projection_contract is not ExampleProjectionContract.FIELD_PATTERN_V1
        ):
            raise ValueError("Paired evaluation requires an active value-blind index")
        active_index = active.index_version
        runtime_bindings = {
            **self._runtime_versions,
            "catalog_version": definitions[0].catalog_version.value,
            "index_version": active_index.value,
        }
        document_id = gold.document.document_id
        with _evaluation_stage(
            tenant_id,
            document_id,
            "index_source_check",
            job_id=job_id,
        ):
            index_source_overlap = await self._leakage_repository.has_indexed_source(
                tenant_id, active_index.value, gold.document.checksum
            )

        started = time.perf_counter()
        vision: ExtractionResult[InvoiceExtraction] | None = None
        vision_ms = 0.0

        def capture_vision(result: ExtractionResult[InvoiceExtraction]) -> None:
            nonlocal vision, vision_ms
            vision = result
            vision_ms = (time.perf_counter() - started) * 1000
            _LOGGER.info(
                "evaluation_vision_baseline_captured",
                extra={
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "job_id": job_id,
                    "stage": "vision_baseline",
                    "duration_ms": round(vision_ms, 3),
                    "field_evidence_count": len(result.field_evidence),
                },
            )

        baseline_reference = None
        baseline_bindings = {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "job_id": job_id,
            "document_checksum": gold.document.checksum,
            "versions": dict(runtime_bindings),
            "policies": self.checkpoint_model_versions(),
        }
        saved = None
        if job_id is not None and self._artifacts is not None and self._codec is not None:
            saved = await self._artifacts.load_evaluation_baseline(
                tenant_id=tenant_id,
                document_id=document_id,
                job_id=job_id,
            )
        if saved is not None:
            payload, baseline_reference = saved
            if any(payload.get(key) != value for key, value in baseline_bindings.items()):
                raise ResourceConflictError("Evaluation baseline bindings changed")
            try:
                if self._codec is None:
                    raise ValueError("Evaluation baseline codec is unavailable")
                for key in ("vision", "vision_ocr"):
                    if not isinstance(payload.get(key), dict):
                        raise ValueError("Evaluation baseline extraction is invalid")
                durations = (payload.get("vision_ms"), payload.get("ocr_ms"))
                if any(
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or not math.isfinite(value)
                    or value < 0
                    for value in durations
                ):
                    raise ValueError("Evaluation baseline timing is invalid")
                vision = self._codec.load(
                    cast(dict[str, JsonValue], payload["vision"]), InvoiceExtraction
                )
                vision_ocr = self._codec.load(
                    cast(dict[str, JsonValue], payload["vision_ocr"]), InvoiceExtraction
                )
                if not vision_ocr.raw_ocr_observations:
                    raise ValueError("Evaluation baseline OCR source evidence is missing")
                vision_ms, ocr_ms = cast(tuple[float, float], durations)
            except Exception as exc:
                raise ResourceConflictError("Evaluation baseline cannot be restored") from exc
            _LOGGER.info(
                "evaluation_baseline_reused",
                extra={
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "job_id": job_id,
                    "stage": "vision_baseline",
                    "duration_ms": round(vision_ms, 3),
                },
            )
        else:
            with _evaluation_stage(
                tenant_id,
                document_id,
                "vision_ocr_extraction",
                job_id=job_id,
                variant="vision_ocr",
            ):
                vision_ocr = await self._extraction.extract(
                    gold.document,
                    InvoiceExtraction,
                    tenant_id,
                    include_ocr=True,
                    persist_artifacts=False,
                    targeted_reread_mode="off",
                    vision_baseline_sink=capture_vision,
                )
            ocr_ms = (time.perf_counter() - started) * 1000
        if vision is None:
            raise ValueError("Vision baseline was not captured before OCR comparison")
        with _evaluation_stage(
            tenant_id,
            document_id,
            "ocr_evidence_check",
            job_id=job_id,
            variant="vision_ocr",
        ):
            self._require_ocr(vision_ocr)

        if (
            saved is None
            and job_id is not None
            and self._artifacts is not None
            and self._codec is not None
        ):
            baseline_reference = await self._artifacts.store_evaluation_evidence(
                tenant_id=tenant_id,
                document_id=document_id,
                job_id=job_id,
                stage="baseline",
                payload={
                    **cast(dict[str, JsonValue], baseline_bindings),
                    "vision_ms": vision_ms,
                    "ocr_ms": ocr_ms,
                    "vision": evaluation_extraction_payload(self._codec, vision),
                    "vision_ocr": evaluation_extraction_payload(self._codec, vision_ocr),
                },
            )

        with _evaluation_stage(
            tenant_id,
            document_id,
            "memory_candidate_selection",
            job_id=job_id,
            variant="vision_ocr_memory",
        ):
            catalog = await self._catalog.prompt_catalog(tenant_id)
            approved_paths = {
                item.canonical_field_path
                for item in catalog.definitions
                if item.approved_aliases or item.negative_aliases or item.context_anchors
            }
            eligible_paths, eligibility_reasons = self._eligible_reread_paths(
                vision_ocr,
                approved_paths,
            )
            review_paths = {
                item.field_path
                for item in self._validator.validate(vision_ocr).field_decisions
                if item.route is ValidationRoute.REVIEW_REQUIRED and item.field_path is not None
            }
            review_with_rules = review_paths & approved_paths
            current_evidence_paths = {
                item.field_path
                for item in vision_ocr.field_evidence
                if item.source is EvidenceSource.VISUAL
                and item.page_number is not None
                and item.candidate_values
                and item.readability is not Readability.MISSING
            }
            current_evidence_paths.update(
                path
                for path in eligible_paths
                if current_reread_eligibility(vision_ocr, path) == "eligible_label_anchor"
            )
            current_evidence_paths.update(
                path
                for link in vision_ocr.field_binding_evidence
                if link.document_id == document_id and link.bounding_box is not None
                for path in link.candidate_field_paths
            )
            retrieval_paths = tuple(
                sorted(
                    review_with_rules & current_evidence_paths,
                    key=lambda path: (
                        current_field_link_status(vision_ocr, path) != "unique_link",
                        path,
                    ),
                )
            )
            _LOGGER.info(
                "evaluation_reread_eligibility",
                extra={
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "job_id": job_id,
                    "stage": "memory_candidate_selection",
                    "reason_counts": dict(sorted(Counter(eligibility_reasons.values()).items())),
                    "review_with_rules_count": len(review_with_rules),
                    "retrieval_candidate_count": len(retrieval_paths),
                },
            )
        started = time.perf_counter()
        reviewed = None
        if retrieval_paths:
            with _evaluation_stage(
                tenant_id,
                document_id,
                "memory_retrieval",
                job_id=job_id,
                variant="vision_ocr_memory",
            ):
                reviewed = await self._retrieval.retrieve_for_extraction(
                    tenant_id,
                    vision_ocr.invoice,
                    tuple(
                        item
                        for item in vision_ocr.field_evidence
                        if item.field_path in retrieval_paths
                    ),
                    persist_telemetry=False,
                    fail_on_error=True,
                    binding_evidence=vision_ocr.field_binding_evidence,
                    document_id=document_id,
                    index_version=active_index if index_version is not None else None,
                    excluded_document_ids=excluded_document_ids,
                    excluded_checksums=excluded_checksums,
                )
        focus = self._focus_paths(vision_ocr, reviewed, eligible_paths)
        retrieved_ids = self._retrieved_ids(reviewed)
        case_paths = {item.field_path for item in self._references(reviewed)} if reviewed else set()
        hint_types = (
            {item.field_path: item.label_type.value for item in self._references(reviewed)}
            if reviewed is not None
            else {}
        )
        _LOGGER.info(
            "evaluation_memory_focus_selected",
            extra={
                "tenant_id": tenant_id,
                "document_id": document_id,
                "job_id": job_id,
                "stage": "memory_focus",
                "retrieval_count": len(retrieved_ids),
                "focus_count": len(focus),
            },
        )
        if reviewed is not None and any(
            reference.index_version.value != active_index.value
            for reference in self._references(reviewed)
        ):
            raise ValueError("Retrieved case index version differs from active index")
        if index_version is not None:
            if await self.index_content_digest(tenant_id, index_version) != index_content_digest:
                raise ValueError("Isolated index content changed")
        else:
            current_index = await self._retrieval.active_index_version(tenant_id)
            if current_index is None or current_index.value != active_index.value:
                raise ValueError("Active index changed during paired evaluation")
        attempted_paths: tuple[str, ...] = ()
        if getattr(self._extraction, "has_pattern_matching", False):
            memory = await self._extraction.match_baseline_patterns(
                gold.document,
                vision_ocr,
                tenant_id,
                reviewed,
                excluded_document_ids=excluded_document_ids,
                excluded_checksums=excluded_checksums,
            )
        elif focus:
            with _evaluation_stage(
                tenant_id,
                document_id,
                "memory_reread",
                job_id=job_id,
                variant="vision_ocr_memory",
            ):
                memory, attempted_paths = await self._extraction.reread_baseline(
                    gold.document,
                    vision_ocr,
                    InvoiceExtraction,
                    tenant_id,
                    VisionPromptContext(
                        reviewed_examples=reviewed,
                        focus_field_paths=focus,
                        field_semantic_catalog=catalog,
                    ),
                )
        else:
            from invoice_intelligence.application.services.field_patterns import (
                attach_pattern_references,
            )

            memory = attach_pattern_references(vision_ocr, reviewed)
            _LOGGER.info(
                "evaluation_memory_reread_skipped",
                extra={
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "job_id": job_id,
                    "stage": "memory_reread",
                    "variant": "vision_ocr_memory",
                    "focus_count": 0,
                },
            )
        memory_ms = ocr_ms + (time.perf_counter() - started) * 1000
        applied_paths = {
            item.field_path
            for item in memory.field_evidence
            if "targeted_region_reread" in item.validation_signals
        }
        pattern_applied_paths = {
            match.field_path
            for link in memory.field_binding_evidence
            for match in link.pattern_matches
            if match.applied_to_ranking
        }
        pattern_scored_paths = {
            match.field_path
            for link in memory.field_binding_evidence
            for match in link.pattern_matches
            if match.applied_to_scoring
        }
        skip_reason = (
            "pattern_requalified"
            if pattern_scored_paths
            else "pattern_ranking_only"
            if pattern_applied_paths
            else "no_approved_rules"
            if not approved_paths
            else "no_current_region"
            if not eligible_paths
            else "no_case_match"
            if not case_paths
            else "no_baseline_review"
            if not focus
            else "reread_not_applied"
            if not applied_paths
            else "applied"
        )
        funnel = {
            "approved_rule_fields": len(approved_paths),
            "retrieval_candidate_fields": len(retrieval_paths),
            "current_region_fields": len(eligible_paths),
            "retrieved_case_fields": len(case_paths),
            "focused_fields": len(focus),
            "reread_attempted_fields": len(attempted_paths),
            "reread_applied_fields": len(applied_paths),
            "pattern_ranking_applied_fields": len(pattern_applied_paths),
            "pattern_scoring_applied_fields": len(pattern_scored_paths),
            "skip_reason": skip_reason,
        }
        if index_version is not None and (
            await self.index_content_digest(tenant_id, index_version) != index_content_digest
        ):
            raise ValueError("Isolated index content changed during paired evaluation")
        if (
            await self.active_runtime_bindings(
                tenant_id,
                **({"index_version": index_version} if index_version else {}),
            )
            != runtime_bindings
        ):
            raise ValueError("Evaluation runtime changed during paired evaluation")

        evidence_reference = None
        if job_id is not None and self._artifacts is not None and self._codec is not None:
            evidence_reference = await self._artifacts.store_evaluation_evidence(
                tenant_id=tenant_id,
                document_id=document_id,
                job_id=job_id,
                payload={
                    "document_checksum": gold.document.checksum,
                    "versions": dict(runtime_bindings),
                    "baseline_reference": baseline_reference,
                    "vision_ocr_memory": evaluation_extraction_payload(self._codec, memory),
                },
            )

        return (
            {
                **self._judgments(gold, "vision", vision, vision_ms, (), runtime_bindings),
                "index_source_overlap": index_source_overlap,
                "evidence_reference": evidence_reference,
            },
            {
                **self._judgments(gold, "vision_ocr", vision_ocr, ocr_ms, (), runtime_bindings),
                "index_source_overlap": index_source_overlap,
                "evidence_reference": evidence_reference,
            },
            {
                **self._judgments(
                    gold,
                    "vision_ocr_memory",
                    memory,
                    memory_ms,
                    retrieved_ids,
                    runtime_bindings,
                    attempted_paths=attempted_paths,
                    hint_types=hint_types,
                    eligibility_reasons=eligibility_reasons,
                ),
                "index_source_overlap": index_source_overlap,
                "funnel": funnel,
                "evidence_reference": evidence_reference,
            },
        )

    @staticmethod
    def _require_ocr(result: ExtractionResult[InvoiceExtraction]) -> None:
        if (
            not result.raw_ocr_observations
            or not result.ocr_comparisons
            or any(
                item.outcome is OCRComparisonOutcome.UNAVAILABLE
                or "ocr_comparison.provider_partial_unavailable" in item.reason_codes
                for item in result.ocr_comparisons
            )
        ):
            raise PairedEvaluationOCRUnavailableError(
                "OCR is unavailable; paired benefit evaluation is invalid"
            )

    def _focus_paths(
        self,
        baseline: ExtractionResult[InvoiceExtraction],
        reviewed: ReviewedExamplePromptContext | None,
        eligible_paths: frozenset[str],
    ) -> tuple[str, ...]:
        if reviewed is None:
            return ()
        review_paths = {
            item.field_path
            for item in self._validator.validate(baseline).field_decisions
            if item.route is ValidationRoute.REVIEW_REQUIRED and item.field_path is not None
        }
        case_paths = {item.field_path for item in self._references(reviewed)}
        return tuple(sorted(review_paths & case_paths & eligible_paths))

    def _eligible_reread_paths(
        self,
        baseline: ExtractionResult[InvoiceExtraction],
        approved_paths: set[str],
    ) -> tuple[frozenset[str], dict[str, str]]:
        eligible: set[str] = set()
        reasons: dict[str, str] = {}
        for path in sorted(FIELD_PATHS):
            if path not in approved_paths:
                reasons[path] = "no_approved_rule"
                continue
            reason = current_reread_eligibility(baseline, path, allow_nonempty=True)
            if reason in {"eligible", "eligible_label_anchor"}:
                eligible.add(path)
            reasons[path] = reason
        return frozenset(eligible), reasons

    @staticmethod
    def _references(
        reviewed: ReviewedExamplePromptContext,
    ) -> tuple[ReviewedExamplePromptReference, ...]:
        return (
            *reviewed.verified_correct_examples,
            *reviewed.reviewed_correction_examples,
            *reviewed.reviewed_negative_examples,
        )

    @classmethod
    def _retrieved_ids(cls, reviewed: ReviewedExamplePromptContext | None) -> tuple[str, ...]:
        return (
            tuple(sorted({item.example_id for item in cls._references(reviewed)}))
            if reviewed is not None
            else ()
        )

    def _judgments(
        self,
        gold: FrozenInvoiceGold,
        variant: str,
        result: ExtractionResult[InvoiceExtraction],
        elapsed_ms: float,
        retrieved_ids: tuple[str, ...],
        runtime_bindings: Mapping[str, str],
        *,
        attempted_paths: tuple[str, ...] = (),
        hint_types: Mapping[str, str] | None = None,
        eligibility_reasons: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        invoice = result.invoice
        if not isinstance(invoice, InvoiceExtraction):
            raise ValueError("Variant has no complete InvoiceExtraction result")
        decisions = {
            item.field_path: item
            for item in self._validator.validate(result).field_decisions
            if item.field_path is not None
        }
        if set(decisions) != FIELD_PATHS:
            raise ValueError("Variant has incomplete field-level decisions")
        actual = invoice.model_dump(mode="python")
        expected = gold.invoice.model_dump(mode="python")
        evidence = {item.field_path: item for item in result.field_evidence}
        comparisons = {item.canonical_field_path: item for item in result.ocr_comparisons}
        bound_ocr = {
            path: tuple(item for item in result.ocr_observations if item.field_path == path)
            for path in FIELD_PATHS
        }
        unaccepted_ocr = {
            path: tuple(
                item
                for item in bound_ocr[path]
                if item.binding_status is not FieldBindingStatus.ACCEPTED
            )
            for path in FIELD_PATHS
        }
        accepted_ocr = {
            path: tuple(
                item
                for item in bound_ocr[path]
                if item.binding_status is FieldBindingStatus.ACCEPTED
            )
            for path in FIELD_PATHS
        }
        clarity = min((page.clarity_score for page in result.page_quality), default=None)
        image_quality = (
            "unknown"
            if clarity is None
            else "low"
            if clarity < 0.4
            else "medium"
            if clarity < 0.75
            else "high"
        )
        outcomes = {item.outcome for item in result.ocr_comparisons}
        error_category = (
            "conflict"
            if outcomes
            & {
                OCRComparisonOutcome.CONFLICTING,
                OCRComparisonOutcome.UNRESOLVED,
            }
            else "vision_only"
            if OCRComparisonOutcome.VISION_ONLY in outcomes
            else "ocr_only"
            if OCRComparisonOutcome.OCR_ONLY in outcomes
            else "none"
        )
        return {
            "case_id": gold.case_id,
            "variant": variant,
            "gold_complete": True,
            "document_checksum": gold.document.checksum,
            "template_group": gold.template_group,
            **gold.versions,
            **runtime_bindings,
            "ocr_healthy": variant == "vision" or bool(result.raw_ocr_observations),
            "ocr_status": "available" if result.raw_ocr_observations else "unavailable",
            "image_quality": image_quality,
            "error_category": error_category,
            "elapsed_ms": round(elapsed_ms, 3),
            "retrieved_example_ids": list(retrieved_ids),
            "name_comparison_policy_version": NAME_COMPARISON_POLICY_VERSION,
            "current_evidence_policy_version": CURRENT_EVIDENCE_POLICY_VERSION,
            "collection_method_policy_version": COLLECTION_METHOD_POLICY_VERSION,
            "fields": {
                path: {
                    "correct": (
                        path not in gold.unreadable_paths
                        and (
                            comparable_party_name(actual[path])
                            == comparable_party_name(expected[path])
                            if path in PARTY_NAME_FIELDS
                            and isinstance(actual[path], str)
                            and isinstance(expected[path], str)
                            else actual[path] == expected[path]
                        )
                    ),
                    "scorable": path not in gold.unreadable_paths,
                    "review_required": decisions[path].route is not ValidationRoute.ACCEPTED,
                    "auto_accepted": decisions[path].route is ValidationRoute.ACCEPTED,
                    "evidence_page_number": (
                        evidence[path].page_number if path in evidence else None
                    ),
                    "failed_rules": sorted(
                        {
                            signal.rule
                            for signal in decisions[path].signals
                            if signal.verdict is SignalVerdict.FAILED
                            and signal.rule
                            in {
                                "schema_validation",
                                "field_presence",
                                "image_clarity",
                                "image_resolution",
                                "vision_evidence_presence",
                                "ocr_multi_source_comparison",
                                "business_rule.amount_total_consistency",
                                "format.date",
                                "format.currency",
                                "format.identifier",
                                "current_evidence_corroboration",
                                "field_label_value_alignment_unverified",
                            }
                        }
                    ),
                    "ocr_outcome": (
                        comparisons[path].outcome.value if path in comparisons else "not_compared"
                    ),
                    "ocr_reason_codes": (
                        sorted(set(comparisons[path].reason_codes) & _SAFE_OCR_REASONS)
                        if path in comparisons
                        else []
                    ),
                    "evidence_source": (
                        evidence[path].source.value if path in evidence else "none"
                    ),
                    "evidence_readability": (
                        evidence[path].readability.value if path in evidence else "none"
                    ),
                    "vision_candidate_count": (
                        len(evidence[path].candidate_values) if path in evidence else 0
                    ),
                    "ocr_binding_status": (
                        bound_ocr[path][0].binding_status.value
                        if len(bound_ocr[path]) == 1
                        else "none"
                        if not bound_ocr[path]
                        else "multiple"
                    ),
                    "binding_reason_codes": sorted(
                        {
                            code
                            for item in unaccepted_ocr[path]
                            for code in item.binding_reason_codes
                            if code in _SAFE_BINDING_REASONS
                        }
                    ),
                    "unaccepted_binding_count": min(len(unaccepted_ocr[path]), 255),
                    "same_page_unaccepted_count": min(
                        sum(
                            item.page_number == accepted_ocr[path][0].page_number
                            for item in unaccepted_ocr[path]
                        ),
                        255,
                    )
                    if len(accepted_ocr[path]) == 1
                    else 0,
                    "value_present": actual[path] is not None,
                    "current_link_status": current_field_link_status(result, path),
                    "region_reread_applied": (
                        path in evidence
                        and "targeted_region_reread" in evidence[path].validation_signals
                    ),
                    "region_reread_attempted": path in attempted_paths,
                    "hint_label_type": (hint_types or {}).get(path),
                    "reread_eligibility_reason": (eligibility_reasons or {}).get(
                        path,
                        "not_recorded",
                    ),
                }
                for path in sorted(FIELD_PATHS)
            },
        }
