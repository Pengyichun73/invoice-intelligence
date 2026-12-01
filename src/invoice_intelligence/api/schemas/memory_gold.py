"""Gold annotation requests and value-free status responses."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class GoldVersionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = Field(min_length=1, max_length=64)
    model_version: str = Field(min_length=1, max_length=256)
    prompt_version: str = Field(min_length=1, max_length=256)
    catalog_version: str = Field(min_length=1, max_length=128)
    index_version: str = Field(default="", max_length=256)


class GoldAnnotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template_group: str = Field(min_length=1, max_length=128)
    versions: GoldVersionsRequest
    fields: dict[str, dict[str, Any]]


class GoldDraftRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    annotation_checksums: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(
        min_length=1, max_length=2,
    )
    fields: dict[str, dict[str, Any]]


class GoldAdjudicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field_choices: dict[str, Literal["first", "second"]]
    document_checksum: str = Field(min_length=64, max_length=64)
    annotation_checksums: list[str] = Field(min_length=1, max_length=2)


class GoldRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_document_id: str = Field(min_length=1, max_length=36)
    expected_gold_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    field_path: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=4096)


class GoldCaseResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str
    status: Literal["open", "frozen"]
    annotation_count: int
    annotator_ids: list[str]
    adjudicator_id: str | None
    document_checksum: str
    template_group: str
    versions: dict[str, str]
    gold_checksum: str | None
    frozen_at: datetime | None
    source_document_id: str | None = None


class GoldDraftRevisionResponse(GoldCaseResponse):
    source_document_id: str
    revision_reference: dict[str, str]


class FrozenGoldDetailResponse(GoldCaseResponse):
    fields: dict[str, dict[str, Any]]


class FrozenGoldGroupResponse(BaseModel):
    template_group: str
    count: int


class GoldComparisonResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str
    first_fields: dict[str, dict[str, Any]]
    second_fields: dict[str, dict[str, Any]] | None
    disagreements: list[str]
    document_checksum: str
    annotation_checksums: list[str]


class GoldSourceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str | None
    document_id: str
    created_at: datetime
    run_status: str
    gold_status: str
    annotation_count: int
    template_group: str | None = None


class GoldSourcePageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[GoldSourceResponse]
    next_offset: int | None


class GoldSourceDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str
    page_count: int
    document_checksum: str
