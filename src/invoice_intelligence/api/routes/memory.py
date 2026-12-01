"""FastAPI adapter for tenant-scoped reviewed-example memory governance."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Path, Query, Response, status

from invoice_intelligence.api.dependencies import (
    MemoryAccuracyValidationDependency,
    MemoryGovernanceServiceDependency,
    TrustedTenantContextDependency,
)
from invoice_intelligence.api.presenters import (
    present_evaluation_run,
    present_example_index_health,
    present_governance_audits,
    present_governance_operation,
    present_index_projection_execution,
    present_memory_admission_batch_decision,
    present_memory_admission_decision_result,
    present_memory_admission_detail,
    present_memory_admission_page,
    present_memory_example,
    present_memory_example_page,
    present_memory_example_projections,
    present_memory_feedback,
    present_memory_index,
    present_ocr_metrics,
)
from invoice_intelligence.api.schemas.common import STANDARD_ERROR_RESPONSES
from invoice_intelligence.api.schemas.memory import (
    AccuracyAcceptanceReference,
    AdmissionBatchDecisionRequest,
    AdmissionDecisionRequest,
    CatalogAccuracyIssueRequest,
    CatalogValidationPreviewRequest,
    CatalogValidationResponse,
    CatalogValidationRetryRequest,
    CatalogValidationStartRequest,
    EvaluationRunResponse,
    ExampleIndexHealthResponse,
    FieldSemanticIndexActivationRequest,
    GovernanceAuditListResponse,
    GovernanceOperationResponse,
    GovernanceReasonRequest,
    IndexProjectionExecutionResponse,
    IndexProjectionRequest,
    IndexRebuildRequest,
    IndexVersionListResponse,
    MemoryAdmissionBatchDecisionResponse,
    MemoryAdmissionDecisionResultResponse,
    MemoryAdmissionDetailResponse,
    MemoryAdmissionListResponse,
    MemoryExampleListResponse,
    MemoryExampleProjectionListResponse,
    MemoryExampleResponse,
    MemoryFeedbackRequest,
    MemoryFeedbackResponse,
    MemoryIndexResponse,
    OCRMetricsSummaryResponse,
    SourceEvidenceRevisionRequest,
    SourceEvidenceSummaryResponse,
    SourceRevalidationRequest,
    ValueRevisionRequest,
)
from invoice_intelligence.application.errors import BadRequestError
from invoice_intelligence.application.services.memory_governance import IndexRebuildSpec
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import (
    ExampleLabelType,
    IndexProjectionStatus,
    IndexVersion,
    ModelVersion,
    PromptVersion,
)
from invoice_intelligence.domain.governance import GovernanceAction

router = APIRouter(prefix="/memory", tags=["memory-governance"])


@router.get(
    "/examples/{example_id}/source-evidence",
    response_model=SourceEvidenceSummaryResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_source_evidence(
    example_id: Annotated[str, Path(min_length=1, max_length=128)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> SourceEvidenceSummaryResponse:
    return SourceEvidenceSummaryResponse(
        **asdict(await service.get_source_evidence(context, example_id))
    )


@router.post(
    "/examples/{example_id}/source-revalidations",
    response_model=SourceEvidenceSummaryResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def revalidate_source_evidence(
    example_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: SourceRevalidationRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1)],
) -> SourceEvidenceSummaryResponse:
    return SourceEvidenceSummaryResponse(
        **asdict(
            await service.revalidate_source_evidence(
                context, example_id, idempotency_key=idempotency_key, **request.model_dump()
            )
        )
    )


@router.post(
    "/examples/{example_id}/source-evidence-revisions",
    response_model=SourceEvidenceSummaryResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def revise_source_evidence(
    example_id: Annotated[str, Path(min_length=1, max_length=128)],
    request: SourceEvidenceRevisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1)],
) -> SourceEvidenceSummaryResponse:
    return SourceEvidenceSummaryResponse(
        **asdict(
            await service.revise_source_evidence(
                context, example_id, idempotency_key=idempotency_key, **request.model_dump()
            )
        )
    )


@router.post(
    "/examples/{example_id}/value-revisions",
    response_model=SourceEvidenceSummaryResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def revise_reviewed_value(
    example_id: Annotated[str, Path(min_length=1, max_length=128)],
    request: ValueRevisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1)],
) -> SourceEvidenceSummaryResponse:
    return SourceEvidenceSummaryResponse(
        **asdict(
            await service.revise_reviewed_value(
                context, example_id, idempotency_key=idempotency_key, **request.model_dump()
            )
        )
    )


@router.get(
    "/ocr-metrics",
    response_model=OCRMetricsSummaryResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_ocr_metrics(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> OCRMetricsSummaryResponse:
    return present_ocr_metrics(await service.get_ocr_metrics(context))


@router.get(
    "/audits",
    response_model=GovernanceAuditListResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_governance_audits(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    operation: Annotated[GovernanceAction | None, Query()] = None,
    resource_type: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    resource_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    trace_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    started_at: Annotated[datetime | None, Query()] = None,
    ended_at: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> GovernanceAuditListResponse:
    return present_governance_audits(
        await service.list_audits(
            context,
            action=operation,
            resource_type=resource_type,
            resource_id=resource_id,
            trace_id=trace_id,
            started_at=started_at,
            ended_at=ended_at,
            limit=limit,
            cursor=cursor,
        )
    )


@router.get(
    "/admissions",
    response_model=MemoryAdmissionListResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_admissions(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    admission_statuses: Annotated[
        list[MemoryAdmissionStatus] | None,
        Query(alias="status"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    run_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    field_path: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    source_evidence_status: Annotated[
        Literal["eligible", "needs_source_revision", "blocked", "precheck_passed"] | None,
        Query(),
    ] = None,
) -> MemoryAdmissionListResponse:
    return present_memory_admission_page(
        await service.list_admissions(
            context,
            statuses=tuple(admission_statuses or tuple(MemoryAdmissionStatus)),
            limit=limit,
            cursor=cursor,
            run_id=run_id,
            field_path=field_path,
            source_evidence_status=source_evidence_status,
        )
    )


async def _decide_admissions_batch(
    target_status: MemoryAdmissionStatus,
    request: AdmissionBatchDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: str | None,
) -> MemoryAdmissionBatchDecisionResponse:
    return present_memory_admission_batch_decision(
        await service.decide_admissions_batch(
            context,
            target_status,
            items=tuple((item.admission_id, item.expected_revision) for item in request.items),
            reason=request.reason,
            idempotency_key=idempotency_key,
        )
    )


@router.post(
    "/admissions/batch/approve",
    response_model=MemoryAdmissionBatchDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def approve_admissions_batch(
    request: AdmissionBatchDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionBatchDecisionResponse:
    return await _decide_admissions_batch(
        MemoryAdmissionStatus.APPROVED,
        request,
        service,
        context,
        idempotency_key,
    )


@router.post(
    "/admissions/batch/reject",
    response_model=MemoryAdmissionBatchDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def reject_admissions_batch(
    request: AdmissionBatchDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionBatchDecisionResponse:
    return await _decide_admissions_batch(
        MemoryAdmissionStatus.REJECTED,
        request,
        service,
        context,
        idempotency_key,
    )


@router.post(
    "/admissions/batch/quarantine",
    response_model=MemoryAdmissionBatchDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def quarantine_admissions_batch(
    request: AdmissionBatchDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionBatchDecisionResponse:
    return await _decide_admissions_batch(
        MemoryAdmissionStatus.QUARANTINED,
        request,
        service,
        context,
        idempotency_key,
    )


@router.post(
    "/admissions/batch/reassess",
    response_model=MemoryAdmissionBatchDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def reassess_admissions_batch(
    request: AdmissionBatchDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionBatchDecisionResponse:
    return await _decide_admissions_batch(
        MemoryAdmissionStatus.PENDING,
        request,
        service,
        context,
        idempotency_key,
    )


@router.get(
    "/admissions/{admission_id}",
    response_model=MemoryAdmissionDetailResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_admission(
    admission_id: Annotated[str, Path(min_length=1, max_length=64)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> MemoryAdmissionDetailResponse:
    return present_memory_admission_detail(await service.get_admission(context, admission_id))


async def _decide_admission(
    admission_id: str,
    target_status: MemoryAdmissionStatus,
    request: AdmissionDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: str | None,
) -> MemoryAdmissionDecisionResultResponse:
    return present_memory_admission_decision_result(
        await service.decide_admission(
            context,
            admission_id,
            target_status,
            reason=request.reason,
            expected_revision=request.expected_revision,
            idempotency_key=idempotency_key,
        )
    )


@router.post(
    "/admissions/{admission_id}/approve",
    response_model=MemoryAdmissionDecisionResultResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def approve_admission(
    admission_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: AdmissionDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionDecisionResultResponse:
    return await _decide_admission(
        admission_id,
        MemoryAdmissionStatus.APPROVED,
        request,
        service,
        context,
        idempotency_key,
    )


@router.post(
    "/admissions/{admission_id}/reject",
    response_model=MemoryAdmissionDecisionResultResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def reject_admission(
    admission_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: AdmissionDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionDecisionResultResponse:
    return await _decide_admission(
        admission_id,
        MemoryAdmissionStatus.REJECTED,
        request,
        service,
        context,
        idempotency_key,
    )


@router.post(
    "/admissions/{admission_id}/quarantine",
    response_model=MemoryAdmissionDecisionResultResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def quarantine_admission(
    admission_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: AdmissionDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionDecisionResultResponse:
    return await _decide_admission(
        admission_id,
        MemoryAdmissionStatus.QUARANTINED,
        request,
        service,
        context,
        idempotency_key,
    )


@router.post(
    "/admissions/{admission_id}/reassess",
    response_model=MemoryAdmissionDecisionResultResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def reassess_admission(
    admission_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: AdmissionDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAdmissionDecisionResultResponse:
    return await _decide_admission(
        admission_id,
        MemoryAdmissionStatus.PENDING,
        request,
        service,
        context,
        idempotency_key,
    )


@router.get(
    "/examples",
    response_model=MemoryExampleListResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_examples(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    schema_version: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    field_path: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    run_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    label_type: Annotated[ExampleLabelType | None, Query()] = None,
    is_valid: Annotated[bool | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> MemoryExampleListResponse:
    return present_memory_example_page(
        await service.list_examples(
            context,
            schema_version=schema_version,
            field_path=field_path,
            run_id=run_id,
            label_type=label_type,
            is_valid=is_valid,
            limit=limit,
            cursor=cursor,
        )
    )


@router.get(
    "/examples/{example_id}",
    response_model=MemoryExampleResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_example(
    example_id: Annotated[str, Path(min_length=1, max_length=64)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> MemoryExampleResponse:
    return present_memory_example(await service.get_example(context, example_id))


@router.get(
    "/examples/{example_id}/projections",
    response_model=MemoryExampleProjectionListResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_example_projections(
    example_id: Annotated[str, Path(min_length=1, max_length=64)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    index_version: Annotated[
        str | None,
        Query(min_length=1, max_length=256),
    ] = None,
    projection_status: Annotated[
        IndexProjectionStatus | None,
        Query(alias="status"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> MemoryExampleProjectionListResponse:
    return present_memory_example_projections(
        await service.list_example_projections(
            context,
            example_id,
            index_version=index_version,
            status=projection_status,
            limit=limit,
            cursor=cursor,
        )
    )


@router.post(
    "/examples/{example_id}/disable",
    response_model=GovernanceOperationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def disable_example(
    example_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: GovernanceReasonRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> GovernanceOperationResponse:
    return present_governance_operation(
        await service.disable_example(
            context,
            example_id,
            request.reason,
            idempotency_key,
        )
    )


@router.post(
    "/schema-versions/{schema_version}/invalidate",
    response_model=GovernanceOperationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def invalidate_schema(
    schema_version: Annotated[str, Path(min_length=1, max_length=64)],
    request: GovernanceReasonRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> GovernanceOperationResponse:
    return present_governance_operation(
        await service.invalidate_schema(
            context,
            schema_version,
            request.reason,
            idempotency_key,
        )
    )


@router.post(
    "/indexes/rebuild",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MemoryIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def rebuild_index(
    request: IndexRebuildRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryIndexResponse:
    return present_memory_index(
        await service.rebuild_index(
            context,
            IndexRebuildSpec(
                index_version=IndexVersion(request.index_version),
                schema_version=request.schema_version,
                dense_model_version=ModelVersion(request.dense_model_version),
                sparse_model_version=(
                    ModelVersion(request.sparse_model_version)
                    if request.sparse_model_version is not None
                    else None
                ),
                rerank_model_version=(
                    ModelVersion(request.rerank_model_version)
                    if request.rerank_model_version is not None
                    else None
                ),
                prompt_version=PromptVersion(request.prompt_version),
                reason=request.reason,
            ),
            idempotency_key,
        )
    )


@router.get("/indexes", response_model=IndexVersionListResponse, responses=STANDARD_ERROR_RESPONSES)
async def list_indexes(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> IndexVersionListResponse:
    return IndexVersionListResponse(versions=await service.list_indexes(context))


@router.get(
    "/indexes/{index_version}",
    response_model=MemoryIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    summary_only: Annotated[bool, Query()] = False,
) -> MemoryIndexResponse:
    if summary_only:
        return present_memory_index(
            await service.get_index(context, index_version, summary_only=True)
        )
    return present_memory_index(await service.get_index(context, index_version))


@router.get(
    "/indexes/{index_version}/health",
    response_model=ExampleIndexHealthResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_example_index_health(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> ExampleIndexHealthResponse:
    response.headers["Cache-Control"] = "no-store"
    return present_example_index_health(
        await service.get_example_index_health(context, index_version)
    )


@router.post(
    "/indexes/{index_version}/project",
    response_model=IndexProjectionExecutionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def project_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: IndexProjectionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> IndexProjectionExecutionResponse:
    return present_index_projection_execution(
        await service.project_index(context, index_version, limit=request.limit)
    )


@router.post(
    "/indexes/{index_version}/accuracy-validation-previews",
    response_model=CatalogValidationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def preview_memory_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogValidationPreviewRequest,
    service: MemoryAccuracyValidationDependency,
    context: TrustedTenantContextDependency,
) -> CatalogValidationResponse:
    if request.previous_run_id is not None:
        return CatalogValidationResponse.model_validate(
            await service.new_attempt_preview(
                context,
                index_version,
                request.gold_document_id,
                request.targets,
                request.previous_run_id,
            )
        )
    return CatalogValidationResponse.model_validate(
        await service.preview(
            context,
            index_version,
            request.gold_document_id,
            request.targets,
        )
    )


@router.post(
    "/indexes/{index_version}/accuracy-validations",
    response_model=CatalogValidationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def start_memory_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogValidationStartRequest,
    service: MemoryAccuracyValidationDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> CatalogValidationResponse:
    return CatalogValidationResponse.model_validate(
        await service.start(
            context,
            index_version,
            request.preview_reference.model_dump(),
            request.reason,
            idempotency_key,
        )
    )


@router.post(
    "/indexes/{index_version}/accuracy-validation-retries",
    response_model=CatalogValidationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def retry_memory_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogValidationRetryRequest,
    service: MemoryAccuracyValidationDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> CatalogValidationResponse:
    return CatalogValidationResponse.model_validate(
        await service.retry(
            context,
            index_version,
            request.preview_reference.model_dump(),
            request.run_id,
            request.retry_token,
            request.reason,
            idempotency_key,
        )
    )


@router.get(
    "/indexes/{index_version}/accuracy-validation",
    response_model=CatalogValidationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_memory_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryAccuracyValidationDependency,
    context: TrustedTenantContextDependency,
    response: Response,
    preview_object_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    preview_checksum: Annotated[str | None, Query(pattern=r"^[a-f0-9]{64}$")] = None,
) -> CatalogValidationResponse:
    response.headers["Cache-Control"] = "no-store"
    if (preview_object_id is None) != (preview_checksum is None):
        raise BadRequestError("Memory validation preview reference incomplete")
    reference = (
        {"object_id": preview_object_id, "checksum": preview_checksum}
        if preview_object_id is not None
        else None
    )
    return CatalogValidationResponse.model_validate(
        await service.status(
            context,
            index_version,
            reference,
        )
    )


@router.post(
    "/indexes/{index_version}/accuracy-acceptance",
    response_model=AccuracyAcceptanceReference,
    responses=STANDARD_ERROR_RESPONSES,
)
async def issue_memory_accuracy(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogAccuracyIssueRequest,
    service: MemoryAccuracyValidationDependency,
    context: TrustedTenantContextDependency,
) -> AccuracyAcceptanceReference:
    return AccuracyAcceptanceReference.model_validate(
        await service.issue(
            context,
            index_version,
            run_id=request.run_id,
            gold_document_id=request.gold_document_id,
            targets=request.targets,
        )
    )


@router.post(
    "/indexes/{index_version}/activate",
    response_model=MemoryIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def activate_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    request: FieldSemanticIndexActivationRequest | None = None,
) -> MemoryIndexResponse:
    reference = request.acceptance_reference if request else None
    return present_memory_index(
        await service.activate_index(
            context,
            index_version,
            acceptance_reference=reference.model_dump() if reference else None,
        )
    )


@router.post(
    "/indexes/{index_version}/rollback",
    response_model=MemoryIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def rollback_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> MemoryIndexResponse:
    return present_memory_index(await service.rollback_index(context, index_version))


@router.post(
    "/feedback",
    response_model=MemoryFeedbackResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def submit_feedback(
    request: MemoryFeedbackRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryFeedbackResponse:
    return present_memory_feedback(
        await service.submit_feedback(
            context,
            trace_id=request.trace_id,
            example_id=request.example_id,
            label=request.label,
            reason=request.reason,
            idempotency_key=idempotency_key,
        )
    )


@router.get(
    "/evaluations/{evaluation_run_id}",
    response_model=EvaluationRunResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_evaluation(
    evaluation_run_id: Annotated[str, Path(min_length=1, max_length=128)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> EvaluationRunResponse:
    return present_evaluation_run(await service.get_evaluation(context, evaluation_run_id))
