"""FastAPI adapter for tenant-scoped field semantic governance."""

from typing import Annotated

from fastapi import APIRouter, Body, Header, Path, Query, Response
from pydantic import JsonValue

from invoice_intelligence.api.dependencies import (
    CatalogAccuracyValidationDependency,
    CatalogPublicationDependency,
    MemoryGovernanceServiceDependency,
    TrustedTenantContextDependency,
)
from invoice_intelligence.api.presenters import (
    present_field_alias,
    present_field_alias_decision,
    present_field_context_anchor,
    present_field_semantic_conflicts,
    present_field_semantic_index,
    present_field_semantic_index_health,
    present_field_semantic_projection_execution,
    present_field_semantics,
    present_memory_conflict_resolution,
)
from invoice_intelligence.api.schemas.catalog_publication import (
    CatalogDiscard,
    ProjectionRecoveryRequest,
    ProjectionRecoverySelection,
    PublicationAcceptance,
    PublicationCostConfirmation,
    PublicationCreate,
    PublicationGovernanceCheck,
    PublicationIssue,
    PublicationRecoveryPreview,
    PublicationSelection,
    PublicationValidation,
)
from invoice_intelligence.api.schemas.common import STANDARD_ERROR_RESPONSES
from invoice_intelligence.api.schemas.memory import (
    AccuracyAcceptanceReference,
    CatalogAccuracyIssueRequest,
    CatalogAliasSourceResponse,
    CatalogMergePreviewResponse,
    CatalogMergeRequest,
    CatalogMergeResponse,
    CatalogMergeSelection,
    CatalogValidationPreviewRequest,
    CatalogValidationResponse,
    CatalogValidationRetryRequest,
    CatalogValidationStartRequest,
    CatalogVersionResponse,
    FieldAliasDecisionRequest,
    FieldAliasDecisionResponse,
    FieldAliasResponse,
    FieldSemanticConflictListResponse,
    FieldSemanticIndexActivationRequest,
    FieldSemanticIndexHealthResponse,
    FieldSemanticIndexRebuildRequest,
    FieldSemanticIndexResponse,
    FieldSemanticListResponse,
    FieldSemanticProjectionExecutionResponse,
    GovernanceReasonRequest,
    IndexProjectionRequest,
    IndexVersionListResponse,
    MemoryConflictResolutionRequest,
    MemoryConflictResolutionResultResponse,
)
from invoice_intelligence.application.ports.field_semantics import CatalogAliasSource
from invoice_intelligence.domain.admission import MemoryConflictStatus
from invoice_intelligence.domain.field_semantics import FieldAliasStatus

router = APIRouter(prefix="/field-semantics", tags=["field-semantic-governance"])


@router.get("/catalog-publications/overview", responses=STANDARD_ERROR_RESPONSES)
async def publication_overview(
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> dict[str, JsonValue]:
    response.headers["Cache-Control"] = "no-store"
    return await service.read_overview(context)


@router.post("/catalog-publications/preview", responses=STANDARD_ERROR_RESPONSES)
async def publication_preview(
    request: PublicationSelection,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    options = (
        {"validation_mode": request.validation_mode, "release_scope": request.release_scope}
        if request.validation_mode != "accuracy" or request.release_scope != "paired"
        else {}
    )
    return await service.preview(context, request.source_versions, **options)


@router.post("/catalog-publications/preview-latest", responses=STANDARD_ERROR_RESPONSES)
async def preview_latest_publication(
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
    request: PublicationSelection | None = None,
) -> dict[str, JsonValue]:
    options = (
        {"validation_mode": request.validation_mode, "release_scope": request.release_scope}
        if request and (request.validation_mode != "accuracy" or request.release_scope != "paired")
        else {}
    )
    return await service.preview_latest(context, **options)


@router.post("/catalog-publications", responses=STANDARD_ERROR_RESPONSES)
async def create_publication(
    request: PublicationCreate,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
) -> dict[str, JsonValue]:
    return await service.create(
        context,
        request.source_versions,
        request.expected_digest,
        request.reason,
        idempotency_key,
        **(
            {"validation_mode": request.validation_mode, "release_scope": request.release_scope}
            if request.validation_mode != "accuracy" or request.release_scope != "paired"
            else {}
        ),
    )


@router.post(
    "/catalog-publications/{publication_id}/governance-check", responses=STANDARD_ERROR_RESPONSES
)
async def check_publication_governance(
    publication_id: str,
    request: PublicationGovernanceCheck,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
) -> dict[str, JsonValue]:
    return await service.governance_check(
        context, publication_id, request.expected_digest, idempotency_key
    )


@router.get("/catalog-publications", responses=STANDARD_ERROR_RESPONSES)
async def list_publications(
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> list[dict[str, JsonValue]]:
    response.headers["Cache-Control"] = "no-store"
    return await service.list_publications(context)


@router.get("/catalog-publications/{publication_id}", responses=STANDARD_ERROR_RESPONSES)
async def publication_status(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> dict[str, JsonValue]:
    response.headers["Cache-Control"] = "no-store"
    return await service.read_status(context, publication_id)


@router.post("/catalog-publications/{publication_id}/prepare", responses=STANDARD_ERROR_RESPONSES)
async def prepare_publication(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.prepare(context, publication_id)


@router.post("/catalog-publications/{publication_id}/project", responses=STANDARD_ERROR_RESPONSES)
async def project_publication(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.project(context, publication_id)


@router.post(
    "/catalog-publications/{publication_id}/validation-preview", responses=STANDARD_ERROR_RESPONSES
)
async def preview_publication_validation(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    request: PublicationValidation,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.validation_preview(
        context, publication_id, request.gold_document_id, request.targets, kind=request.kind
    )


@router.post(
    "/catalog-publications/{publication_id}/validation-recovery-preview",
    responses=STANDARD_ERROR_RESPONSES,
)
async def preview_publication_recovery(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    request: PublicationRecoveryPreview,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.recovery_preview(
        context,
        publication_id,
        request.previous_run_id,
        request.preview_reference.model_dump(),
        kind=request.kind,
        **(
            {"additional_attempts": request.additional_attempts, "reason": request.reason}
            if request.additional_attempts
            else {}
        ),
    )


@router.post(
    "/catalog-publications/{publication_id}/cost-confirmation", responses=STANDARD_ERROR_RESPONSES
)
async def confirm_publication_cost(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    request: PublicationCostConfirmation,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.confirm_cost(
        context,
        publication_id,
        request.preview_reference.model_dump(),
        request.reason,
        kind=request.kind,
        **({"resubmission_id": request.resubmission_id} if request.resubmission_id else {}),
        **({"fresh_execution": True} if request.fresh_execution else {}),
    )


@router.post("/catalog-publications/{publication_id}/issue", responses=STANDARD_ERROR_RESPONSES)
async def issue_publication(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    request: PublicationIssue,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.issue(context, publication_id, kind=request.kind)


@router.post(
    "/catalog-publications/{publication_id}/prepare-cases", responses=STANDARD_ERROR_RESPONSES
)
async def prepare_publication_cases(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.prepare_cases(context, publication_id)


@router.post(
    "/catalog-publications/{publication_id}/project-cases", responses=STANDARD_ERROR_RESPONSES
)
async def project_publication_cases(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.project_cases(context, publication_id)


@router.post(
    "/catalog-publications/{publication_id}/case-recovery-preview",
    responses=STANDARD_ERROR_RESPONSES,
)
async def preview_case_projection_recovery(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    request: ProjectionRecoverySelection,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.preview_case_recovery(context, publication_id, request.after_projection_id)


@router.post(
    "/catalog-publications/{publication_id}/case-recovery",
    responses=STANDARD_ERROR_RESPONSES,
)
async def recover_case_projection_failures(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    request: ProjectionRecoveryRequest,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.recover_case_projections(
        context,
        publication_id,
        request.expected_digest,
        request.reason,
        request.after_projection_id,
    )


@router.post(
    "/catalog-publications/{publication_id}/acceptance", responses=STANDARD_ERROR_RESPONSES
)
async def attach_publication_acceptance(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    request: PublicationAcceptance,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.attach_acceptance(
        context, publication_id, request.acceptance_reference.model_dump()
    )


@router.post("/catalog-publications/{publication_id}/activate", responses=STANDARD_ERROR_RESPONSES)
async def activate_publication(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.activate(context, publication_id)


@router.post("/catalog-publications/{publication_id}/recover", responses=STANDARD_ERROR_RESPONSES)
async def recover_publication(
    publication_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.recover(context, publication_id)


@router.get("/catalogs/{catalog_version}/impact", responses=STANDARD_ERROR_RESPONSES)
async def catalog_impact(
    catalog_version: Annotated[str, Path(min_length=1, max_length=128)],
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> dict[str, JsonValue]:
    response.headers["Cache-Control"] = "no-store"
    return await service.catalog_impact(context, catalog_version)


@router.post("/catalogs/{catalog_version}/discard", responses=STANDARD_ERROR_RESPONSES)
async def discard_catalog(
    catalog_version: Annotated[str, Path(min_length=1, max_length=128)],
    request: CatalogDiscard,
    service: CatalogPublicationDependency,
    context: TrustedTenantContextDependency,
) -> dict[str, JsonValue]:
    return await service.discard_catalog(
        context, catalog_version, request.expected_digest, request.reason
    )


@router.get(
    "/catalogs",
    response_model=tuple[CatalogVersionResponse, ...],
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_catalog_versions(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> tuple[CatalogVersionResponse, ...]:
    versions = await service.list_field_catalog_versions(context)
    return tuple(
        CatalogVersionResponse(
            catalog_version=item.catalog_version,
            is_active=item.is_active,
            is_valid=item.is_valid,
            approved_alias_count=item.approved_alias_count,
            created_at=item.created_at,
            source_alias_ids=item.source_alias_ids,
            activated_at=item.activated_at,
            publication_status=item.publication_status,
            included_alias_count=item.included_alias_count,
            pending_alias_count=item.pending_alias_count,
            active_catalog_version=item.active_catalog_version,
            active_index_version=item.active_index_version,
        )
        for item in versions
    )


@router.post(
    "/catalogs/merge-preview",
    response_model=CatalogMergePreviewResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def preview_catalog_merge(
    request: CatalogMergeSelection,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> CatalogMergePreviewResponse:
    preview = await service.preview_field_catalog_merge(context, request.source_versions)

    def present_source(item: CatalogAliasSource) -> CatalogAliasSourceResponse:
        return CatalogAliasSourceResponse(
            alias_id=item.alias.alias_id,
            decision_id=item.decision_id,
            catalog_version=item.alias.catalog_version.value,
            document_type=item.alias.document_type,
            canonical_field_path=item.alias.canonical_field_path,
            alias_text=item.alias.alias_text,
            is_negative=item.alias.is_negative,
            normalized_alias=item.alias.normalized_alias,
            context_anchors=tuple(
                present_field_context_anchor(anchor) for anchor in item.alias.context_anchors
            ),
            source_run_id=item.alias.source_run_id,
            source_document_id=item.alias.source_document_id,
            source_evidence_id=item.alias.source_evidence_id,
        )

    return CatalogMergePreviewResponse(
        digest=preview.digest,
        projected_alias_count=preview.projected_alias_count,
        conflicts=preview.conflicts,
        sources=tuple(present_source(item) for item in preview.sources),
        effective_sources=tuple(present_source(item) for item in preview.effective_sources),
    )


@router.post(
    "/catalogs/merge", response_model=CatalogMergeResponse, responses=STANDARD_ERROR_RESPONSES
)
async def merge_catalogs(
    request: CatalogMergeRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=256)],
) -> CatalogMergeResponse:
    result = await service.merge_field_catalogs(
        context,
        request.source_versions,
        request.expected_digest,
        request.reason,
        idempotency_key,
    )
    return CatalogMergeResponse(
        catalog_version=result.catalog_version,
        source_digest=result.source_digest,
        source_alias_ids=result.source_alias_ids,
        source_decision_ids=result.source_decision_ids,
        status=result.status,
    )


@router.post(
    "/indexes/rebuild",
    response_model=FieldSemanticIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def register_field_semantic_index(
    request: FieldSemanticIndexRebuildRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> FieldSemanticIndexResponse:
    return present_field_semantic_index(
        await service.register_field_semantic_index(
            context,
            index_version=request.index_version,
            schema_version=request.schema_version,
            catalog_version=request.catalog_version,
            dense_model_version=request.dense_model_version,
            sparse_model_version=request.sparse_model_version,
        )
    )


@router.get("/indexes", response_model=IndexVersionListResponse, responses=STANDARD_ERROR_RESPONSES)
async def list_field_semantic_indexes(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> IndexVersionListResponse:
    return IndexVersionListResponse(versions=await service.list_field_semantic_indexes(context))


@router.get(
    "/indexes/{index_version}",
    response_model=FieldSemanticIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_field_semantic_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> FieldSemanticIndexResponse:
    return present_field_semantic_index(
        await service.get_field_semantic_index(context, index_version)
    )


@router.get(
    "/indexes/{index_version}/health",
    response_model=FieldSemanticIndexHealthResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_field_semantic_index_health(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> FieldSemanticIndexHealthResponse:
    response.headers["Cache-Control"] = "no-store"
    return present_field_semantic_index_health(
        await service.get_field_semantic_index_health(context, index_version)
    )


@router.post(
    "/indexes/{index_version}/project",
    response_model=FieldSemanticProjectionExecutionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def project_field_semantic_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: IndexProjectionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> FieldSemanticProjectionExecutionResponse:
    return present_field_semantic_projection_execution(
        await service.project_field_semantic_index(
            context,
            index_version,
            limit=request.limit,
        )
    )


@router.post(
    "/indexes/{index_version}/accuracy-acceptance",
    response_model=AccuracyAcceptanceReference,
    responses=STANDARD_ERROR_RESPONSES,
)
async def issue_catalog_accuracy(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogAccuracyIssueRequest,
    service: CatalogAccuracyValidationDependency,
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
    "/indexes/{index_version}/accuracy-validation-previews",
    response_model=CatalogValidationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def preview_catalog_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogValidationPreviewRequest,
    service: CatalogAccuracyValidationDependency,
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
async def start_catalog_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogValidationStartRequest,
    service: CatalogAccuracyValidationDependency,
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
async def retry_catalog_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    request: CatalogValidationRetryRequest,
    service: CatalogAccuracyValidationDependency,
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
async def get_catalog_validation(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: CatalogAccuracyValidationDependency,
    context: TrustedTenantContextDependency,
    response: Response,
    preview_object_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    preview_checksum: Annotated[str | None, Query(pattern=r"^[a-f0-9]{64}$")] = None,
) -> CatalogValidationResponse:
    from invoice_intelligence.application.errors import BadRequestError

    response.headers["Cache-Control"] = "no-store"
    if (preview_object_id is None) != (preview_checksum is None):
        raise BadRequestError("Catalog validation preview reference incomplete")
    reference = (
        {"object_id": preview_object_id, "checksum": preview_checksum}
        if preview_object_id is not None and preview_checksum is not None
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
    "/indexes/{index_version}/activate",
    response_model=FieldSemanticIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def activate_field_semantic_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    request: Annotated[FieldSemanticIndexActivationRequest | None, Body()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> FieldSemanticIndexResponse:
    return present_field_semantic_index(
        await service.activate_field_semantic_index(
            context,
            index_version,
            evaluation_run_id=request.evaluation_run_id if request else None,
            acceptance_reference=(
                request.acceptance_reference.model_dump()
                if request and request.acceptance_reference
                else None
            ),
            reason=request.reason if request else None,
            idempotency_key=idempotency_key,
        )
    )


@router.post(
    "/indexes/{index_version}/rollback",
    response_model=FieldSemanticIndexResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def rollback_field_semantic_index(
    index_version: Annotated[str, Path(min_length=1, max_length=256)],
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
) -> FieldSemanticIndexResponse:
    return present_field_semantic_index(
        await service.rollback_field_semantic_index(context, index_version)
    )


@router.get(
    "",
    response_model=FieldSemanticListResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_field_semantics(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    document_type: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    canonical_field_path: Annotated[
        str | None,
        Query(min_length=1, max_length=512),
    ] = None,
    catalog_version: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    alias_statuses: Annotated[
        list[FieldAliasStatus] | None,
        Query(alias="alias_status"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> FieldSemanticListResponse:
    return present_field_semantics(
        await service.list_field_semantics(
            context,
            document_type=document_type,
            canonical_field_path=canonical_field_path,
            catalog_version=catalog_version,
            alias_statuses=tuple(alias_statuses or tuple(FieldAliasStatus)),
            limit=limit,
            cursor=cursor,
        )
    )


@router.get(
    "/conflicts",
    response_model=FieldSemanticConflictListResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_field_semantic_conflicts(
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    conflict_statuses: Annotated[
        list[MemoryConflictStatus] | None,
        Query(alias="status"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    field_path: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
) -> FieldSemanticConflictListResponse:
    return present_field_semantic_conflicts(
        await service.list_field_semantic_conflicts(
            context,
            statuses=tuple(conflict_statuses or (MemoryConflictStatus.OPEN,)),
            limit=limit,
            cursor=cursor,
            field_path=field_path,
        )
    )


@router.post(
    "/conflicts/{conflict_id}/resolve",
    response_model=MemoryConflictResolutionResultResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def resolve_field_semantic_conflict(
    conflict_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: MemoryConflictResolutionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryConflictResolutionResultResponse:
    return present_memory_conflict_resolution(
        await service.resolve_field_semantic_conflict(
            context,
            conflict_id,
            expected_status=request.expected_status,
            source_snapshot_checksum=request.source_snapshot_checksum,
            reason=request.reason,
            selected_canonical_field_path=(request.selected_canonical_field_path),
            resolution_note=request.resolution_note,
            idempotency_key=idempotency_key,
        )
    )


@router.post(
    "/conflicts/{conflict_id}/dismiss",
    response_model=MemoryConflictResolutionResultResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def dismiss_field_semantic_conflict(
    conflict_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: MemoryConflictResolutionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryConflictResolutionResultResponse:
    return present_memory_conflict_resolution(
        await service.dismiss_field_semantic_conflict(
            context,
            conflict_id,
            expected_status=request.expected_status,
            source_snapshot_checksum=request.source_snapshot_checksum,
            reason=request.reason,
            selected_canonical_field_path=(request.selected_canonical_field_path),
            resolution_note=request.resolution_note,
            idempotency_key=idempotency_key,
        )
    )


@router.post(
    "/aliases/{alias_id}/approve",
    response_model=FieldAliasDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def approve_field_alias(
    alias_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: FieldAliasDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> FieldAliasDecisionResponse:
    return present_field_alias_decision(
        await service.approve_field_alias(
            context,
            alias_id,
            request.reason,
            request.expected_revision,
            idempotency_key,
        )
    )


@router.post(
    "/aliases/{alias_id}/reject",
    response_model=FieldAliasDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def reject_field_alias(
    alias_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: FieldAliasDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> FieldAliasDecisionResponse:
    return present_field_alias_decision(
        await service.reject_field_alias(
            context,
            alias_id,
            request.reason,
            request.expected_revision,
            idempotency_key,
        )
    )


@router.post(
    "/aliases/{alias_id}/disable",
    response_model=FieldAliasDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def disable_field_alias(
    alias_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: FieldAliasDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> FieldAliasDecisionResponse:
    return present_field_alias_decision(
        await service.disable_field_alias(
            context,
            alias_id,
            request.reason,
            request.expected_revision,
            idempotency_key,
        )
    )


@router.post(
    "/aliases/{alias_id}/delete",
    response_model=FieldAliasDecisionResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def delete_field_alias(
    alias_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: FieldAliasDecisionRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> FieldAliasDecisionResponse:
    return present_field_alias_decision(
        await service.delete_field_alias(
            context,
            alias_id,
            request.reason,
            request.expected_revision,
            idempotency_key,
        )
    )


@router.post(
    "/catalog-aliases/{alias_id}/disable",
    response_model=FieldAliasResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def disable_catalog_alias(
    alias_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: GovernanceReasonRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> FieldAliasResponse:
    return present_field_alias(
        await service.govern_catalog_alias(
            context,
            alias_id,
            request.reason,
            idempotency_key,
            delete=False,
        )
    )


@router.post(
    "/catalog-aliases/{alias_id}/delete",
    response_model=FieldAliasResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def delete_catalog_alias(
    alias_id: Annotated[str, Path(min_length=1, max_length=64)],
    request: GovernanceReasonRequest,
    service: MemoryGovernanceServiceDependency,
    context: TrustedTenantContextDependency,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> FieldAliasResponse:
    return present_field_alias(
        await service.govern_catalog_alias(
            context,
            alias_id,
            request.reason,
            idempotency_key,
            delete=True,
        )
    )
