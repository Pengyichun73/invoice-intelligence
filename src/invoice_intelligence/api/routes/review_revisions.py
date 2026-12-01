"""独立重新审核；Router 仅调用 Application Service。"""

from typing import Annotated

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from invoice_intelligence.api.dependencies import (
    ReviewRevisionServiceDependency,
    TrustedTenantContextDependency,
)

router = APIRouter(prefix="/memory/review-revisions", tags=["review-revisions"])


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: tuple[str, ...] = Field(min_length=1, max_length=18)


class BeginRequest(PreviewRequest):
    reason: str = Field(min_length=1, max_length=2000)
    snapshot: str = Field(pattern=r"^[a-f0-9]{64}$")


class RevisionField(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field_path: str = Field(min_length=1, max_length=128)
    value: JsonValue
    evidence_id: str | None = Field(default=None, min_length=1, max_length=128)
    ocr_reference: str | None = Field(default=None, min_length=1, max_length=128)


class SubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)
    fields: list[RevisionField] = Field(min_length=1, max_length=18)


@router.get("/{run_id}")
async def detail(
    run_id: str, service: ReviewRevisionServiceDependency, context: TrustedTenantContextDependency
) -> dict:
    return await service.get(context, run_id)


@router.post("/{run_id}/preview")
async def preview(
    run_id: str,
    request: PreviewRequest,
    service: ReviewRevisionServiceDependency,
    context: TrustedTenantContextDependency,
) -> dict:
    return await service.preview(context, run_id, request.fields)


@router.post("/{run_id}")
async def begin(
    run_id: str,
    request: BeginRequest,
    service: ReviewRevisionServiceDependency,
    context: TrustedTenantContextDependency,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> dict:
    return await service.begin(context, run_id, **request.model_dump(), idempotency_key=key)


@router.post("/{run_id}/{task_id}/submit")
async def submit(
    run_id: str,
    task_id: str,
    request: SubmitRequest,
    service: ReviewRevisionServiceDependency,
    context: TrustedTenantContextDependency,
) -> dict:
    return await service.submit(context, run_id, task_id, **request.model_dump())


@router.post("/{run_id}/{task_id}/recover")
async def recover(
    run_id: str,
    task_id: str,
    service: ReviewRevisionServiceDependency,
    context: TrustedTenantContextDependency,
) -> dict:
    return await service.recover(context, run_id, task_id)
