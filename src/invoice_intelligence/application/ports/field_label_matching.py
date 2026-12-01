"""Bounded, non-authoritative semantic suggestions for observed field labels."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from invoice_intelligence.application.ports.current_evidence_review import (
        CurrentEvidenceBatchResult,
        CurrentEvidenceCandidate,
        FullEvidencePackage,
        ReviewFieldSummary,
    )

from invoice_intelligence.domain.field_patterns import FieldPattern, ValueShape
from invoice_intelligence.domain.field_semantics import FieldContextRelation

PATTERN_BATCH_OUTPUT_CONTRACT = "field-pattern-batch-output-v2"


class InvalidPatternSuggestion(ValueError):
    """模型输出不符合引用契约；不包含原始响应或业务值。"""

    reason_code = "field_pattern.invalid_output_references"


@dataclass(frozen=True, slots=True)
class FieldPatternMatchCandidate:
    candidate_id: str
    field_path: str
    observed_label: str
    context_labels: tuple[str, ...]
    value_shape: ValueShape
    local_relation: str
    role_support: tuple[str, ...]
    role_conflicts: tuple[str, ...]
    semantic_context: tuple[tuple[str, str], ...] = ()
    score: float | None = None


@dataclass(frozen=True, slots=True)
class FieldPatternMatchOption:
    pattern_id: str
    label_type: Literal["confirmed_correct", "corrected", "confirmed_incorrect"]
    pattern: FieldPattern


@dataclass(frozen=True, slots=True)
class FieldPatternMatch:
    candidate_id: str
    field_path: str
    relation: Literal["equivalent", "ambiguous", "unrelated"]
    support_pattern_ids: tuple[str, ...] = ()
    conflict_pattern_ids: tuple[str, ...] = ()


def validate_pattern_matches(
    candidates: tuple[FieldPatternMatchCandidate, ...],
    patterns: tuple[FieldPatternMatchOption, ...],
    matches: tuple[FieldPatternMatch, ...],
    *, max_candidates: int = 24,
) -> None:
    """Provider 和 Application 共用引用校验，不信任模型或替代 Provider。"""
    if not 0 < len(candidates) <= max_candidates or not 0 < len(patterns) <= 12:
        raise ValueError("Pattern matching input exceeds its bounds")
    by_candidate = {item.candidate_id: item for item in candidates}
    by_pattern = {item.pattern_id: item for item in patterns}
    if len(by_candidate) != len(candidates) or len(by_pattern) != len(patterns):
        raise ValueError("Pattern matching input has duplicate identifiers")
    if any(not re.fullmatch(r"c\d{2,6}" if max_candidates > 24 else r"c\d{2}",
                            item.candidate_id) for item in candidates) or any(
        not re.fullmatch(r"p\d{2}", item.pattern_id) for item in patterns
    ):
        raise ValueError("Pattern matching identifiers must be value-blind")
    if any(
        item.label_type not in {"confirmed_correct", "corrected", "confirmed_incorrect"}
        for item in patterns
    ):
        raise ValueError("Pattern matching category is invalid")
    if len(matches) > len(candidates) or len({item.candidate_id for item in matches}) != len(
        matches
    ):
        raise ValueError("Pattern matching output has duplicate or excess candidates")
    for item in matches:
        candidate = by_candidate.get(item.candidate_id)
        if candidate is None or candidate.field_path != item.field_path:
            raise ValueError("Pattern matching output has an unknown candidate")
        if item.relation not in {"equivalent", "ambiguous", "unrelated"}:
            raise ValueError("Pattern matching output has an invalid relation")
        references = (*item.support_pattern_ids, *item.conflict_pattern_ids)
        if len(references) > 12 or len(set(references)) != len(references):
            raise ValueError("Pattern matching output has invalid references")
        for reference in references:
            pattern = by_pattern.get(reference)
            if pattern is None or pattern.pattern.field_path != item.field_path:
                raise ValueError("Pattern matching output has an unknown pattern")
            if (
                reference in item.support_pattern_ids
                and pattern.label_type == "confirmed_incorrect"
            ):
                raise ValueError("Negative patterns cannot provide positive support")
        if item.relation == "equivalent" and not item.support_pattern_ids:
            raise ValueError("Equivalent matching requires positive support")
        if item.relation == "unrelated" and item.support_pattern_ids:
            raise ValueError("Unrelated matching cannot provide positive support")


@dataclass(frozen=True, slots=True)
class FieldLabelOption:
    field_path: str
    display_name: str
    description: str
    approved_aliases: tuple[str, ...]
    negative_aliases: tuple[str, ...]
    context_anchors: tuple[str, ...] = ()
    negative_alias_contexts: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True, slots=True)
class FieldLabelContext:
    label: str
    relation: FieldContextRelation
    distance: int | None


@dataclass(frozen=True, slots=True)
class FieldLabelMatchSuggestion:
    relation: Literal["equivalent", "ambiguous", "unrelated"]
    candidate_field_paths: tuple[str, ...]
    model_version: str
    prompt_version: str


class FieldLabelMatchingProvider(Protocol):
    def prepare_review_inputs(
        self, candidates: tuple["CurrentEvidenceCandidate", ...],
        summaries: tuple["ReviewFieldSummary", ...],
    ) -> tuple[tuple["CurrentEvidenceCandidate", ...], tuple["ReviewFieldSummary", ...]]: ...

    async def suggest_review_batch(
        self, *, document_id: str, candidates: tuple[FieldPatternMatchCandidate, ...],
        patterns: tuple[FieldPatternMatchOption, ...],
        review_candidates: tuple["CurrentEvidenceCandidate", ...],
        schema_fields: tuple[dict[str, str], ...],
        field_summary: tuple["ReviewFieldSummary", ...] = (),
        full_evidence: "FullEvidencePackage | None" = None,
    ) -> "CurrentEvidenceBatchResult": ...

    async def suggest_batch(
        self,
        *,
        document_id: str,
        candidates: tuple[FieldPatternMatchCandidate, ...],
        patterns: tuple[FieldPatternMatchOption, ...],
    ) -> tuple[FieldPatternMatch, ...]: ...

    async def suggest(
        self,
        *,
        observed_label: str,
        page_number: int,
        bounding_box: tuple[int, int, int, int] | None,
        observed_value_type: str | None,
        observed_value_text: str | None,
        context_labels: tuple[str, ...],
        nearby_labels: tuple[FieldLabelContext, ...],
        options: tuple[FieldLabelOption, ...],
    ) -> FieldLabelMatchSuggestion: ...
