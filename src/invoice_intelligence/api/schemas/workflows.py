"""Stable HTTP schemas for extraction runs, results, and human review."""

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from pydantic import (
    JsonValue as PydanticJsonValue,
)

from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.extraction import (
    CurrentEvidenceReview,
    EvidenceSource,
    OCRComparisonOutcome,
    Readability,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingDecisionAuthority,
    FieldBindingStatus,
    FieldContextRelation,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.review_tasks import ReviewTaskStatus
from invoice_intelligence.domain.workflow import (
    HumanReviewAction,
    SignalVerdict,
    ValidationRoute,
    WorkflowStatus,
)


class FieldReviewDecisionRequest(BaseModel):
    """One explicit human decision; unchanged fields are not implicit confirmations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str = Field(min_length=1)
    action: HumanReviewAction
    reason: str | None = None
    rejected_value: PydanticJsonValue = None

    @field_validator("field_path")
    @classmethod
    def strip_non_empty_path(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Review field_path must not be blank")
        return normalized

    @field_validator("reason")
    @classmethod
    def strip_optional_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Review reason must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_action_payload(self) -> "FieldReviewDecisionRequest":
        if (
            self.action
            in {
                HumanReviewAction.CORRECT,
                HumanReviewAction.CONFIRM_INCORRECT,
            }
            and self.reason is None
        ):
            raise ValueError("Corrected and rejected decisions require a reason")
        rejected_was_supplied = "rejected_value" in self.model_fields_set
        if self.action is HumanReviewAction.CONFIRM_INCORRECT and not rejected_was_supplied:
            raise ValueError("confirm_incorrect requires an explicit rejected_value")
        if (
            self.action is not HumanReviewAction.CONFIRM_INCORRECT
            and rejected_was_supplied
            and self.rejected_value is not None
        ):
            raise ValueError("Only confirm_incorrect may provide rejected_value")
        return self


class FieldBindingReviewDecisionRequest(BaseModel):
    """Explicit human mapping choice; it cannot alter the current invoice value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: str = Field(min_length=1, max_length=128)
    selected_canonical_field_path: str | None = Field(default=None, min_length=1, max_length=512)
    reason: str = Field(min_length=1, max_length=2000)
    action: Literal["map", "ignore"] = "map"
    selected_association_index: int | None = Field(default=None, ge=0, lt=24, strict=True)
    selected_ocr_reference: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("evidence_id", "reason")
    @classmethod
    def strip_binding_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Field binding review values must not be blank")
        return normalized

    @field_validator("selected_canonical_field_path")
    @classmethod
    def strip_optional_field_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Standard field path must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_binding_action(self) -> "FieldBindingReviewDecisionRequest":
        if self.action == "map" and not self.selected_canonical_field_path:
            raise ValueError("Mapped label requires a standard field path")
        if self.action == "ignore" and self.selected_canonical_field_path is not None:
            raise ValueError("Ignored label cannot select a standard field path")
        if self.action == "ignore" and self.selected_association_index is not None:
            raise ValueError("Ignored label cannot select a current association")
        if self.selected_ocr_reference is not None and (
            self.action != "map" or self.selected_association_index is not None
        ):
            raise ValueError("OCR reference and association index are mutually exclusive")
        return self


class HumanCorrectionRequest(BaseModel):
    """Attributable field decisions with an optional corrected invoice."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    corrected_invoice: InvoiceExtraction | None = None
    fields: tuple[FieldReviewDecisionRequest, ...] = ()
    field_bindings: tuple[FieldBindingReviewDecisionRequest, ...] = ()
    document_type: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="before")
    @classmethod
    def normalize_explicit_amount_text(cls, value: object) -> object:
        if not isinstance(value, dict) or not isinstance(value.get("corrected_invoice"), dict):
            return value
        invoice = value["corrected_invoice"]
        updates = {
            path: str(parsed)
            for path in AMOUNT_FIELDS
            if isinstance(invoice.get(path), str)
            and (parsed := parse_amount(invoice[path])) is not None
        }
        return {**value, "corrected_invoice": {**invoice, **updates}} if updates else value

    @field_validator("document_type")
    @classmethod
    def strip_document_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("document_type must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_unique_paths(self) -> "HumanCorrectionRequest":
        if not self.fields and not self.field_bindings:
            raise ValueError("Human review requires a field or binding decision")
        paths = [item.field_path for item in self.fields]
        if len(paths) != len(set(paths)):
            raise ValueError("Review field_path values must be unique")
        if (
            any(item.action is HumanReviewAction.CORRECT for item in self.fields)
            and self.corrected_invoice is None
        ):
            raise ValueError("Correct actions require corrected_invoice")
        if (
            not any(item.action is HumanReviewAction.CORRECT for item in self.fields)
            and self.corrected_invoice is not None
        ):
            raise ValueError("corrected_invoice is only allowed for correct actions")
        evidence_ids = [item.evidence_id for item in self.field_bindings]
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("Field binding evidence_id values must be unique")
        return self


class FieldEvidenceResponse(BaseModel):
    """Persistable field-level evidence without model reasoning."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str
    source: EvidenceSource
    page_number: int | None
    candidate_values: tuple[str, ...]
    readability: Readability
    validation_signals: tuple[str, ...]
    ambiguous: bool = False


class ExtractionAnomalyResponse(BaseModel):
    """Safe extraction anomaly returned to a reviewer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    field_path: str | None
    page_number: int | None


class PageQualityResponse(BaseModel):
    """Deterministic page clarity and normalized resolution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    page_number: int
    width: int
    height: int
    clarity_score: float


class OCRFieldObservationResponse(BaseModel):
    """Optional independent OCR candidates used for validation only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str
    page_number: int | None
    candidate_values: tuple[str, ...]
    source_id: str = "legacy"
    provider_name: str = "unknown"
    provider_version: str = "unknown"
    model_version: str = "unknown"
    observed_text: str = ""
    normalized_text: str = ""
    bounding_box: tuple[float, float, float, float] | None = None
    provider_score: float | None = Field(default=None, ge=0.0, le=1.0)
    source_reference: str | None = None
    anomalies: tuple[str, ...] = ()
    candidate_field_paths: tuple[str, ...] = ()
    binding_status: FieldBindingStatus = FieldBindingStatus.ACCEPTED
    binding_reason_codes: tuple[str, ...] = ()


class RawOCRObservationResponse(BaseModel):
    """Unbound OCR line retained as technical evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    provider_name: str
    provider_version: str
    model_version: str
    page_number: int
    observed_text: str
    normalized_text: str
    bounding_box: tuple[float, float, float, float] | None
    provider_score: float | None = Field(default=None, ge=0.0, le=1.0)
    source_reference: str | None = None
    anomalies: tuple[str, ...] = ()


class OCRVisionComparisonResponse(BaseModel):
    """Canonical aggregation without authority to alter InvoiceExtraction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    canonical_field_path: str
    vision_candidates: tuple[str, ...]
    ocr_candidates: tuple[str, ...]
    supporting_sources: tuple[str, ...]
    conflicting_sources: tuple[str, ...]
    outcome: OCRComparisonOutcome
    reason_codes: tuple[str, ...]
    review_required: bool


class FieldContextObservationResponse(BaseModel):
    """Nearby text relation used to assess a visual label."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    normalized_text: str
    relation: FieldContextRelation
    distance: int | None


class FieldBindingDecisionSummaryResponse(BaseModel):
    """Uncalibrated binding decision summary without vector-search payloads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: str
    evidence_id: str
    document_type: str
    schema_version: str
    status: FieldBindingStatus
    selected_canonical_field_path: str | None
    reason_codes: tuple[str, ...]
    catalog_version: str
    index_version: str | None
    policy_version: str
    authority: FieldBindingDecisionAuthority
    top1_score: float | None
    top2_score: float | None
    score_margin: float | None
    requires_review: bool
    component_scores: tuple[tuple[str, float], ...] = Field(default=(), max_length=6)
    score_candidate_path: str | None = None


class FieldValueAssociationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str
    value_box: tuple[int, int, int, int]
    value_text: str
    source_scope: str
    relation: str
    ranking_score: float
    reason_codes: tuple[str, ...] = ()
    semantic_context: "SemanticContextResponse | None" = None
    geometry_score: float = 0.0
    text_match_score: float = 0.0
    type_compatibility_score: float = 0.0
    structure_score: float = 0.0
    region_score: float = 0.0
    competition_penalty: float = 0.0
    layout_association_score: float = 0.0


class FieldPatternReferenceResponse(BaseModel):
    validation_catalog_version: str | None = None
    source_validation_reference: str | None = None
    index_manifest_checksum: str | None = None
    model_config = ConfigDict(extra="forbid", frozen=True)

    example_id: str
    field_path: str
    label_type: str
    index_version: str
    source_document_id: str
    source_run_id: str
    source_checksum: str
    source_evidence_ids: tuple[str, ...]
    value_shape_score: float = Field(ge=0, le=1, allow_inf_nan=False)
    version: Literal["field_pattern_v1"]


class FieldPatternMatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    candidate_id: str
    field_path: str
    relation: Literal["equivalent", "ambiguous", "unrelated"]
    supporting_example_ids: tuple[str, ...] = Field(default=(), max_length=12)
    conflicting_example_ids: tuple[str, ...] = Field(default=(), max_length=12)
    applied_to_ranking: bool = False
    applied_to_scoring: bool = False
    proposed_binding_status: str | None = None
    rescored_top1: float | None = Field(default=None, ge=0, le=1)
    rescored_margin: float | None = Field(default=None, ge=0, le=1)
    reason_codes: tuple[str, ...] = ()


class ReviewOCRBoxResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reference_id: str
    text: str
    bounding_box: tuple[int, int, int, int]
    source_scope: str
    kind: str = "text"
    verified: bool = False


class SemanticComponentResponse(ReviewOCRBoxResponse):
    parent_reference: str | None = None
    ocr_reference: str | None = None
    text_span: tuple[int, int] | None = None


class SemanticContextResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal["semantic_context_v1"]
    components: tuple[SemanticComponentResponse, ...] = Field(max_length=24)
    value_reference: str | None = None
    reason_codes: tuple[str, ...] = Field(default=(), max_length=24)
    display_label: str


class FieldBindingDiagnosticsResponse(BaseModel):
    """仅解释保存证据，不重评分或授予来源资格。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    structure_type: str | None = None
    structure_anchor_ids: tuple[str, ...] = ()
    main_reason: str
    reason_codes: tuple[str, ...] = ()
    top1_score: float | None = None
    score_margin: float | None = None
    label_box: tuple[int, int, int, int] | None = None
    value_box: tuple[int, int, int, int] | None = None


class FieldBindingEvidenceResponse(BaseModel):
    """Current-image label, candidates, and non-authoritative binding result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: str
    document_id: str
    page_number: int
    image_reference: str
    observed_label: str
    normalized_label: str
    nearby_text: tuple[str, ...]
    observed_value_type: str | None
    current_value_text: str | None = None
    current_value_box: tuple[int, int, int, int] | None = None
    current_value_source: str | None = None
    current_value_unique: bool = False
    association_verified: bool = False
    association_reason_codes: tuple[str, ...] = ()
    association_candidates: tuple[FieldValueAssociationResponse, ...] = Field(
        default=(),
        max_length=24,
    )
    role_support: tuple[str, ...] = ()
    role_conflicts: tuple[str, ...] = ()
    local_region_box: tuple[int, int, int, int] | None = None
    local_region_anchor_ids: tuple[str, ...] = Field(default=(), max_length=24)
    local_region_verified: bool = False
    local_region_reason_codes: tuple[str, ...] = ()
    review_ocr_boxes: tuple[ReviewOCRBoxResponse, ...] = Field(default=(), max_length=256)
    structure_anchors: tuple[ReviewOCRBoxResponse, ...] = Field(default=(), max_length=24)
    semantic_context: SemanticContextResponse | None = None
    human_selected_ocr_reference: str | None = None
    human_association_confirmed: bool = False
    pattern_references: tuple[FieldPatternReferenceResponse, ...] = Field(
        default=(),
        max_length=12,
    )
    pattern_matches: tuple[FieldPatternMatchResponse, ...] = Field(default=(), max_length=24)
    bounding_box: tuple[int, int, int, int] | None
    context_observations: tuple[FieldContextObservationResponse, ...]
    candidate_field_paths: tuple[str, ...]
    binding_decision: FieldBindingDecisionSummaryResponse | None
    diagnostics: FieldBindingDiagnosticsResponse | None = None

    @model_validator(mode="before")
    @classmethod
    def explain_saved_binding(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        decision = value.get("binding_decision") or {}
        if isinstance(decision, BaseModel):
            decision = decision.model_dump()
        reasons = tuple(
            dict.fromkeys(
                (
                    *decision.get("reason_codes", ()),
                    *value.get("association_reason_codes", ()),
                    *value.get("local_region_reason_codes", ()),
                )
            )
        )
        if value.get("role_conflicts"):
            main = "role_conflict"
        elif any("conflict" in code or "competition" in code for code in reasons):
            main = "source_competition"
        elif "field_binding.current_detail_column_without_total" in reasons:
            main = "detail_column_excluded"
        elif any(
            code in reasons
            for code in (
                "field_binding.score_below_acceptance",
                "field_binding.margin_below_acceptance",
            )
        ):
            main = "score_insufficient"
        elif not value.get("current_value_box"):
            main = "value_link_missing"
        elif not value.get("association_verified"):
            main = "structure_unverified"
        elif decision.get("status") != "accepted":
            main = "binding_unresolved"
        else:
            main = "association_verified"
        return {
            **value,
            "diagnostics": {
                "structure_type": next(
                    (
                        code.split(":", 1)[1]
                        for code in reasons
                        if code.startswith("ocr_comparison.structure:")
                    ),
                    None,
                ),
                "structure_anchor_ids": value.get("local_region_anchor_ids", ()),
                "main_reason": main,
                "reason_codes": reasons,
                "top1_score": decision.get("top1_score"),
                "score_margin": decision.get("score_margin"),
                "label_box": value.get("bounding_box"),
                "value_box": value.get("current_value_box"),
            },
        }


class LegacyInvoiceExtractionV4(InvoiceExtraction):
    """只读保留旧版入账日期的datetime值，不转换历史时间。"""

    bookkeeping_datetime: datetime | None = Field(title="入账日期")


class LegacyInvoiceExtractionV3(LegacyInvoiceExtractionV4):
    """Read-only compatibility for results persisted before attribute_2 was removed."""

    attribute_2: str | None = Field(description="历史 Schema 3.0.0 字段")


class ExtractionResultResponse(BaseModel):
    """Business extraction kept separate from field evidence and anomalies."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    invoice: InvoiceExtraction | LegacyInvoiceExtractionV4 | LegacyInvoiceExtractionV3 | None
    field_evidence: tuple[FieldEvidenceResponse, ...]
    anomalies: tuple[ExtractionAnomalyResponse, ...]
    page_quality: tuple[PageQualityResponse, ...] = ()
    raw_ocr_observations: tuple[RawOCRObservationResponse, ...] = ()
    ocr_observations: tuple[OCRFieldObservationResponse, ...] = ()
    ocr_comparisons: tuple[OCRVisionComparisonResponse, ...] = ()
    field_binding_evidence: tuple[FieldBindingEvidenceResponse, ...] = ()
    current_evidence_reviews: tuple[CurrentEvidenceReview, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def preserve_historical_invoice(cls, value: object) -> object:
        if not isinstance(value, dict) or not isinstance(value.get("invoice"), dict):
            return value
        invoice = value["invoice"]
        timestamp = invoice.get("bookkeeping_datetime")
        if "attribute_2" in invoice:
            return {**value, "invoice": LegacyInvoiceExtractionV3.model_validate(invoice)}
        if isinstance(timestamp, datetime) or isinstance(timestamp, str) and "T" in timestamp:
            return {**value, "invoice": LegacyInvoiceExtractionV4.model_validate(invoice)}
        return value


class ValidationIssueResponse(BaseModel):
    """Deterministic validation issue that caused review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    field_path: str | None


class ValidationSignalResponse(BaseModel):
    """One independent field-level validation signal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str | None
    rule: str
    verdict: SignalVerdict
    score: float
    message: str
    observed_value: PydanticJsonValue
    expected: str | None
    failure_route: ValidationRoute


class FieldDecisionResponse(BaseModel):
    """Composed field-level routing decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str | None
    current_value: PydanticJsonValue
    candidate_values: tuple[str, ...]
    signals: tuple[ValidationSignalResponse, ...]
    score: float
    route: ValidationRoute
    user_action: str | None


class ReviewFieldResponse(BaseModel):
    """One field and the reasons it requires human confirmation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str | None
    current_value: PydanticJsonValue
    candidate_values: tuple[str, ...]
    triggered_rules: tuple[str, ...]
    reasons: tuple[str, ...]
    user_action: str
    # 可选展示诊断；旧审核任务没有这些键时仍按原契约读取。
    display_status: str | None = None
    primary_blocker: str | None = None
    next_action: str | None = None
    blocking_stage: str | None = None
    dependency_fields: tuple[str, ...] = ()
    evidence_summary: PydanticJsonValue | None = None
    binding_diagnostics: tuple[str, ...] = ()
    alias_learning_status: str | None = None
    alias_skip_reason: str | None = None


class ReviewEvidenceSummaryResponse(BaseModel):
    """Bounded OCR/Vision evidence without complete OCR line text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str
    source_type: str
    source_id: str
    candidate_values: tuple[str, ...]
    page_number: int | None
    bounding_box: tuple[float, float, float, float] | None
    provider_name: str | None
    provider_version: str | None
    model_version: str | None
    provider_score: float | None = Field(default=None, ge=0.0, le=1.0)
    source_reference: str | None
    comparison_outcome: str | None
    reason_codes: tuple[str, ...]


class ReviewRequestResponse(BaseModel):
    """Pending human-review payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fields: tuple[ReviewFieldResponse, ...]
    field_bindings: tuple[FieldBindingEvidenceResponse, ...] = ()
    evidence_sources: tuple[ReviewEvidenceSummaryResponse, ...] = ()


class RunCheckpointProgressResponse(BaseModel):
    last_finished_node: str | None
    next_nodes: tuple[str, ...]
    checkpoint_at: datetime | None
    refinement_route_reason: str | None
    text_review_observation: str | None = None


class RunProgressResponse(BaseModel):
    run_id: str
    status: WorkflowStatus
    updated_at: datetime
    queue_status: str | None
    checkpoint: RunCheckpointProgressResponse | None


class ExtractionRunResponse(BaseModel):
    """Stable business representation of one extraction run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    document_id: str
    status: WorkflowStatus
    validation_route: ValidationRoute | None
    failure_message: str | None
    memory_status: Literal["pending", "failed_retryable", "completed"] | None = None
    memory_trace_id: str | None = None
    memory_error_code: str | None = None
    created_at: datetime
    updated_at: datetime


class ExtractionResultEnvelopeResponse(BaseModel):
    """Final result plus stable business identifiers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    document_id: str
    result: ExtractionResultResponse
    created_at: datetime


class ReviewTaskResponse(BaseModel):
    """Persisted human-review task for one extraction run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    status: ReviewTaskStatus
    request: ReviewRequestResponse
    current_invoice: (
        InvoiceExtraction | LegacyInvoiceExtractionV4 | LegacyInvoiceExtractionV3 | None
    )
    version: int
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
