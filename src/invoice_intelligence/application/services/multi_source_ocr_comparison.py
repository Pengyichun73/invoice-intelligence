"""Deterministic comparison of Vision facts and independently observed OCR text."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import TypeVar

from invoice_intelligence.application.ports.observability import (
    OCRComparisonMetric,
    OCRTelemetry,
)
from invoice_intelligence.application.ports.validation import InvoiceSchemaInspector
from invoice_intelligence.application.services.current_layout import (
    amount_column,
    compose_semantic_context,
    detail_regions,
    explicit_party_label,
    header_kind,
    key_value_row,
    party_region,
    reference,
    role_title,
    section_title,
    table_column,
)
from invoice_intelligence.application.services.evaluation_provider_failure import (
    should_abort_evaluation,
)
from invoice_intelligence.application.services.field_association_contract import (
    competition_candidates,
    ocr_source_scope,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
    FieldSemanticBindingRequest,
    FieldSemanticBindingService,
)
from invoice_intelligence.application.services.field_semantic_catalog import (
    FieldSemanticCatalog,
)
from invoice_intelligence.application.services.label_fragments import classify_label_suffix
from invoice_intelligence.application.services.layout_association import score_layout_association
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.extraction import (
    BoundingBox,
    EvidenceSource,
    ExtractionResult,
    OCRComparisonOutcome,
    OCRFieldObservation,
    OCRProviderStatus,
    OCRVisionComparison,
    RawOCRObservation,
    RawOCRResult,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingDecision,
    FieldBindingDecisionAuthority,
    FieldBindingDecisionSummary,
    FieldBindingEvidence,
    FieldBindingStatus,
    FieldContextObservation,
    FieldContextRelation,
    FieldSemanticDefinition,
    FieldValueAssociation,
    ReviewOCRBox,
    canonical_field_path_template,
    compact_field_label,
    field_label_matches,
    is_non_target_contact_label,
    normalize_field_label,
)
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.domain.value_normalization import comparable_value, normalize_text

InvoiceT = TypeVar("InvoiceT")
_LOGGER = logging.getLogger(__name__)
_LABEL_SEPARATOR = re.compile(r"\s*[:=]\s*", re.UNICODE)


def ocr_binding_evidence_id(document_id: str, observation: RawOCRObservation) -> str:
    """即使旧观察尚无值来源标记，仍能从受控 OCR 复算其身份。"""
    return sha256(
        (
            f"ocr-binding\0{document_id}\0{observation.provider_name}\0"
            f"{observation.source_id}\0{observation.page_number}\0"
            f"{observation.normalized_text}\0{observation.bounding_box}"
        ).encode()
    ).hexdigest()


_UNKNOWN_LABEL_LINE = re.compile(r"^([^:=：\r\n]{2,16})\s*[:：=]\s*(.*)$")
_UNKNOWN_LABEL_SUFFIXES = (
    "号",
    "名称",
    "日期",
    "时间",
    "编码",
    "代码",
    "金额",
    "总额",
    "方式",
    "类型",
    "币种",
    "币别",
    "税额",
    "税金",
    "备注",
)
_DATE_PATTERN = re.compile(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?$")
_DECIMAL_PATTERN = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_HEADER_QUALIFIER = re.compile(r"^\(\s*(?:[A-Z]{3}|元|人民币|含税|不含税)\s*\)$")
_LABEL_QUALIFIER = re.compile(r"\s*\(\s*(?:[A-Z]{3}|元|人民币|含税|不含税|大\s*写|小\s*写)\s*\)$")
_SUMMARY_CURRENCY_HEADER = re.compile(r"^(金额|税额)\s*\(?\s*(?:[A-Z]{3}|元|人民币)\s*\)?$", re.I)
_LOWERCASE_TOTAL_HEADER = re.compile(r"^价税合计\s*\(?\s*小\s*写\s*\)?$")
_UPPERCASE_TOTAL_HEADER = re.compile(r"^价税合计\s*\(?\s*大\s*写\s*\)?$")


class OCRComparisonRiskLevel(StrEnum):
    """Configured review sensitivity for one canonical field."""

    LOW = "low"
    STANDARD = "standard"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class OCRComparisonPolicy:
    """Versioned policy; provider scores remain uncalibrated and source-local."""

    version: str
    provider_score_thresholds: Mapping[str, float] = field(default_factory=dict)
    default_provider_score_threshold: float = 0.5
    covered_field_paths: frozenset[str] = frozenset()
    field_risk_levels: Mapping[str, OCRComparisonRiskLevel] = field(default_factory=dict)
    default_field_risk_level: OCRComparisonRiskLevel = OCRComparisonRiskLevel.STANDARD
    review_risk_levels: frozenset[OCRComparisonRiskLevel] = frozenset(
        {OCRComparisonRiskLevel.HIGH, OCRComparisonRiskLevel.CRITICAL}
    )
    amount_tolerance: Decimal = Decimal("0.01")
    max_context_observations: int = 6

    def __post_init__(self) -> None:
        if not self.version.strip() or self.version != self.version.strip():
            raise ValueError("OCR comparison policy version must be normalized")
        thresholds = dict(self.provider_score_thresholds)
        for provider, threshold in thresholds.items():
            if not provider.strip() or provider != provider.strip():
                raise ValueError("OCR provider threshold keys must be normalized")
            self._require_threshold(threshold)
        self._require_threshold(self.default_provider_score_threshold)
        if any(not path.strip() or path != path.strip() for path in self.covered_field_paths):
            raise ValueError("OCR covered field paths must be normalized")
        risks = dict(self.field_risk_levels)
        if any(not path.strip() or path != path.strip() for path in risks):
            raise ValueError("OCR field risk keys must be normalized")
        if any(not isinstance(risk, OCRComparisonRiskLevel) for risk in risks.values()):
            raise TypeError("OCR field risks must use OCRComparisonRiskLevel")
        if not isinstance(self.default_field_risk_level, OCRComparisonRiskLevel):
            raise TypeError("OCR default field risk must use OCRComparisonRiskLevel")
        if not self.review_risk_levels:
            raise ValueError("OCR comparison review risk levels must not be empty")
        if any(not isinstance(risk, OCRComparisonRiskLevel) for risk in self.review_risk_levels):
            raise TypeError("OCR review risks must use OCRComparisonRiskLevel")
        if not isinstance(self.amount_tolerance, Decimal):
            raise TypeError("OCR comparison amount tolerance must use Decimal")
        if not self.amount_tolerance.is_finite() or self.amount_tolerance < 0:
            raise ValueError("OCR comparison amount tolerance must be finite and non-negative")
        if self.max_context_observations <= 0:
            raise ValueError("OCR comparison context limit must be positive")
        object.__setattr__(self, "provider_score_thresholds", thresholds)
        object.__setattr__(self, "field_risk_levels", risks)

    @staticmethod
    def _require_threshold(value: float) -> None:
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("OCR provider thresholds must be finite scores from zero to one")

    def covers(self, field_path: str) -> bool:
        return (
            not self.covered_field_paths
            or field_path in self.covered_field_paths
            or canonical_field_path_template(field_path) in self.covered_field_paths
        )

    def requires_vision_only_review(self, field_path: str) -> bool:
        risk = self.field_risk_levels.get(
            field_path,
            self.field_risk_levels.get(
                canonical_field_path_template(field_path),
                self.default_field_risk_level,
            ),
        )
        return risk in self.review_risk_levels

    def accepts_provider_score(self, observation: RawOCRObservation | OCRFieldObservation) -> bool:
        # PDF文本层不是模型置信度输出；它可补充文字，但不能被伪造成视觉定位证据。
        if observation.provider_name == "pdf_text_layer":
            return True
        threshold = self.provider_score_thresholds.get(
            observation.provider_name,
            self.default_provider_score_threshold,
        )
        if observation.provider_score is None:
            return threshold == 0.0
        return observation.provider_score >= threshold


@dataclass(frozen=True, slots=True)
class _LabelMatch:
    label_text: str
    inline_value: str | None
    candidate_paths: tuple[str, ...]


class _ValueKind(StrEnum):
    AMOUNT = "amount"
    DATE = "date"
    DATETIME = "datetime"
    IDENTIFIER = "identifier"
    NAME = "name"
    CURRENCY = "currency"
    TEXT = "text"


class DeterministicMultiSourceOCRComparisonService[InvoiceT]:
    """Bind raw OCR lines, aggregate by field path, and compare without voting."""

    def __init__(
        self,
        *,
        catalog: FieldSemanticCatalog[InvoiceT],
        binding_service: FieldSemanticBindingService[InvoiceT],
        schema_inspector: InvoiceSchemaInspector,
        schema_version: str,
        policy: OCRComparisonPolicy,
        telemetry: OCRTelemetry | None = None,
    ) -> None:
        if not schema_version.strip() or schema_version != schema_version.strip():
            raise ValueError("OCR comparison schema_version must be normalized")
        self._catalog = catalog
        self._binding_service = binding_service
        self._schema_inspector = schema_inspector
        self._schema_version = schema_version
        self._policy = policy
        self._telemetry = telemetry

    async def compare(
        self,
        *,
        tenant_id: str,
        document_id: str,
        document_type: str,
        result: ExtractionResult[InvoiceT],
        raw_results: Sequence[RawOCRResult],
        label_matching_budget: FieldLabelMatchingBudget | None = None,
    ) -> ExtractionResult[InvoiceT]:
        """Return the same Vision result enriched only with technical OCR evidence."""

        self._require_scope("tenant_id", tenant_id)
        self._require_scope("document_id", document_id)
        self._require_scope("document_type", document_type)
        all_raw = self._raw_observations(raw_results)
        definition_templates = tuple(
            item
            for item in await self._catalog.list_definitions(
                tenant_id,
                document_type=document_type,
            )
            if item.is_valid and self._policy.covers(item.canonical_field_path)
        )
        definitions = self._runtime_definitions(definition_templates, result)
        definition_by_path = {item.canonical_field_path: item for item in definitions}
        available_raw = tuple(
            item for item in self._available_observations(raw_results)
            if item.provider_name != "pdf_text_layer"
        )
        bound, unresolved, new_bindings = await self._bind_raw_observations(
            tenant_id=tenant_id,
            document_id=document_id,
            document_type=document_type,
            definitions=definitions,
            observations=available_raw,
            label_matching_budget=label_matching_budget,
        )
        bound = self._deduplicate_bound((*result.ocr_observations, *bound))
        vision = self._vision_candidates(result, definition_by_path)
        existing_binding_ids = {item.evidence_id for item in result.field_binding_evidence}
        combined_bindings = (
            *result.field_binding_evidence,
            *(item for item in new_bindings if item.evidence_id not in existing_binding_ids),
        )
        disambiguation = self._merge_visual_binding_uncertainty(
            combined_bindings,
            definition_by_path,
            unresolved,
            observations=bound,
            raw_observations=all_raw,
        )
        unavailable = not raw_results or not any(
            item.status is OCRProviderStatus.AVAILABLE for item in raw_results
        )
        partial_unavailable = (
            any(item.status is OCRProviderStatus.UNAVAILABLE for item in raw_results)
            and not unavailable
        )
        comparisons = self._compare_paths(
            vision=vision,
            observations=bound,
            definitions=definition_by_path,
            unresolved=unresolved,
            visual_unresolved=self._visual_unresolved_paths(
                result.field_binding_evidence, definition_by_path, bound, all_raw,
            ),
            unavailable=unavailable,
            partial_unavailable=partial_unavailable,
            provider_anomalies=tuple(
                sorted({anomaly for raw_result in raw_results for anomaly in raw_result.anomalies})
            ),
        )
        comparisons = self._with_disambiguation(comparisons, disambiguation)
        comparisons = self._with_pdf_text_support(comparisons, all_raw, definition_by_path)
        self._record_telemetry(raw_results, bound, comparisons)
        return replace(
            result,
            raw_ocr_observations=all_raw,
            ocr_observations=bound,
            ocr_comparisons=comparisons,
            field_binding_evidence=combined_bindings,
        )

    async def compare_bound(
        self,
        *,
        tenant_id: str,
        document_type: str,
        result: ExtractionResult[InvoiceT],
        field_path: str,
    ) -> ExtractionResult[InvoiceT]:
        """Recompare a focused current-image value against already bound OCR."""
        self._require_scope("tenant_id", tenant_id)
        self._require_scope("document_type", document_type)
        definitions = self._runtime_definitions(
            tuple(
                item
                for item in await self._catalog.list_definitions(
                    tenant_id,
                    document_type=document_type,
                )
                if item.is_valid and self._policy.covers(item.canonical_field_path)
            ),
            result,
        )
        by_path = {item.canonical_field_path: item for item in definitions}
        unresolved: dict[str, set[str]] = {}
        disambiguation = self._merge_visual_binding_uncertainty(
            result.field_binding_evidence,
            by_path,
            unresolved,
            observations=result.ocr_observations,
            raw_observations=result.raw_ocr_observations,
        )
        comparisons = self._compare_paths(
            vision=self._vision_candidates(result, by_path),
            observations=result.ocr_observations,
            definitions=by_path,
            unresolved=unresolved,
            visual_unresolved=self._visual_unresolved_paths(
                result.field_binding_evidence, by_path,
                result.ocr_observations, result.raw_ocr_observations,
            ),
            unavailable=not result.raw_ocr_observations,
            partial_unavailable=any(
                "ocr_comparison.provider_partial_unavailable" in item.reason_codes
                for item in result.ocr_comparisons
            ),
            provider_anomalies=(),
        )
        comparisons = self._with_disambiguation(comparisons, disambiguation)
        updated = next(
            (item for item in comparisons if item.canonical_field_path == field_path),
            None,
        )
        if updated is None:
            return result
        return replace(
            result,
            ocr_comparisons=tuple(
                updated if item.canonical_field_path == field_path else item
                for item in result.ocr_comparisons
            ),
        )

    async def requalify_patterns(
        self,
        *,
        tenant_id: str,
        document_type: str,
        result: ExtractionResult[InvoiceT],
    ) -> ExtractionResult[InvoiceT]:
        """复核当前关联并重算字段评分、多源比较；不读取或生成历史值。"""
        conflicts = {
            item.canonical_field_path
            for item in result.ocr_comparisons
            if item.outcome is OCRComparisonOutcome.CONFLICTING
        }
        links = []
        decisions: dict[str, tuple[FieldBindingEvidence, FieldBindingDecision]] = {}
        for link in result.field_binding_evidence:
            paths = tuple(
                sorted(
                    {
                        match.field_path
                        for match in link.pattern_matches
                        if match.applied_to_ranking
                        and "field_pattern.selected_current_value" in match.reason_codes
                    }
                )
            )
            if (
                not paths
                or not link.association_verified
                or not link.current_value_unique
                or link.role_conflicts
                or set(paths) & conflicts
                or any(match.conflicting_example_ids for match in link.pattern_matches)
            ):
                links.append(link)
                continue
            if (
                link.binding_decision is not None
                and link.binding_decision.status is FieldBindingStatus.ACCEPTED
                and link.binding_decision.selected_canonical_field_path in paths
            ):
                links.append(
                    replace(
                        link,
                        pattern_matches=tuple(
                            replace(
                                match,
                                proposed_binding_status=FieldBindingStatus.ACCEPTED.value,
                                reason_codes=tuple(
                                    dict.fromkeys(
                                        (
                                            *match.reason_codes,
                                            "field_pattern.accepted_binding_preserved",
                                        )
                                    )
                                ),
                            )
                            if match.applied_to_ranking
                            and "field_pattern.selected_current_value" in match.reason_codes
                            else match
                            for match in link.pattern_matches
                        ),
                    )
                )
                continue
            decision = await self._binding_service.rebind_verified_patterns(
                FieldSemanticBindingRequest(
                    tenant_id,
                    document_type,
                    self._schema_version,
                    link,
                ),
                paths,
            )
            updated = replace(
                link,
                binding_decision=decision.to_summary(),
                pattern_matches=tuple(
                    replace(
                        match,
                        applied_to_scoring=True,
                        proposed_binding_status=decision.status.value,
                        rescored_top1=decision.top1_score,
                        rescored_margin=decision.score_margin,
                        reason_codes=tuple(
                            dict.fromkeys(
                                (
                                    *match.reason_codes,
                                    "field_pattern.existing_components_recomputed",
                                )
                            )
                        ),
                    )
                    if match.applied_to_ranking
                    and "field_pattern.selected_current_value" in match.reason_codes
                    else match
                    for match in link.pattern_matches
                ),
            )
            links.append(updated)
            decisions[link.evidence_id] = (updated, decision)
        if not decisions:
            return replace(result, field_binding_evidence=tuple(links))
        observations = []
        for observation in result.ocr_observations:
            matches = [
                decision
                for link, decision in decisions.values()
                if observation.field_path in link.candidate_field_paths
                and observation.page_number == link.page_number
                and observation.bounding_box == link.current_value_box
                and observation.candidate_values == (link.current_value_text,)
                and any(
                    candidate.source_scope
                    == ocr_source_scope(
                        page_number=observation.page_number,
                        provider_name=observation.provider_name,
                        provider_version=observation.provider_version,
                        model_version=observation.model_version,
                        source_id=observation.source_id,
                        source_reference=observation.source_reference,
                    )
                    for candidate in link.association_candidates
                    if candidate.value_box == link.current_value_box
                )
            ]
            if len(matches) == 1:
                decision = matches[0]
                selected = decision.selected_canonical_field_path
                observation = replace(
                    observation,
                    binding_status=decision.status,
                    field_path=selected or observation.field_path,
                    binding_reason_codes=decision.reason_codes,
                    anomalies=tuple(
                        code
                        for code in observation.anomalies
                        if code != "ocr_field_binding_unresolved"
                        or decision.status is not FieldBindingStatus.ACCEPTED
                    ),
                )
            observations.append(observation)
        updated_result = replace(
            result,
            field_binding_evidence=tuple(self._check_association_competition(links)),
            ocr_observations=self._deduplicate_bound(observations),
        )
        for path in sorted(
            {path for link, _ in decisions.values() for path in link.candidate_field_paths}
        ):
            if path not in conflicts:
                updated_result = await self.compare_bound(
                    tenant_id=tenant_id,
                    document_type=document_type,
                    result=updated_result,
                    field_path=path,
                )
        return updated_result

    def _runtime_definitions(
        self,
        definitions: Sequence[FieldSemanticDefinition],
        result: ExtractionResult[InvoiceT],
    ) -> tuple[FieldSemanticDefinition, ...]:
        runtime_paths = tuple(self._schema_inspector.inspect(result.invoice).json_values)
        materialized: list[FieldSemanticDefinition] = []
        for definition in definitions:
            if "*" not in definition.canonical_field_path:
                materialized.append(definition)
                continue
            materialized.extend(
                replace(definition, canonical_field_path=field_path)
                for field_path in runtime_paths
                if canonical_field_path_template(field_path) == definition.canonical_field_path
            )
        return tuple(sorted(materialized, key=lambda item: item.canonical_field_path))

    def degrade(
        self,
        *,
        result: ExtractionResult[InvoiceT],
        raw_results: Sequence[RawOCRResult],
        reason_code: str,
    ) -> ExtractionResult[InvoiceT]:
        """Persist a deterministic summary when centralized comparison is unavailable."""

        if not reason_code.strip() or reason_code != reason_code.strip():
            raise ValueError("OCR comparison degradation reason must be normalized")
        raw_observations = self._raw_observations(raw_results)
        observations = self._deduplicate_bound(result.ocr_observations)
        vision = self._unscoped_vision_candidates(result)
        ocr_by_path: dict[str, list[OCRFieldObservation]] = {}
        for observation in observations:
            if self._policy.covers(observation.field_path):
                ocr_by_path.setdefault(observation.field_path, []).append(observation)
        unavailable = (
            not any(item.status is OCRProviderStatus.AVAILABLE for item in raw_results)
            and not ocr_by_path
        )
        provider_reasons = {
            anomaly for raw_result in raw_results for anomaly in raw_result.anomalies
        }
        provider_reasons.add(reason_code)
        provider_reasons.add(
            "ocr_comparison.safe_degradation"
            if unavailable
            else "ocr_comparison.field_binding_unavailable"
        )
        comparisons = tuple(
            OCRVisionComparison(
                canonical_field_path=field_path,
                vision_candidates=vision.get(field_path, ()),
                ocr_candidates=self._unique_text(
                    candidate
                    for observation in ocr_by_path.get(field_path, ())
                    for candidate in observation.candidate_values
                ),
                supporting_sources=(),
                conflicting_sources=(),
                outcome=(
                    OCRComparisonOutcome.VISION_ONLY
                    if vision.get(field_path, ()) and not unavailable
                    else OCRComparisonOutcome.UNAVAILABLE
                ),
                reason_codes=tuple(sorted(provider_reasons)),
                # 降级只记录辅助来源缺失；不把OCR在线与否变成视觉字段的硬门禁。
                review_required=False,
            )
            for field_path in sorted(set(vision) | set(ocr_by_path))
        )
        self._record_telemetry(raw_results, observations, comparisons)
        return replace(
            result,
            raw_ocr_observations=raw_observations,
            ocr_observations=observations,
            ocr_comparisons=comparisons,
        )

    async def _bind_raw_observations(
        self,
        *,
        tenant_id: str,
        document_id: str,
        document_type: str,
        definitions: Sequence[FieldSemanticDefinition],
        observations: tuple[RawOCRObservation, ...],
        label_matching_budget: FieldLabelMatchingBudget | None = None,
    ) -> tuple[
        tuple[OCRFieldObservation, ...], dict[str, set[str]], tuple[FieldBindingEvidence, ...]
    ]:
        bound: list[OCRFieldObservation] = []
        unresolved: dict[str, set[str]] = {}
        new_bindings: list[FieldBindingEvidence] = []
        seen_unknown: set[tuple[str, str]] = set()
        from invoice_intelligence.application.services.label_fragments import (
            is_non_target_sequence_label,
        )

        for observation in observations:
            if is_non_target_contact_label(
                observation.observed_text
            ) or is_non_target_sequence_label(observation.observed_text):
                continue
            key: tuple[str, str] | None = None
            label = self._match_label(observation.observed_text, definitions)
            generic = self._unknown_label(observation.observed_text)
            direct_role = explicit_party_label(observation)
            if label is None and generic is not None and direct_role is not None:
                label = _LabelMatch(generic.label_text, generic.inline_value, (direct_role,))
            if generic is not None and compact_field_label(generic.label_text) == "名称":
                region = party_region(observation, observations)
                if region is not None:
                    label = _LabelMatch(generic.label_text, generic.inline_value, (region.kind,))
            if label is None:
                label = self._unknown_label(observation.observed_text)
                key = (
                    (self._source_scope(observation), normalize_field_label(label.label_text))
                    if label is not None
                    else None
                )
                if (
                    label is None
                    or observation.bounding_box is None
                    or key in seen_unknown
                    or len(seen_unknown) >= 8
                ):
                    continue
            nearby = self._nearby_observations(observation, observations)
            inline_value = (
                label.inline_value
                if label.inline_value and not _HEADER_QUALIFIER.fullmatch(label.inline_value)
                else None
            )
            value_observation = (
                None
                if inline_value
                else self._nearest_value_observation(
                    observation,
                    nearby,
                    observations,
                    definitions,
                    label.candidate_paths,
                )
            )
            provisional_value = inline_value or (
                value_observation.observed_text.strip() if value_observation is not None else None
            )
            if not label.candidate_paths and provisional_value is None:
                continue
            if not label.candidate_paths and key is not None:
                seen_unknown.add(key)
            evidence = self._binding_evidence(
                document_id=document_id,
                observation=observation,
                label=label,
                nearby=nearby,
                provisional_value=provisional_value,
                value_observation=value_observation,
                inline_value=inline_value,
                definitions=definitions,
            )
            evidence = self._association_evidence(
                evidence,
                observation,
                label,
                observations,
                definitions,
                inline_value,
                value_observation,
            )
            column = (
                amount_column(observation, observations)
                if (
                    not inline_value
                    and len(label.candidate_paths) == 1
                    and label.candidate_paths[0]
                    in {
                        "invoice_total_amount",
                        "invoice_total_tax_amount",
                    }
                )
                else None
            )
            if (
                column is not None
                and column.summary_rows == 0
                and any(
                    reference(observation) in region.anchors
                    for region in detail_regions(observations)
                )
                and not any(
                    self._source_scope(item) == self._source_scope(observation)
                    and item.bounding_box is not None
                    and observation.bounding_box is not None
                    and item.bounding_box[1] > observation.bounding_box[3]
                    and compact_field_label(item.observed_text)
                    in {
                        "合",
                        "计",
                        "合计",
                        "总计",
                        "小计",
                        "本页合计",
                        "累计",
                    }
                    for item in observations
                )
                or self._unvalued_repeated_amount_header(observation, observations, evidence)
            ):
                reason = "field_binding.current_detail_column_without_total"
                new_bindings.append(
                    replace(
                        evidence,
                        binding_decision=FieldBindingDecisionSummary(
                            decision_id=sha256(
                                f"{evidence.evidence_id}\0{reason}".encode()
                            ).hexdigest(),
                            evidence_id=evidence.evidence_id,
                            document_type=document_type,
                            schema_version=self._schema_version,
                            status=FieldBindingStatus.IGNORED,
                            selected_canonical_field_path=None,
                            reason_codes=(reason,),
                            catalog_version=definitions[0].catalog_version,
                            index_version=None,
                            policy_version="current-detail-column-exclusion-v1",
                            authority=FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
                            top1_score=None,
                            top2_score=None,
                            score_margin=None,
                            requires_review=False,
                        ),
                    )
                )
                continue
            try:
                decision = await self._binding_service.bind(
                    FieldSemanticBindingRequest(
                        tenant_id=tenant_id,
                        document_type=document_type,
                        schema_version=self._schema_version,
                        evidence=evidence,
                        label_matching_budget=label_matching_budget,
                    )
                )
            except Exception as exc:
                if should_abort_evaluation(exc):
                    raise
                new_bindings.append(evidence)
                reason_codes = ("ocr_comparison.field_binding_unavailable",)
                self._mark_unresolved(
                    unresolved,
                    label.candidate_paths,
                    reason_codes,
                )
                bound.extend(
                    self._uncertain_binding_observations(
                        observation=observation,
                        label=label,
                        inline_value=inline_value,
                        value_observation=value_observation,
                        definitions=definitions,
                        candidate_paths=label.candidate_paths,
                        binding_status=FieldBindingStatus.UNRESOLVED,
                        reason_codes=reason_codes,
                    )
                )
                continue
            candidate_paths = tuple(
                dict.fromkeys(
                    (
                        *(
                            item.canonical_field_path
                            for item in decision.candidates
                            if self._policy.covers(item.canonical_field_path)
                        ),
                        *label.candidate_paths,
                    )
                )
            )
            association_label = label
            semantic_path = decision.selected_canonical_field_path
            semantic_path_narrowed = False
            if (
                not label.candidate_paths
                and isinstance(decision, FieldBindingDecision)
                and semantic_path is None
                and decision.candidates
                and not decision.candidates[0].rule_failures
                and (decision.score_margin or 0.0) >= self._binding_service.minimum_candidate_margin
            ):
                semantic_path = decision.candidates[0].canonical_field_path
            if (
                not label.candidate_paths
                and semantic_path is not None
                and semantic_path
                not in {
                    "invoice_date",
                    "bookkeeping_datetime",
                }
            ):
                association_label = _LabelMatch(
                    label.label_text,
                    label.inline_value,
                    (semantic_path,),
                )
                evidence = self._binding_evidence(
                    document_id=document_id,
                    observation=observation,
                    label=association_label,
                    nearby=nearby,
                    provisional_value=provisional_value,
                    value_observation=value_observation,
                    inline_value=inline_value,
                    definitions=definitions,
                )
            elif (
                isinstance(decision, FieldBindingDecision)
                and decision.status is FieldBindingStatus.ACCEPTED
                and semantic_path is not None
                and semantic_path in label.candidate_paths
                and len(label.candidate_paths) > 1
            ):
                # 语义绑定已唯一选中字段后，值框关联必须在该字段的类型和
                # 结构约束下重算；保留 candidate_field_paths 供诊断，
                # 不让其它召回字段继续污染当前值框竞争。
                association_label = _LabelMatch(
                    label.label_text,
                    label.inline_value,
                    (semantic_path,),
                )
                if not inline_value:
                    value_observation = self._nearest_value_observation(
                        observation,
                        nearby,
                        observations,
                        definitions,
                        (semantic_path,),
                    )
                    provisional_value = (
                        value_observation.observed_text.strip()
                        if value_observation is not None
                        else None
                    )
                evidence = self._binding_evidence(
                    document_id=document_id,
                    observation=observation,
                    label=association_label,
                    nearby=nearby,
                    provisional_value=provisional_value,
                    value_observation=value_observation,
                    inline_value=inline_value,
                    definitions=definitions,
                )
                semantic_path_narrowed = True
            evidence = self._association_evidence(
                evidence,
                observation,
                association_label,
                observations,
                definitions,
                inline_value,
                value_observation,
                candidate_paths=candidate_paths,
            )
            if semantic_path_narrowed and evidence.association_verified:
                decision = await self._binding_service.bind(
                    FieldSemanticBindingRequest(
                        tenant_id,
                        document_type,
                        self._schema_version,
                        evidence,
                        label_matching_budget=label_matching_budget,
                    )
                )
            field_scores = {
                item.canonical_field_path: item.combined_match_score for item in decision.candidates
            }
            evidence = replace(
                evidence,
                association_candidates=tuple(
                    sorted(
                        (
                            replace(
                                item,
                                ranking_score=item.ranking_score
                                * field_scores.get(item.field_path, 0.0),
                            )
                            for item in evidence.association_candidates
                        ),
                        key=lambda item: (-item.ranking_score, item.field_path, item.value_box),
                    )
                ),
            )
            if (
                decision.selected_canonical_field_path is not None
                and decision.selected_canonical_field_path not in association_label.candidate_paths
            ):
                evidence = replace(
                    evidence,
                    association_verified=False,
                    association_reason_codes=tuple(
                        sorted(
                            {
                                *evidence.association_reason_codes,
                                "ocr_comparison.current_label_assignment_unverified",
                            }
                        )
                    ),
                )
            new_bindings.append(
                replace(
                    evidence,
                    candidate_field_paths=candidate_paths,
                    binding_decision=decision.to_summary(),
                )
            )
            if (
                decision.status is not FieldBindingStatus.ACCEPTED
                or decision.selected_canonical_field_path is None
            ):
                unresolved_paths = label.candidate_paths
                self._mark_unresolved(
                    unresolved,
                    unresolved_paths,
                    decision.reason_codes,
                )
                bound.extend(
                    self._uncertain_binding_observations(
                        observation=observation,
                        label=label,
                        inline_value=inline_value,
                        value_observation=value_observation,
                        definitions=definitions,
                        candidate_paths=unresolved_paths,
                        binding_status=decision.status,
                        reason_codes=decision.reason_codes,
                    )
                )
                continue
            field_path = decision.selected_canonical_field_path
            definition = next(
                (item for item in definitions if item.canonical_field_path == field_path),
                None,
            )
            if definition is None:
                continue
            value_observation, value = self._select_value(
                observation,
                inline_value,
                value_observation,
                definition,
            )
            anomalies = () if value is not None else ("ocr_value_unresolved",)
            if value is None:
                self._mark_unresolved(
                    unresolved,
                    (field_path,),
                    ("ocr_comparison.value_position_unresolved",),
                )
            bound.append(
                OCRFieldObservation(
                    field_path=field_path,
                    page_number=observation.page_number,
                    candidate_values=(value,) if value is not None else (),
                    source_id=value_observation.source_id,
                    provider_name=value_observation.provider_name,
                    provider_version=value_observation.provider_version,
                    model_version=value_observation.model_version,
                    observed_text=value_observation.observed_text,
                    normalized_text=normalize_ocr_text(value_observation.observed_text),
                    bounding_box=value_observation.bounding_box,
                    provider_score=value_observation.provider_score,
                    source_reference=value_observation.source_reference,
                    anomalies=anomalies,
                    candidate_field_paths=candidate_paths,
                    binding_status=decision.status,
                    binding_reason_codes=decision.reason_codes,
                )
            )
        new_bindings = self._check_association_competition(new_bindings)
        for link in new_bindings:
            summary = link.binding_decision
            if summary is None or summary.selected_canonical_field_path is None:
                continue
            path = summary.selected_canonical_field_path
            if not link.association_verified:
                self._mark_unresolved(
                    unresolved,
                    (path,),
                    link.association_reason_codes or ("ocr_comparison.association_unverified",),
                )
        return self._deduplicate_bound(bound), unresolved, tuple(new_bindings)

    def _unvalued_repeated_amount_header(
        self,
        anchor: RawOCRObservation,
        observations: tuple[RawOCRObservation, ...],
        evidence: FieldBindingEvidence,
    ) -> bool:
        if (
            anchor.bounding_box is None
            or evidence.current_value_text is not None
            or evidence.association_candidates
            or header_kind(anchor) not in {"amount", "tax"}
        ):
            return False
        current = tuple(
            o
            for o in observations
            if o.bounding_box is not None and self._source_scope(o) == self._source_scope(anchor)
        )
        peers = tuple(
            o
            for o in current
            if o.bounding_box is not None
            and self._same_line(anchor.bounding_box, o.bounding_box)
            and header_kind(o) is not None
        )
        if len({header_kind(o) for o in peers}) < 2:
            return False
        for repeated in current:
            if (
                repeated.bounding_box is None
                or header_kind(repeated) != header_kind(anchor)
                or repeated.bounding_box[1] <= anchor.bounding_box[3]
            ):
                continue
            later = tuple(
                o
                for o in current
                if o.bounding_box is not None
                and o.bounding_box[1] > anchor.bounding_box[3]
                and abs(o.bounding_box[0] - repeated.bounding_box[0])
                <= 2 * (repeated.bounding_box[3] - repeated.bounding_box[1])
                and abs(o.bounding_box[1] - repeated.bounding_box[1])
                <= 3 * (repeated.bounding_box[3] - repeated.bounding_box[1])
                and header_kind(o) in {"amount", "tax"}
            )
            if {header_kind(o) for o in later} == {"amount", "tax"} and all(
                (row := key_value_row(o, observations)) is not None
                and len(row.candidates) == 1
                and parse_amount(row.candidates[0].observed_text) is not None
                for o in later
            ):
                return True
        return False

    @staticmethod
    def _source_scope(observation: RawOCRObservation) -> str:
        return ocr_source_scope(
            page_number=observation.page_number,
            provider_name=observation.provider_name,
            provider_version=observation.provider_version,
            model_version=observation.model_version,
            source_id=observation.source_id,
            source_reference=observation.source_reference,
        )

    def _association_evidence(
        self,
        evidence: FieldBindingEvidence,
        anchor: RawOCRObservation,
        label: _LabelMatch,
        observations: tuple[RawOCRObservation, ...],
        definitions: Sequence[FieldSemanticDefinition],
        inline_value: str | None,
        selected: RawOCRObservation | None,
        *,
        candidate_paths: tuple[str, ...] | None = None,
    ) -> FieldBindingEvidence:
        scope = self._source_scope(anchor)
        candidates: list[FieldValueAssociation] = []
        # 语义绑定候选用于解释标签竞争，不能直接扩大已确定标签的值框归属。
        # 只有标签本身未确定字段时，才使用绑定候选建立值框竞争组。
        paths = (
            label.candidate_paths
            if len(label.candidate_paths) == 1
            else tuple(dict.fromkeys((*label.candidate_paths, *(candidate_paths or ()))))
        )
        form_row = key_value_row(anchor, observations) if not inline_value else None
        form_candidates = form_row.candidates if form_row is not None else ()
        column = (
            amount_column(anchor, observations)
            if form_row is None
            and not inline_value
            and len(label.candidate_paths) == 1
            and label.candidate_paths[0] in AMOUNT_FIELDS
            else None
        )
        summary_candidates = column.candidates if column is not None else ()
        generic_column = (
            table_column(anchor, observations)
            if (
                form_row is None
                and not inline_value
                and column is None
                and not any(p in AMOUNT_FIELDS for p in paths)
            )
            else None
        )
        column_candidates = generic_column.candidates if generic_column is not None else ()
        table_header = (
            form_row is None
            and self._is_amount_table_header(anchor, observations)
            and any(path.startswith("invoice_total_") for path in label.candidate_paths)
        )
        summary_selected = (
            form_row is None
            and selected is not None
            and len(label.candidate_paths) == 1
            and label.candidate_paths[0].startswith("invoice_total_")
            and self._summary_value_observation(
                anchor,
                observations,
                label.candidate_paths[0],
                definitions,
            )
            is selected
            and (table_header or label.candidate_paths[0] == "invoice_total_tax_price")
            and not _UPPERCASE_TOTAL_HEADER.fullmatch(
                normalize_ocr_text(anchor.observed_text).strip()
            )
        )
        if inline_value and evidence.current_value_box is not None:
            candidates.extend(
                FieldValueAssociation(
                    path,
                    evidence.current_value_box,
                    inline_value,
                    scope,
                    "inline",
                    1.0,
                    ("explicit_label",),
                )
                for path in paths
                if self._infer_observed_type(inline_value, (path,), definitions) is not None
            )
        else:
            for item in observations:
                box = self._integer_box(item.bounding_box)
                if box is None or item is anchor or self._source_scope(item) != scope:
                    continue
                if table_header and not (
                    item in summary_candidates or summary_selected and item is selected
                ):
                    continue
                if generic_column is not None and item not in column_candidates:
                    continue
                if (
                    section_title(item)
                    or self._match_label(item.observed_text, definitions) is not None
                    or self._unknown_label(item.observed_text) is not None
                    or _HEADER_QUALIFIER.fullmatch(normalize_ocr_text(item.observed_text))
                ):
                    continue
                if form_row is not None and item not in form_candidates:
                    continue
                if not (
                    item in form_candidates
                    or item in column_candidates
                    or item in summary_candidates
                    or summary_selected
                    and item is selected
                    or self._is_local_value_candidate(anchor, item, observations, definitions)
                ):
                    continue
                for path in paths:
                    if self._infer_observed_type(item.observed_text, (path,), definitions) is None:
                        continue
                    distance = (
                        self._box_distance(anchor.bounding_box, item.bounding_box)
                        if anchor.bounding_box is not None and item.bounding_box is not None
                        else math.inf
                    )
                    height = (
                        max(1.0, anchor.bounding_box[3] - anchor.bounding_box[1])
                        if anchor.bounding_box is not None
                        else 1.0
                    )
                    same_line = (
                        anchor.bounding_box is not None
                        and item.bounding_box is not None
                        and self._same_line(anchor.bounding_box, item.bounding_box)
                    )
                    candidates.append(
                        FieldValueAssociation(
                            path,
                            box,
                            item.observed_text.strip(),
                            scope,
                            "summary"
                            if item in summary_candidates or item is selected and summary_selected
                            else "adjacent",
                            (1.0 if same_line else 0.5) / (1.0 + distance / height),
                            ("current_label_value_candidate",),
                        )
                    )
        candidates.sort(
            key=lambda item: (
                -item.ranking_score,
                item.field_path,
                item.value_box,
                item.value_text,
            )
        )
        reasons: set[str] = set()
        structure = form_row or column or generic_column
        if column is not None and column.summary_rows != 1:
            reasons.add("ocr_comparison.summary_row_not_unique")
        if len(candidates) > 24:
            reasons.add("ocr_comparison.association_candidates_truncated")
        if not evidence.current_value_unique:
            reasons.add("ocr_comparison.value_position_unresolved")
        if len(label.candidate_paths) != 1:
            reasons.add("ocr_comparison.field_assignment_ambiguous")
        selected_candidates = tuple(
            item
            for item in candidates
            if item.value_box == evidence.current_value_box
            and item.value_text == evidence.current_value_text
            and item.field_path in label.candidate_paths
        )
        if len(selected_candidates) != 1:
            reasons.add("ocr_comparison.selected_association_unverified")
        elif selected_candidates[0].relation != "summary":
            alternatives = tuple(
                item
                for item in candidates
                if item.field_path == selected_candidates[0].field_path
                and item.value_box != selected_candidates[0].value_box
            )
            if alternatives and (
                selected_candidates[0].ranking_score
                - max(item.ranking_score for item in alternatives)
                < self._binding_service.minimum_candidate_margin
            ):
                reasons.add("ocr_comparison.value_candidate_margin_insufficient")
        role_support: tuple[str, ...] = ()
        role_conflicts: tuple[str, ...] = ()
        region = (
            party_region(anchor, observations)
            if any(path in {"buyer_name", "seller_name", "company_name"} for path in paths)
            else None
        )
        if (
            region is None
            and form_row is not None
            and (
                explicit_party_label(anchor) in label.candidate_paths
                or not any(path in {"buyer_name", "seller_name", "company_name"} for path in paths)
            )
        ):
            region = form_row.region
        region_verified = (
            region is not None
            and len(region.anchors) <= 24
            and evidence.current_value_box is not None
            and region.box[0] <= evidence.current_value_box[0]
            and region.box[1] <= evidence.current_value_box[1]
            and evidence.current_value_box[2] <= region.box[2]
            and evidence.current_value_box[3] <= region.box[3]
        )
        if region_verified and region is not None:
            region_titles = tuple(
                item
                for item in observations
                if role_title(item) == region.kind and reference(item) in region.anchors
            )
            region_context = tuple(
                self._context_observation(anchor, item) for item in region_titles
            )
            evidence = replace(
                evidence,
                nearby_text=tuple(
                    dict.fromkeys(
                        (
                            *(item.observed_text.strip() for item in region_titles),
                            *evidence.nearby_text,
                        )
                    )
                )[:8],
                context_observations=tuple(
                    dict.fromkeys(
                        (
                            *region_context,
                            *evidence.context_observations,
                        )
                    )
                )[:8],
            )
        if len(label.candidate_paths) == 1:
            path = label.candidate_paths[0]
            if path in {"buyer_name", "seller_name", "company_name"}:
                # 角色只读取当前标签，不从公司字符串或印章推断。
                text = compact_field_label(label.label_text)
                roles = {
                    "buyer_name": ("购方", "购买方", "买方", "受票方"),
                    "seller_name": ("销货方", "销售方", "销方", "卖方", "开票方"),
                    "company_name": ("公司名称",),
                }
                role_support = (path,) if any(word in text for word in roles[path]) else ()
                conflicts = set(
                    other
                    for other, words in roles.items()
                    if other != path and any(word in text for word in words)
                )
                if region_verified and region is not None and region.kind in roles:
                    if region.kind == path:
                        role_support = (path,)
                    else:
                        conflicts.add(region.kind)
                regions: list[tuple[float, str]] = []
                for item in observations:
                    if item is anchor or self._source_scope(item) != scope:
                        continue
                    if anchor.bounding_box is None or item.bounding_box is None:
                        continue
                    marker = compact_field_label(item.observed_text)
                    if not (
                        item.bounding_box[3] <= anchor.bounding_box[1]
                        or (
                            item.bounding_box[2] <= anchor.bounding_box[0]
                            and self._same_line(anchor.bounding_box, item.bounding_box)
                        )
                    ):
                        continue
                    for role in ("buyer_name", "seller_name"):
                        if marker in {
                            word + suffix for word in roles[role] for suffix in ("", "信息")
                        }:
                            regions.append(
                                (
                                    self._box_distance(anchor.bounding_box, item.bounding_box),
                                    role,
                                )
                            )
                if regions and not region_verified:
                    nearest = min(distance for distance, _ in regions)
                    region_roles = {role for distance, role in regions if distance == nearest}
                    if path in {"buyer_name", "seller_name"}:
                        # 最近标题不能证明容器归属，只保留反向角色风险。
                        conflicts.update(region_roles - {path})
                role_conflicts = tuple(sorted(conflicts))
                if not role_support:
                    reasons.add("ocr_comparison.party_assignment_unverified")
                if role_conflicts:
                    reasons.add("ocr_comparison.party_role_conflicting")
        if column is not None:
            region = column.region
            region_verified = (
                summary_selected and len(region.anchors) <= 24 and column.summary_rows == 1
            )
        elif generic_column is not None and region is None:
            region = generic_column.region
            region_verified = len(region.anchors) <= 24
        # 归一化布局评分只描述当前标签和值框的关系；不把别名评分当作来源证明。
        layout_candidates = []
        structure_verified = bool(
            (form_row is not None or column is not None or generic_column is not None)
            and region_verified
            and not role_conflicts
        )
        for candidate in candidates:
            matching = next(
                (
                    item
                    for item in observations
                    if self._source_scope(item) == scope
                    and self._integer_box(item.bounding_box) == candidate.value_box
                    and item.observed_text.strip() == candidate.value_text
                ),
                None,
            )
            if matching is None:
                layout_candidates.append(candidate)
                continue
            competition = sum(
                item.field_path == candidate.field_path and item.value_box != candidate.value_box
                for item in candidates
            )
            metrics = score_layout_association(
                anchor,
                matching,
                observations,
                relation=candidate.relation,
                structure_verified=structure_verified,
                value_type_compatible=True,
                text_matches=(
                    evidence.current_value_text is not None
                    and candidate.value_text == evidence.current_value_text
                ),
                region_verified=region_verified,
                competing_values=competition,
            )
            layout_candidates.append(
                replace(
                    candidate,
                    geometry_score=metrics.geometry_score,
                    text_match_score=metrics.text_match_score,
                    type_compatibility_score=metrics.type_compatibility_score,
                    structure_score=metrics.structure_score,
                    region_score=metrics.region_score,
                    competition_penalty=metrics.competition_penalty,
                    layout_association_score=metrics.layout_association_score,
                    reason_codes=tuple(
                        dict.fromkeys((*candidate.reason_codes, "layout_association.scored"))
                    ),
                )
            )
        candidates = layout_candidates
        review_boxes: dict[str, ReviewOCRBox] = {}
        anchors: dict[str, ReviewOCRBox] = {}
        for item in observations:
            box = self._integer_box(item.bounding_box)
            if box is None or self._source_scope(item) != scope or not item.observed_text.strip():
                continue
            ref = reference(item)
            kind = (
                "text"
                if form_row is not None
                and item is not anchor
                and reference(item) in form_row.region.anchors
                else "label"
                if form_row is not None and item is anchor
                else "role_title"
                if role_title(item)
                else "column_header"
                if header_kind(item)
                else "summary"
                if compact_field_label(item.observed_text) in {"合计", "总计"}
                else "label"
                if item is anchor
                else "text"
            )
            is_anchor = item is anchor or region is not None and ref in region.anchors
            entry = ReviewOCRBox(
                ref,
                item.observed_text.strip(),
                box,
                scope,
                kind,
                bool(is_anchor and region_verified),
            )
            if is_anchor:
                anchors[ref] = entry
            if (
                summary_selected
                and "invoice_total_tax_price" in label.candidate_paths
                and anchor.bounding_box is not None
                and item.bounding_box is not None
                and self._same_line(anchor.bounding_box, item.bounding_box)
                and compact_field_label(item.observed_text) in {"价税合计", "含税合计"}
            ):
                anchors[ref] = replace(entry, kind="label", verified=True)
            if region is None or (
                region.box[0] <= box[0]
                and region.box[1] <= box[1]
                and box[2] <= region.box[2]
                and box[3] <= region.box[3]
            ):
                review_boxes[ref] = entry
        context = compose_semantic_context(
            anchor,
            selected if not inline_value else anchor,
            observations,
            region=region,
            region_verified=region_verified and not role_conflicts,
            parent_labels=tuple(
                ref
                for ref, entry in anchors.items()
                if entry.kind == "label" and entry.verified and ref != reference(anchor)
            ),
        )
        verified_refs = {
            c.ocr_reference or c.reference_id
            for c in context.components
            if c.verified and c.kind != "row_header"
        }
        structural_observations = tuple(
            self._context_observation(anchor, o)
            for o in observations
            if o is not anchor and reference(o) in verified_refs
        )
        structural_conflicts = set(context.reason_codes) & {
            "semantic_context.group_header_competition",
            "semantic_context.summary_competition",
            "semantic_context.repeated_header_boundary",
            "semantic_context.component_limit_exceeded",
        }
        reasons.update(structural_conflicts)
        contextual_candidates = []
        for candidate in candidates[:24]:
            matching = tuple(
                o
                for o in observations
                if self._source_scope(o) == scope
                and self._integer_box(o.bounding_box) == candidate.value_box
                and o.observed_text.strip() == candidate.value_text
            )
            candidate_context = (
                context if candidate.value_box == evidence.current_value_box else None
            )
            if len(matching) == 1:
                inside = (
                    region_verified
                    and region is not None
                    and (
                        region.box[0] <= candidate.value_box[0]
                        and region.box[1] <= candidate.value_box[1]
                        and candidate.value_box[2] <= region.box[2]
                        and candidate.value_box[3] <= region.box[3]
                    )
                )
                candidate_context = compose_semantic_context(
                    anchor,
                    matching[0],
                    observations,
                    region=region,
                    region_verified=bool(inside and not role_conflicts),
                    parent_labels=tuple(
                        ref
                        for ref, entry in anchors.items()
                        if entry.kind == "label" and entry.verified and ref != reference(anchor)
                    ),
                )
            contextual_candidates.append(replace(candidate, semantic_context=candidate_context))
        return replace(
            evidence,
            review_ocr_boxes=tuple(review_boxes.values())[:256],
            structure_anchors=tuple(anchors.values())[:24],
            semantic_context=context,
            context_observations=tuple(
                dict.fromkeys(
                    (
                        *structural_observations,
                        *evidence.context_observations,
                    )
                )
            )[:8],
            association_candidates=tuple(contextual_candidates),
            association_verified=not reasons,
            association_reason_codes=(
                *(tuple(sorted(reasons)) or ("current_association_verified",)),
                *(
                    (f"ocr_comparison.structure:{structure.region.kind}",)
                    if structure is not None
                    else ()
                ),
                *(
                    f"{
                        'current_catalog_label'
                        if self._match_label(anchor.observed_text, definitions) is not None
                        else 'current_schema_semantic_label'
                    }:{path}"
                    for path in label.candidate_paths
                ),
            ),
            role_support=role_support,
            role_conflicts=role_conflicts,
            local_region_box=self._integer_box(region.box) if region is not None else None,
            local_region_anchor_ids=region.anchors[:24] if region is not None else (),
            local_region_verified=region_verified,
            local_region_reason_codes=(
                ("current_amount_column_verified",)
                if column is not None and region_verified
                else ("current_amount_column_unverified",)
                if column is not None
                else ("current_key_value_rows_verified",)
                if form_row is not None and region is form_row.region and region_verified
                else ("current_role_region_verified",)
                if region_verified
                else ("current_role_region_unverified",)
            ),
        )

    @staticmethod
    def _check_association_competition(
        links: list[FieldBindingEvidence],
    ) -> list[FieldBindingEvidence]:
        result: list[FieldBindingEvidence] = []
        for link in links:
            if not link.association_candidates and not link.association_verified:
                result.append(link)
                continue
            decision = link.binding_decision
            selected = decision.selected_canonical_field_path if decision else None
            reasons = set(link.association_reason_codes)
            if selected is not None:
                if selected not in {item.field_path for item in link.association_candidates}:
                    reasons.add("ocr_comparison.field_assignment_unverified")
                for other in links:
                    if other is link or other.page_number != link.page_number:
                        continue
                    other_decision = other.binding_decision
                    other_label_paths = {
                        reason.split(":", 1)[1]
                        for reason in other.association_reason_codes
                        if reason.startswith(
                            ("current_catalog_label:", "current_schema_semantic_label:")
                        )
                    }
                    if not other_label_paths:
                        continue
                    other_selected = (
                        other_decision.selected_canonical_field_path
                        if other_decision is not None
                        and other_decision.status is FieldBindingStatus.ACCEPTED
                        else None
                    )
                    matching = tuple(
                        (left, right)
                        for left in competition_candidates(link)
                        for right in competition_candidates(other)
                        if left.source_scope == right.source_scope
                        and left.field_path == selected
                        and right.field_path in other_label_paths
                        and (other_selected is None or right.field_path == other_selected)
                    )
                    if not matching:
                        continue
                    if (
                        other_selected == selected
                        or (
                            other_selected is None
                            and other.binding_decision is None
                            and selected in other_label_paths
                        )
                        and other.current_value_unique
                        and any(
                            right.field_path == selected
                            and right.value_box == other.current_value_box
                            for _, right in matching
                        )
                    ):
                        common_date = False
                        if (
                            selected in {"invoice_date", "bookkeeping_datetime"}
                            and other_selected == selected
                            and link.association_verified
                            and other.association_verified
                            and link.current_value_text
                            and other.current_value_text
                        ):
                            left_day = parse_current_datetime(link.current_value_text)
                            common_date = left_day is not None and left_day == (
                                parse_current_datetime(other.current_value_text)
                            )
                        if (
                            selected in AMOUNT_FIELDS
                            and other_selected == selected
                            and link.association_verified
                            and other.association_verified
                            and link.current_value_text
                            and other.current_value_text
                        ):
                            left_amount = parse_amount(link.current_value_text)
                            common_date = left_amount is not None and left_amount == parse_amount(
                                other.current_value_text
                            )
                        if not common_date:
                            reasons.add("ocr_comparison.duplicate_field_label")
                    if link.current_value_box is not None and any(
                        right.value_box == link.current_value_box
                        and right.field_path != selected
                        and (
                            other.current_value_box == link.current_value_box
                            or right.ranking_score >= left.ranking_score
                        )
                        for left, right in matching
                        if left.value_box == link.current_value_box
                    ):
                        reasons.add("ocr_comparison.value_box_competition")
            informational = {
                reason
                for reason in reasons
                if reason == "current_association_verified"
                or reason == "field_pattern.input_groups_bounded"
                or reason.startswith(
                    (
                        "current_catalog_label:",
                        "current_schema_semantic_label:",
                        "ocr_comparison.structure:",
                    )
                )
            }
            failures = reasons - informational
            verified = link.association_verified and not failures
            if not verified:
                reasons.discard("current_association_verified")
            result.append(
                replace(
                    link,
                    association_verified=verified,
                    association_reason_codes=tuple(sorted(reasons)),
                )
            )
        return result

    @staticmethod
    def _unknown_label(text: str) -> _LabelMatch | None:
        normalized = normalize_ocr_text(text).strip()
        match = _UNKNOWN_LABEL_LINE.fullmatch(normalized)
        if match is not None:
            label, inline_value = match.group(1).strip(), match.group(2).strip()
        else:
            label, inline_value = normalized, ""
            if not (2 <= len(label) <= 8 and label.endswith(_UNKNOWN_LABEL_SUFFIXES)):
                return None
        if (
            not label
            or any(char.isdigit() for char in label)
            or not any("\u4e00" <= char <= "\u9fff" for char in label)
        ):
            return None
        return _LabelMatch(label, inline_value or None, ())

    def _uncertain_binding_observations(
        self,
        *,
        observation: RawOCRObservation,
        label: _LabelMatch,
        inline_value: str | None,
        value_observation: RawOCRObservation | None,
        definitions: Sequence[FieldSemanticDefinition],
        candidate_paths: tuple[str, ...],
        binding_status: FieldBindingStatus,
        reason_codes: tuple[str, ...],
    ) -> tuple[OCRFieldObservation, ...]:
        """Keep bounded reviewer candidates without claiming a canonical binding."""

        definition_by_path = {item.canonical_field_path: item for item in definitions}
        observations: list[OCRFieldObservation] = []
        for field_path in sorted(set(candidate_paths)):
            definition = definition_by_path.get(field_path)
            if definition is None:
                continue
            selected_observation, value = self._select_value(
                observation,
                inline_value,
                value_observation,
                definition,
            )
            anomalies = ["ocr_field_binding_unresolved"]
            if value is None:
                anomalies.append("ocr_value_unresolved")
            observations.append(
                OCRFieldObservation(
                    field_path=field_path,
                    page_number=selected_observation.page_number,
                    candidate_values=(value,) if value is not None else (),
                    source_id=selected_observation.source_id,
                    provider_name=selected_observation.provider_name,
                    provider_version=selected_observation.provider_version,
                    model_version=selected_observation.model_version,
                    observed_text=selected_observation.observed_text,
                    normalized_text=normalize_ocr_text(selected_observation.observed_text),
                    bounding_box=selected_observation.bounding_box,
                    provider_score=selected_observation.provider_score,
                    source_reference=selected_observation.source_reference,
                    anomalies=tuple(anomalies),
                    candidate_field_paths=tuple(sorted(set(candidate_paths))),
                    binding_status=binding_status,
                    binding_reason_codes=tuple(sorted(set(reason_codes))),
                )
            )
        return tuple(observations)

    def _compare_paths(
        self,
        *,
        vision: Mapping[str, tuple[str, ...]],
        observations: tuple[OCRFieldObservation, ...],
        definitions: Mapping[str, FieldSemanticDefinition],
        unresolved: Mapping[str, set[str]],
        unavailable: bool,
        partial_unavailable: bool,
        provider_anomalies: tuple[str, ...],
        visual_unresolved: frozenset[str] | None = None,
    ) -> tuple[OCRVisionComparison, ...]:
        by_path: dict[str, list[OCRFieldObservation]] = {}
        for observation in observations:
            if (
                observation.field_path in definitions
                and observation.binding_status is FieldBindingStatus.ACCEPTED
            ):
                by_path.setdefault(observation.field_path, []).append(observation)
        paths = sorted(set(vision) | set(by_path) | set(unresolved))
        comparisons: list[OCRVisionComparison] = []
        for field_path in paths:
            vision_values = vision.get(field_path, ())
            ocr_items = tuple(by_path.get(field_path, ()))
            ocr_values = self._unique_text(
                value for item in ocr_items for value in item.candidate_values
            )
            reasons = set(unresolved.get(field_path, set()))
            reasons.update(provider_anomalies)
            if partial_unavailable:
                reasons.add("ocr_comparison.provider_partial_unavailable")
            if field_path in unresolved:
                outcome = OCRComparisonOutcome.UNRESOLVED
                reasons.add("ocr_comparison.field_binding_unresolved")
                # OCR自身的绑定未决只保留候选；视觉字段歧义和已确认异值仍需审核。
                review_required = visual_unresolved is None or field_path in visual_unresolved
                supporting: tuple[str, ...] = ()
                conflicting: tuple[str, ...] = ()
                # 绑定未决不能掩盖已接受OCR与Vision之间的实际异值。
                if vision_values and ocr_values:
                    compared, support, conflict, value_reasons = self._compare_values(
                        field_path,
                        vision_values,
                        ocr_items,
                        definitions[field_path],
                    )
                    if compared is OCRComparisonOutcome.CONFLICTING:
                        outcome, supporting, conflicting = compared, support, conflict
                        review_required = True
                        reasons.update(value_reasons)
                if not review_required:
                    outcome = (
                        OCRComparisonOutcome.VISION_ONLY if vision_values
                        else OCRComparisonOutcome.UNAVAILABLE
                    )
                    reasons.add("ocr_comparison.auxiliary_binding_unresolved")
            elif unavailable and not ocr_values:
                outcome = OCRComparisonOutcome.UNAVAILABLE
                reasons.update(
                    {
                        "ocr_comparison.ocr_unavailable",
                        "ocr_comparison.safe_degradation",
                    }
                )
                review_required = False
                supporting = ()
                conflicting = ()
            elif vision_values and not ocr_values:
                outcome = OCRComparisonOutcome.VISION_ONLY
                reasons.add("ocr_comparison.vision_only")
                # 视觉结果具有更高权重。缺少OCR辅助本身不阻断，
                # 除非视觉侧已存在字段级冲突或不可读证据。
                review_required = False
                supporting = (EvidenceSource.VISUAL.value,)
                conflicting = ()
            elif ocr_values and not vision_values:
                outcome = OCRComparisonOutcome.OCR_ONLY
                reasons.update(
                    {
                        "ocr_comparison.ocr_only",
                        "ocr_comparison.automatic_fill_forbidden",
                    }
                )
                review_required = True
                supporting = self._source_keys(ocr_items)
                conflicting = ()
            else:
                outcome, supporting, conflicting, comparison_reasons = self._compare_values(
                    field_path,
                    vision_values,
                    ocr_items,
                    definitions[field_path],
                )
                reasons.update(comparison_reasons)
                review_required = outcome in {
                    OCRComparisonOutcome.CONFLICTING,
                    OCRComparisonOutcome.UNRESOLVED,
                }
            comparisons.append(
                OCRVisionComparison(
                    canonical_field_path=field_path,
                    vision_candidates=vision_values,
                    ocr_candidates=ocr_values,
                    supporting_sources=supporting,
                    conflicting_sources=conflicting,
                    outcome=outcome,
                    reason_codes=tuple(sorted(reasons)),
                    review_required=review_required,
                )
            )
        return tuple(comparisons)

    def _compare_values(
        self,
        field_path: str,
        vision_values: tuple[str, ...],
        ocr_items: tuple[OCRFieldObservation, ...],
        definition: FieldSemanticDefinition,
    ) -> tuple[
        OCRComparisonOutcome,
        tuple[str, ...],
        tuple[str, ...],
        tuple[str, ...],
    ]:
        kind = self._value_kind(field_path, definition.value_type)
        if kind is _ValueKind.AMOUNT:
            raw_values = (
                *vision_values,
                *(value for item in ocr_items for value in item.candidate_values),
            )
            if any(
                re.search(r"[零一二三四五六七八九壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]", value)
                for value in raw_values
            ):
                amounts = {
                    amount for value in raw_values if (amount := parse_amount(value)) is not None
                }
                if len(amounts) > 1:
                    return (
                        OCRComparisonOutcome.CONFLICTING,
                        (),
                        tuple(sorted({EvidenceSource.VISUAL.value, *self._source_keys(ocr_items)})),
                        (
                            "ocr_comparison.amount_representation_conflict",
                            "ocr_comparison.source_conflict",
                        ),
                    )
        normalized_vision = tuple(
            self._normalize_comparable(value, kind) for value in vision_values
        )
        valid_vision = tuple(value for value in normalized_vision if value is not None)
        if not valid_vision or len(set(valid_vision)) > 1:
            return (
                OCRComparisonOutcome.UNRESOLVED,
                (),
                (),
                ("ocr_comparison.vision_candidates_unresolved",),
            )
        matched: set[str] = set()
        mismatched: set[str] = set()
        normalization_failed = False
        for item in ocr_items:
            source = self._source_key(item)
            for candidate in item.candidate_values:
                normalized = self._normalize_comparable(candidate, kind)
                if normalized is None:
                    normalization_failed = True
                elif any(self._equivalent(expected, normalized, kind) for expected in valid_vision):
                    matched.add(source)
                else:
                    mismatched.add(source)
        if normalization_failed:
            return (
                OCRComparisonOutcome.UNRESOLVED,
                tuple(sorted(matched)),
                tuple(sorted(mismatched)),
                ("ocr_comparison.value_normalization_unresolved",),
            )
        if mismatched:
            return (
                OCRComparisonOutcome.CONFLICTING,
                tuple(sorted({EvidenceSource.VISUAL.value, *matched})),
                tuple(sorted({EvidenceSource.VISUAL.value, *mismatched})),
                (
                    "ocr_comparison.source_conflict",
                    "ocr_comparison.majority_vote_forbidden",
                ),
            )
        if matched:
            return (
                OCRComparisonOutcome.CORROBORATED,
                tuple(sorted({EvidenceSource.VISUAL.value, *matched})),
                (),
                (
                    "ocr_comparison.corroborated",
                    "ocr_comparison.positive_validation_only",
                ),
            )
        return (
            OCRComparisonOutcome.UNRESOLVED,
            (),
            (),
            ("ocr_comparison.insufficient_comparable_evidence",),
        )

    def _vision_candidates(
        self,
        result: ExtractionResult[InvoiceT],
        definitions: Mapping[str, FieldSemanticDefinition],
    ) -> dict[str, tuple[str, ...]]:
        inspection = self._schema_inspector.inspect(result.invoice)
        candidates: dict[str, list[str]] = {}
        for field_path, value in inspection.json_values.items():
            if field_path in definitions and value is not None:
                candidates.setdefault(field_path, []).append(self._json_text(value))
        for evidence in result.field_evidence:
            if evidence.field_path in definitions:
                candidates.setdefault(evidence.field_path, []).extend(evidence.candidate_values)
        return {
            path: self._unique_text(values) for path, values in sorted(candidates.items()) if values
        }

    def _unscoped_vision_candidates(
        self,
        result: ExtractionResult[InvoiceT],
    ) -> dict[str, tuple[str, ...]]:
        inspection = self._schema_inspector.inspect(result.invoice)
        candidates: dict[str, list[str]] = {}
        for field_path, value in inspection.json_values.items():
            if self._policy.covers(field_path) and value is not None:
                candidates.setdefault(field_path, []).append(self._json_text(value))
        for evidence in result.field_evidence:
            if self._policy.covers(evidence.field_path):
                candidates.setdefault(evidence.field_path, []).extend(evidence.candidate_values)
        return {
            path: self._unique_text(values) for path, values in sorted(candidates.items()) if values
        }

    def _match_label(
        self,
        text: str,
        definitions: Sequence[FieldSemanticDefinition],
    ) -> _LabelMatch | None:
        normalized = normalize_ocr_text(text)
        parts = _LABEL_SEPARATOR.split(normalized, maxsplit=1)
        label_text = parts[0].strip()
        inline_value = parts[1].strip() if len(parts) == 2 and parts[1].strip() else None
        if is_non_target_contact_label(text):
            return None
        summary = _SUMMARY_CURRENCY_HEADER.fullmatch(label_text)
        if summary is not None or label_text in {"金额", "税额"}:
            summary_label = summary.group(1) if summary is not None else label_text
            expected_path = {
                "金额": "invoice_total_amount",
                "税额": "invoice_total_tax_amount",
            }[summary_label]
            matches = tuple(
                item.canonical_field_path
                for item in definitions
                if item.canonical_field_path == expected_path and item.display_name == summary_label
            )
            return _LabelMatch(summary_label, inline_value, matches) if len(matches) == 1 else None
        if _LOWERCASE_TOTAL_HEADER.fullmatch(label_text) or _UPPERCASE_TOTAL_HEADER.fullmatch(
            label_text
        ):
            matches = tuple(
                item.canonical_field_path
                for item in definitions
                if item.canonical_field_path == "invoice_total_tax_price"
                and item.display_name == "价税合计"
            )
            return _LabelMatch("价税合计", inline_value, matches) if len(matches) == 1 else None
        normalized_label = normalize_field_label(label_text)
        labels_by_text: dict[str, set[str]] = {}
        for definition in definitions:
            for candidate in self._definition_label_texts(definition):
                labels_by_text.setdefault(candidate, set()).add(definition.canonical_field_path)
        matched_paths = tuple(sorted(labels_by_text.get(normalized_label, set())))
        if not matched_paths:
            plain_label = _LABEL_QUALIFIER.sub("", normalized).strip()
            if plain_label != normalized:
                plain_paths = labels_by_text.get(normalize_field_label(plain_label), set())
                if plain_paths:
                    label_text = plain_label
                    inline_value = None
                    matched_paths = tuple(sorted(plain_paths))
        if not matched_paths:
            compact_label = compact_field_label(normalized_label)
            matched_paths = tuple(
                sorted(
                    {
                        path
                        for label, paths in labels_by_text.items()
                        if compact_field_label(label) == compact_label
                        for path in paths
                    }
                )
            )
        if not matched_paths:
            matched_paths = tuple(
                sorted(
                    {
                        definition.canonical_field_path
                        for definition in definitions
                        for candidate in self._definition_label_texts(definition)
                        if field_label_matches(
                            definition.canonical_field_path, normalized_label, candidate
                        )
                    }
                )
            )
        if not matched_paths and len(parts) == 1:
            prefix_matches = tuple(
                sorted(
                    (candidate, paths)
                    for candidate, paths in labels_by_text.items()
                    if normalized_label.startswith(f"{candidate} ")
                )
            )
            if prefix_matches:
                longest = max(len(candidate) for candidate, _ in prefix_matches)
                selected = tuple(
                    (candidate, paths)
                    for candidate, paths in prefix_matches
                    if len(candidate) == longest
                )
                split = self._split_label_prefix(normalized, selected[0][0])
                if split is None:
                    return None
                label_text, inline_value = split
                matched_paths = tuple(sorted({path for _, paths in selected for path in paths}))
        if not matched_paths:
            return None
        return _LabelMatch(label_text, inline_value, matched_paths)

    @staticmethod
    def _split_label_prefix(
        text: str,
        normalized_label: str,
    ) -> tuple[str, str | None] | None:
        """Split a label prefix without using normalized character counts as offsets."""

        end = next(
            (
                index
                for index in range(1, len(text) + 1)
                if normalize_field_label(text[:index]) == normalized_label
            ),
            None,
        )
        if end is None:
            return None
        label_text = text[:end].strip()
        suffix = text[end:].strip()
        if not suffix:
            return label_text, None
        separated = bool(re.match(r"\s*[:：=]", text[end:]))
        if not separated:
            kind = classify_label_suffix(suffix).kind
            if kind == "qualifier" and re.fullmatch(r"[A-Za-z .\-/]+", suffix):
                # 英文业务限定不能借前缀命中丢失语义；完整批准标签由上游精确匹配处理。
                return None
            if kind in {"qualifier", "description"}:
                return label_text, None
            if kind == "ambiguous":
                return None
        inline_value = text[end:].lstrip(" \t:;=").strip() or None
        return label_text, inline_value

    @staticmethod
    def _definition_label_texts(definition: FieldSemanticDefinition) -> frozenset[str]:
        return frozenset(
            normalize_field_label(value)
            for value in (
                definition.display_name,
                *(alias.alias_text for alias in definition.aliases if alias.eligible_for_binding),
            )
            if normalize_field_label(value)
        )

    def _binding_evidence(
        self,
        *,
        document_id: str,
        observation: RawOCRObservation,
        label: _LabelMatch,
        nearby: tuple[RawOCRObservation, ...],
        provisional_value: str | None,
        value_observation: RawOCRObservation | None,
        inline_value: str | None,
        definitions: Sequence[FieldSemanticDefinition],
    ) -> FieldBindingEvidence:
        digest = ocr_binding_evidence_id(document_id, observation)
        contexts = tuple(self._context_observation(observation, item) for item in nearby)
        unique_contexts = tuple(
            dict.fromkeys((item.normalized_text, item.relation, item.distance) for item in contexts)
        )
        context_by_key = {
            (item.normalized_text, item.relation, item.distance): item for item in contexts
        }
        return FieldBindingEvidence(
            evidence_id=digest,
            document_id=document_id,
            page_number=observation.page_number,
            image_reference=observation.source_reference or f"ocr:{digest}",
            observed_label=label.label_text,
            normalized_label=normalize_field_label(label.label_text),
            nearby_text=self._unique_text(item.observed_text for item in nearby),
            observed_value_type=self._infer_observed_type(
                provisional_value,
                label.candidate_paths,
                definitions,
            ),
            bounding_box=self._integer_box(observation.bounding_box),
            current_value_text=(
                provisional_value
                if observation.bounding_box is not None
                and len(label.candidate_paths) == 1
                and self._infer_observed_type(
                    provisional_value,
                    label.candidate_paths,
                    definitions,
                )
                is not None
                else None
            ),
            current_value_box=self._integer_box(
                value_observation.bounding_box
                if value_observation is not None
                else observation.bounding_box
                if inline_value
                else None
            ),
            current_value_source=(
                "ocr:inline"
                if inline_value
                else "ocr:adjacent"
                if value_observation is not None
                else None
            ),
            current_value_unique=(
                observation.bounding_box is not None
                and len(label.candidate_paths) == 1
                and self._infer_observed_type(
                    provisional_value,
                    label.candidate_paths,
                    definitions,
                )
                is not None
                and (inline_value is not None or value_observation is not None)
            ),
            context_observations=tuple(context_by_key[key] for key in unique_contexts),
            candidate_field_paths=label.candidate_paths,
        )

    def _nearby_observations(
        self,
        anchor: RawOCRObservation,
        observations: Sequence[RawOCRObservation],
    ) -> tuple[RawOCRObservation, ...]:
        scoped = (
            item
            for item in observations
            if item is not anchor
            and bool(item.observed_text.strip())
            and bool(normalize_field_label(item.observed_text))
            and item.page_number == anchor.page_number
            and item.provider_name == anchor.provider_name
            and item.provider_version == anchor.provider_version
            and item.model_version == anchor.model_version
            and item.source_id == anchor.source_id
            and item.source_reference == anchor.source_reference
        )
        return tuple(
            sorted(scoped, key=lambda item: self._spatial_key(anchor, item))[
                : self._policy.max_context_observations
            ]
        )

    def _nearest_value_observation(
        self,
        anchor: RawOCRObservation,
        nearby: Sequence[RawOCRObservation],
        observations: Sequence[RawOCRObservation],
        definitions: Sequence[FieldSemanticDefinition],
        candidate_paths: tuple[str, ...],
    ) -> RawOCRObservation | None:
        form_row = key_value_row(anchor, tuple(observations))
        if form_row is not None:
            eligible = tuple(
                item
                for item in form_row.candidates
                if self._infer_observed_type(
                    item.observed_text,
                    candidate_paths,
                    definitions,
                )
                is not None
                and self._match_label(item.observed_text, definitions) is None
                and self._unknown_label(item.observed_text) is None
            )
            return eligible[0] if len(eligible) == 1 else None
        if len(candidate_paths) == 1 and candidate_paths[0] in {
            "invoice_total_amount",
            "invoice_total_tax_amount",
            "invoice_total_tax_price",
        }:
            if (
                self._is_amount_table_header(anchor, observations)
                or candidate_paths[0] == "invoice_total_tax_price"
                and not _UPPERCASE_TOTAL_HEADER.fullmatch(
                    normalize_ocr_text(anchor.observed_text).strip()
                )
                and any(
                    self._source_scope(item) == self._source_scope(anchor)
                    and normalize_ocr_text(item.observed_text).strip() in {"(小写)", "小写"}
                    and anchor.bounding_box is not None
                    and item.bounding_box is not None
                    and self._same_line(anchor.bounding_box, item.bounding_box)
                    for item in observations
                )
            ):
                return self._summary_value_observation(
                    anchor,
                    observations,
                    candidate_paths[0],
                    definitions,
                )
        generic_column = table_column(anchor, tuple(observations))
        if generic_column is not None and not any(p in AMOUNT_FIELDS for p in candidate_paths):
            eligible = tuple(
                o
                for o in generic_column.candidates
                if self._infer_observed_type(o.observed_text, candidate_paths, definitions)
                is not None
                and self._match_label(o.observed_text, definitions) is None
                and self._unknown_label(o.observed_text) is None
            )
            return eligible[0] if len(eligible) == 1 else None
        nearby = self._nearby_observations(anchor, observations)
        candidate = next(
            (
                item
                for item in nearby
                if item.bounding_box is not None
                if not _HEADER_QUALIFIER.fullmatch(normalize_ocr_text(item.observed_text).strip())
                if not section_title(item)
                if len(candidate_paths) != 1
                or self._infer_observed_type(
                    item.observed_text,
                    candidate_paths,
                    definitions,
                )
                is not None
                if self._match_label(item.observed_text, definitions) is None
                and self._unknown_label(item.observed_text) is None
                and self._is_local_value_candidate(anchor, item, observations, definitions)
            ),
            None,
        )
        if candidate is None or anchor.bounding_box is None:
            return None
        distance = self._spatial_key(anchor, candidate)[:2]
        for other in observations:
            if other is anchor or other is candidate:
                continue
            if (
                other.page_number != anchor.page_number
                or other.provider_name != anchor.provider_name
                or other.provider_version != anchor.provider_version
                or other.model_version != anchor.model_version
                or other.source_id != anchor.source_id
                or other.source_reference != anchor.source_reference
            ):
                continue
            if _HEADER_QUALIFIER.fullmatch(normalize_ocr_text(other.observed_text).strip()):
                continue
            if (
                self._match_label(other.observed_text, definitions) is None
                and self._unknown_label(other.observed_text) is None
            ):
                if (
                    self._is_local_value_candidate(anchor, other, observations, definitions)
                    and self._spatial_key(anchor, other)[:2] <= distance
                ):
                    return None
                continue
            if (
                self._is_local_value_candidate(other, candidate, observations, definitions)
                and self._spatial_key(other, candidate)[:2] <= distance
            ):
                return None
        return candidate

    def _is_amount_table_header(
        self,
        anchor: RawOCRObservation,
        observations: Sequence[RawOCRObservation],
    ) -> bool:
        if amount_column(anchor, tuple(observations)) is not None:
            return True
        text = normalize_ocr_text(anchor.observed_text).strip()
        if "(不含税)" in text:
            return True
        monetary_headers = 0
        for other in observations:
            if self._source_scope(other) != self._source_scope(anchor):
                continue
            text = compact_field_label(other.observed_text)
            if (
                other is anchor
                or anchor.bounding_box is None
                or other.bounding_box is None
                or not self._same_line(anchor.bounding_box, other.bounding_box)
            ):
                continue
            if text in {"单价", "数量", "税率"}:
                return True
            if text in {"金额", "税额"}:
                monetary_headers += 1
        return monetary_headers > 0 and any(
            self._source_scope(item) == self._source_scope(anchor)
            and compact_field_label(item.observed_text) in {"合计", "合"}
            and anchor.bounding_box is not None
            and item.bounding_box is not None
            and item.bounding_box[1] > anchor.bounding_box[3]
            for item in observations
        )

    def _summary_value_observation(
        self,
        anchor: RawOCRObservation,
        observations: Sequence[RawOCRObservation],
        field_path: str,
        definitions: Sequence[FieldSemanticDefinition],
    ) -> RawOCRObservation | None:
        if anchor.bounding_box is None:
            return None
        column = amount_column(anchor, tuple(observations))
        if column is not None and field_path in AMOUNT_FIELDS:
            return (
                column.candidates[0]
                if column.summary_rows == 1 and len(column.candidates) == 1
                else None
            )
        same_source = tuple(
            (item, box)
            for item in observations
            if (box := item.bounding_box) is not None
            and item.page_number == anchor.page_number
            and item.provider_name == anchor.provider_name
            and item.provider_version == anchor.provider_version
            and item.model_version == anchor.model_version
            and item.source_id == anchor.source_id
            and item.source_reference == anchor.source_reference
        )
        if field_path == "invoice_total_tax_price":
            markers = tuple(
                (item, box)
                for item, box in same_source
                if normalize_ocr_text(item.observed_text).strip() in {"(小写)", "小写"}
                and self._same_line(anchor.bounding_box, box)
            )
            if len(markers) != 1:
                _LOGGER.info(
                    "ocr_summary_value_unresolved",
                    extra={
                        "field_path": field_path,
                        "page_number": anchor.page_number,
                        "summary_reason_code": "summary_marker_not_unique",
                        "marker_count": len(markers),
                    },
                )
                return None
            _, marker_box = markers[0]
            values = tuple(
                item
                for item, box in same_source
                if box[0] >= marker_box[2]
                and self._same_line(marker_box, box)
                and self._infer_observed_type(item.observed_text, (field_path,), definitions)
            )
        else:
            normalized_anchor = normalize_ocr_text(anchor.observed_text)
            if not (
                _LABEL_QUALIFIER.search(normalized_anchor)
                or _SUMMARY_CURRENCY_HEADER.fullmatch(normalized_anchor)
                or normalized_anchor.strip() in {"金额", "税额"}
            ):
                return None
            markers = tuple(
                (item, box)
                for item, box in same_source
                if (
                    normalize_ocr_text(item.observed_text).strip() == "合计"
                    or (
                        normalize_ocr_text(item.observed_text).strip() == "合"
                        and any(
                            normalize_ocr_text(other.observed_text).strip() == "计"
                            and self._same_line(box, other_box)
                            and 0 <= other_box[0] - box[2] <= 30
                            for other, other_box in same_source
                        )
                    )
                )
            )
            if len(markers) != 1:
                _LOGGER.info(
                    "ocr_summary_value_unresolved",
                    extra={
                        "field_path": field_path,
                        "page_number": anchor.page_number,
                        "summary_reason_code": "summary_marker_not_unique",
                        "marker_count": len(markers),
                    },
                )
                return None
            _, marker_box = markers[0]
            row_values = tuple(
                (item, box)
                for item, box in same_source
                if box[1] > anchor.bounding_box[3]
                and self._same_line(marker_box, box)
                and self._infer_observed_type(item.observed_text, (field_path,), definitions)
            )
            values = tuple(
                item
                for item, box in row_values
                if min(anchor.bounding_box[2], box[2]) > max(anchor.bounding_box[0], box[0])
            )
            if len(values) != 1:
                _LOGGER.info(
                    "ocr_summary_value_unresolved",
                    extra={
                        "field_path": field_path,
                        "page_number": anchor.page_number,
                        "summary_reason_code": "summary_value_not_unique",
                        "marker_count": len(markers),
                        "row_value_count": len(row_values),
                        "column_value_count": len(values),
                    },
                )
        return values[0] if len(values) == 1 else None

    def _select_value(
        self,
        anchor: RawOCRObservation,
        inline_value: str | None,
        value_observation: RawOCRObservation | None,
        definition: FieldSemanticDefinition,
    ) -> tuple[RawOCRObservation, str | None]:
        kind = self._value_kind(definition.canonical_field_path, definition.value_type)
        if inline_value is not None and self._normalize_comparable(inline_value, kind) is not None:
            return anchor, inline_value
        if (
            kind is _ValueKind.DATETIME
            and inline_value is not None
            and _normalize_date(inline_value) is not None
        ):
            return anchor, inline_value
        if (
            value_observation is not None
            and self._normalize_comparable(
                value_observation.observed_text,
                kind,
            )
            is not None
        ):
            return value_observation, value_observation.observed_text.strip()
        if (
            kind is _ValueKind.DATETIME
            and value_observation is not None
            and _normalize_date(value_observation.observed_text) is not None
        ):
            return value_observation, value_observation.observed_text.strip()
        return anchor, None

    @classmethod
    def _visual_unresolved_paths(
        cls,
        evidence: Sequence[FieldBindingEvidence],
        definitions: Mapping[str, FieldSemanticDefinition],
        observations: Sequence[OCRFieldObservation],
        raw_observations: tuple[RawOCRObservation, ...],
    ) -> frozenset[str]:
        # 新旧OCR观察均可复算身份，避免把辅助标签歧义当成视觉模型自身歧义。
        visual_links = tuple(
            item for item in evidence
            if not (item.current_value_source or "").startswith("ocr:")
            and item.evidence_id not in {
                ocr_binding_evidence_id(item.document_id, observation)
                for observation in raw_observations
            }
        )
        unresolved: dict[str, set[str]] = {}
        cls._merge_visual_binding_uncertainty(
            visual_links, definitions, unresolved,
            observations=observations, raw_observations=raw_observations,
        )
        return frozenset(unresolved)

    @classmethod
    def _merge_visual_binding_uncertainty(
        cls,
        evidence: Sequence[FieldBindingEvidence],
        definitions: Mapping[str, FieldSemanticDefinition],
        unresolved: dict[str, set[str]],
        *,
        observations: Sequence[OCRFieldObservation] = (),
        raw_observations: tuple[RawOCRObservation, ...] = (),
    ) -> tuple[tuple[str, str, str], ...]:
        disambiguation: list[tuple[str, str, str]] = []
        for item in evidence:
            decision = item.binding_decision
            paths = cls._explicit_label_paths(item.observed_label, definitions)
            if decision is None:
                cls._mark_unresolved(
                    unresolved,
                    paths,
                    ("ocr_comparison.vision_field_binding_unavailable",),
                )
                continue
            if (
                decision.status is FieldBindingStatus.IGNORED
                and "field_binding.current_detail_column_without_total" in decision.reason_codes
            ):
                continue
            if decision.status is FieldBindingStatus.ACCEPTED:
                continue
            if len(paths) == 1:
                from invoice_intelligence.application.services.field_association_contract import (
                    corroborated_label_only_observation,
                    verified_current_candidates,
                )

                owners = [
                    owner
                    for owner in evidence
                    if corroborated_label_only_observation(
                        item,
                        owner,
                        paths[0],
                        raw_observations=raw_observations,
                    )
                    and (
                        item.image_reference == owner.image_reference
                        or item.image_reference
                        == (f"document:{item.document_id}#page={item.page_number}")
                        and len(
                            {
                                o.source_reference
                                for o in observations
                                if o.page_number == item.page_number
                            }
                        )
                        == 1
                    )
                ]
                if len(owners) == 1:
                    owner = owners[0]
                    candidate = verified_current_candidates(owner)[0]
                    supports = [
                        o
                        for o in observations
                        if o.field_path == paths[0]
                        and o.binding_status is FieldBindingStatus.ACCEPTED
                        and not o.anomalies
                        and o.page_number == owner.page_number
                        and o.bounding_box == candidate.value_box
                        and o.candidate_values == (candidate.value_text,)
                        and ocr_source_scope(
                            page_number=o.page_number,
                            provider_name=o.provider_name,
                            provider_version=o.provider_version,
                            model_version=o.model_version,
                            source_id=o.source_id,
                            source_reference=o.source_reference,
                        )
                        == candidate.source_scope
                    ]
                    if len(supports) == 1:
                        disambiguation.append((paths[0], item.evidence_id, owner.evidence_id))
                        continue
            cls._mark_unresolved(
                unresolved,
                paths,
                decision.reason_codes,
            )
        return tuple(disambiguation)

    @staticmethod
    def _with_disambiguation(
        comparisons: tuple[OCRVisionComparison, ...],
        proofs: tuple[tuple[str, str, str], ...],
    ) -> tuple[OCRVisionComparison, ...]:
        """保留双方证据引用；消歧仅影响被证明没有独立值的标签观察。"""
        return tuple(
            replace(
                comparison,
                reason_codes=tuple(
                    dict.fromkeys(
                        (
                            *comparison.reason_codes,
                            *(
                                f"ocr_comparison.label_only_corroborated:{label_id}:{owner_id}"
                                for path, label_id, owner_id in proofs
                                if path == comparison.canonical_field_path
                            ),
                        )
                    )
                ),
            )
            for comparison in comparisons
        )

    @staticmethod
    def _explicit_label_paths(
        label_text: str,
        definitions: Mapping[str, FieldSemanticDefinition],
    ) -> tuple[str, ...]:
        normalized = normalize_field_label(label_text)
        compact = compact_field_label(normalized)
        label_texts = DeterministicMultiSourceOCRComparisonService._definition_label_texts
        return tuple(
            sorted(
                path
                for path, definition in definitions.items()
                if any(
                    normalized == label
                    or compact == compact_field_label(label)
                    or field_label_matches(path, label_text, label)
                    for label in label_texts(definition)
                )
            )
        )

    @staticmethod
    def _mark_unresolved(
        unresolved: dict[str, set[str]],
        paths: Sequence[str],
        reasons: Sequence[str],
    ) -> None:
        for path in sorted(set(paths)):
            unresolved.setdefault(path, set()).update(reasons)

    def _available_observations(
        self,
        results: Sequence[RawOCRResult],
    ) -> tuple[RawOCRObservation, ...]:
        return self._sort_raw(
            observation
            for result in results
            if result.status is OCRProviderStatus.AVAILABLE
            for observation in result.observations
            if self._policy.accepts_provider_score(observation)
        )

    def filter_result(self, result: RawOCRResult) -> RawOCRResult:
        """在存储、复核及字段绑定前丢弃低质量辅助文字。"""
        return replace(
            result,
            observations=tuple(
                item for item in result.observations if self._policy.accepts_provider_score(item)
            ),
        )

    @property
    def quality_policy(self) -> OCRComparisonPolicy:
        return self._policy

    def _with_pdf_text_support(
        self,
        comparisons: tuple[OCRVisionComparison, ...],
        observations: tuple[RawOCRObservation, ...],
        definitions: Mapping[str, FieldSemanticDefinition],
    ) -> tuple[OCRVisionComparison, ...]:
        # 只确认已存在的视觉候选；不生成字段值、坐标、冲突或自动通过结论。
        support: dict[str, set[str]] = {}
        for item in observations:
            if item.provider_name != "pdf_text_layer":
                continue
            match = self._match_label(item.observed_text, tuple(definitions.values()))
            if match is not None and match.inline_value and len(match.candidate_paths) == 1:
                support.setdefault(match.candidate_paths[0], set()).add(match.inline_value)
        enriched = []
        for comparison in comparisons:
            path = comparison.canonical_field_path
            definition = definitions.get(path)
            values = support.get(path, ())
            kind = self._value_kind(path, definition.value_type) if definition else _ValueKind.TEXT
            if len(comparison.vision_candidates) == 1 and any(
                (candidate := self._normalize_comparable(value, kind)) is not None
                and candidate == self._normalize_comparable(comparison.vision_candidates[0], kind)
                for value in values
            ):
                comparison = replace(
                    comparison,
                    supporting_sources=tuple(
                        sorted({*comparison.supporting_sources, "pdf_text_layer"})
                    ),
                    reason_codes=tuple(
                        sorted({*comparison.reason_codes, "pdf_text_layer.supports_vision"})
                    ),
                )
            enriched.append(comparison)
        return tuple(enriched)

    def _raw_observations(
        self,
        results: Sequence[RawOCRResult],
    ) -> tuple[RawOCRObservation, ...]:
        return self._sort_raw(
            observation for result in results for observation in result.observations
            if self._policy.accepts_provider_score(observation)
        )

    @classmethod
    def _sort_raw(
        cls,
        observations: Iterable[RawOCRObservation],
    ) -> tuple[RawOCRObservation, ...]:
        unique: dict[tuple[object, ...], RawOCRObservation] = {}
        for raw_item in observations:
            item = replace(
                raw_item,
                normalized_text=normalize_ocr_text(raw_item.observed_text),
                anomalies=tuple(sorted(set(raw_item.anomalies))),
            )
            key = (
                item.provider_name,
                item.provider_version,
                item.model_version,
                item.source_id,
                item.page_number,
                item.normalized_text,
                item.observed_text,
                item.bounding_box,
                item.provider_score,
                item.source_reference,
                item.anomalies,
            )
            unique[key] = item
        return tuple(
            sorted(
                unique.values(),
                key=cls._raw_key,
            )
        )

    @staticmethod
    def _raw_key(item: RawOCRObservation) -> tuple[object, ...]:
        box = item.bounding_box or (math.inf, math.inf, math.inf, math.inf)
        return (
            item.provider_name,
            item.provider_version,
            item.model_version,
            item.page_number,
            box[1],
            box[0],
            item.source_id,
            item.normalized_text,
            item.observed_text,
            item.provider_score if item.provider_score is not None else -1.0,
            item.source_reference or "",
            item.anomalies,
        )

    @classmethod
    def _deduplicate_bound(
        cls,
        observations: Sequence[OCRFieldObservation],
    ) -> tuple[OCRFieldObservation, ...]:
        unique: dict[tuple[object, ...], OCRFieldObservation] = {}
        for raw_item in observations:
            item = replace(
                raw_item,
                candidate_values=cls._unique_text(raw_item.candidate_values),
                normalized_text=normalize_ocr_text(raw_item.observed_text),
                anomalies=tuple(sorted(set(raw_item.anomalies))),
                candidate_field_paths=tuple(sorted(set(raw_item.candidate_field_paths))),
                binding_reason_codes=tuple(sorted(set(raw_item.binding_reason_codes))),
            )
            key = (
                item.field_path,
                item.provider_name,
                item.provider_version,
                item.model_version,
                item.source_id,
                item.page_number,
                tuple(normalize_ocr_text(value) for value in item.candidate_values),
                item.bounding_box,
                item.observed_text,
                item.normalized_text,
                item.provider_score,
                item.source_reference,
                item.anomalies,
                item.candidate_field_paths,
                item.binding_status,
                item.binding_reason_codes,
            )
            unique[key] = item
        return tuple(
            sorted(
                unique.values(),
                key=lambda item: (
                    item.field_path,
                    item.provider_name,
                    item.provider_version,
                    item.model_version,
                    item.page_number or 0,
                    item.source_id,
                    tuple(normalize_ocr_text(value) for value in item.candidate_values),
                    item.observed_text,
                    item.normalized_text,
                    item.provider_score if item.provider_score is not None else -1.0,
                    item.source_reference or "",
                    item.anomalies,
                    item.candidate_field_paths,
                    item.binding_status.value,
                    item.binding_reason_codes,
                ),
            )
        )

    @classmethod
    def _spatial_key(
        cls,
        anchor: RawOCRObservation,
        candidate: RawOCRObservation,
    ) -> tuple[object, ...]:
        if anchor.bounding_box is None or candidate.bounding_box is None:
            return (
                2,
                math.inf,
                *cls._raw_key(candidate),
            )
        relation_priority = (
            0
            if cls._same_line(
                anchor.bounding_box,
                candidate.bounding_box,
            )
            else 1
        )
        distance = cls._box_distance(anchor.bounding_box, candidate.bounding_box)
        return (
            relation_priority,
            distance,
            *cls._raw_key(candidate),
        )

    @classmethod
    def _context_observation(
        cls,
        anchor: RawOCRObservation,
        candidate: RawOCRObservation,
    ) -> FieldContextObservation:
        relation = FieldContextRelation.FOLLOWING
        if anchor.bounding_box is not None and candidate.bounding_box is not None:
            if cls._same_line(
                anchor.bounding_box,
                candidate.bounding_box,
            ):
                relation = FieldContextRelation.SAME_LINE
            elif candidate.bounding_box[3] <= anchor.bounding_box[1]:
                relation = FieldContextRelation.PRECEDING
        distance = (
            round(
                cls._box_distance(
                    anchor.bounding_box,
                    candidate.bounding_box,
                )
            )
            if anchor.bounding_box is not None and candidate.bounding_box is not None
            else None
        )
        return FieldContextObservation(
            text=candidate.observed_text.strip(),
            normalized_text=normalize_field_label(candidate.observed_text),
            relation=relation,
            distance=distance,
        )

    @classmethod
    def _is_value_position(
        cls,
        anchor: BoundingBox | None,
        candidate: BoundingBox | None,
    ) -> bool:
        if anchor is None or candidate is None:
            return False
        same_line_right = cls._same_line(anchor, candidate) and candidate[0] >= anchor[2]
        below = candidate[1] >= anchor[3] and candidate[0] < anchor[2] and candidate[2] > anchor[0]
        height = max(1.0, min(anchor[3] - anchor[1], candidate[3] - candidate[1]))
        return (
            same_line_right
            and candidate[0] - anchor[2] <= 8.0 * height
            or below
            and candidate[1] - anchor[3] <= 3.0 * height
        )

    def _is_local_value_candidate(
        self,
        anchor: RawOCRObservation,
        candidate: RawOCRObservation,
        observations: Sequence[RawOCRObservation],
        definitions: Sequence[FieldSemanticDefinition],
    ) -> bool:
        if (
            self._source_scope(anchor) != self._source_scope(candidate)
            or not self._is_value_position(anchor.bounding_box, candidate.bounding_box)
            or anchor.bounding_box is None
            or candidate.bounding_box is None
        ):
            return False
        left, right = anchor.bounding_box, candidate.bounding_box
        possible_table_crossing = not self._same_line(left, right) and any(
            item.bounding_box is not None
            and self._source_scope(item) == self._source_scope(anchor)
            and left[3] <= item.bounding_box[1] <= right[1]
            and header_kind(item) is not None
            for item in observations
        )
        for region in detail_regions(tuple(observations)) if possible_table_crossing else ():
            if (
                region.source_scope == self._source_scope(anchor)
                and left[3] <= region.box[1] <= right[1]
                and right[1] < region.box[3]
                and right[0] < region.box[2]
                and right[2] > region.box[0]
            ):
                return False
        horizontal = self._same_line(left, right)
        # 当前标签阻隔搜索，不跨越另一组键值；未知标签仍保留在审核候选层。
        for item in observations:
            if item is anchor or item is candidate or item.bounding_box is None:
                continue
            if self._source_scope(item) != self._source_scope(anchor):
                continue
            if (
                self._match_label(item.observed_text, definitions) is None
                and self._unknown_label(item.observed_text) is None
            ):
                continue
            box = item.bounding_box
            if horizontal:
                if self._same_line(left, box) and left[2] <= box[0] and box[2] <= right[0]:
                    return False
            elif (
                left[3] <= box[1]
                and box[3] <= right[1]
                and box[0] < min(left[2], right[2])
                and box[2] > max(left[0], right[0])
            ):
                return False
        return True

    @staticmethod
    def _same_line(left: BoundingBox, right: BoundingBox) -> bool:
        overlap = max(0.0, min(left[3], right[3]) - max(left[1], right[1]))
        minimum_height = min(left[3] - left[1], right[3] - right[1])
        return minimum_height > 0 and overlap / minimum_height >= 0.5

    @staticmethod
    def _box_distance(left: BoundingBox, right: BoundingBox) -> float:
        horizontal = max(left[0] - right[2], right[0] - left[2], 0.0)
        vertical = max(left[1] - right[3], right[1] - left[3], 0.0)
        return horizontal + vertical

    @staticmethod
    def _integer_box(value: BoundingBox | None) -> tuple[int, int, int, int] | None:
        if value is None:
            return None
        left, top, right, bottom = (max(0, round(item)) for item in value)
        return (left, top, max(left + 1, right), max(top + 1, bottom))

    @classmethod
    def _infer_observed_type(
        cls,
        value: str | None,
        candidate_paths: Sequence[str],
        definitions: Sequence[FieldSemanticDefinition],
    ) -> str | None:
        if value is None:
            return None
        if not candidate_paths:
            normalized = normalize_ocr_text(value).strip()
            if parse_current_datetime(normalized) is not None:
                return "date"
            if parse_amount(normalized) is not None:
                return "number"
            if len(normalized) <= 64 and any(char.isalpha() for char in normalized):
                return "string"
            if re.fullmatch(r"[A-Za-z0-9._/-]{1,64}", normalized):
                return "string"
            return None
        observed_types = {
            observed_type
            for definition in definitions
            if definition.canonical_field_path in candidate_paths
            for observed_type in (cls._schema_observed_type(value, definition),)
            if observed_type is not None
        }
        if len(observed_types) == 1:
            return next(iter(observed_types))
        if not observed_types:
            return None
        # 候选路径的Schema不同不能让原始文字失去类型；每字段另行验证兼容性。
        return cls._infer_observed_type(value, (), definitions)

    @staticmethod
    def _schema_observed_type(
        value: str,
        definition: FieldSemanticDefinition,
    ) -> str | None:
        try:
            schema = json.loads(definition.value_type)
        except json.JSONDecodeError:
            return None
        schema_text = json.dumps(schema, sort_keys=True, separators=(",", ":"))
        if '"format":"date-time"' in schema_text:
            if parse_current_datetime(normalize_ocr_text(value)) is not None:
                return "datetime"
            return "date" if _normalize_date(value) is not None else None
        if '"format":"date"' in schema_text:
            return "date" if _normalize_date(value) is not None else None
        decimal_value = _normalize_decimal(value)
        if '"type":"integer"' in schema_text:
            return (
                "integer"
                if decimal_value is not None and decimal_value == decimal_value.to_integral_value()
                else None
            )
        if '"type":"number"' in schema_text:
            return "number" if decimal_value is not None else None
        if '"type":"string"' in schema_text:
            return "string" if normalize_ocr_text(value) else None
        return None

    @staticmethod
    def _value_kind(field_path: str, value_type: str) -> _ValueKind:
        lowered = field_path.casefold()
        if field_path == "currency":
            return _ValueKind.CURRENCY
        try:
            schema = json.loads(value_type)
        except json.JSONDecodeError:
            schema = {}
        schema_text = json.dumps(schema, sort_keys=True, separators=(",", ":"))
        if '"format":"date-time"' in schema_text:
            return _ValueKind.DATETIME
        if '"format":"date' in schema_text or "date" in lowered:
            return _ValueKind.DATE
        if '"type":"number"' in schema_text or any(
            token in lowered for token in ("amount", "price", "quantity", "tax_rate")
        ):
            return _ValueKind.AMOUNT
        if '"type":"integer"' in schema_text or any(
            token in lowered
            for token in ("number", "code", "tax", "account", "voucher", "po_", "er_")
        ):
            return _ValueKind.IDENTIFIER
        if lowered.endswith("name") or "company" in lowered:
            return _ValueKind.NAME
        return _ValueKind.TEXT

    def _normalize_comparable(
        self,
        value: str,
        kind: _ValueKind,
    ) -> str | Decimal | date | None:
        return comparable_value(value, kind.value)

    def _equivalent(
        self,
        left: str | Decimal | date,
        right: str | Decimal | date,
        kind: _ValueKind,
    ) -> bool:
        if kind is _ValueKind.AMOUNT:
            return (
                isinstance(left, Decimal)
                and isinstance(right, Decimal)
                and abs(left - right) <= self._policy.amount_tolerance
            )
        return left == right

    @staticmethod
    def _source_key(item: OCRFieldObservation) -> str:
        return ":".join(
            (
                item.provider_name,
                item.provider_version,
                item.model_version,
                item.source_id,
            )
        )

    @classmethod
    def _source_keys(cls, observations: Sequence[OCRFieldObservation]) -> tuple[str, ...]:
        return tuple(sorted({cls._source_key(item) for item in observations}))

    @staticmethod
    def _unique_text(values: Iterable[str]) -> tuple[str, ...]:
        unique: dict[str, str] = {}
        for value in values:
            stripped = value.strip()
            normalized = normalize_ocr_text(stripped)
            if stripped and normalized:
                unique[normalized] = min(stripped, unique.get(normalized, stripped))
        return tuple(unique[key] for key in sorted(unique))

    @staticmethod
    def _json_text(value: JsonValue) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _require_scope(name: str, value: str) -> None:
        if not value.strip() or value != value.strip():
            raise ValueError(f"{name} must be non-empty and normalized")

    def _record_telemetry(
        self,
        raw_results: Sequence[RawOCRResult],
        observations: Sequence[OCRFieldObservation],
        comparisons: Sequence[OCRVisionComparison],
    ) -> None:
        telemetry = self._telemetry
        if telemetry is None:
            return
        try:
            telemetry.record_comparison(
                OCRComparisonMetric(
                    trace_ids=tuple(
                        sorted(
                            {
                                result.trace_id
                                for result in raw_results
                                if result.trace_id is not None
                            }
                        )
                    ),
                    raw_observation_count=sum(len(result.observations) for result in raw_results),
                    bound_field_count=len(
                        {
                            item.field_path
                            for item in observations
                            if item.binding_status is FieldBindingStatus.ACCEPTED
                        }
                    ),
                    corroborated_count=sum(
                        item.outcome
                        in {
                            OCRComparisonOutcome.CORROBORATED,
                            OCRComparisonOutcome.CONSISTENT,
                        }
                        for item in comparisons
                    ),
                    conflicting_count=sum(
                        item.outcome is OCRComparisonOutcome.CONFLICTING for item in comparisons
                    ),
                    ocr_only_count=sum(
                        item.outcome is OCRComparisonOutcome.OCR_ONLY for item in comparisons
                    ),
                    vision_only_count=sum(
                        item.outcome is OCRComparisonOutcome.VISION_ONLY for item in comparisons
                    ),
                    unresolved_count=sum(
                        item.outcome
                        in {
                            OCRComparisonOutcome.UNRESOLVED,
                            OCRComparisonOutcome.INSUFFICIENT_EVIDENCE,
                        }
                        for item in comparisons
                    ),
                    unavailable_count=sum(
                        item.outcome is OCRComparisonOutcome.UNAVAILABLE for item in comparisons
                    ),
                    conflict_review_required=any(
                        item.outcome is OCRComparisonOutcome.CONFLICTING and item.review_required
                        for item in comparisons
                    ),
                )
            )
        except Exception:
            return


def normalize_ocr_text(value: str) -> str:
    """Apply shared NFKC, punctuation, and whitespace normalization."""

    return normalize_text(value)


def _normalize_decimal(value: str) -> Decimal | None:
    return parse_amount(value)


def _normalize_date(value: str) -> date | None:
    parsed = parse_current_datetime(normalize_ocr_text(value))
    return parsed.date() if parsed is not None else None
