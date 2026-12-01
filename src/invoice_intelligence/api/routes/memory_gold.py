"""OIDC-scoped gold annotation endpoints."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Query, Response

from invoice_intelligence.api.dependencies import (
    MemoryGoldServiceDependency,
    TrustedTenantContextDependency,
)
from invoice_intelligence.api.schemas.common import STANDARD_ERROR_RESPONSES
from invoice_intelligence.api.schemas.memory_gold import (
    FrozenGoldDetailResponse,
    FrozenGoldGroupResponse,
    GoldAdjudicationRequest,
    GoldAnnotationRequest,
    GoldCaseResponse,
    GoldComparisonResponse,
    GoldDraftRevisionRequest,
    GoldDraftRevisionResponse,
    GoldRevisionRequest,
    GoldSourceDetailResponse,
    GoldSourcePageResponse,
    GoldSourceResponse,
)

router = APIRouter(prefix="/memory/gold", tags=["memory-gold"])


@router.post("/{document_id}/draft-revisions", response_model=GoldDraftRevisionResponse,
             responses=STANDARD_ERROR_RESPONSES)
async def draft_open_revision(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    request: GoldDraftRevisionRequest,
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
) -> GoldDraftRevisionResponse:
    return GoldDraftRevisionResponse.model_validate(await service.draft_open_revision(
        context, document_id, request.document_checksum,
        request.annotation_checksums, request.fields,
    ))


@router.get("/sources", response_model=GoldSourcePageResponse,
            responses=STANDARD_ERROR_RESPONSES)
async def list_sources(
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=50)] = 30,
    run_id: str | None = None,
    document_id: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    gold_status: Annotated[str | None, Query(pattern="^frozen$")] = None,
    template_group: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
) -> GoldSourcePageResponse:
    response.headers["Cache-Control"] = "no-store"
    items, more = await service.sources(
        context, offset, limit, run_id, document_id, created_from, created_to,
        gold_status, template_group,
    )
    return GoldSourcePageResponse(
        items=[GoldSourceResponse.model_validate(item) for item in items],
        next_offset=offset + limit if more else None,
    )


@router.get("/frozen/groups", response_model=list[FrozenGoldGroupResponse],
            responses=STANDARD_ERROR_RESPONSES)
async def list_frozen_groups(
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> list[FrozenGoldGroupResponse]:
    response.headers["Cache-Control"] = "no-store"
    return [FrozenGoldGroupResponse.model_validate(item)
            for item in await service.frozen_groups(context)]


@router.get("/{document_id}/frozen", response_model=FrozenGoldDetailResponse,
            responses=STANDARD_ERROR_RESPONSES)
async def get_frozen_detail(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> FrozenGoldDetailResponse:
    response.headers["Cache-Control"] = "no-store"
    return FrozenGoldDetailResponse.model_validate(
        await service.frozen_detail(context, document_id)
    )


@router.get("/{document_id}/pages/{page_number}", response_class=Response,
            responses=STANDARD_ERROR_RESPONSES)
async def get_page(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    page_number: Annotated[int, Path(ge=1)],
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
) -> Response:
    image, page_count = await service.page(context, document_id, page_number)
    return Response(content=image.content, media_type=image.mime_type, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "X-Page-Count": str(page_count),
    })


@router.post("/{document_id}/revisions", response_model=GoldCaseResponse,
             responses=STANDARD_ERROR_RESPONSES)
async def draft_revision(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    request: GoldRevisionRequest,
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
) -> GoldCaseResponse:
    return GoldCaseResponse.model_validate(await service.draft_revision(
        context, document_id, request.target_document_id,
        request.expected_gold_checksum, request.field_path, request.value,
    ))


@router.get("/{document_id}/source", response_model=GoldSourceDetailResponse,
            responses=STANDARD_ERROR_RESPONSES)
async def get_source(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> GoldSourceDetailResponse:
    response.headers["Cache-Control"] = "no-store"
    return GoldSourceDetailResponse.model_validate(await service.source(context, document_id))


@router.post(
    "/{document_id}/annotations", response_model=GoldCaseResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def submit_annotation(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    request: GoldAnnotationRequest,
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
) -> GoldCaseResponse:
    return GoldCaseResponse.model_validate(await service.submit(
        context, document_id, request.template_group,
        request.versions.model_dump(), request.fields,
    ))


@router.post(
    "/{document_id}/adjudication", response_model=GoldCaseResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def adjudicate(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    request: GoldAdjudicationRequest,
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
) -> GoldCaseResponse:
    return GoldCaseResponse.model_validate(await service.adjudicate(
        context, document_id, request.field_choices,
        request.document_checksum, request.annotation_checksums,
    ))


@router.get(
    "/{document_id}/comparison", response_model=GoldComparisonResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_comparison(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> GoldComparisonResponse:
    response.headers["Cache-Control"] = "no-store"
    return GoldComparisonResponse.model_validate(await service.comparison(context, document_id))


@router.get(
    "/{document_id}", response_model=GoldCaseResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_case(
    document_id: Annotated[str, Path(min_length=1, max_length=36)],
    service: MemoryGoldServiceDependency,
    context: TrustedTenantContextDependency,
    response: Response,
) -> GoldCaseResponse:
    response.headers["Cache-Control"] = "no-store"
    return GoldCaseResponse.model_validate(await service.get(context, document_id))
