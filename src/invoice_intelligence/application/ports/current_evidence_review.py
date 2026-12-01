"""当前证据选择建议；不提供审批权限或新业务值。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from invoice_intelligence.application.ports.field_label_matching import FieldPatternMatch
from invoice_intelligence.domain.extraction import CurrentEvidenceReview

CONTRACT_VERSION = "current-evidence-review-v1"
SUMMARY_CONTRACT_VERSION = "current-evidence-review-v2"
FULL_EVIDENCE_CONTRACT_VERSION = "current-evidence-review-v4"


@dataclass(frozen=True, slots=True)
class FullEvidenceObservation:
    """发送给文本复核的当前观察；引用是本次快照内的短编号。"""

    reference: str
    kind: str
    field_path: str | None
    text: str
    page_number: int | None
    bounding_box: tuple[float, float, float, float] | None
    source_scope: str | None
    source_reference: str | None = None
    semantic_path: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FullEvidencePackage:
    """视觉、OCR、当前候选和字段摘要的不可变技术快照。"""

    contract: str
    visual: tuple[FullEvidenceObservation, ...]
    observations: tuple[FullEvidenceObservation, ...]
    candidates: tuple[dict[str, object], ...]
    field_summary: tuple[dict[str, object], ...]
    semantic_index: tuple[dict[str, object], ...] = ()

    def to_payload(self) -> dict[str, object]:
        return {
            "contract": self.contract,
            "visual": [asdict(item) for item in self.visual],
            "observations": [asdict(item) for item in self.observations],
            "candidates": list(self.candidates),
            "field_summary": list(self.field_summary),
            "semantic_index": list(self.semantic_index),
        }


def build_full_evidence_package(
    result: object,
    field_summary: tuple[ReviewFieldSummary, ...],
    candidates: tuple[CurrentEvidenceCandidate, ...],
    schema_fields: tuple[dict[str, str], ...],
) -> FullEvidencePackage:
    """从当前结果构建稳定、可审计的全证据输入；不从审核值补造框。"""
    from invoice_intelligence.application.services.field_association_contract import (
        ocr_source_scope,
    )

    invoice = getattr(result, "invoice", None)
    visual = tuple(
        FullEvidenceObservation(
            reference=f"v{index:02d}", kind="visual", field_path=path,
            text=str(getattr(invoice, path, "")) if invoice is not None
            and getattr(invoice, path, None) is not None else "",
            page_number=None, bounding_box=None, source_scope=None,
        )
        for index, path in enumerate(schema_field["field_path"] for schema_field in schema_fields)
        if invoice is not None and getattr(invoice, path, None) is not None
    )
    observations = tuple(
        FullEvidenceObservation(
            reference=f"o{index:02d}", kind="ocr", field_path=None,
            text=item.observed_text, page_number=item.page_number,
            bounding_box=item.bounding_box,
            source_scope=ocr_source_scope(
                page_number=item.page_number, provider_name=item.provider_name,
                provider_version=item.provider_version, model_version=item.model_version,
                source_id=item.source_id, source_reference=item.source_reference,
            ),
            source_reference=item.source_reference,
        )
        for index, item in enumerate(getattr(result, "raw_ocr_observations", ()))
    )
    return FullEvidencePackage(
        contract=FULL_EVIDENCE_CONTRACT_VERSION,
        visual=visual,
        observations=observations,
        candidates=tuple(asdict(item) for item in candidates),
        field_summary=tuple(asdict(item) for item in field_summary),
        semantic_index=tuple({
            "field_path": field["field_path"],
            "display_name": field["display_name"],
            "description": field["description"],
            "value_type": field["value_type"],
        } for field in schema_fields),
    )


@dataclass(frozen=True, slots=True)
class ReviewFieldSummary:
    field_path: str
    current_value: str | None
    comparison_value: str | None
    gate: str
    readonly: bool
    primary_blocker: str | None
    source_status: str
    candidate_ids: tuple[str, ...] = ()
    coverage_status: str = "included"
    truncated: bool = False


class TextFieldReview(BaseModel):
    """有界结构化返回；字段与引用语义由Application逐项核验。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    field_path: str = Field(min_length=1, max_length=64)
    outcome: str = Field(min_length=1, max_length=32)
    candidate_id: str | None = Field(default=None, max_length=128)
    format_rule: str | None = Field(default=None, max_length=64)
    relation: str | None = Field(default=None, max_length=32)
    relation_category: str | None = Field(default=None, max_length=32)
    expression_references: tuple[str, ...] = Field(default=(), max_length=128)
    selected_observation_refs: tuple[str, ...] = Field(default=(), max_length=128)


class CurrentEvidenceReferenceError(ValueError):
    """固定诊断码，不携带模型输出或业务值。"""

    def __init__(self, diagnostic_code: Literal[
        "input_bounds", "duplicate_field", "unknown_field", "duplicate_evidence",
        "unknown_evidence", "unknown_candidate", "candidate_field_mismatch",
        "selected_evidence_missing", "outcome_incompatible",
    ]) -> None:
        self.diagnostic_code = diagnostic_code
        super().__init__("Current evidence review references invalid")


@dataclass(frozen=True, slots=True)
class CurrentEvidenceCandidate:
    candidate_id: str
    field_path: str
    evidence_id: str
    value_reference: str
    current_value: str
    vision_values: tuple[str, ...]
    label: str
    page_number: int
    source_scope: str
    value_box: tuple[int, int, int, int]
    relation: str
    semantic_path: tuple[tuple[str, str], ...]
    role_support: tuple[str, ...]
    role_conflicts: tuple[str, ...]
    score: float | None
    margin: float | None
    blockers: tuple[str, ...]
    amount_renderings: tuple[tuple[str, str], ...] = ()
    normalization_version: str | None = None
    comparison_value: str | None = None
    readonly_context: tuple[tuple[str, str, str], ...] = ()
    source_qualified: bool = False


class CurrentEvidenceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    field_path: str = Field(min_length=1, max_length=64)
    outcome: str = Field(pattern="^(selected|insufficient|conflict)$")
    candidate_id: str | None = Field(default=None, pattern=r"^r\d{2}$")
    evidence_ids: tuple[str, ...] = Field(max_length=24)
    reason: str = Field(
        pattern="^(current_structure_support|evidence_insufficient|current_conflict)$",
    )
    format_rule: Literal["amount_decimal", "calendar_date", "currency_parentheses"] | None = None


@dataclass(frozen=True, slots=True)
class CurrentEvidenceBatchResult:
    selections: tuple[CurrentEvidenceSelection, ...]
    matches: tuple[FieldPatternMatch, ...]
    field_reviews: tuple[TextFieldReview, ...] = ()


def validate_selections(
    candidates: tuple[CurrentEvidenceCandidate, ...],
    selections: tuple[CurrentEvidenceSelection, ...],
) -> tuple[CurrentEvidenceReview, ...]:
    if (not candidates or len(candidates) > 24
            or len({c.field_path for c in candidates}) > 18
            or len({c.candidate_id for c in candidates}) != len(candidates)):
        raise CurrentEvidenceReferenceError("input_bounds")
    if len({s.field_path for s in selections}) != len(selections):
        raise CurrentEvidenceReferenceError("duplicate_field")
    by_id = {c.candidate_id: c for c in candidates}
    fields = {c.field_path for c in candidates}
    result = []
    for selection in selections:
        allowed = {c.evidence_id for c in candidates if c.field_path == selection.field_path}
        if selection.field_path not in fields:
            raise CurrentEvidenceReferenceError("unknown_field")
        if len(set(selection.evidence_ids)) != len(selection.evidence_ids):
            raise CurrentEvidenceReferenceError("duplicate_evidence")
        if not set(selection.evidence_ids) <= allowed:
            raise CurrentEvidenceReferenceError("unknown_evidence")
        if selection.outcome == "selected":
            candidate = by_id.get(selection.candidate_id or "")
            if candidate is None:
                raise CurrentEvidenceReferenceError("unknown_candidate")
            if candidate.field_path != selection.field_path:
                raise CurrentEvidenceReferenceError("candidate_field_mismatch")
            if candidate.evidence_id not in selection.evidence_ids:
                raise CurrentEvidenceReferenceError("selected_evidence_missing")
            if selection.reason != "current_structure_support":
                raise CurrentEvidenceReferenceError("outcome_incompatible")
            if selection.format_rule is not None:
                from invoice_intelligence.domain.value_normalization import format_candidate

                if format_candidate(candidate.field_path, candidate.current_value,
                                    selection.format_rule) is None:
                    raise CurrentEvidenceReferenceError("outcome_incompatible")
        elif selection.candidate_id is not None or selection.reason != {
            "insufficient": "evidence_insufficient", "conflict": "current_conflict",
        }[selection.outcome]:
            raise CurrentEvidenceReferenceError("outcome_incompatible")
        if selection.outcome != "selected" and selection.format_rule is not None:
            raise CurrentEvidenceReferenceError("outcome_incompatible")
        result.append(CurrentEvidenceReview(
            selection.field_path, selection.outcome, selection.candidate_id,
            selection.evidence_ids, selection.reason, format_rule=selection.format_rule,
        ))
    return tuple(result)
