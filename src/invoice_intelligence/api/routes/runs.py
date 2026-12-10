"""Extraction-run query protocol adapters."""

from typing import Annotated

from fastapi import APIRouter, Path

from invoice_intelligence.api.dependencies import (
    ExtractionWorkflowServiceDependency,
    TrustedTenantContextDependency,
)
from invoice_intelligence.api.presenters import present_result, present_run
from invoice_intelligence.api.schemas.common import STANDARD_ERROR_RESPONSES
from invoice_intelligence.api.schemas.workflows import (
    ExtractionResultEnvelopeResponse,
    ExtractionRunResponse,
    RunProgressResponse,
)

router = APIRouter(prefix="/runs", tags=["runs"])


@router.get(
    "/{run_id}/progress", response_model=RunProgressResponse, responses=STANDARD_ERROR_RESPONSES,
)
async def read_progress(
    run_id: Annotated[str, Path(min_length=1)], service: ExtractionWorkflowServiceDependency,
    context: TrustedTenantContextDependency,
) -> RunProgressResponse:
    progress = await service.read_progress(run_id, context.tenant_id)
    return RunProgressResponse.model_validate(progress)


@router.get("", response_model=list[ExtractionRunResponse], responses=STANDARD_ERROR_RESPONSES)
async def list_runs(
    service: ExtractionWorkflowServiceDependency,
    context: TrustedTenantContextDependency,
) -> list[ExtractionRunResponse]:
    return [
        present_run(run)
        for run in await service.list_recent_runs(context.tenant_id, context.actor_id)
    ]


@router.get(
    "/{run_id}",
    response_model=ExtractionRunResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_run(
    run_id: Annotated[str, Path(min_length=1)],
    service: ExtractionWorkflowServiceDependency,
    context: TrustedTenantContextDependency,
) -> ExtractionRunResponse:
    return present_run(await service.get_run(run_id, context.tenant_id))


@router.get(
    "/{run_id}/result",
    response_model=ExtractionResultEnvelopeResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_result(
    run_id: Annotated[str, Path(min_length=1)],
    service: ExtractionWorkflowServiceDependency,
    context: TrustedTenantContextDependency,
) -> ExtractionResultEnvelopeResponse:
    return present_result(await service.get_result(run_id, context.tenant_id))
