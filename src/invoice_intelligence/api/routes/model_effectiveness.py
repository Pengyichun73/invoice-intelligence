"""Tenant-scoped model call observations; no model output is returned."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query

from invoice_intelligence.api.dependencies import (
    ModelEffectivenessServiceDependency,
    TrustedTenantContextDependency,
)
from invoice_intelligence.api.schemas.common import STANDARD_ERROR_RESPONSES
from invoice_intelligence.api.schemas.model_effectiveness import (
    ModelCallEventListResponse,
    ModelCallOverviewResponse,
    ModelDecisionListResponse,
)

router = APIRouter(prefix="/model-effectiveness", tags=["model-effectiveness"])


@router.get(
    "/decisions", response_model=ModelDecisionListResponse, responses=STANDARD_ERROR_RESPONSES
)
async def decisions(
    service: ModelEffectivenessServiceDependency,
    context: TrustedTenantContextDependency,
    since: datetime | None = None,
    until: datetime | None = None,
    run_id: Annotated[str | None, Query(max_length=64)] = None,
    batch_id: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> ModelDecisionListResponse:
    return ModelDecisionListResponse.model_validate(
        await service.decisions(
            context,
            since=since,
            until=until,
            run_id=run_id,
            batch_id=batch_id,
            limit=limit,
        )
    )


@router.get(
    "/overview", response_model=ModelCallOverviewResponse, responses=STANDARD_ERROR_RESPONSES
)
async def overview(
    service: ModelEffectivenessServiceDependency,
    context: TrustedTenantContextDependency,
    since: datetime | None = None,
    until: datetime | None = None,
    source_type: Annotated[str | None, Query(max_length=64)] = None,
    source_id: Annotated[str | None, Query(max_length=128)] = None,
    run_id: Annotated[str | None, Query(max_length=64)] = None,
    batch_id: Annotated[str | None, Query(max_length=64)] = None,
    model_version: Annotated[str | None, Query(max_length=128)] = None,
    outcome: Annotated[str | None, Query(max_length=32)] = None,
) -> ModelCallOverviewResponse:
    return ModelCallOverviewResponse.model_validate(
        await service.overview(
            context,
            since=since,
            until=until,
            source_type=source_type,
            source_id=source_id,
            run_id=run_id,
            batch_id=batch_id,
            model_version=model_version,
            outcome=outcome,
        )
    )


@router.get(
    "/events", response_model=ModelCallEventListResponse, responses=STANDARD_ERROR_RESPONSES
)
async def events(
    service: ModelEffectivenessServiceDependency,
    context: TrustedTenantContextDependency,
    since: datetime | None = None,
    until: datetime | None = None,
    source_type: Annotated[str | None, Query(max_length=64)] = None,
    source_id: Annotated[str | None, Query(max_length=128)] = None,
    run_id: Annotated[str | None, Query(max_length=64)] = None,
    batch_id: Annotated[str | None, Query(max_length=64)] = None,
    operation: Annotated[str | None, Query(max_length=64)] = None,
    model_version: Annotated[str | None, Query(max_length=128)] = None,
    outcome: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ModelCallEventListResponse:
    return ModelCallEventListResponse.model_validate(
        await service.events(
            context,
            since=since,
            until=until,
            source_type=source_type,
            source_id=source_id,
            run_id=run_id,
            batch_id=batch_id,
            operation=operation,
            model_version=model_version,
            outcome=outcome,
            limit=limit,
            offset=offset,
        )
    )
