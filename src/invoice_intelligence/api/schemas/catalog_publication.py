"""技术发布契约不扩展 InvoiceExtraction。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from invoice_intelligence.api.schemas.memory import AccuracyAcceptanceReference


class PublicationSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_versions: tuple[str, ...] = Field(default=(), max_length=99)
    validation_mode: Literal["accuracy", "governance"] = "accuracy"
    release_scope: Literal["paired", "field_only"] = "paired"

    @model_validator(mode="after")
    def compatible_mode(self) -> "PublicationSelection":
        if self.validation_mode == "accuracy" and self.release_scope == "field_only":
            raise ValueError("Field-only publication requires governance mode")
        return self


class PublicationGovernanceCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class PublicationCreate(PublicationSelection):
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=2000)


class PublicationValidation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    gold_document_id: str = Field(min_length=1, max_length=64)
    targets: tuple[str, ...] = Field(min_length=1, max_length=18)
    kind: Literal["catalog", "memory"] = "catalog"


class PublicationCostConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    preview_reference: AccuracyAcceptanceReference
    reason: str = Field(min_length=1, max_length=2000)
    kind: Literal["catalog", "memory"] = "catalog"
    resubmission_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    fresh_execution: bool = Field(default=False, strict=True)


class PublicationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["catalog", "memory"] = "catalog"


class PublicationRecoveryPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["catalog", "memory"] = "catalog"
    previous_run_id: str = Field(min_length=1, max_length=64)
    preview_reference: AccuracyAcceptanceReference
    additional_attempts: int = Field(default=0, ge=0, le=3, strict=True)
    reason: str = Field(default="", max_length=2000)


class PublicationAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    acceptance_reference: AccuracyAcceptanceReference


class CatalogDiscard(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=2000)


class ProjectionRecoverySelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    after_projection_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class ProjectionRecoveryRequest(ProjectionRecoverySelection):
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=1000)
