"""Tenant-scoped field alias annotation protocol adapters."""

from typing import Annotated

from fastapi import APIRouter, Path, Query, Response, status

from invoice_intelligence.api.dependencies import (
    FieldAliasAnnotationServiceDependency,
    TrustedTenantContextDependency,
)
from invoice_intelligence.api.schemas.common import STANDARD_ERROR_RESPONSES
from invoice_intelligence.api.schemas.field_alias_annotations import (
    AliasAnnotationRequest,
    AliasAnnotationResponse,
    AliasSourcePageResponse,
    AliasSourceResponse,
    AliasSuggestionJobResponse,
)

router = APIRouter(prefix="/field-semantics/annotations", tags=["field-alias-annotations"])


@router.get("/sources", response_model=AliasSourcePageResponse, responses=STANDARD_ERROR_RESPONSES)
async def list_sources(
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=50)] = 30,
) -> AliasSourcePageResponse:
    items, more = await service.sources(context, offset, limit)
    return AliasSourcePageResponse(
        items=[AliasSourceResponse.model_validate(item) for item in items],
        next_offset=offset + limit if more else None,
    )


@router.get(
    "/sources/{run_id}", response_model=AliasSourceResponse, responses=STANDARD_ERROR_RESPONSES
)
async def get_source(
    run_id: Annotated[str, Path(min_length=1)],
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> AliasSourceResponse:
    return AliasSourceResponse.model_validate(await service.source_detail(context, run_id))


@router.get(
    "/sources/{run_id}/pages/{page_number}",
    response_class=Response,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_page(
    run_id: Annotated[str, Path(min_length=1)],
    page_number: Annotated[int, Path(ge=1)],
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> Response:
    image, _ = await service.page(context, run_id, page_number)
    return Response(
        content=image.content,
        media_type=image.mime_type,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/sources/{run_id}/pages/{page_number}/ocr", responses=STANDARD_ERROR_RESPONSES)
async def get_ocr_boxes(
    run_id: Annotated[str, Path(min_length=1)],
    page_number: Annotated[int, Path(ge=1)],
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> list[dict]:
    return await service.ocr_boxes(context, run_id, page_number)


@router.get(
    "/sources/{run_id}/labels",
    response_model=list[AliasAnnotationResponse],
    responses=STANDARD_ERROR_RESPONSES,
)
async def list_annotations(
    run_id: Annotated[str, Path(min_length=1)],
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> list[AliasAnnotationResponse]:
    return [
        AliasAnnotationResponse.model_validate(item)
        for item in await service.annotations(context, run_id)
    ]


@router.get(
    "/sources/{run_id}/labels/{annotation_id}",
    response_model=AliasAnnotationResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_annotation(
    run_id: Annotated[str, Path(min_length=1)],
    annotation_id: Annotated[str, Path(min_length=1)],
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> AliasAnnotationResponse:
    return AliasAnnotationResponse.model_validate(
        await service.annotation(context, run_id, annotation_id)
    )


@router.post(
    "/sources/{run_id}/labels",
    response_model=AliasAnnotationResponse,
    status_code=status.HTTP_201_CREATED,
    responses=STANDARD_ERROR_RESPONSES,
)
async def annotate(
    run_id: Annotated[str, Path(min_length=1)],
    request: AliasAnnotationRequest,
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> AliasAnnotationResponse:
    item = await service.annotate(
        context,
        run_id=run_id,
        page_number=request.page_number,
        box=request.box,
        observed_label=request.observed_label,
        canonical_field_path=request.canonical_field_path,
        reason=request.reason,
    )
    return AliasAnnotationResponse.model_validate(item)


@router.post(
    "/sources/{run_id}/suggestions",
    response_model=AliasSuggestionJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=STANDARD_ERROR_RESPONSES,
)
async def request_suggestions(
    run_id: Annotated[str, Path(min_length=1)],
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> AliasSuggestionJobResponse:
    return AliasSuggestionJobResponse.model_validate(
        await service.enqueue_suggestions(context, run_id)
    )


@router.get(
    "/jobs/{job_id}", response_model=AliasSuggestionJobResponse, responses=STANDARD_ERROR_RESPONSES
)
async def get_suggestion_job(
    job_id: Annotated[str, Path(min_length=1)],
    service: FieldAliasAnnotationServiceDependency,
    context: TrustedTenantContextDependency,
) -> AliasSuggestionJobResponse:
    return AliasSuggestionJobResponse.model_validate(await service.suggestion_job(context, job_id))
