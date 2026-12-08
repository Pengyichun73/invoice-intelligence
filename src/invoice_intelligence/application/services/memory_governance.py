"""Tenant-scoped governance use cases for reviewed-example memory."""

import json
import logging
import re
import unicodedata
from asyncio import Semaphore, gather
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from functools import wraps
from hashlib import sha256
from typing import Any, Literal, TypeVar, cast
from uuid import uuid4

from invoice_intelligence.application.errors import (
    ApplicationServiceError,
    BadRequestError,
    ForbiddenError,
    IdempotencyInProgressError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
    UnprocessableEntityError,
    WorkflowPersistenceError,
)
from invoice_intelligence.application.ports.admission import (
    MemoryAdmissionRepository,
    MemoryConflictRepository,
)
from invoice_intelligence.application.ports.business_persistence import (
    BusinessQueryRepository,
    IdempotencyRepository,
    IdempotencyStatus,
)
from invoice_intelligence.application.ports.catalog_publication import CatalogReleaseReader
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.evaluation import (
    EvaluationDatasetRepository,
    EvaluationRunRepository,
)
from invoice_intelligence.application.ports.examples import IndexProjectionRepository
from invoice_intelligence.application.ports.field_alias_annotations import (
    FieldAliasAnnotationRepository,
)
from invoice_intelligence.application.ports.field_semantics import (
    CatalogMergeRecord,
    CatalogVersionSummary,
    FieldAliasCandidateRepository,
)
from invoice_intelligence.application.ports.governance import (
    MemoryGovernanceRepository,
    RetrievalTelemetryRepository,
)
from invoice_intelligence.application.ports.observability import (
    OCRMetricsRepository,
    OCRMetricsSummary,
)
from invoice_intelligence.application.services.admission_alias_learning import (
    AdmissionAliasLearningService,
)
from invoice_intelligence.application.services.example_index_projection import (
    ExampleIndexHealth,
    ExampleIndexProjectionService,
    ProjectionBatchResult,
)
from invoice_intelligence.application.services.field_alias_learning import (
    CatalogMergePreview,
    FieldAliasLearningService,
)
from invoice_intelligence.application.services.field_semantic_catalog import (
    FieldSemanticCatalog,
)
from invoice_intelligence.application.services.field_semantic_index_projection import (
    FieldSemanticIndexHealth,
    FieldSemanticIndexProjectionService,
    FieldSemanticProjectionBatchResult,
)
from invoice_intelligence.application.services.idempotency import normalize_idempotency_key
from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.application.services.source_evidence_revision import (
    SourceEvidenceRevisionService,
    SourceEvidenceSummary,
)
from invoice_intelligence.domain.admission import (
    MemoryAdmissionDecision,
    MemoryAdmissionDecisionAuthority,
    MemoryAdmissionRecord,
    MemoryAdmissionStatus,
    MemoryAssessmentSource,
    MemoryConflictRecord,
    MemoryConflictReevaluationTarget,
    MemoryConflictReevaluationTargetType,
    MemoryConflictResolutionDecision,
    MemoryConflictStatus,
    MemoryQualityAssessment,
)
from invoice_intelligence.domain.evaluation import (
    EvaluationRun,
    EvaluationRunStatus,
    EvaluationSuite,
    EvaluationVariant,
)
from invoice_intelligence.domain.examples import (
    ExampleIndexProjectionState,
    ExampleLabelType,
    ExampleProjectionContract,
    IndexProjectionStatus,
    IndexVersion,
    ModelVersion,
    PromptVersion,
    ReviewedExample,
)
from invoice_intelligence.domain.field_semantics import (
    FieldAlias,
    FieldAliasCandidate,
    FieldAliasStatus,
    FieldAliasSupportSummary,
    FieldSemanticCatalogVersion,
    FieldSemanticDefinition,
    FieldSemanticIndexVersionRecord,
)
from invoice_intelligence.domain.governance import (
    GovernanceAction,
    GovernanceAuditEvent,
    IndexGovernanceRecord,
    MemoryPermission,
    RetrievalFeedback,
    RetrievalFeedbackLabel,
    RetrievalMetricSummary,
    TrustedTenantContext,
)
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.workflow import SignalVerdict

_LOGGER = logging.getLogger(__name__)
_EnumT = TypeVar("_EnumT")
_Claim = tuple[str, str, str, str]
_ACTIVE_CLAIM: ContextVar[_Claim | None] = ContextVar(
    "memory_governance_active_claim",
    default=None,
)


def _release_claim_on_exception(
    method: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """Release only the claim created by this request when its operation fails."""

    @wraps(method)
    async def wrapped(
        self: "MemoryGovernanceService",
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        token = _ACTIVE_CLAIM.set(None)
        try:
            return await method(self, *args, **kwargs)
        except Exception:
            claim = _ACTIVE_CLAIM.get()
            if claim is not None:
                operation, key, request_hash, resource_id = claim
                try:
                    await self._idempotency.release_idempotency(
                        operation,
                        key,
                        request_hash,
                        resource_id,
                    )
                except Exception as release_error:
                    _LOGGER.warning(
                        "memory_governance_idempotency_release_failed",
                        extra={"error_type": type(release_error).__name__},
                    )
            raise
        finally:
            _ACTIVE_CLAIM.reset(token)

    return cast(Callable[..., Awaitable[Any]], wrapped)


_DATA_IMAGE_RE = re.compile(r"data\s*:\s*image\s*/", re.IGNORECASE)
_BASE64_BLOCK_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{256,}={0,2}")
_EMAIL_RE = re.compile(
    r"(?<![\w.])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
)
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\s()-]?){7,}\d(?!\w)")
_LONG_NUMBER_RE = re.compile(r"(?<!\d)\d{7,}(?!\d)")


@dataclass(frozen=True, slots=True)
class MemoryExamplePage:
    items: tuple[ReviewedExample, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class MemoryExampleProjectionPage:
    example_id: str
    admission_status: MemoryAdmissionStatus
    eligible_for_long_term_retrieval: bool
    items: tuple[ExampleIndexProjectionState, ...]
    next_cursor: str | None

    def __post_init__(self) -> None:
        if any(item.example_id != self.example_id for item in self.items):
            raise ValueError("Projection page contains another example")


@dataclass(frozen=True, slots=True)
class GovernanceAuditPage:
    items: tuple[GovernanceAuditEvent, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class GovernanceOperationResult:
    action: GovernanceAction
    resource_id: str
    changed_count: int
    audit_id: str
    resource_version: str | None
    trace_id: str | None
    performed_at: datetime


@dataclass(frozen=True, slots=True)
class IndexRebuildSpec:
    index_version: IndexVersion
    schema_version: str
    dense_model_version: ModelVersion
    sparse_model_version: ModelVersion | None
    rerank_model_version: ModelVersion | None
    prompt_version: PromptVersion
    reason: str

    def __post_init__(self) -> None:
        if not self.schema_version.strip() or self.schema_version != self.schema_version.strip():
            raise ValueError("schema_version must be non-empty and normalized")
        if not self.reason.strip() or self.reason != self.reason.strip():
            raise ValueError("reason must be non-empty and normalized")


@dataclass(frozen=True, slots=True)
class MemoryIndexView:
    index: IndexGovernanceRecord
    metrics: RetrievalMetricSummary
    audit_event: GovernanceAuditEvent | None = None
    effective_memory_mode: Literal["off", "shadow", "apply"] | None = "shadow"
    memory_release_status: str = "acceptance_missing"
    source_preflight: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class IndexProjectionExecution:
    batch: ProjectionBatchResult
    index: MemoryIndexView


@dataclass(frozen=True, slots=True)
class FieldSemanticProjectionExecution:
    batch: FieldSemanticProjectionBatchResult
    index: FieldSemanticIndexVersionRecord


@dataclass(frozen=True, slots=True)
class MemoryAdmissionGovernanceItem:
    admission: MemoryAdmissionRecord
    example: ReviewedExample
    source_evidence_status: str | None = None

    def __post_init__(self) -> None:
        if (
            self.admission.tenant_id != self.example.tenant_id
            or self.admission.example_id != self.example.example_id
        ):
            raise ValueError("Admission governance item has inconsistent scope")


@dataclass(frozen=True, slots=True)
class MemoryAdmissionPage:
    items: tuple[MemoryAdmissionGovernanceItem, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class MemoryAdmissionDetail:
    item: MemoryAdmissionGovernanceItem
    assessments: tuple[MemoryQualityAssessment, ...]
    decisions: tuple[MemoryAdmissionDecision, ...]
    conflicts: tuple[MemoryConflictRecord, ...]
    approval_policy_version: str | None = None
    source_evidence_summary: SourceEvidenceSummary | None = None
    alias_candidate_submission: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True)
class MemoryAdmissionDecisionResult:
    item: MemoryAdmissionGovernanceItem
    decision: MemoryAdmissionDecision
    projection_reconciled: bool
    audit_event: GovernanceAuditEvent | None = None
    alias_candidate_submission: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True)
class MemoryAdmissionBatchDecisionItem:
    admission_id: str
    result: MemoryAdmissionDecisionResult | None = None
    error_type: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        succeeded = self.result is not None
        failed = self.error_type is not None and self.error_message is not None
        if succeeded == failed:
            raise ValueError("Batch decision item must contain one outcome")


@dataclass(frozen=True, slots=True)
class MemoryAdmissionBatchDecisionResult:
    target_status: MemoryAdmissionStatus
    items: tuple[MemoryAdmissionBatchDecisionItem, ...]

    def __post_init__(self) -> None:
        if not self.items:
            raise ValueError("Batch decision result must not be empty")


@dataclass(frozen=True, slots=True)
class FieldAliasGovernanceItem:
    candidate: FieldAliasCandidate
    support: FieldAliasSupportSummary
    application_count: int
    source_reviewer_count: int
    conflict_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FieldSemanticGovernancePage:
    definitions: tuple[FieldSemanticDefinition, ...]
    alias_candidates: tuple[FieldAliasGovernanceItem, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class FieldSemanticConflictPage:
    items: tuple[MemoryConflictRecord, ...]
    next_cursor: str | None
    evidence_summaries: tuple["MemoryConflictEvidenceSummary", ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryConflictEvidenceSource:
    candidate_id: str
    canonical_field_path: str
    run_id: str | None
    document_id: str | None
    example_id: str | None
    evidence_id: str | None
    binding_decision_id: str | None
    source_snapshot_checksum: str | None
    observed_label: str | None
    semantic_path: str | None
    page_number: int | None
    label_box: tuple[int, int, int, int] | None
    value_box: tuple[int, int, int, int] | None
    value_summary: str | None
    top1_score: float | None
    top2_score: float | None
    score_margin: float | None
    candidate_field_paths: tuple[str, ...]
    candidate_scores: tuple[tuple[str, float], ...]
    role_support: tuple[str, ...]
    role_conflicts: tuple[str, ...]
    reason_codes: tuple[str, ...]
    binding_status: str
    document_checksum: str | None = None
    source_scope: str | None = None
    structure_verified: bool = False
    qualification_status: str | None = None
    observed_value_type: str | None = None
    original_ocr_label: str | None = None
    candidate_status: str | None = None


@dataclass(frozen=True, slots=True)
class MemoryConflictEvidenceSummary:
    conflict_id: str
    sources: tuple[MemoryConflictEvidenceSource, ...]
    evidence_available: bool
    next_action: str
    snapshot_checksum: str = ""
    selectable_field_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MemoryConflictResolutionResult:
    conflict: MemoryConflictRecord
    decision: MemoryConflictResolutionDecision
    reevaluation_registered: bool
    audit_event: GovernanceAuditEvent | None = None


@dataclass(frozen=True, slots=True)
class FieldAliasDecisionResult:
    item: FieldAliasGovernanceItem
    promoted_catalog_version: FieldSemanticCatalogVersion | None
    audit_event: GovernanceAuditEvent | None = None


@dataclass(frozen=True, slots=True)
class MemoryFeedbackResult:
    feedback: RetrievalFeedback
    audit_event: GovernanceAuditEvent | None


class MemoryGovernanceService:
    """Apply governance policy while preserving PostgreSQL/Milvus boundaries."""

    def __init__(
        self,
        *,
        example_repository: IndexProjectionRepository,
        governance_repository: MemoryGovernanceRepository,
        telemetry_repository: RetrievalTelemetryRepository,
        evaluation_repository: EvaluationRunRepository,
        idempotency_repository: IdempotencyRepository,
        projection_service: ExampleIndexProjectionService | None,
        admission_repository: MemoryAdmissionRepository,
        conflict_repository: MemoryConflictRepository,
        field_alias_candidate_repository: FieldAliasCandidateRepository,
        field_alias_learning_service: FieldAliasLearningService[Any],
        field_semantic_catalog: FieldSemanticCatalog[Any],
        admission_policy_version: str,
        conflict_resolution_policy_version: str,
        schema_version: str,
        ocr_metrics_repository: OCRMetricsRepository | None = None,
        field_semantic_projection_service: (FieldSemanticIndexProjectionService[Any] | None) = None,
        alias_annotation_repository: FieldAliasAnnotationRepository | None = None,
        evaluation_dataset_repository: EvaluationDatasetRepository | None = None,
        evaluation_model_version: str | None = None,
        evaluation_prompt_version: str | None = None,
        field_binding_policy_version: str | None = None,
        model_call_recorder: ModelCallRecorder | None = None,
        accuracy_publication: Any = None,
        accuracy_gold: Any = None,
        accuracy_validator: Any = None,
        accuracy_codec: Any = None,
        accuracy_release_objects: dict[str, tuple[str, str]] | None = None,
        release_reader: CatalogReleaseReader | None = None,
        accuracy_pattern_mode: Literal["off", "shadow", "apply"] = "shadow",
        source_evidence: SourceEvidenceRevisionService | None = None,
        extraction_result_repository: BusinessQueryRepository | None = None,
        document_repository: DocumentReferenceRepository | None = None,
        admission_alias_learning: AdmissionAliasLearningService[Any] | None = None,
    ) -> None:
        self._examples = example_repository
        self._source_evidence = source_evidence
        self._accuracy_publication = accuracy_publication
        self._accuracy_gold = accuracy_gold
        self._accuracy_validator = accuracy_validator
        self._accuracy_codec = accuracy_codec
        self._accuracy_release_objects = accuracy_release_objects or {}
        self._release_reader = release_reader
        self._accuracy_pattern_mode = accuracy_pattern_mode
        self._governance = governance_repository
        self._telemetry = telemetry_repository
        self._evaluations = evaluation_repository
        self._evaluation_datasets = evaluation_dataset_repository
        self._evaluation_model_version = evaluation_model_version
        self._evaluation_prompt_version = evaluation_prompt_version
        self._field_binding_policy_version = field_binding_policy_version
        self._idempotency = idempotency_repository
        self._projection_service = projection_service
        self._admissions = admission_repository
        self._conflicts = conflict_repository
        self._field_alias_candidates = field_alias_candidate_repository
        self._extraction_results = extraction_result_repository
        self._documents = document_repository
        self._admission_alias_learning = admission_alias_learning
        self._field_alias_learning = field_alias_learning_service
        self._field_semantics = field_semantic_catalog
        self._admission_policy_version = self._normalize_identifier(
            "admission_policy_version",
            admission_policy_version,
        )
        self._conflict_resolution_policy_version = self._normalize_identifier(
            "conflict_resolution_policy_version",
            conflict_resolution_policy_version,
        )
        self._schema_version = self._normalize_identifier(
            "schema_version",
            schema_version,
        )
        self._ocr_metrics = ocr_metrics_repository
        self._field_semantic_projection = field_semantic_projection_service
        self._alias_annotations = alias_annotation_repository
        self._model_calls = model_call_recorder

    async def get_ocr_metrics(
        self,
        context: TrustedTenantContext,
    ) -> OCRMetricsSummary:
        self._require(context, MemoryPermission.READ)
        if self._ocr_metrics is None:
            raise ServiceUnavailableError("OCR metric persistence is not configured")
        return await self._ocr_metrics.summarize()

    async def list_field_catalog_versions(
        self,
        context: TrustedTenantContext,
    ) -> tuple[CatalogVersionSummary, ...]:
        return await self._field_alias_learning.list_catalog_versions(context)

    async def preview_field_catalog_merge(
        self,
        context: TrustedTenantContext,
        source_versions: tuple[str, ...],
    ) -> CatalogMergePreview:
        return await self._field_alias_learning.preview_catalog_merge(context, source_versions)

    async def merge_field_catalogs(
        self,
        context: TrustedTenantContext,
        source_versions: tuple[str, ...],
        expected_digest: str,
        reason: str,
        idempotency_key: str,
    ) -> CatalogMergeRecord:
        return await self._field_alias_learning.merge_approved_catalogs(
            context,
            source_versions,
            expected_digest,
            reason,
            idempotency_key,
        )

    async def project_field_semantic_index(
        self,
        context: TrustedTenantContext,
        index_version: str,
        *,
        limit: int | None = None,
    ) -> FieldSemanticProjectionExecution:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        service = self._field_semantic_projection
        if service is None:
            raise ServiceUnavailableError("Field semantic projection is not configured")
        if limit is not None and not 1 <= limit <= 500:
            raise BadRequestError("Projection limit must be between 1 and 500")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        if await service.get_index_version(context.tenant_id, version) is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        batch = await service.project_pending(
            context.tenant_id,
            version,
            limit=limit,
            trace_id=context.trace_id,
        )
        index = await service.get_index_version(context.tenant_id, version)
        if index is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        return FieldSemanticProjectionExecution(batch=batch, index=index)

    async def register_field_semantic_index(
        self,
        context: TrustedTenantContext,
        *,
        index_version: str,
        schema_version: str,
        catalog_version: str,
        dense_model_version: str,
        sparse_model_version: str | None,
    ) -> FieldSemanticIndexVersionRecord:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        service = self._field_semantic_projection
        if service is None:
            raise ServiceUnavailableError("Field semantic projection is not configured")
        normalized_schema_version = self._normalize_identifier("schema_version", schema_version)
        if normalized_schema_version != self._schema_version:
            raise BadRequestError(
                f"schema_version must match the current Schema: {self._schema_version}"
            )
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        try:
            await service.register_index_version(
                context.tenant_id,
                version,
                normalized_schema_version,
                FieldSemanticCatalogVersion(
                    self._normalize_identifier("catalog_version", catalog_version)
                ),
                ModelVersion(
                    self._normalize_identifier("dense_model_version", dense_model_version)
                ),
                (
                    ModelVersion(
                        self._normalize_identifier(
                            "sparse_model_version",
                            sparse_model_version,
                        )
                    )
                    if sparse_model_version is not None
                    else None
                ),
            )
        except ValueError as exc:
            if str(exc) not in {
                "Field semantic catalog version is absent or invalidated",
                "Field semantic catalog contains no projectable definitions",
            }:
                raise
            raise BadRequestError(
                "Field semantic catalog version has no projectable definitions"
            ) from exc
        index = await service.get_index_version(context.tenant_id, version)
        if index is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        return index

    async def get_field_semantic_index(
        self,
        context: TrustedTenantContext,
        index_version: str,
    ) -> FieldSemanticIndexVersionRecord:
        self._require(context, MemoryPermission.READ)
        service = self._field_semantic_projection
        if service is None:
            raise ServiceUnavailableError("Field semantic projection is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        index = await service.get_index_version(context.tenant_id, version)
        if index is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        return index

    async def list_field_semantic_indexes(
        self,
        context: TrustedTenantContext,
    ) -> tuple[str, ...]:
        self._require(context, MemoryPermission.READ)
        service = self._field_semantic_projection
        if service is None:
            raise ServiceUnavailableError("Field semantic projection is not configured")
        return tuple(
            version.value for version in await service.list_index_versions(context.tenant_id)
        )

    async def get_field_semantic_index_health(
        self,
        context: TrustedTenantContext,
        index_version: str,
    ) -> FieldSemanticIndexHealth:
        self._require(context, MemoryPermission.READ)
        service = self._field_semantic_projection
        if service is None:
            raise ServiceUnavailableError("Field semantic projection is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        if await service.get_index_version(context.tenant_id, version) is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        return await service.check_index_health(context.tenant_id, version)

    async def issue_catalog_accuracy(
        self,
        context: TrustedTenantContext,
        index_version: str,
        *,
        run_id: str,
        gold_document_id: str,
        targets: tuple[str, ...],
    ) -> dict[str, str]:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        if any(
            item is None
            for item in (
                self._accuracy_publication,
                self._accuracy_gold,
                self._accuracy_validator,
                self._accuracy_codec,
                self._field_semantic_projection,
            )
        ):
            raise ServiceUnavailableError("Catalog accuracy issuance is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        index = await self._field_semantic_projection.get_index_version(context.tenant_id, version)
        if index is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        return await self._accuracy_publication.issue(
            context,
            run_id=run_id,
            gold_document_id=gold_document_id,
            targets=targets,
            kind="catalog",
            gold_service=self._accuracy_gold,
            validator=self._accuracy_validator,
            codec=self._accuracy_codec,
            expected_semantic_index_version=version.value,
        )

    async def activate_field_semantic_index(
        self,
        context: TrustedTenantContext,
        index_version: str,
        *,
        evaluation_run_id: str | None = None,
        acceptance_reference: dict[str, str] | None = None,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> FieldSemanticIndexVersionRecord:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        service = self._field_semantic_projection
        if service is None:
            raise ServiceUnavailableError("Field semantic projection is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        index = await service.get_index_version(context.tenant_id, version)
        if index is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        if self._accuracy_publication is None or acceptance_reference is None:
            raise ResourceConflictError("Catalog accuracy acceptance reference required")
        await self._accuracy_publication.require_record(
            context.tenant_id,
            acceptance_reference,
            "catalog",
            index_version=index_version,
        )
        await self._require_published_pair_target(context, semantic_index=index_version)
        merge = await self._field_alias_learning.get_catalog_merge(
            context,
            index.catalog_version.value,
        )
        publish_catalog = merge is not None
        if merge is None:
            definitions = await self._field_semantics.list_definitions(context.tenant_id)
            if not definitions or definitions[0].catalog_version != index.catalog_version:
                catalogs = await self._field_alias_learning.list_catalog_versions(context)
                governed = next(
                    (c for c in catalogs if c.catalog_version == index.catalog_version.value), None
                )
                if governed is None or not governed.is_valid or governed.approved_alias_count < 1:
                    raise ResourceConflictError("Index catalog has no valid approved governance")
                publish_catalog = True
        if merge is not None and merge.status != "ready":
            raise ResourceConflictError("Catalog merge is incomplete")
        if publish_catalog and (not reason or not idempotency_key):
            raise BadRequestError("Catalog publication requires reason and Idempotency-Key")
        try:
            await service.activate_index_version(
                context.tenant_id,
                version,
                catalog_actor=context.actor_id if publish_catalog else None,
                reason=reason,
                idempotency_key=idempotency_key,
            )
        except ValueError as exc:
            raise ResourceConflictError(str(exc)) from exc
        index = await service.get_index_version(context.tenant_id, version)
        if index is None:
            raise ResourceNotFoundError("Field semantic index version was not found")
        return index

    async def _require_alias_holdout_evidence(
        self,
        tenant_id: str,
        index: FieldSemanticIndexVersionRecord,
        evaluation_run_id: str | None,
    ) -> None:
        if evaluation_run_id is None or self._evaluation_datasets is None:
            raise ResourceConflictError("Alias catalog holdout evaluation is required")
        run = await self._evaluations.get_run(tenant_id, evaluation_run_id)
        if run is None:
            raise ResourceNotFoundError("Alias holdout evaluation was not found")
        if (
            run.status is not EvaluationRunStatus.COMPLETED
            or run.suite is not EvaluationSuite.TRUSTED_MEMORY_FIELD_BINDING
            or not run.leakage_check_passed
            or run.schema_version != index.schema_version
            or run.bindings.catalog_version != index.catalog_version.value
            or run.bindings.index_version != index.index_version
            or run.bindings.model_version.value != self._evaluation_model_version
            or run.bindings.prompt_version.value != self._evaluation_prompt_version
            or run.bindings.field_binding_policy_version != self._field_binding_policy_version
        ):
            raise ResourceConflictError("Alias holdout evaluation versions or status do not match")
        dataset = await self._evaluation_datasets.get_dataset(
            tenant_id,
            run.dataset_id,
            run.dataset_version,
        )
        if dataset is None or dataset.schema_version != index.schema_version:
            raise ResourceConflictError("Alias holdout dataset is unavailable")
        binding_cases = tuple(
            case for case in dataset.cases if case.field_binding_ground_truth is not None
        )
        if (
            len({case.document_id for case in binding_cases}) < 20
            or len({case.template_fingerprint for case in binding_cases}) < 3
        ):
            raise ResourceConflictError("Alias holdout coverage is below minimum")
        results = {item.variant: item for item in run.results}
        baseline = results[EvaluationVariant.STATIC_FIELD_DESCRIPTIONS]
        candidate = results[EvaluationVariant.FIELD_DESCRIPTIONS_ALIASES]
        baseline_metrics = baseline.overall.trusted_memory_field_metrics
        candidate_metrics = candidate.overall.trusted_memory_field_metrics
        if not baseline_metrics or len(baseline_metrics) != len(candidate_metrics):
            raise ResourceConflictError("Alias holdout binding metrics are incomplete")
        for before, after in zip(baseline_metrics, candidate_metrics):
            if (
                before.k != after.k
                or after.field_binding_case_count < 20
                or after.wrong_field_auto_fill_count != 0
                or after.correct_alias_binding_count < before.correct_alias_binding_count
            ):
                raise ResourceConflictError("Alias holdout binding gate did not pass")

    async def rollback_field_semantic_index(
        self, context: TrustedTenantContext, index_version: str
    ) -> FieldSemanticIndexVersionRecord:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        service = self._field_semantic_projection
        if service is None:
            raise ServiceUnavailableError("Field semantic projection is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        await self._require_published_pair_target(context, semantic_index=index_version)
        target = await service.get_index_version(context.tenant_id, version)
        if (
            target is None
            or not target.is_valid
            or not target.ready_for_activation
            or target.activated_at is None
        ):
            raise ResourceConflictError("Rollback target is not a previously activated valid index")
        active_definitions = await self._field_semantics.list_definitions(context.tenant_id)
        if not active_definitions or any(
            definition.catalog_version != target.catalog_version
            for definition in active_definitions
        ):
            raise ResourceConflictError("Rollback target does not match the active catalog")
        await service.activate_index_version(context.tenant_id, version)
        return target

    async def list_examples(
        self,
        context: TrustedTenantContext,
        *,
        schema_version: str | None,
        field_path: str | None,
        label_type: ExampleLabelType | None,
        is_valid: bool | None,
        limit: int,
        cursor: str | None,
        run_id: str | None = None,
    ) -> MemoryExamplePage:
        self._require(context, MemoryPermission.READ)
        if not 1 <= limit <= 100:
            raise BadRequestError("limit must be between 1 and 100")
        schema_version = self._normalize_optional_identifier(
            "schema_version",
            schema_version,
        )
        field_path = self._normalize_optional_identifier("field_path", field_path)
        run_id = self._normalize_optional_identifier("run_id", run_id)
        cursor = self._normalize_optional_identifier("cursor", cursor)
        items = await self._examples.list_for_governance(
            context.tenant_id,
            schema_version=schema_version,
            field_path=field_path,
            label_type=label_type,
            is_valid=is_valid,
            limit=limit + 1,
            after_example_id=cursor,
            **({"run_id": run_id} if run_id is not None else {}),
        )
        has_more = len(items) > limit
        page = items[:limit]
        return MemoryExamplePage(
            items=page,
            next_cursor=page[-1].example_id if has_more and page else None,
        )

    async def list_audits(
        self,
        context: TrustedTenantContext,
        *,
        action: GovernanceAction | None,
        resource_type: str | None,
        resource_id: str | None,
        trace_id: str | None,
        started_at: datetime | None,
        ended_at: datetime | None,
        limit: int,
        cursor: str | None,
    ) -> GovernanceAuditPage:
        self._require(context, MemoryPermission.READ)
        if not 1 <= limit <= 100:
            raise BadRequestError("limit must be between 1 and 100")
        resource_type = self._normalize_optional_identifier(
            "resource_type",
            resource_type,
        )
        resource_id = self._normalize_optional_identifier("resource_id", resource_id)
        trace_id = self._normalize_optional_identifier("trace_id", trace_id)
        for name, value in (("started_at", started_at), ("ended_at", ended_at)):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise BadRequestError(f"{name} must include a timezone")
        if started_at is not None and ended_at is not None and started_at > ended_at:
            raise BadRequestError("started_at must not be later than ended_at")
        cursor = self._normalize_optional_identifier("cursor", cursor)
        records = await self._governance.list_audits(
            context.tenant_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            trace_id=trace_id,
            started_at=started_at,
            ended_at=ended_at,
            limit=limit + 1,
            after_audit_id=cursor,
        )
        has_more = len(records) > limit
        page = tuple(records[:limit])
        return GovernanceAuditPage(
            items=page,
            next_cursor=page[-1].audit_id if has_more and page else None,
        )

    async def get_example(
        self,
        context: TrustedTenantContext,
        example_id: str,
    ) -> ReviewedExample:
        self._require(context, MemoryPermission.READ)
        return await self._get_example(
            context.tenant_id,
            self._normalize_identifier("example_id", example_id),
        )

    async def list_example_projections(
        self,
        context: TrustedTenantContext,
        example_id: str,
        *,
        index_version: str | None,
        status: IndexProjectionStatus | None,
        limit: int,
        cursor: str | None,
    ) -> MemoryExampleProjectionPage:
        """Read PostgreSQL projection facts without querying the derived index."""

        self._require(context, MemoryPermission.READ)
        if not 1 <= limit <= 100:
            raise BadRequestError("limit must be between 1 and 100")
        example_id = self._normalize_identifier("example_id", example_id)
        normalized_version = self._normalize_optional_identifier(
            "index_version",
            index_version,
        )
        cursor = self._normalize_optional_identifier("cursor", cursor)
        example = await self._get_example(context.tenant_id, example_id)
        admission = await self._admissions.get(context.tenant_id, example_id)
        if admission is None:
            raise ResourceConflictError("Reviewed example has no admission record")
        records = await self._examples.list_example_projections(
            context.tenant_id,
            example_id,
            index_version=(
                IndexVersion(normalized_version) if normalized_version is not None else None
            ),
            status=status,
            limit=limit + 1,
            after_projection_id=cursor,
        )
        has_more = len(records) > limit
        page = records[:limit]
        return MemoryExampleProjectionPage(
            example_id=example_id,
            admission_status=admission.status,
            eligible_for_long_term_retrieval=(
                admission.eligible_for_long_term_retrieval
                and example.is_reviewed
                and example.is_valid
            ),
            items=page,
            next_cursor=(page[-1].projection_id if has_more and page else None),
        )

    async def _get_example(
        self,
        tenant_id: str,
        example_id: str,
    ) -> ReviewedExample:
        example = await self._examples.get_for_governance(
            tenant_id,
            example_id,
        )
        if example is None:
            raise ResourceNotFoundError("Reviewed example was not found")
        return example

    async def list_admissions(
        self,
        context: TrustedTenantContext,
        *,
        statuses: Sequence[MemoryAdmissionStatus],
        limit: int,
        cursor: str | None,
        run_id: str | None = None,
        field_path: str | None = None,
        source_evidence_status: str | None = None,
    ) -> MemoryAdmissionPage:
        self._require(context, MemoryPermission.GOVERN)
        if not 1 <= limit <= 100:
            raise BadRequestError("limit must be between 1 and 100")
        normalized_statuses = self._unique_values("admission status", statuses)
        cursor = self._normalize_optional_identifier("cursor", cursor)
        run_id = self._normalize_optional_identifier("run_id", run_id)
        field_path = self._normalize_optional_identifier("field_path", field_path)
        if source_evidence_status is not None:
            if source_evidence_status not in {
                "eligible",
                "needs_source_revision",
                "blocked",
                "precheck_passed",
            }:
                raise BadRequestError("Unknown source evidence status")
            if self._source_evidence is None:
                raise ServiceUnavailableError("Source evidence revision is not configured")
            matches: list[MemoryAdmissionGovernanceItem] = []
            scan_cursor = cursor
            semaphore = Semaphore(4)
            scanned = 0
            continuation = None

            async def inspect_source(
                item: MemoryAdmissionGovernanceItem,
            ) -> MemoryAdmissionGovernanceItem:
                async with semaphore:
                    summary = await self._source_evidence.summarize_status(context, item.example)
                    current_status = (
                        "precheck_passed"
                        if summary.admission_gate
                        and summary.admission_gate.get("stage") == "pre_admission"
                        and summary.source_precheck
                        and summary.source_precheck.get("passed")
                        else summary.status
                    )
                    return replace(item, source_evidence_status=current_status)

            while len(matches) <= limit:
                records = await self._admissions.list_by_status(
                    context.tenant_id,
                    normalized_statuses,
                    limit=20,
                    after_example_id=scan_cursor,
                    run_id=run_id,
                    **({"field_path": field_path} if field_path is not None else {}),
                )
                if not records:
                    break
                scanned += len(records)
                items = await self._admission_items(context.tenant_id, records)
                for item in await gather(*(inspect_source(item) for item in items)):
                    if item.source_evidence_status == source_evidence_status:
                        matches.append(item)
                        if len(matches) > limit:
                            break
                if len(matches) > limit or len(records) < 20:
                    break
                next_scan_cursor = records[-1].example_id
                if next_scan_cursor == scan_cursor:
                    raise ResourceConflictError("Admission source pagination did not advance")
                scan_cursor = next_scan_cursor
                if scanned >= 60:
                    continuation = scan_cursor
                    break
            return MemoryAdmissionPage(
                items=tuple(matches[:limit]),
                next_cursor=(
                    matches[limit - 1].admission.example_id
                    if len(matches) > limit
                    else continuation
                ),
            )
        records = await self._admissions.list_by_status(
            context.tenant_id,
            normalized_statuses,
            limit=limit + 1,
            after_example_id=cursor,
            run_id=run_id,
            **({"field_path": field_path} if field_path is not None else {}),
        )
        has_more = len(records) > limit
        page = records[:limit]
        items = await self._admission_items(context.tenant_id, page)
        return MemoryAdmissionPage(
            items=items,
            next_cursor=(items[-1].admission.example_id if has_more and items else None),
        )

    async def get_admission(
        self,
        context: TrustedTenantContext,
        admission_id: str,
    ) -> MemoryAdmissionDetail:
        self._require(context, MemoryPermission.GOVERN)
        admission_id = self._normalize_identifier("admission_id", admission_id)
        admission = await self._require_admission(context.tenant_id, admission_id)
        item = await self._admission_item(context.tenant_id, admission)
        assessments = await self._admissions.list_assessments(
            context.tenant_id,
            admission.example_id,
        )
        decisions = await self._admissions.list_decisions(
            context.tenant_id,
            admission.example_id,
        )
        conflicts = await self._conflicts.list_open_for_example(
            context.tenant_id,
            admission.example_id,
        )
        source_evidence = getattr(self, "_source_evidence", None)
        return MemoryAdmissionDetail(
            item=item,
            assessments=assessments,
            decisions=decisions,
            conflicts=conflicts,
            approval_policy_version=self._admission_policy_version,
            source_evidence_summary=(
                await source_evidence.summarize(context, item.example)
                if source_evidence is not None
                else None
            ),
            alias_candidate_submission=(
                await self._admission_alias_learning.read(
                    item.example,
                    admission,
                )
                if getattr(self, "_admission_alias_learning", None) is not None
                else None
            ),
        )

    async def get_source_evidence(
        self, context: TrustedTenantContext, example_id: str
    ) -> SourceEvidenceSummary:
        self._require(context, MemoryPermission.READ)
        if self._source_evidence is None:
            raise ServiceUnavailableError("Source evidence revision is not configured")
        example = await self._get_example(context.tenant_id, example_id)
        return await self._source_evidence.summarize(context, example)

    async def revise_source_evidence(
        self, context: TrustedTenantContext, example_id: str, **request: Any
    ) -> SourceEvidenceSummary:
        self._require(context, MemoryPermission.GOVERN)
        if self._source_evidence is None:
            raise ServiceUnavailableError("Source evidence revision is not configured")
        example = await self._get_example(context.tenant_id, example_id)
        key = normalize_idempotency_key(request.pop("idempotency_key"))
        operation = f"source-evidence-revision:{context.tenant_id}:{context.actor_id}"
        digest = sha256(
            json.dumps({"example_id": example_id, **request}, sort_keys=True).encode()
        ).hexdigest()
        await self._idempotency.claim_idempotency(operation, key, digest, example_id)
        claim = await self._idempotency.get_idempotency(operation, key)
        if claim is not None and claim.status is IdempotencyStatus.COMPLETED:
            return await self._source_evidence.summarize(context, example)
        try:
            result = await self._source_evidence.revise(context, example, **request)
            await self._governance.save_audit(
                self._audit_event(
                    context,
                    GovernanceAction.REVISE_SOURCE_EVIDENCE,
                    "source_evidence_revision",
                    example_id,
                    "source_evidence_confirmed",
                    key,
                    datetime.now(UTC),
                    resource_version=result.revision_checksum,
                )
            )
            await self._idempotency.complete_idempotency(
                operation, key, digest, {"example_id": example_id}
            )
            if getattr(self, "_admission_alias_learning", None) is not None:
                admission = await self._admissions.get(context.tenant_id, example_id)
                if admission is not None:
                    await self._admission_alias_learning.reconcile(example, admission)
            return result
        except Exception:
            await self._idempotency.release_idempotency(operation, key, digest, example_id)
            raise

    async def revise_reviewed_value(
        self, context: TrustedTenantContext, example_id: str, **request: Any
    ) -> SourceEvidenceSummary:
        self._require(context, MemoryPermission.GOVERN)
        if self._source_evidence is None:
            raise ServiceUnavailableError("Source evidence revision is not configured")
        example = await self._get_example(context.tenant_id, example_id)
        key = normalize_idempotency_key(request.pop("idempotency_key"))
        operation = f"reviewed-value-revision:{context.tenant_id}:{context.actor_id}"
        digest = sha256(
            json.dumps(
                {"example_id": example_id, **request}, sort_keys=True, ensure_ascii=False
            ).encode()
        ).hexdigest()
        await self._idempotency.claim_idempotency(operation, key, digest, example_id)
        claim = await self._idempotency.get_idempotency(operation, key)
        if claim is not None and claim.status is IdempotencyStatus.COMPLETED:
            saved_summary = (claim.response_payload or {}).get("summary")
            if not isinstance(saved_summary, dict):
                raise ResourceConflictError("Value revision response is unavailable")
            return SourceEvidenceSummary(**saved_summary)
        try:
            result = await self._source_evidence.revise_value(context, example, **request)
            event = self._audit_event(
                context,
                GovernanceAction.REVISE_REVIEWED_VALUE,
                "reviewed_value_revision",
                example_id,
                "reviewed_value_revision_saved",
                key,
                datetime.now(UTC),
                resource_version=(result.value_revision_reference or {}).get("checksum"),
            )
            existing = await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                event.action,
                event.idempotency_key_hash,
            )
            if existing is not None:
                event = replace(event, trace_id=existing.trace_id, created_at=existing.created_at)
            await self._governance.save_audit(event)
            if (result.value_revision_reference or {}).get("status") != "pending_materialization":
                await self._idempotency.complete_idempotency(
                    operation,
                    key,
                    digest,
                    {
                        "example_id": example_id,
                        "summary": json.loads(json.dumps(asdict(result), ensure_ascii=False)),
                    },
                )
            else:
                await self._idempotency.release_idempotency(operation, key, digest, example_id)
            return result
        except Exception:
            await self._idempotency.release_idempotency(operation, key, digest, example_id)
            raise

    async def revalidate_source_evidence(
        self, context: TrustedTenantContext, example_id: str, **request: Any
    ) -> SourceEvidenceSummary:
        self._require(context, MemoryPermission.GOVERN)
        if self._source_evidence is None:
            raise ServiceUnavailableError("Source revalidation is not configured")
        example = await self._get_example(context.tenant_id, example_id)
        key = normalize_idempotency_key(request.pop("idempotency_key"))
        operation = f"source-revalidation:{context.tenant_id}:{context.actor_id}"
        digest = sha256(
            json.dumps({"example_id": example_id, **request}, sort_keys=True).encode()
        ).hexdigest()
        await self._idempotency.claim_idempotency(operation, key, digest, example_id)
        try:
            result = await self._source_evidence.revalidate(context, example, **request)
            event = self._audit_event(
                context,
                GovernanceAction.REVISE_SOURCE_EVIDENCE,
                "source_revalidation",
                example_id,
                "source_qualification_revalidated",
                key,
                datetime.now(UTC),
                resource_version=(result.revalidation_reference or {}).get("checksum"),
            )
            existing_audit = await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                event.action,
                event.idempotency_key_hash,
            )
            if existing_audit is not None:
                # 重放沿用原Trace，Repository仍严格核验资源、操作者及版本。
                event = replace(
                    event, trace_id=existing_audit.trace_id, created_at=existing_audit.created_at
                )
            await self._governance.save_audit(event)
            await self._idempotency.complete_idempotency(
                operation, key, digest, {"example_id": example_id}
            )
            if getattr(self, "_admission_alias_learning", None) is not None:
                admission = await self._admissions.get(context.tenant_id, example_id)
                if admission is not None:
                    await self._admission_alias_learning.reconcile(example, admission)
            return result
        except Exception:
            await self._idempotency.release_idempotency(operation, key, digest, example_id)
            raise

    async def decide_admission(
        self,
        context: TrustedTenantContext,
        admission_id: str,
        target_status: MemoryAdmissionStatus,
        *,
        reason: str,
        expected_revision: int,
        idempotency_key: str | None,
    ) -> MemoryAdmissionDecisionResult:
        self._require(context, MemoryPermission.GOVERN)
        admission_id = self._normalize_identifier("admission_id", admission_id)
        reason = self._normalize_reason(reason)
        key = normalize_idempotency_key(idempotency_key)
        if expected_revision <= 0:
            raise BadRequestError("expected_revision must be greater than zero")
        if target_status not in {
            MemoryAdmissionStatus.PENDING,
            MemoryAdmissionStatus.APPROVED,
            MemoryAdmissionStatus.REJECTED,
            MemoryAdmissionStatus.QUARANTINED,
        }:
            raise BadRequestError("Unsupported human admission decision")

        current = await self._require_admission(context.tenant_id, admission_id)
        example = await self._get_example(context.tenant_id, current.example_id)
        idempotency_hash = self._decision_idempotency_hash(
            context.tenant_id,
            "admission",
            key,
        )
        action = self._admission_action(target_status)
        decisions = await self._admissions.list_decisions(
            context.tenant_id,
            current.example_id,
        )
        replay = next(
            (item for item in decisions if item.idempotency_key_hash == idempotency_hash),
            None,
        )
        if replay is not None:
            if (
                replay.status is not target_status
                or replay.reason != reason
                or replay.policy_version != self._admission_policy_version
            ):
                raise ResourceConflictError(
                    "Idempotency-Key is already bound to another admission decision"
                )
            if self._model_calls is not None:
                await self._link_admission_decision(
                    context.tenant_id,
                    current.example_id,
                    replay,
                    await self._admissions.list_assessments(context.tenant_id, current.example_id),
                )
            return MemoryAdmissionDecisionResult(
                item=MemoryAdmissionGovernanceItem(current, example),
                decision=replay,
                projection_reconciled=await self._reconcile_admission_projection(
                    example,
                    current,
                ),
                audit_event=await self._governance.get_audit_by_idempotency_hash(
                    context.tenant_id,
                    action,
                    idempotency_hash,
                ),
                alias_candidate_submission=(
                    await self._admission_alias_learning.reconcile(
                        example,
                        current,
                    )
                    if getattr(self, "_admission_alias_learning", None) is not None
                    else None
                ),
            )
        if current.revision != expected_revision:
            raise ResourceConflictError("Memory admission revision is stale")
        if current.status is target_status:
            raise ResourceConflictError("Memory admission already has the requested status")
        self._validate_human_admission_transition(current.status, target_status)
        assessments = await self._admissions.list_assessments(
            context.tenant_id,
            current.example_id,
        )
        conflicts = await self._conflicts.list_open_for_example(
            context.tenant_id,
            current.example_id,
        )
        if target_status is MemoryAdmissionStatus.APPROVED:
            self._validate_human_approval(example, assessments, conflicts)
        now = datetime.now(UTC)
        decision = MemoryAdmissionDecision(
            decision_id=sha256(
                f"memory-admission-human-decision\0{idempotency_hash}".encode()
            ).hexdigest(),
            tenant_id=context.tenant_id,
            example_id=current.example_id,
            previous_status=current.status,
            status=target_status,
            authority=MemoryAdmissionDecisionAuthority.HUMAN_GOVERNOR,
            decided_by=context.actor_id,
            reason=reason,
            reason_codes=(f"human_governance.{target_status.value}",),
            assessment_ids=tuple(item.assessment_id for item in assessments),
            conflict_ids=tuple(item.conflict_id for item in conflicts),
            policy_version=self._admission_policy_version,
            idempotency_key_hash=idempotency_hash,
            revision=current.revision + 1,
            decided_at=now,
        )
        audit_event = self._audit_event_from_hash(
            context,
            action,
            "memory_admission",
            current.example_id,
            reason,
            idempotency_hash,
            str(decision.revision),
            now,
        )
        try:
            updated = await self._admissions.append_decision(
                decision,
                expected_revision=current.revision,
                audit_event=audit_event,
            )
        except WorkflowPersistenceError as exc:
            raise ResourceConflictError(
                "Memory admission decision conflicts with current state"
            ) from exc
        if self._model_calls is not None:
            await self._link_admission_decision(
                context.tenant_id,
                current.example_id,
                decision,
                assessments,
            )
        persisted_audit = await self._governance.get_audit_by_idempotency_hash(
            context.tenant_id,
            action,
            idempotency_hash,
        )
        return MemoryAdmissionDecisionResult(
            item=MemoryAdmissionGovernanceItem(updated, example),
            decision=decision,
            projection_reconciled=await self._reconcile_admission_projection(
                example,
                updated,
            ),
            audit_event=persisted_audit,
            alias_candidate_submission=(
                await self._admission_alias_learning.reconcile(
                    example,
                    updated,
                )
                if getattr(self, "_admission_alias_learning", None) is not None
                else None
            ),
        )

    async def _link_admission_decision(
        self,
        tenant_id: str,
        example_id: str,
        decision: MemoryAdmissionDecision,
        assessments: Sequence[MemoryQualityAssessment],
    ) -> None:
        advisory = max(
            (
                item
                for item in assessments
                if item.source is MemoryAssessmentSource.MODEL_ADVISORY
                and item.assessment_id in decision.assessment_ids
            ),
            key=lambda item: item.created_at,
            default=None,
        )
        if advisory is not None and self._model_calls is not None:
            await self._model_calls.link_human_decision(
                tenant_id,
                operation="memory_quality_advisory",
                proposal_id=advisory.assessment_id,
                source_id=example_id,
                fact_type="memory_admission_decision",
                fact_id=decision.decision_id,
                outcome=decision.status.value,
                revision=decision.revision,
                decided_at=decision.decided_at,
            )

    async def decide_admissions_batch(
        self,
        context: TrustedTenantContext,
        target_status: MemoryAdmissionStatus,
        *,
        items: Sequence[tuple[str, int]],
        reason: str,
        idempotency_key: str | None,
    ) -> MemoryAdmissionBatchDecisionResult:
        """Apply one governed decision to a bounded, revision-pinned batch."""

        self._require(context, MemoryPermission.GOVERN)
        normalized_reason = self._normalize_reason(reason)
        root_key = normalize_idempotency_key(idempotency_key)
        commands = tuple(items)
        if not commands or len(commands) > 100:
            raise BadRequestError("Batch decisions require 1 to 100 admissions")
        identifiers = tuple(
            self._normalize_identifier("admission_id", admission_id)
            for admission_id, _revision in commands
        )
        if len(identifiers) != len(set(identifiers)):
            raise BadRequestError("Batch admission identifiers must be unique")

        outcomes: list[MemoryAdmissionBatchDecisionItem] = []
        for (_admission_id, expected_revision), normalized_id in zip(
            commands,
            identifiers,
            strict=True,
        ):
            item_key = sha256(
                f"memory-admission-batch\0{root_key}\0{normalized_id}".encode()
            ).hexdigest()
            try:
                result = await self.decide_admission(
                    context,
                    normalized_id,
                    target_status,
                    reason=normalized_reason,
                    expected_revision=expected_revision,
                    idempotency_key=item_key,
                )
                outcomes.append(
                    MemoryAdmissionBatchDecisionItem(
                        admission_id=normalized_id,
                        result=result,
                    )
                )
            except ApplicationServiceError as exc:
                outcomes.append(
                    MemoryAdmissionBatchDecisionItem(
                        admission_id=normalized_id,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                )

        return MemoryAdmissionBatchDecisionResult(
            target_status=target_status,
            items=tuple(outcomes),
        )

    async def list_field_semantics(
        self,
        context: TrustedTenantContext,
        *,
        document_type: str | None,
        canonical_field_path: str | None,
        catalog_version: str | None,
        alias_statuses: Sequence[FieldAliasStatus],
        limit: int,
        cursor: str | None,
    ) -> FieldSemanticGovernancePage:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        if not 1 <= limit <= 100:
            raise BadRequestError("limit must be between 1 and 100")
        document_type = self._normalize_optional_identifier(
            "document_type",
            document_type,
        )
        canonical_field_path = self._normalize_optional_identifier(
            "canonical_field_path",
            canonical_field_path,
        )
        cursor = self._normalize_optional_identifier("cursor", cursor)
        version = (
            FieldSemanticCatalogVersion(
                self._normalize_identifier("catalog_version", catalog_version)
            )
            if catalog_version is not None
            else None
        )
        try:
            definitions = await self._field_semantics.list_definitions(
                context.tenant_id,
                document_type=document_type,
                catalog_version=version,
            )
        except ValueError as exc:
            raise BadRequestError("Field semantic catalog scope is invalid") from exc
        if canonical_field_path is not None:
            definitions = tuple(
                item for item in definitions if item.canonical_field_path == canonical_field_path
            )
        statuses = self._unique_values("field alias status", alias_statuses)
        candidates = await self._field_alias_candidates.list_for_governance(
            context.tenant_id,
            statuses,
            schema_version=self._schema_version,
            document_type=document_type,
            canonical_field_path=canonical_field_path,
            limit=limit + 1,
            after_candidate_id=cursor,
        )
        has_more = len(candidates) > limit
        page = candidates[:limit]
        items = tuple([await self._field_alias_item(context.tenant_id, item) for item in page])
        return FieldSemanticGovernancePage(
            definitions=definitions,
            alias_candidates=items,
            next_cursor=(items[-1].candidate.candidate_id if has_more and items else None),
        )

    async def list_field_semantic_conflicts(
        self,
        context: TrustedTenantContext,
        *,
        statuses: Sequence[MemoryConflictStatus],
        limit: int,
        cursor: str | None,
        field_path: str | None = None,
    ) -> FieldSemanticConflictPage:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        if not 1 <= limit <= 100:
            raise BadRequestError("limit must be between 1 and 100")
        cursor = self._normalize_optional_identifier("cursor", cursor)
        field_path = self._normalize_optional_identifier("field_path", field_path)
        records = await self._conflicts.list_for_governance(
            context.tenant_id,
            self._unique_values("conflict status", statuses),
            alias_conflicts_only=True,
            limit=limit + 1,
            after_conflict_id=cursor,
            **({"field_path": field_path} if field_path is not None else {}),
        )
        has_more = len(records) > limit
        page = records[:limit]
        evidence_summaries = await self._conflict_evidence_summaries(
            context.tenant_id,
            page,
        )
        return FieldSemanticConflictPage(
            items=page,
            next_cursor=(page[-1].conflict_id if has_more and page else None),
            evidence_summaries=evidence_summaries,
        )

    async def _conflict_evidence_summaries(
        self,
        tenant_id: str,
        conflicts: Sequence[MemoryConflictRecord],
    ) -> tuple[MemoryConflictEvidenceSummary, ...]:
        """Hydrate bounded, tenant-scoped evidence for alias governance."""
        if not conflicts or not hasattr(self._field_alias_candidates, "list_sources"):
            return ()
        candidate_ids = tuple(
            dict.fromkeys(
                candidate_id
                for conflict in conflicts
                for candidate_id in conflict.field_alias_candidate_ids
            )
        )
        candidates = [
            await self._field_alias_candidates.get(tenant_id, key) for key in candidate_ids
        ]
        by_candidate = {item.candidate_id: item for item in candidates if item is not None}
        result: list[MemoryConflictEvidenceSummary] = []
        for conflict in conflicts:
            sources: list[MemoryConflictEvidenceSource] = []
            all_candidates_traced = True
            for candidate_id in conflict.field_alias_candidate_ids:
                candidate = by_candidate.get(candidate_id)
                if candidate is None or candidate.tenant_id != tenant_id:
                    all_candidates_traced = False
                    continue
                supports = await self._field_alias_candidates.list_sources(
                    tenant_id,
                    candidate_id,
                )
                if len(supports) > 8:
                    sources = []
                    all_candidates_traced = False
                    break
                if not supports:
                    all_candidates_traced = False
                for support in supports:
                    hydrated = await self._hydrate_conflict_source(
                        tenant_id,
                        candidate.canonical_field_path,
                        support,
                    )
                    status = getattr(candidate, "status", None)
                    sources.append(
                        replace(hydrated, candidate_status=getattr(status, "value", status))
                    )
            complete = (
                all_candidates_traced
                and bool(sources)
                and all(
                    source.source_snapshot_checksum
                    and source.document_checksum
                    and source.label_box
                    and source.value_box
                    and source.structure_verified
                    and not source.role_conflicts
                    and source.qualification_status in {"eligible", "precheck_passed"}
                    for source in sources
                )
            )
            selectable = (
                tuple(
                    sorted(
                        {
                            source.canonical_field_path
                            for source in sources
                            if source.qualification_status in {"eligible", "precheck_passed"}
                        }
                    )
                )
                if complete
                else ()
            )
            if len(selectable) != 1:
                selectable = ()
            checksum = sha256(
                json.dumps(
                    {
                        "conflict": asdict(conflict),
                        "candidates": [
                            asdict(by_candidate[key])
                            for key in conflict.field_alias_candidate_ids
                            if key in by_candidate
                        ],
                        "sources": [asdict(source) for source in sources],
                    },
                    sort_keys=True,
                    default=str,
                ).encode()
            ).hexdigest()
            result.append(
                MemoryConflictEvidenceSummary(
                    conflict_id=conflict.conflict_id,
                    sources=tuple(sources),
                    evidence_available=complete,
                    next_action=(
                        "查看来源证据并确认唯一字段"
                        if selectable
                        else "不同上下文支持多个字段，需修订上下文标签，不能全局选择一个字段"
                        if complete
                        else "来源证据不完整或仍有阻断，请先复核或修订来源"
                    ),
                    snapshot_checksum=checksum,
                    selectable_field_paths=selectable,
                )
            )
        return tuple(result)

    async def _hydrate_conflict_source(
        self,
        tenant_id: str,
        canonical_field_path: str,
        support: Any,
    ) -> MemoryConflictEvidenceSource:
        binding: dict[str, Any] | None = None
        example_id: str | None = None
        qualification_status: str | None = None
        document = (
            await self._documents.get_document(support.document_id, tenant_id)
            if self._documents is not None
            else None
        )
        if self._extraction_results is not None and hasattr(self._extraction_results, "get_result"):
            record = await self._extraction_results.get_result(support.run_id, tenant_id)
            if (
                record is not None
                and record.document_id == support.document_id
                and isinstance(record.payload, dict)
            ):
                bindings = record.payload.get("field_binding_evidence", [])
                binding = next(
                    (
                        item
                        for item in bindings
                        if isinstance(item, dict) and item.get("evidence_id") == support.evidence_id
                    ),
                    None,
                )
        examples = await self._examples.list_for_governance(
            tenant_id,
            schema_version=None,
            field_path=canonical_field_path,
            label_type=None,
            is_valid=None,
            limit=2,
            run_id=support.run_id,
        )
        if len(examples) == 1 and examples[0].document_id == support.document_id:
            example_id = examples[0].example_id
            if self._source_evidence is not None:
                try:
                    summary = await self._source_evidence.summarize(
                        TrustedTenantContext(tenant_id, "conflict-evidence-reader", frozenset()),
                        examples[0],
                    )
                except (ResourceConflictError, ResourceNotFoundError):
                    qualification_status = "source_unavailable_or_changed"
                else:
                    qualification_status = (
                        summary.status
                        if summary.evidence_id == support.evidence_id
                        else "source_not_selected"
                    )
                    revised = summary.evidence
                    if revised is not None and revised.get("evidence_id") == support.evidence_id:
                        binding = revised
        decision = binding.get("binding_decision") if binding else None
        context = binding.get("semantic_context") if binding else None
        components = context.get("components", []) if isinstance(context, dict) else []
        semantic_path = (
            (context.get("display_label") if isinstance(context, dict) else None)
            or "／".join(
                str(item.get("text"))
                for item in components
                if isinstance(item, dict) and item.get("verified") and item.get("text")
            )
            or None
        )
        associations = binding.get("association_candidates", []) if binding else []
        candidate_scores = tuple(
            (str(item["field_path"]), float(item["ranking_score"]))
            for item in associations
            if isinstance(item, dict)
            and isinstance(item.get("field_path"), str)
            and isinstance(item.get("ranking_score"), (int, float))
        )
        payload_digest = (
            sha256(
                json.dumps(
                    binding or {},
                    sort_keys=True,
                    ensure_ascii=True,
                ).encode()
            ).hexdigest()
            if binding
            else None
        )
        value = binding.get("current_value_text") if binding else None
        label_boxes = (
            [
                box
                for box in binding.get("review_ocr_boxes", [])
                if isinstance(box, dict) and box.get("bounding_box") == binding.get("bounding_box")
            ]
            if binding
            else []
        )
        return MemoryConflictEvidenceSource(
            candidate_id=support.candidate_id,
            canonical_field_path=canonical_field_path,
            run_id=support.run_id,
            document_id=support.document_id,
            example_id=example_id,
            evidence_id=support.evidence_id,
            binding_decision_id=support.binding_decision_id,
            source_snapshot_checksum=payload_digest,
            observed_label=binding.get("observed_label") if binding else None,
            semantic_path=semantic_path,
            page_number=binding.get("page_number") if binding else None,
            label_box=tuple(binding["bounding_box"])
            if binding
            and isinstance(binding.get("bounding_box"), list)
            and len(binding["bounding_box"]) == 4
            else None,
            value_box=tuple(binding["current_value_box"])
            if binding
            and isinstance(binding.get("current_value_box"), list)
            and len(binding["current_value_box"]) == 4
            else None,
            value_summary=self._mask_conflict_value(value),
            top1_score=decision.get("top1_score") if isinstance(decision, dict) else None,
            top2_score=decision.get("top2_score") if isinstance(decision, dict) else None,
            score_margin=decision.get("score_margin") if isinstance(decision, dict) else None,
            candidate_field_paths=tuple(
                str(item.get("field_path"))
                for item in associations
                if isinstance(item, dict) and item.get("field_path")
            )
            or tuple(binding.get("candidate_field_paths", ()))
            if binding
            else (),
            candidate_scores=candidate_scores,
            role_support=tuple(binding.get("role_support", ())) if binding else (),
            role_conflicts=tuple(binding.get("role_conflicts", ())) if binding else (),
            reason_codes=tuple(
                decision.get("reason_codes", ())
                if isinstance(decision, dict)
                else binding.get("association_reason_codes", ())
                if binding
                else ()
            ),
            binding_status=str(decision.get("status", "missing"))
            if isinstance(decision, dict)
            else "missing",
            document_checksum=document.checksum if document is not None else None,
            source_scope=next(
                (item.get("source_scope") for item in associations if isinstance(item, dict)), None
            ),
            structure_verified=bool(
                binding
                and binding.get("association_verified")
                and binding.get("current_value_unique")
            ),
            qualification_status=qualification_status,
            observed_value_type=binding.get("observed_value_type") if binding else None,
            original_ocr_label=label_boxes[0].get("text") if len(label_boxes) == 1 else None,
        )

    @staticmethod
    def _mask_conflict_value(value: Any) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        if len(value) <= 4:
            return "*" * len(value)
        return f"{value[:2]}***{value[-2:]}"

    async def _require_conflict_evidence(
        self,
        tenant_id: str,
        conflict: MemoryConflictRecord,
        target_status: MemoryConflictStatus,
        selected_path: str | None,
        expected_checksum: str | None,
    ) -> str:
        summaries = await self._conflict_evidence_summaries(tenant_id, (conflict,))
        summary = summaries[0] if summaries else None
        if summary is None or not summary.evidence_available:
            raise ResourceConflictError("Conflict source evidence is incomplete")
        if expected_checksum is not None and expected_checksum != summary.snapshot_checksum:
            raise ResourceConflictError("Conflict source evidence changed")
        if (
            target_status is MemoryConflictStatus.RESOLVED
            and selected_path not in summary.selectable_field_paths
        ):
            raise UnprocessableEntityError("Selected field lacks verified conflict evidence")
        return summary.snapshot_checksum

    async def resolve_field_semantic_conflict(
        self,
        context: TrustedTenantContext,
        conflict_id: str,
        *,
        expected_status: MemoryConflictStatus,
        reason: str,
        selected_canonical_field_path: str | None,
        resolution_note: str | None,
        idempotency_key: str | None,
        source_snapshot_checksum: str | None = None,
    ) -> MemoryConflictResolutionResult:
        return await self._decide_field_semantic_conflict(
            context,
            conflict_id,
            MemoryConflictStatus.RESOLVED,
            expected_status=expected_status,
            reason=reason,
            selected_canonical_field_path=selected_canonical_field_path,
            resolution_note=resolution_note,
            idempotency_key=idempotency_key,
            source_snapshot_checksum=source_snapshot_checksum,
        )

    async def dismiss_field_semantic_conflict(
        self,
        context: TrustedTenantContext,
        conflict_id: str,
        *,
        expected_status: MemoryConflictStatus,
        reason: str,
        selected_canonical_field_path: str | None,
        resolution_note: str | None,
        idempotency_key: str | None,
        source_snapshot_checksum: str | None = None,
    ) -> MemoryConflictResolutionResult:
        return await self._decide_field_semantic_conflict(
            context,
            conflict_id,
            MemoryConflictStatus.DISMISSED,
            expected_status=expected_status,
            reason=reason,
            selected_canonical_field_path=selected_canonical_field_path,
            resolution_note=resolution_note,
            idempotency_key=idempotency_key,
            source_snapshot_checksum=source_snapshot_checksum,
        )

    async def _decide_field_semantic_conflict(
        self,
        context: TrustedTenantContext,
        conflict_id: str,
        target_status: MemoryConflictStatus,
        *,
        expected_status: MemoryConflictStatus,
        reason: str,
        selected_canonical_field_path: str | None,
        resolution_note: str | None,
        idempotency_key: str | None,
        source_snapshot_checksum: str | None = None,
    ) -> MemoryConflictResolutionResult:
        if not (
            context.permits(MemoryPermission.GOVERN)
            or context.permits(MemoryPermission.GOVERN_FIELD_ALIAS)
        ):
            raise ForbiddenError("Missing required conflict governance permission")
        conflict_id = self._normalize_identifier("conflict_id", conflict_id)
        reason = self._normalize_reason(reason)
        if len(reason) > 2_000:
            raise BadRequestError("reason exceeds 2000 characters")
        if expected_status is not MemoryConflictStatus.OPEN:
            raise BadRequestError("expected_status must be open")
        if target_status not in {
            MemoryConflictStatus.RESOLVED,
            MemoryConflictStatus.DISMISSED,
        }:
            raise BadRequestError("Unsupported conflict resolution status")
        selected_path = self._normalize_optional_identifier(
            "selected_canonical_field_path",
            selected_canonical_field_path,
        )
        sanitized_note = self._sanitize_resolution_note(resolution_note)
        key = normalize_idempotency_key(idempotency_key)

        conflict = await self._conflicts.get(context.tenant_id, conflict_id)
        if conflict is None:
            raise ResourceNotFoundError("Memory conflict was not found")
        self._require(
            context,
            (
                MemoryPermission.GOVERN_FIELD_ALIAS
                if conflict.field_alias_candidate_ids
                else MemoryPermission.GOVERN
            ),
        )
        idempotency_hash = self._decision_idempotency_hash(
            context.tenant_id,
            "memory-conflict-resolution",
            key,
        )
        action = (
            GovernanceAction.RESOLVE_CONFLICT
            if target_status is MemoryConflictStatus.RESOLVED
            else GovernanceAction.DISMISS_CONFLICT
        )
        replay = await self._conflicts.get_resolution_by_idempotency_hash(
            context.tenant_id,
            idempotency_hash,
        )
        if replay is not None:
            self._validate_conflict_resolution_replay(
                replay,
                context=context,
                conflict_id=conflict_id,
                target_status=target_status,
                reason=reason,
                selected_path=selected_path,
                resolution_note=sanitized_note,
            )
            if conflict.resolution_decision_id != replay.resolution_decision_id:
                raise ResourceConflictError(
                    "Conflict resolution replay no longer matches current state"
                )
            return MemoryConflictResolutionResult(
                conflict=conflict,
                decision=replay,
                reevaluation_registered=bool(replay.reevaluation_targets),
                audit_event=await self._governance.get_audit_by_idempotency_hash(
                    context.tenant_id,
                    action,
                    idempotency_hash,
                ),
            )
        if conflict.status is not expected_status:
            raise ResourceConflictError("Memory conflict status is stale")
        evidence_checksum = None
        if conflict.field_alias_candidate_ids:
            evidence_checksum = await self._require_conflict_evidence(
                context.tenant_id,
                conflict,
                target_status,
                selected_path,
                source_snapshot_checksum,
            )
        is_field_mapping_conflict = bool(conflict.candidate_field_paths)
        if target_status is MemoryConflictStatus.RESOLVED:
            if is_field_mapping_conflict and selected_path is None:
                raise UnprocessableEntityError(
                    "Resolved field mapping conflicts require a selected candidate field"
                )
        elif selected_path is not None:
            raise UnprocessableEntityError(
                "Dismissed conflicts cannot select a canonical field path"
            )
        if selected_path is not None:
            if conflict.schema_version != self._schema_version:
                raise ResourceConflictError(
                    "Memory conflict Schema version is no longer current; dismiss it instead"
                )
            if selected_path not in conflict.candidate_field_paths:
                raise UnprocessableEntityError(
                    "Selected canonical field path is not a conflict candidate"
                )
            try:
                definition = await self._field_semantics.get_definition(
                    context.tenant_id,
                    conflict.document_type,
                    selected_path,
                )
            except ValueError as exc:
                raise UnprocessableEntityError(
                    "Current field semantic catalog cannot validate the selected path"
                ) from exc
            if (
                definition is None
                or not definition.is_valid
                or definition.schema_version != self._schema_version
            ):
                raise UnprocessableEntityError(
                    "Selected canonical field path is absent from the current Schema"
                )

        reevaluation_targets = tuple(
            sorted(
                (
                    *(
                        MemoryConflictReevaluationTarget(
                            MemoryConflictReevaluationTargetType.MEMORY_ADMISSION,
                            example_id,
                        )
                        for example_id in conflict.example_ids
                    ),
                    *(
                        MemoryConflictReevaluationTarget(
                            MemoryConflictReevaluationTargetType.FIELD_ALIAS,
                            candidate_id,
                        )
                        for candidate_id in conflict.field_alias_candidate_ids
                    ),
                ),
                key=lambda item: (item.target_type.value, item.target_id),
            )
        )
        now = datetime.now(UTC)
        decision = MemoryConflictResolutionDecision(
            resolution_decision_id=sha256(
                f"memory-conflict-resolution\0{idempotency_hash}".encode()
            ).hexdigest(),
            tenant_id=context.tenant_id,
            conflict_id=conflict.conflict_id,
            previous_status=MemoryConflictStatus.OPEN,
            target_status=target_status,
            selected_canonical_field_path=selected_path,
            reviewer_id=context.actor_id,
            reason=reason,
            resolution_note=sanitized_note,
            idempotency_key_hash=idempotency_hash,
            policy_version=self._conflict_resolution_policy_version,
            decided_at=now,
            reevaluation_targets=reevaluation_targets,
        )
        audit_event = self._audit_event_from_hash(
            context,
            action,
            "memory_conflict",
            conflict.conflict_id,
            reason,
            idempotency_hash,
            decision.resolution_decision_id,
            now,
        )
        try:
            if evidence_checksum is not None:
                await self._require_conflict_evidence(
                    context.tenant_id,
                    conflict,
                    target_status,
                    selected_path,
                    evidence_checksum,
                )
            updated = await self._conflicts.resolve_with_decision(
                decision,
                audit_event,
            )
        except WorkflowPersistenceError as exc:
            concurrent = await self._conflicts.get_resolution_by_idempotency_hash(
                context.tenant_id,
                idempotency_hash,
            )
            if concurrent is not None:
                self._validate_conflict_resolution_replay(
                    concurrent,
                    context=context,
                    conflict_id=conflict_id,
                    target_status=target_status,
                    reason=reason,
                    selected_path=selected_path,
                    resolution_note=sanitized_note,
                )
                latest = await self._conflicts.get(context.tenant_id, conflict_id)
                if (
                    latest is not None
                    and latest.resolution_decision_id == concurrent.resolution_decision_id
                ):
                    return MemoryConflictResolutionResult(
                        conflict=latest,
                        decision=concurrent,
                        reevaluation_registered=bool(concurrent.reevaluation_targets),
                        audit_event=(
                            await self._governance.get_audit_by_idempotency_hash(
                                context.tenant_id,
                                action,
                                idempotency_hash,
                            )
                        ),
                    )
            latest = await self._conflicts.get(context.tenant_id, conflict_id)
            if latest is not None and latest.status is not MemoryConflictStatus.OPEN:
                raise ResourceConflictError("Memory conflict was resolved concurrently") from exc
            raise ServiceUnavailableError(
                "Conflict decision persistence failed; verify current state before retrying"
            ) from exc
        persisted_audit = await self._governance.get_audit_by_idempotency_hash(
            context.tenant_id,
            action,
            idempotency_hash,
        )
        return MemoryConflictResolutionResult(
            conflict=updated,
            decision=decision,
            reevaluation_registered=bool(reevaluation_targets),
            audit_event=persisted_audit,
        )

    async def approve_field_alias(
        self,
        context: TrustedTenantContext,
        alias_id: str,
        reason: str,
        expected_revision: int,
        idempotency_key: str | None,
    ) -> FieldAliasDecisionResult:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        alias_id = self._normalize_identifier("alias_id", alias_id)
        reason = self._normalize_reason(reason)
        if expected_revision <= 0:
            raise BadRequestError("expected_revision must be greater than zero")
        key = normalize_idempotency_key(idempotency_key)
        await self._require_field_alias_candidate(
            context.tenant_id,
            alias_id,
        )
        idempotency_hash = sha256(key.encode("utf-8")).hexdigest()
        action = GovernanceAction.APPROVE_FIELD_ALIAS
        audit_event = self._audit_event_from_hash(
            context,
            action,
            "field_alias_candidate",
            alias_id,
            reason,
            idempotency_hash,
            str(expected_revision + 1),
            datetime.now(UTC),
        )
        try:
            promotion = await self._field_alias_learning.approve_tenant_candidate(
                context,
                alias_id,
                reason,
                key,
                expected_revision,
                audit_event,
            )
        except WorkflowPersistenceError as exc:
            raise ResourceConflictError(
                "Field alias approval conflicts with current state"
            ) from exc
        return FieldAliasDecisionResult(
            item=await self._field_alias_item(context.tenant_id, promotion.candidate),
            promoted_catalog_version=promotion.catalog_version,
            audit_event=await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                action,
                idempotency_hash,
            ),
        )

    async def reject_field_alias(
        self,
        context: TrustedTenantContext,
        alias_id: str,
        reason: str,
        expected_revision: int,
        idempotency_key: str | None,
    ) -> FieldAliasDecisionResult:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        alias_id = self._normalize_identifier("alias_id", alias_id)
        reason = self._normalize_reason(reason)
        if expected_revision <= 0:
            raise BadRequestError("expected_revision must be greater than zero")
        key = normalize_idempotency_key(idempotency_key)
        await self._require_field_alias_candidate(context.tenant_id, alias_id)
        idempotency_hash = sha256(key.encode("utf-8")).hexdigest()
        action = GovernanceAction.REJECT_FIELD_ALIAS
        audit_event = self._audit_event_from_hash(
            context,
            action,
            "field_alias_candidate",
            alias_id,
            reason,
            idempotency_hash,
            str(expected_revision + 1),
            datetime.now(UTC),
        )
        try:
            rejected = await self._field_alias_learning.reject_tenant_candidate(
                context,
                alias_id,
                reason,
                key,
                expected_revision,
                audit_event,
            )
        except WorkflowPersistenceError as exc:
            raise ResourceConflictError(
                "Field alias rejection conflicts with current state"
            ) from exc
        return FieldAliasDecisionResult(
            item=await self._field_alias_item(context.tenant_id, rejected),
            promoted_catalog_version=None,
            audit_event=await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                action,
                idempotency_hash,
            ),
        )

    async def disable_field_alias(
        self,
        context: TrustedTenantContext,
        alias_id: str,
        reason: str,
        expected_revision: int,
        idempotency_key: str | None,
    ) -> FieldAliasDecisionResult:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        alias_id = self._normalize_identifier("alias_id", alias_id)
        reason = self._normalize_reason(reason)
        if expected_revision <= 0:
            raise BadRequestError("expected_revision must be greater than zero")
        key = normalize_idempotency_key(idempotency_key)
        await self._require_field_alias_candidate(context.tenant_id, alias_id)
        idempotency_hash = sha256(key.encode("utf-8")).hexdigest()
        action = GovernanceAction.DISABLE_FIELD_ALIAS
        audit_event = self._audit_event_from_hash(
            context,
            action,
            "field_alias_candidate",
            alias_id,
            reason,
            idempotency_hash,
            str(expected_revision + 1),
            datetime.now(UTC),
        )
        try:
            candidate = await self._field_alias_learning.disable_tenant_alias(
                context,
                alias_id,
                reason,
                key,
                expected_revision,
                audit_event,
            )
        except WorkflowPersistenceError as exc:
            raise ResourceConflictError(
                "Field alias disable operation conflicts with current state"
            ) from exc
        return FieldAliasDecisionResult(
            item=await self._field_alias_item(context.tenant_id, candidate),
            promoted_catalog_version=candidate.promoted_catalog_version,
            audit_event=await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                action,
                idempotency_hash,
            ),
        )

    async def delete_field_alias(
        self,
        context: TrustedTenantContext,
        alias_id: str,
        reason: str,
        expected_revision: int,
        idempotency_key: str | None,
    ) -> FieldAliasDecisionResult:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        alias_id = self._normalize_identifier("alias_id", alias_id)
        reason = self._normalize_reason(reason)
        if expected_revision <= 0:
            raise BadRequestError("expected_revision must be greater than zero")
        key = normalize_idempotency_key(idempotency_key)
        await self._require_field_alias_candidate(context.tenant_id, alias_id)
        idempotency_hash = sha256(key.encode("utf-8")).hexdigest()
        action = GovernanceAction.DELETE_FIELD_ALIAS
        audit_event = self._audit_event_from_hash(
            context,
            action,
            "field_alias_candidate",
            alias_id,
            reason,
            idempotency_hash,
            str(expected_revision + 1),
            datetime.now(UTC),
        )
        try:
            candidate = await self._field_alias_learning.delete_tenant_alias(
                context,
                alias_id,
                reason,
                key,
                expected_revision,
                audit_event,
            )
        except WorkflowPersistenceError as exc:
            raise ResourceConflictError(
                "Field alias deletion conflicts with current state"
            ) from exc
        return FieldAliasDecisionResult(
            item=await self._field_alias_item(context.tenant_id, candidate),
            promoted_catalog_version=None,
            audit_event=await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                action,
                idempotency_hash,
            ),
        )

    async def govern_catalog_alias(
        self,
        context: TrustedTenantContext,
        alias_id: str,
        reason: str,
        idempotency_key: str | None,
        *,
        delete: bool,
    ) -> FieldAlias:
        self._require(context, MemoryPermission.GOVERN_FIELD_ALIAS)
        return await self._field_alias_learning.govern_catalog_alias(
            context,
            self._normalize_identifier("alias_id", alias_id),
            self._normalize_reason(reason),
            normalize_idempotency_key(idempotency_key),
            FieldAliasStatus.INVALIDATED if delete else FieldAliasStatus.SUSPENDED,
        )

    @_release_claim_on_exception
    async def disable_example(
        self,
        context: TrustedTenantContext,
        example_id: str,
        reason: str,
        idempotency_key: str | None,
    ) -> GovernanceOperationResult:
        self._require(context, MemoryPermission.GOVERN)
        example_id = self._normalize_identifier("example_id", example_id)
        normalized_reason = self._normalize_reason(reason)
        action = GovernanceAction.DISABLE_EXAMPLE
        key, fingerprint, operation = await self._claim(
            context,
            action,
            idempotency_key,
            {"example_id": example_id, "reason": normalized_reason},
        )
        completed = await self._completed_result(operation, key, fingerprint)
        if completed is not None:
            return completed
        recovered = await self._recover_governance_operation(
            context,
            action,
            operation,
            key,
            fingerprint,
        )
        if recovered is not None:
            return recovered
        example = await self._get_example(context.tenant_id, example_id)
        versions = await self._examples.list_index_versions(
            context.tenant_id,
            schema_version=example.schema_version,
        )
        if versions and self._projection_service is None:
            raise ServiceUnavailableError(
                "Example index cleanup is unavailable for registered index versions"
            )
        audit_event = self._audit_event(
            context,
            action,
            "reviewed_example",
            example_id,
            normalized_reason,
            key,
            datetime.now(UTC),
            resource_version=None,
        )
        if self._projection_service is not None and versions:
            changed = await self._projection_service.invalidate_example(
                context.tenant_id,
                example_id,
                versions,
                normalized_reason,
                audit_event,
            )
        else:
            changed = await self._examples.invalidate(
                context.tenant_id,
                example_id,
                normalized_reason,
                audit_event,
            )
        result = self._governance_operation_result(
            audit_event,
            1 if changed else 0,
        )
        await self._complete(operation, key, fingerprint, result)
        return result

    @_release_claim_on_exception
    async def invalidate_schema(
        self,
        context: TrustedTenantContext,
        schema_version: str,
        reason: str,
        idempotency_key: str | None,
    ) -> GovernanceOperationResult:
        self._require(context, MemoryPermission.GOVERN)
        schema_version = self._normalize_identifier("schema_version", schema_version)
        normalized_reason = self._normalize_reason(reason)
        action = GovernanceAction.INVALIDATE_SCHEMA
        key, fingerprint, operation = await self._claim(
            context,
            action,
            idempotency_key,
            {"schema_version": schema_version, "reason": normalized_reason},
        )
        completed = await self._completed_result(operation, key, fingerprint)
        if completed is not None:
            return completed
        recovered = await self._recover_governance_operation(
            context,
            action,
            operation,
            key,
            fingerprint,
        )
        if recovered is not None:
            return recovered
        versions = await self._examples.list_index_versions(
            context.tenant_id,
            schema_version=schema_version,
        )
        if versions and self._projection_service is None:
            raise ServiceUnavailableError(
                "Schema index cleanup is unavailable for registered index versions"
            )
        audit_event = self._audit_event(
            context,
            action,
            "schema_version",
            schema_version,
            normalized_reason,
            key,
            datetime.now(UTC),
            resource_version=schema_version,
        )
        if self._projection_service is not None and versions:
            count = await self._projection_service.invalidate_schema(
                context.tenant_id,
                schema_version,
                versions,
                normalized_reason,
                audit_event,
            )
        else:
            count = await self._examples.invalidate_schema(
                context.tenant_id,
                schema_version,
                normalized_reason,
                audit_event,
            )
        result = self._governance_operation_result(audit_event, count)
        await self._complete(operation, key, fingerprint, result)
        return result

    @_release_claim_on_exception
    async def rebuild_index(
        self,
        context: TrustedTenantContext,
        spec: IndexRebuildSpec,
        idempotency_key: str | None,
    ) -> MemoryIndexView:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        if self._projection_service is None:
            raise ServiceUnavailableError("Example index projection is not configured")
        action = GovernanceAction.REBUILD_INDEX
        request_payload: dict[str, object] = {
            "index_version": spec.index_version.value,
            "schema_version": spec.schema_version,
            "dense_model_version": spec.dense_model_version.value,
            "sparse_model_version": (
                spec.sparse_model_version.value if spec.sparse_model_version else None
            ),
            "rerank_model_version": (
                spec.rerank_model_version.value if spec.rerank_model_version else None
            ),
            "prompt_version": spec.prompt_version.value,
            "reason": spec.reason,
        }
        key, fingerprint, operation = await self._claim(
            context,
            action,
            idempotency_key,
            request_payload,
        )
        claim = await self._idempotency.get_idempotency(operation, key)
        if claim is not None and claim.status is IdempotencyStatus.COMPLETED:
            audit_event = await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                action,
                self._audit_idempotency_hash(context, action, key),
            )
            return await self._get_index_view(
                context.tenant_id,
                spec.index_version,
                audit_event=audit_event,
            )
        recovered_audit = await self._governance.get_audit_by_idempotency_hash(
            context.tenant_id,
            action,
            self._audit_idempotency_hash(context, action, key),
        )
        if recovered_audit is not None:
            if self._projection_service is not None:
                await self._projection_service.resume_source_preflight(
                    context.tenant_id,
                    spec.index_version,
                    spec.schema_version,
                )
            recovered = self._governance_operation_result(recovered_audit, 0)
            await self._complete(operation, key, fingerprint, recovered)
            return await self._get_index_view(
                context.tenant_id,
                spec.index_version,
                audit_event=recovered_audit,
            )
        existing = await self._examples.get_index_governance(
            context.tenant_id,
            spec.index_version,
        )
        if existing is not None and not self._same_index_definition(existing, spec):
            raise ResourceConflictError(
                "Index version is already bound to different immutable configuration"
            )
        audit_event = self._audit_event(
            context,
            action,
            "index_version",
            spec.index_version.value,
            spec.reason,
            key,
            datetime.now(UTC),
            resource_version=spec.index_version.value,
        )
        await self._projection_service.register_index_version(
            context.tenant_id,
            spec.index_version,
            spec.schema_version,
            spec.dense_model_version,
            spec.sparse_model_version,
            spec.rerank_model_version,
            spec.prompt_version,
            audit_event,
        )
        result = self._governance_operation_result(audit_event, 1)
        await self._complete(operation, key, fingerprint, result)
        return await self._get_index_view(
            context.tenant_id,
            spec.index_version,
            audit_event=audit_event,
        )

    async def get_index(
        self,
        context: TrustedTenantContext,
        index_version: str,
        *,
        summary_only: bool = False,
    ) -> MemoryIndexView:
        self._require(context, MemoryPermission.READ)
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        return await self._get_index_view(context.tenant_id, version, summary_only=summary_only)

    async def get_example_index_health(
        self,
        context: TrustedTenantContext,
        index_version: str,
    ) -> ExampleIndexHealth:
        self._require(context, MemoryPermission.READ)
        if self._projection_service is None:
            raise ServiceUnavailableError("Example index projection is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        if await self._projection_service.get_index_governance(context.tenant_id, version) is None:
            raise ResourceNotFoundError("Index version was not found")
        return await self._projection_service.check_index_health(context.tenant_id, version)

    async def list_indexes(self, context: TrustedTenantContext) -> tuple[str, ...]:
        self._require(context, MemoryPermission.READ)
        if self._projection_service is None:
            raise ServiceUnavailableError("Example index projection is not configured")
        return tuple(
            version.value
            for version in await self._projection_service.list_index_versions(context.tenant_id)
        )

    async def project_index(
        self,
        context: TrustedTenantContext,
        index_version: str,
        *,
        limit: int | None = None,
    ) -> IndexProjectionExecution:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        if self._projection_service is None:
            raise ServiceUnavailableError("Example index projection is not configured")
        if limit is not None and not 1 <= limit <= 500:
            raise BadRequestError("Projection limit must be between 1 and 500")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        await self._get_index_view(context.tenant_id, version)
        batch = await self._projection_service.project_pending(
            context.tenant_id,
            version,
            limit=limit,
            trace_id=context.trace_id,
        )
        return IndexProjectionExecution(
            batch=batch,
            index=await self._get_index_view(context.tenant_id, version),
        )

    async def activate_index(
        self,
        context: TrustedTenantContext,
        index_version: str,
        *,
        acceptance_reference: dict[str, str] | None = None,
    ) -> MemoryIndexView:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        if self._projection_service is None:
            raise ServiceUnavailableError("Example index projection is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        await self._require_published_pair_target(context, case_index=index_version)
        if self._accuracy_publication is not None:
            if acceptance_reference is None:
                raise ResourceConflictError("Memory accuracy acceptance reference required")
            record = await self._accuracy_publication.require_record(
                context.tenant_id,
                acceptance_reference,
                "memory",
            )
            if record["binding"]["index_version"] != index_version:
                raise ResourceConflictError("Memory acceptance index mismatch")
        try:
            await self._projection_service.activate_index_version(
                context.tenant_id,
                version,
            )
        except WorkflowPersistenceError as exc:
            raise ResourceConflictError(str(exc)) from exc
        return await self._get_index_view(context.tenant_id, version)

    async def rollback_index(
        self, context: TrustedTenantContext, index_version: str
    ) -> MemoryIndexView:
        self._require(context, MemoryPermission.REBUILD_INDEX)
        if self._projection_service is None:
            raise ServiceUnavailableError("Example index projection is not configured")
        version = IndexVersion(self._normalize_identifier("index_version", index_version))
        await self._require_published_pair_target(context, case_index=index_version)
        target = await self._projection_service.get_index_governance(context.tenant_id, version)
        if (
            target is None
            or not target.is_valid
            or target.projection_counts.pending
            or target.projection_counts.processing
            or target.projection_counts.failed
        ):
            raise ResourceConflictError("Rollback target is not a fully verified valid index")
        try:
            await self._projection_service.activate_index_version(context.tenant_id, version)
        except WorkflowPersistenceError as exc:
            raise ResourceConflictError(str(exc)) from exc
        return await self._get_index_view(context.tenant_id, version)

    async def _require_published_pair_target(
        self,
        context: TrustedTenantContext,
        *,
        semantic_index: str | None = None,
        case_index: str | None = None,
    ) -> None:
        reader = getattr(self, "_release_reader", None)
        reference = (
            await reader.resolve_release(context.tenant_id)
            if reader is not None
            else getattr(self, "_accuracy_release_objects", {}).get(context.tenant_id)
        )
        if reference is None:
            return
        if self._accuracy_publication is None:
            raise ResourceConflictError("Published pair verifier unavailable")
        record = await self._accuracy_publication.require_record(
            context.tenant_id,
            {"object_id": reference[0], "checksum": reference[1]},
            "memory",
            require_active=True,
            allow_released_model_migration=True,
        )
        binding = record["binding"]
        if (
            semantic_index is not None
            and binding["semantic_index_version"] != semantic_index
            or case_index is not None
            and binding["index_version"] != case_index
        ):
            raise ResourceConflictError("Paired publication required for published index changes")

    async def _get_index_view(
        self,
        tenant_id: str,
        version: IndexVersion,
        *,
        audit_event: GovernanceAuditEvent | None = None,
        summary_only: bool = False,
    ) -> MemoryIndexView:
        index = await self._examples.get_index_governance(tenant_id, version)
        if index is None:
            raise ResourceNotFoundError("Index version was not found")
        metrics = await self._telemetry.summarize(tenant_id, version.value)
        if summary_only:
            return MemoryIndexView(
                index=index,
                metrics=metrics,
                audit_event=audit_event,
                effective_memory_mode=None,
                memory_release_status="not_checked",
            )
        mode: Literal["off", "shadow", "apply"] = "shadow"
        release_status = "acceptance_missing"
        releases = getattr(self, "_accuracy_release_objects", {})
        reader = getattr(self, "_release_reader", None)
        reference = (
            await reader.resolve_release(tenant_id)
            if reader is not None
            else releases.get(tenant_id)
        )
        if getattr(self, "_accuracy_pattern_mode", "shadow") == "off":
            mode, release_status = "off", "disabled"
        elif reference is not None and self._accuracy_publication is not None:
            try:
                object_id, checksum = reference
                record = await self._accuracy_publication.require_record(
                    tenant_id,
                    {"object_id": object_id, "checksum": checksum},
                    "memory",
                    require_active=True,
                    allow_released_model_migration=True,
                )
                if record["binding"]["index_version"] == version.value:
                    release_status = "valid"
                    mode = getattr(self, "_accuracy_pattern_mode", "shadow")
                else:
                    if record["binding"]["index_version"] is None:
                        mode, release_status = "off", "field_only"
                    else:
                        release_status = "index_mismatch"
            except Exception:
                release_status = "acceptance_invalid"
        report = (
            await self._projection_service.source_report(tenant_id, version)
            if self._projection_service
            else None
        )
        return MemoryIndexView(
            index=index,
            metrics=metrics,
            audit_event=audit_event,
            effective_memory_mode=mode,
            memory_release_status=release_status,
            source_preflight=report,
        )

    @_release_claim_on_exception
    async def submit_feedback(
        self,
        context: TrustedTenantContext,
        *,
        trace_id: str,
        example_id: str,
        label: RetrievalFeedbackLabel,
        reason: str | None,
        idempotency_key: str | None,
    ) -> MemoryFeedbackResult:
        self._require(context, MemoryPermission.SUBMIT_FEEDBACK)
        trace_id = self._normalize_identifier("trace_id", trace_id)
        example_id = self._normalize_identifier("example_id", example_id)
        normalized_reason = self._normalize_optional_reason(reason)
        action = GovernanceAction.SUBMIT_FEEDBACK
        key, fingerprint, operation = await self._claim(
            context,
            action,
            idempotency_key,
            {
                "trace_id": trace_id,
                "example_id": example_id,
                "label": label.value,
                "reason": normalized_reason,
            },
        )
        claim = await self._idempotency.get_idempotency(operation, key)
        if claim is not None and claim.status is IdempotencyStatus.COMPLETED:
            response = claim.response_payload or {}
            feedback_id = response.get("feedback_id")
            if not isinstance(feedback_id, str):
                raise ResourceConflictError("Completed feedback response is invalid")
            existing = await self._governance.get_feedback(context.tenant_id, feedback_id)
            if existing is None:
                raise ResourceConflictError("Completed feedback record is missing")
            audit_hash = self._audit_idempotency_hash(context, action, key)
            return MemoryFeedbackResult(
                feedback=existing,
                audit_event=await self._governance.get_audit_by_idempotency_hash(
                    context.tenant_id,
                    action,
                    audit_hash,
                ),
            )
        recovered_audit = await self._governance.get_audit_by_idempotency_hash(
            context.tenant_id,
            action,
            self._audit_idempotency_hash(context, action, key),
        )
        if recovered_audit is not None:
            existing = await self._governance.get_feedback(
                context.tenant_id,
                recovered_audit.resource_id,
            )
            if existing is None:
                raise ResourceConflictError("Governance audit references missing feedback")
            await self._idempotency.complete_idempotency(
                operation,
                key,
                fingerprint,
                {"feedback_id": existing.feedback_id},
            )
            return MemoryFeedbackResult(
                feedback=existing,
                audit_event=recovered_audit,
            )
        trace = await self._telemetry.get_trace(context.tenant_id, trace_id)
        if trace is None:
            raise ResourceNotFoundError("Retrieval trace was not found")
        if example_id not in set(trace.positive_example_ids + trace.negative_example_ids):
            raise ResourceConflictError("Example was not returned by the retrieval trace")
        await self._get_example(context.tenant_id, example_id)
        now = datetime.now(UTC)
        feedback_id = sha256(
            f"memory-feedback\0{context.tenant_id}\0{fingerprint}".encode()
        ).hexdigest()
        feedback_record = RetrievalFeedback(
            feedback_id=feedback_id,
            tenant_id=context.tenant_id,
            trace_id=trace_id,
            example_id=example_id,
            label=label,
            reviewer_id=context.actor_id,
            reason=normalized_reason,
            created_at=now,
        )
        audit_event = self._audit_event(
            context,
            action,
            "retrieval_feedback",
            feedback_record.feedback_id,
            normalized_reason or "confirmed_helpful",
            key,
            now,
            resource_version=None,
        )
        feedback = await self._governance.save_feedback(
            feedback_record,
            audit_event,
        )
        await self._idempotency.complete_idempotency(
            operation,
            key,
            fingerprint,
            {"feedback_id": feedback.feedback_id},
        )
        return MemoryFeedbackResult(feedback=feedback, audit_event=audit_event)

    async def get_evaluation(
        self,
        context: TrustedTenantContext,
        evaluation_run_id: str,
    ) -> EvaluationRun:
        self._require(context, MemoryPermission.READ_EVALUATION)
        evaluation_run_id = self._normalize_identifier(
            "evaluation_run_id",
            evaluation_run_id,
        )
        run = await self._evaluations.get_run(context.tenant_id, evaluation_run_id)
        if run is None:
            raise ResourceNotFoundError("Evaluation run was not found")
        return run

    async def _require_admission(
        self,
        tenant_id: str,
        admission_id: str,
    ) -> MemoryAdmissionRecord:
        admission = await self._admissions.get(tenant_id, admission_id)
        if admission is None:
            raise ResourceNotFoundError("Memory admission was not found")
        return admission

    async def _admission_item(
        self,
        tenant_id: str,
        admission: MemoryAdmissionRecord,
    ) -> MemoryAdmissionGovernanceItem:
        return MemoryAdmissionGovernanceItem(
            admission=admission,
            example=await self._get_example(tenant_id, admission.example_id),
        )

    async def _admission_items(
        self,
        tenant_id: str,
        admissions: Sequence[MemoryAdmissionRecord],
    ) -> tuple[MemoryAdmissionGovernanceItem, ...]:
        if not admissions:
            return ()
        examples = await self._examples.get_many_for_governance(
            tenant_id, tuple(record.example_id for record in admissions)
        )
        mapped = {example.example_id: example for example in examples}
        if any(record.example_id not in mapped for record in admissions):
            raise ResourceNotFoundError("Reviewed example was not found")
        return tuple(
            MemoryAdmissionGovernanceItem(admission=record, example=mapped[record.example_id])
            for record in admissions
        )

    @staticmethod
    def _validate_human_admission_transition(
        current: MemoryAdmissionStatus,
        target: MemoryAdmissionStatus,
    ) -> None:
        allowed = {
            MemoryAdmissionStatus.PENDING: frozenset(
                {
                    MemoryAdmissionStatus.APPROVED,
                    MemoryAdmissionStatus.REJECTED,
                    MemoryAdmissionStatus.QUARANTINED,
                }
            ),
            MemoryAdmissionStatus.QUARANTINED: frozenset(
                {
                    MemoryAdmissionStatus.PENDING,
                    MemoryAdmissionStatus.APPROVED,
                    MemoryAdmissionStatus.REJECTED,
                }
            ),
            MemoryAdmissionStatus.SUSPENDED: frozenset({MemoryAdmissionStatus.APPROVED}),
            MemoryAdmissionStatus.APPROVED: frozenset(),
            MemoryAdmissionStatus.REJECTED: frozenset(),
            MemoryAdmissionStatus.INVALIDATED: frozenset(),
        }
        if target not in allowed[current]:
            raise ResourceConflictError(
                f"Memory admission cannot transition from {current.value} to {target.value}"
            )

    def _validate_human_approval(
        self,
        example: ReviewedExample,
        assessments: Sequence[MemoryQualityAssessment],
        conflicts: Sequence[MemoryConflictRecord],
    ) -> None:
        if not example.is_reviewed or not example.is_valid:
            raise ResourceConflictError("Only reviewed and valid examples may be approved")
        deterministic = tuple(
            item
            for item in assessments
            if item.source is MemoryAssessmentSource.DETERMINISTIC
            and item.policy_version == self._admission_policy_version
        )
        latest = max(
            deterministic,
            key=lambda item: (item.created_at, item.assessment_id),
            default=None,
        )
        if latest is None:
            raise ResourceConflictError(
                "A current deterministic quality assessment is required before approval"
            )
        if any(signal.verdict is SignalVerdict.FAILED for signal in latest.signals):
            raise ResourceConflictError(
                "Deterministic quality failures cannot be overridden by human approval"
            )
        if any(item.status is MemoryConflictStatus.OPEN for item in conflicts):
            raise ResourceConflictError("Open memory conflicts must be resolved before approval")

    async def _reconcile_admission_projection(
        self,
        example: ReviewedExample,
        admission: MemoryAdmissionRecord,
    ) -> bool:
        if self._projection_service is None:
            return True
        try:
            if admission.status is MemoryAdmissionStatus.APPROVED:
                await self._projection_service.schedule_approved_example(
                    example.tenant_id,
                    example.example_id,
                    example.schema_version,
                )
            else:
                await self._projection_service.remove_derived_example(
                    example.tenant_id,
                    example.example_id,
                    example.schema_version,
                )
            return True
        except Exception as exc:
            _LOGGER.error(
                "memory_governance_projection_reconciliation_failed",
                extra={
                    "tenant_id": example.tenant_id,
                    "example_id": example.example_id,
                    "admission_status": admission.status.value,
                    "error_type": type(exc).__name__,
                },
            )
            return False

    async def _require_field_alias_candidate(
        self,
        tenant_id: str,
        candidate_id: str,
    ) -> FieldAliasCandidate:
        candidate = await self._field_alias_candidates.get(tenant_id, candidate_id)
        if candidate is None:
            raise ResourceNotFoundError("Field alias candidate was not found")
        return candidate

    async def _field_alias_item(
        self,
        tenant_id: str,
        candidate: FieldAliasCandidate,
    ) -> FieldAliasGovernanceItem:
        now = datetime.now(UTC)
        support = await self._field_alias_candidates.summarize_support(
            tenant_id,
            candidate.candidate_id,
            now,
        )
        reviewers = await self._field_alias_candidates.list_source_reviewer_ids(
            tenant_id,
            candidate.candidate_id,
        )
        conflicts = await self._conflicts.list_open_for_alias_candidate(
            tenant_id,
            candidate.candidate_id,
        )
        return FieldAliasGovernanceItem(
            candidate=candidate,
            support=support,
            application_count=await self._field_alias_candidates.count_sources(
                tenant_id,
                candidate.candidate_id,
            ),
            source_reviewer_count=len(reviewers),
            conflict_ids=tuple(item.conflict_id for item in conflicts),
        )

    @staticmethod
    def _decision_idempotency_hash(
        tenant_id: str,
        namespace: str,
        key: str,
    ) -> str:
        return sha256(f"{tenant_id}\0{namespace}\0{key}".encode()).hexdigest()

    def _validate_conflict_resolution_replay(
        self,
        replay: MemoryConflictResolutionDecision,
        *,
        context: TrustedTenantContext,
        conflict_id: str,
        target_status: MemoryConflictStatus,
        reason: str,
        selected_path: str | None,
        resolution_note: str | None,
    ) -> None:
        if (
            replay.conflict_id != conflict_id
            or replay.target_status is not target_status
            or replay.reviewer_id != context.actor_id
            or replay.reason != reason
            or replay.selected_canonical_field_path != selected_path
            or replay.resolution_note != resolution_note
        ):
            raise ResourceConflictError(
                "Idempotency-Key is already bound to another conflict decision"
            )

    @staticmethod
    def _sanitize_resolution_note(note: str | None) -> str | None:
        if note is None:
            return None
        normalized = " ".join(unicodedata.normalize("NFKC", note).split())
        if not normalized:
            raise BadRequestError("resolution_note must not be blank")
        if len(normalized) > 2_000:
            raise BadRequestError("resolution_note exceeds 2000 characters")
        if _DATA_IMAGE_RE.search(normalized) or _BASE64_BLOCK_RE.search(normalized):
            raise UnprocessableEntityError(
                "resolution_note must not contain image or Base64 payloads"
            )
        normalized = _EMAIL_RE.sub("[REDACTED_EMAIL]", normalized)
        normalized = _PHONE_RE.sub("[REDACTED_NUMBER]", normalized)
        normalized = _LONG_NUMBER_RE.sub("[REDACTED_NUMBER]", normalized)
        return normalized

    @staticmethod
    def _unique_values(name: str, values: Sequence[_EnumT]) -> tuple[_EnumT, ...]:
        normalized = tuple(dict.fromkeys(values))
        if not normalized:
            raise BadRequestError(f"At least one {name} is required")
        return normalized

    async def _claim(
        self,
        context: TrustedTenantContext,
        action: GovernanceAction,
        idempotency_key: str | None,
        payload: dict[str, object],
    ) -> tuple[str, str, str]:
        key = normalize_idempotency_key(idempotency_key)
        fingerprint = sha256(
            self._canonical(
                {"tenant_id": context.tenant_id, "action": action.value, **payload}
            ).encode("utf-8")
        ).hexdigest()
        tenant_namespace = sha256(context.tenant_id.encode("utf-8")).hexdigest()[:24]
        operation = f"memory.{action.value}.{tenant_namespace}"
        resource_id = str(uuid4())
        claim = await self._idempotency.claim_idempotency(
            operation,
            key,
            fingerprint,
            resource_id,
        )
        if claim.status is IdempotencyStatus.IN_PROGRESS and claim.resource_id != resource_id:
            audit = await self._governance.get_audit_by_idempotency_hash(
                context.tenant_id,
                action,
                self._audit_idempotency_hash(context, action, key),
            )
            if audit is None:
                raise IdempotencyInProgressError(
                    "An equivalent memory governance operation is already in progress"
                )
        if claim.status is IdempotencyStatus.IN_PROGRESS and claim.resource_id == resource_id:
            _ACTIVE_CLAIM.set((operation, key, fingerprint, resource_id))
        return key, fingerprint, operation

    async def _recover_governance_operation(
        self,
        context: TrustedTenantContext,
        action: GovernanceAction,
        operation: str,
        key: str,
        fingerprint: str,
    ) -> GovernanceOperationResult | None:
        audit = await self._governance.get_audit_by_idempotency_hash(
            context.tenant_id,
            action,
            self._audit_idempotency_hash(context, action, key),
        )
        if audit is None:
            return None
        result = self._governance_operation_result(audit, 0)
        await self._complete(operation, key, fingerprint, result)
        return result

    async def _completed_result(
        self,
        operation: str,
        key: str,
        fingerprint: str,
    ) -> GovernanceOperationResult | None:
        record = await self._idempotency.get_idempotency(operation, key)
        if record is None or record.status is not IdempotencyStatus.COMPLETED:
            return None
        if record.request_hash != fingerprint or record.response_payload is None:
            raise ResourceConflictError("Completed idempotency record is inconsistent")
        payload = record.response_payload
        try:
            changed_count_value = payload["changed_count"]
            if isinstance(changed_count_value, bool) or not isinstance(
                changed_count_value,
                int,
            ):
                raise TypeError("changed_count is not an integer")
            return GovernanceOperationResult(
                action=GovernanceAction(str(payload["action"])),
                resource_id=str(payload["resource_id"]),
                changed_count=changed_count_value,
                audit_id=str(payload["audit_id"]),
                resource_version=(
                    str(payload["resource_version"])
                    if payload.get("resource_version") is not None
                    else None
                ),
                trace_id=(
                    str(payload["trace_id"]) if payload.get("trace_id") is not None else None
                ),
                performed_at=datetime.fromisoformat(str(payload["performed_at"])),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ResourceConflictError("Completed governance response is invalid") from exc

    @staticmethod
    def _governance_operation_result(
        event: GovernanceAuditEvent,
        changed_count: int,
    ) -> GovernanceOperationResult:
        return GovernanceOperationResult(
            action=event.action,
            resource_id=event.resource_id,
            changed_count=changed_count,
            audit_id=event.audit_id,
            resource_version=event.resource_version,
            trace_id=event.trace_id,
            performed_at=event.created_at,
        )

    async def _complete(
        self,
        operation: str,
        key: str,
        fingerprint: str,
        result: GovernanceOperationResult,
    ) -> None:
        await self._idempotency.complete_idempotency(
            operation,
            key,
            fingerprint,
            {
                "action": result.action.value,
                "resource_id": result.resource_id,
                "changed_count": result.changed_count,
                "audit_id": result.audit_id,
                "resource_version": result.resource_version,
                "trace_id": result.trace_id,
                "performed_at": result.performed_at.isoformat(),
            },
        )

    @staticmethod
    def _audit_event(
        context: TrustedTenantContext,
        action: GovernanceAction,
        resource_type: str,
        resource_id: str,
        reason: str,
        key: str,
        now: datetime,
        *,
        resource_version: str | None,
    ) -> GovernanceAuditEvent:
        key_hash = MemoryGovernanceService._audit_idempotency_hash(
            context,
            action,
            key,
        )
        return MemoryGovernanceService._audit_event_from_hash(
            context,
            action,
            resource_type,
            resource_id,
            reason,
            key_hash,
            resource_version,
            now,
        )

    @staticmethod
    def _audit_event_from_hash(
        context: TrustedTenantContext,
        action: GovernanceAction,
        resource_type: str,
        resource_id: str,
        reason: str,
        key_hash: str,
        resource_version: str | None,
        now: datetime,
    ) -> GovernanceAuditEvent:
        audit_id = sha256(
            f"memory-audit\0{context.tenant_id}\0{action.value}\0{key_hash}".encode()
        ).hexdigest()
        return GovernanceAuditEvent(
            audit_id=audit_id,
            tenant_id=context.tenant_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            reviewer_id=context.actor_id,
            reason=MemoryGovernanceService._sanitize_audit_reason(reason),
            resource_version=resource_version,
            trace_id=context.trace_id or uuid4().hex,
            idempotency_key_hash=key_hash,
            created_at=now,
        )

    @staticmethod
    def _sanitize_audit_reason(reason: str) -> str:
        normalized = " ".join(unicodedata.normalize("NFKC", reason).split())
        if not normalized:
            raise BadRequestError("reason must not be blank")
        if len(normalized) > 2_000:
            raise BadRequestError("reason exceeds 2000 characters")
        if _DATA_IMAGE_RE.search(normalized) or _BASE64_BLOCK_RE.search(normalized):
            raise UnprocessableEntityError("reason must not contain image or Base64 payloads")
        normalized = _EMAIL_RE.sub("[REDACTED_EMAIL]", normalized)
        normalized = _PHONE_RE.sub("[REDACTED_NUMBER]", normalized)
        return _LONG_NUMBER_RE.sub("[REDACTED_NUMBER]", normalized)

    @staticmethod
    def _audit_idempotency_hash(
        context: TrustedTenantContext,
        action: GovernanceAction,
        key: str,
    ) -> str:
        return sha256(f"{context.tenant_id}\0{action.value}\0{key}".encode()).hexdigest()

    @staticmethod
    def _admission_action(status: MemoryAdmissionStatus) -> GovernanceAction:
        return {
            MemoryAdmissionStatus.PENDING: GovernanceAction.REQUEUE_ADMISSION,
            MemoryAdmissionStatus.APPROVED: GovernanceAction.APPROVE_ADMISSION,
            MemoryAdmissionStatus.REJECTED: GovernanceAction.REJECT_ADMISSION,
            MemoryAdmissionStatus.QUARANTINED: GovernanceAction.QUARANTINE_ADMISSION,
        }[status]

    @staticmethod
    def _same_index_definition(
        index: IndexGovernanceRecord,
        spec: IndexRebuildSpec,
    ) -> bool:
        return (
            index.schema_version == spec.schema_version
            and index.projection_contract is ExampleProjectionContract.FIELD_PATTERN_V1
            and index.dense_model_version == spec.dense_model_version
            and index.sparse_model_version == spec.sparse_model_version
            and index.rerank_model_version == spec.rerank_model_version
            and index.prompt_version == spec.prompt_version
            and index.is_valid
        )

    @staticmethod
    def _require(
        context: TrustedTenantContext,
        permission: MemoryPermission,
    ) -> None:
        if not context.permits(permission):
            raise ForbiddenError(f"Missing required permission: {permission.value}")

    @staticmethod
    def _normalize_reason(reason: str) -> str:
        normalized = reason.strip()
        if not normalized:
            raise BadRequestError("reason must not be blank")
        return normalized

    @classmethod
    def _normalize_optional_reason(cls, reason: str | None) -> str | None:
        return cls._normalize_reason(reason) if reason is not None else None

    @staticmethod
    def _normalize_identifier(name: str, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise BadRequestError(f"{name} must not be blank")
        return normalized

    @classmethod
    def _normalize_optional_identifier(
        cls,
        name: str,
        value: str | None,
    ) -> str | None:
        return cls._normalize_identifier(name, value) if value is not None else None

    @staticmethod
    def _canonical(value: object) -> str:
        return json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
