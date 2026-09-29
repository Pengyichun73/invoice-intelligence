"""Source-bound field alias annotation HTTP contracts."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class AliasAnnotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_number: int = Field(ge=1)
    box: tuple[float, float, float, float]
    observed_label: str = Field(min_length=1, max_length=256)
    canonical_field_path: str = Field(min_length=1, max_length=512)
    reason: str = Field(min_length=1, max_length=512)


class AliasAnnotationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    annotation_id: str
    run_id: str
    document_id: str
    page_number: int
    box_json: dict[str, float]
    observed_label: str
    canonical_field_path: str
    reason: str
    reviewer_id: str
    candidate_id: str
    candidate_status: str | None = None
    catalog_version: str | None = None
    active: bool = False
    indexed: bool = False
    created_at: datetime


class AliasSourceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    document_id: str
    status: str
    mime_type: str
    created_at: datetime | None = None
    page_count: int | None = None


class AliasSourcePageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[AliasSourceResponse]
    next_offset: int | None


class AliasSuggestionJobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str
    run_id: str
    document_id: str
    status: str
    suggestions_json: list[dict]
    model_version: str | None
    failure_code: str | None
    attempt_count: int
    created_at: datetime
    updated_at: datetime
