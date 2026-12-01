"""Deterministic field-level multi-signal extraction validation."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import TypeVar, cast

from invoice_intelligence.application.ports.validation import InvoiceSchemaInspector
from invoice_intelligence.application.services.field_association_contract import (
    accepted_box_owners,
    ocr_source_scope,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import normalize_ocr_text
from invoice_intelligence.application.services.null_semantics import normalize_extraction_nulls
from invoice_intelligence.application.services.reviewed_revalidation_contract import (
    QUALITY_ANOMALY_CODES,
)
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount, single_amount
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionAnomaly,
    ExtractionResult,
    FieldEvidence,
    OCRComparisonOutcome,
    OCRFieldObservation,
    OCRVisionComparison,
    PageQuality,
    Readability,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingDecisionAuthority,
    FieldBindingEvidence,
    FieldBindingStatus,
    canonical_field_path_template,
)
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name
from invoice_intelligence.domain.workflow import (
    FieldDecision,
    SignalVerdict,
    ValidationIssue,
    ValidationOutcome,
    ValidationRoute,
    ValidationSignal,
)

InvoiceT = TypeVar("InvoiceT")

_IDENTIFIER_FIELDS = frozenset(
    {
        "attribute_1",
        "batch_code",
        "invoice_number",
        "invoice_unique_code",
        "po_number",
        "voucher_number",
    }
)
_CORROBORATION_REQUIRED_FIELDS = frozenset(
    {
        "invoice_date",
        "bookkeeping_datetime",
        "buyer_name",
        "company_name",
        "seller_name",
        "invoice_total_amount",
        "invoice_total_tax_amount",
        "invoice_total_tax_price",
    }
)


def current_field_link_message(status: str) -> str:
    messages = {
        "unique_link": "当前字段归属与值框关联已核实",
        "no_accepted_ocr": "当前字段未形成通过完整校验的 OCR 关联，请查看标签评分、值框与结构原因",
        "no_accepted_label_link": "当前值框缺少已通过的标签关联",
        "multiple_accepted_ocr": "当前字段存在多个已接受的 OCR 值框，需核对竞争",
        "multiple_label_links": "当前字段存在多个标签关联，尚未确定唯一来源",
        "date_exact_label_required": "日期未关联到当前目录的准确标签或批准别名",
        "datetime_calendar_day_missing_or_invalid": "入账日期缺少有效年月日证据",
        "association_unverified": "标签和值框的结构关联尚未核实",
        "role_conflicting": "当前来源存在主体角色冲突",
        "party_assignment_unverified": "当前来源缺少购方、销货方或所属企业的角色支持",
        "selected_association_unverified": "选定值框缺少唯一对应的保存关联",
        "source_scope_mismatch": "标签和值框的来源范围不一致",
        "non_unique_link": "当前关联缺少值框或存在多个有效值框",
        "region_mismatch": "当前 OCR 框、页码或来源区域与关联不一致",
        "value_mismatch": "当前关联值与 OCR 保存值不一致",
        "shared_value_box": "当前值框已被另一个通过字段校验的关联使用",
    }
    return messages.get(status, "当前来源证据尚未通过关联校验")


def current_field_link_status[InvoiceT](
    result: ExtractionResult[InvoiceT],
    field_path: str,
) -> str:
    """Classify a current-image, accepted label/value link without exposing its text."""
    ocr = tuple(
        item
        for item in result.ocr_observations
        if item.field_path == field_path and item.binding_status is FieldBindingStatus.ACCEPTED
    )
    if not ocr:
        return "no_accepted_ocr"
    if len(ocr) != 1:
        if field_path in {"invoice_date", "bookkeeping_datetime"} or field_path in AMOUNT_FIELDS:
            links = tuple(
                item
                for item in result.field_binding_evidence
                if item.binding_decision is not None
                and item.binding_decision.status is FieldBindingStatus.ACCEPTED
                and item.binding_decision.selected_canonical_field_path == field_path
                and item.current_value_source in {"ocr:inline", "ocr:adjacent"}
            )
            if len(links) != len(ocr):
                return "multiple_label_links"
            scopes = {
                ocr_source_scope(
                    page_number=item.page_number,
                    provider_name=item.provider_name,
                    provider_version=item.provider_version,
                    model_version=item.model_version,
                    source_id=item.source_id,
                    source_reference=item.source_reference,
                )
                for item in ocr
            }
            if len(scopes) != 1:
                return "source_scope_mismatch"
            dates: set[datetime | Decimal] = set()
            used: set[str] = set()
            for observation in ocr:
                matches = tuple(
                    link
                    for link in links
                    if link.page_number == observation.page_number
                    and observation.bounding_box is not None
                    and link.current_value_box
                    == tuple(max(0, round(value)) for value in observation.bounding_box)
                )
                if len(matches) != 1 or matches[0].evidence_id in used:
                    return "multiple_label_links"
                used.add(matches[0].evidence_id)
                status = current_field_link_status(
                    replace(
                        result, ocr_observations=(observation,), field_binding_evidence=matches
                    ),
                    field_path,
                )
                if status != "unique_link":
                    return status
                try:
                    if field_path in AMOUNT_FIELDS:
                        amount = parse_amount(observation.candidate_values[0])
                        if amount is None:
                            return "value_mismatch"
                        dates.add(amount)
                    else:
                        parsed_day = parse_current_datetime(observation.candidate_values[0])
                        if parsed_day is None:
                            return "value_mismatch"
                        dates.add(parsed_day)
                except (ValueError, IndexError):
                    return "value_mismatch"
            return "unique_link" if len(dates) == 1 else "value_mismatch"
        return "multiple_accepted_ocr"
    links = tuple(
        item
        for item in result.field_binding_evidence
        if item.current_value_source in {"ocr:inline", "ocr:adjacent"}
        and item.binding_decision is not None
        and item.binding_decision.status is FieldBindingStatus.ACCEPTED
        and item.binding_decision.selected_canonical_field_path == field_path
    )
    if not links:
        return "no_accepted_label_link"
    if len(links) != 1:
        return "multiple_label_links"
    link, observation = links[0], ocr[0]
    if field_path in {"invoice_date", "bookkeeping_datetime"} and (
        f"current_catalog_label:{field_path}" not in link.association_reason_codes
    ):
        return "date_exact_label_required"
    if field_path == "bookkeeping_datetime" and (
        len(observation.candidate_values) != 1
        or parse_current_datetime(observation.candidate_values[0]) is None
        or parse_current_datetime(link.current_value_text) is None
    ):
        return "datetime_calendar_day_missing_or_invalid"
    if not link.association_verified:
        return "association_unverified"
    if link.role_conflicts:
        return "role_conflicting"
    if field_path in {"buyer_name", "seller_name", "company_name"} and (
        field_path not in link.role_support
    ):
        return "party_assignment_unverified"
    selected = tuple(
        item
        for item in link.association_candidates
        if item.field_path == field_path
        and item.value_box == link.current_value_box
        and item.value_text == link.current_value_text
    )
    if len(selected) != 1:
        return "selected_association_unverified"
    if selected[0].source_scope != ocr_source_scope(
        page_number=observation.page_number,
        provider_name=observation.provider_name,
        provider_version=observation.provider_version,
        model_version=observation.model_version,
        source_id=observation.source_id,
        source_reference=observation.source_reference,
    ):
        return "source_scope_mismatch"
    if not link.current_value_unique or link.current_value_box is None:
        return "non_unique_link"
    if (
        observation.anomalies
        or observation.bounding_box is None
        or observation.page_number != link.page_number
        or tuple(max(0, round(value)) for value in observation.bounding_box)
        != link.current_value_box
    ):
        return "region_mismatch"
    if (
        link.current_value_text is None
        or len(observation.candidate_values) != 1
        or (
            comparable_party_name(link.current_value_text)
            != comparable_party_name(observation.candidate_values[0])
            if field_path in PARTY_NAME_FIELDS
            else link.current_value_text.strip() != observation.candidate_values[0].strip()
            if field_path in _IDENTIFIER_FIELDS
            else parse_current_datetime(link.current_value_text)
            != parse_current_datetime(observation.candidate_values[0])
            if field_path in {"invoice_date", "bookkeeping_datetime"}
            else normalize_ocr_text(link.current_value_text).casefold()
            != normalize_ocr_text(observation.candidate_values[0]).casefold()
        )
    ):
        return "value_mismatch"
    if any(
        path != field_path
        for path in accepted_box_owners(
            result.field_binding_evidence,
            page_number=link.page_number,
            source_scope=selected[0].source_scope,
            value_box=selected[0].value_box,
        )
    ):
        return "shared_value_box"
    return "unique_link"


def current_reread_eligibility[InvoiceT](
    result: ExtractionResult[InvoiceT],
    field_path: str,
    *,
    allow_nonempty: bool = False,
) -> str:
    """提取与评估共享资格；已有冲突不能通过局部重读解除。"""
    if result.invoice is None:
        return "no_invoice"
    comparisons = tuple(
        item for item in result.ocr_comparisons if item.canonical_field_path == field_path
    )
    if len(comparisons) != 1:
        return "no_unique_ocr_comparison"
    comparison = comparisons[0]
    if comparison.outcome is OCRComparisonOutcome.CONFLICTING or comparison.conflicting_sources:
        return "ocr_conflicting"
    if current_label_location_anchor(result, field_path) is not None:
        return "eligible_label_anchor"
    if comparison.outcome is OCRComparisonOutcome.UNRESOLVED:
        return "ocr_unresolved"
    if "ocr_comparison.provider_partial_unavailable" in comparison.reason_codes:
        return "ocr_partial_unavailable"
    value = getattr(result.invoice, field_path, None)
    if not (
        (comparison.outcome is OCRComparisonOutcome.OCR_ONLY and value is None)
        or (
            allow_nonempty
            and comparison.outcome is OCRComparisonOutcome.CORROBORATED
            and value is not None
            and not comparison.review_required
        )
    ):
        return "ocr_not_actionable"
    status = current_field_link_status(result, field_path)
    if status != "unique_link":
        return status
    return "eligible"


def current_label_location_anchor[InvoiceT](
    result: ExtractionResult[InvoiceT],
    field_path: str,
) -> FieldBindingEvidence | None:
    """缺值定位允许仅缺类型的唯一目录标签；不授予自动通过资格。"""
    if result.invoice is None or getattr(result.invoice, field_path, None) is not None:
        return None
    comparisons = tuple(
        item for item in result.ocr_comparisons if item.canonical_field_path == field_path
    )
    if len(comparisons) != 1 or (
        comparisons[0].outcome
        in {
            OCRComparisonOutcome.CONFLICTING,
            OCRComparisonOutcome.UNAVAILABLE,
        }
        or comparisons[0].conflicting_sources
        or "ocr_comparison.provider_partial_unavailable" in comparisons[0].reason_codes
    ):
        return None
    if any(
        item.field_path == field_path and item.candidate_values for item in result.ocr_observations
    ):
        return None
    if any(
        item.field_path == field_path
        and (item.ambiguous or item.readability is Readability.UNREADABLE)
        for item in result.field_evidence
    ):
        return None
    links = tuple(
        item for item in result.field_binding_evidence if field_path in item.candidate_field_paths
    )
    if len(links) != 1:
        return None
    link = links[0]
    decision = link.binding_decision
    accepted = (
        decision is not None
        and decision.status is FieldBindingStatus.ACCEPTED
        and decision.selected_canonical_field_path == field_path
    )
    label_only = (
        decision is not None
        and decision.status is FieldBindingStatus.REVIEW_REQUIRED
        and decision.authority is FieldBindingDecisionAuthority.DETERMINISTIC_POLICY
        and "field_binding.value_type_unavailable" in decision.reason_codes
        and set(decision.reason_codes)
        <= {
            "field_binding.value_type_unavailable",
            "field_binding.score_below_acceptance",
        }
        and link.candidate_field_paths == (field_path,)
        and f"current_catalog_label:{field_path}" in link.association_reason_codes
    )
    if (
        not (accepted or label_only)
        or link.bounding_box is None
        or link.current_value_box is not None
        or link.current_value_text is not None
        or link.association_candidates
        or link.role_conflicts
        or (
            field_path in {"buyer_name", "seller_name", "company_name"}
            and field_path not in link.role_support
        )
    ):
        return None
    return link


@dataclass(frozen=True, slots=True)
class ValidationThresholds:
    """Technical routing thresholds with optional per-field replacement."""

    accept_threshold: float = 0.80
    reject_threshold: float = 0.25
    min_clarity: float = 0.45
    min_width: int = 800
    min_height: int = 800
    ocr_match_threshold: float = 0.85
    amount_tolerance: Decimal = Decimal("0.01")

    def __post_init__(self) -> None:
        if not 0.0 <= self.reject_threshold < self.accept_threshold <= 1.0:
            raise ValueError("Validation thresholds require 0 <= reject < accept <= 1")
        if not 0.0 <= self.min_clarity <= 1.0:
            raise ValueError("min_clarity must be between zero and one")
        if self.min_width <= 0 or self.min_height <= 0:
            raise ValueError("Minimum image dimensions must be greater than zero")
        if not 0.0 <= self.ocr_match_threshold <= 1.0:
            raise ValueError("ocr_match_threshold must be between zero and one")
        if self.amount_tolerance < 0:
            raise ValueError("amount_tolerance must not be negative")


@dataclass(frozen=True, slots=True)
class ValidationThresholdOverride:
    """Sparse field-specific threshold override."""

    accept_threshold: float | None = None
    reject_threshold: float | None = None
    min_clarity: float | None = None
    min_width: int | None = None
    min_height: int | None = None
    ocr_match_threshold: float | None = None
    amount_tolerance: Decimal | None = None

    def apply(self, defaults: ValidationThresholds) -> ValidationThresholds:
        return ValidationThresholds(
            accept_threshold=(
                self.accept_threshold
                if self.accept_threshold is not None
                else defaults.accept_threshold
            ),
            reject_threshold=(
                self.reject_threshold
                if self.reject_threshold is not None
                else defaults.reject_threshold
            ),
            min_clarity=(
                self.min_clarity if self.min_clarity is not None else defaults.min_clarity
            ),
            min_width=self.min_width if self.min_width is not None else defaults.min_width,
            min_height=self.min_height if self.min_height is not None else defaults.min_height,
            ocr_match_threshold=(
                self.ocr_match_threshold
                if self.ocr_match_threshold is not None
                else defaults.ocr_match_threshold
            ),
            amount_tolerance=(
                self.amount_tolerance
                if self.amount_tolerance is not None
                else defaults.amount_tolerance
            ),
        )


@dataclass(frozen=True, slots=True)
class ValidationPolicy:
    """Global thresholds plus exact field-path overrides."""

    defaults: ValidationThresholds
    field_overrides: Mapping[str, ValidationThresholdOverride]

    def resolve(self, field_path: str | None) -> ValidationThresholds:
        normalized_path = field_path or ""
        override = self.field_overrides.get(normalized_path) or self.field_overrides.get(
            canonical_field_path_template(normalized_path)
        )
        return override.apply(self.defaults) if override is not None else self.defaults


class EvidenceBasedExtractionValidator:
    """Combine independent observable signals without model confidence scores."""

    def __init__(
        self,
        policy: ValidationPolicy,
        schema_inspector: InvoiceSchemaInspector,
    ) -> None:
        self._policy = policy
        self._schema_inspector = schema_inspector

    def validate(self, result: ExtractionResult[InvoiceT]) -> ValidationOutcome:
        from invoice_intelligence.application.services.semantic_text_review import (
            effective_review_result,
        )

        result = normalize_extraction_nulls(effective_review_result(result))
        inspection = self._schema_inspector.inspect(result.invoice)
        python_values = inspection.python_values
        json_values = inspection.json_values
        schema_valid = inspection.valid
        evidence_by_path = {item.field_path: item for item in result.field_evidence}
        ocr_by_path = self._group_ocr(result.ocr_observations)
        comparisons_by_path = self._group_ocr_comparisons(result.ocr_comparisons)
        anomalies_by_path = self._group_anomalies(result.anomalies)
        document_anomalies = anomalies_by_path.get(None, ())
        missing_fields = tuple(path for path, value in json_values.items() if value is None)
        missing_anomalies = tuple(
            item for item in document_anomalies if item.code == "MISSING_FIELD"
        )
        if missing_fields and missing_anomalies:
            # 全局缺失提示落实到空值字段，原异常保留；字段审核不能被全局提示再次阻断。
            for path in missing_fields:
                anomalies_by_path[path] = (*anomalies_by_path.get(path, ()), *missing_anomalies)
            document_anomalies = tuple(
                item for item in document_anomalies if item.code != "MISSING_FIELD"
            )
            if document_anomalies:
                anomalies_by_path[None] = document_anomalies
            else:
                anomalies_by_path.pop(None, None)
        quality_anomalies = tuple(
            item for item in document_anomalies if item.code in QUALITY_ANOMALY_CODES
        )
        if quality_anomalies and json_values:
            # 质量告警由逐字段审核裁决，原始异常和图像指标仍保留在结果中。
            for path in json_values:
                anomalies_by_path[path] = (*anomalies_by_path.get(path, ()), *quality_anomalies)
            remaining = tuple(
                item for item in document_anomalies if item.code not in QUALITY_ANOMALY_CODES
            )
            if remaining:
                anomalies_by_path[None] = remaining
            else:
                anomalies_by_path.pop(None, None)
        business_signals = self._business_rule_signals(python_values, json_values)
        amount_group_verified = all(
            python_values.get(path) is not None
            and (amount_evidence := evidence_by_path.get(path)) is not None
            and amount_evidence.source is EvidenceSource.VISUAL
            and amount_evidence.readability is Readability.READABLE
            and not amount_evidence.ambiguous
            and single_amount(amount_evidence.candidate_values) == python_values[path]
            and current_field_link_status(result, path) == "unique_link"
            and (comparison := comparisons_by_path.get(path)) is not None
            and comparison.outcome is OCRComparisonOutcome.CORROBORATED
            and not comparison.review_required
            and not comparison.conflicting_sources
            and not anomalies_by_path.get(path)
            for path in AMOUNT_FIELDS
        )
        for path in AMOUNT_FIELDS:
            evidence = evidence_by_path.get(path)
            if evidence is not None and evidence.source is EvidenceSource.HUMAN_CORRECTION:
                continue
            business_signals[path] = (
                *business_signals.get(path, ()),
                self._signal(
                    path,
                    "amount_group_current_evidence",
                    passed=amount_group_verified,
                    failure_route=ValidationRoute.REVIEW_REQUIRED,
                    message=(
                        "三项金额均有当前关联及多源印证"
                        if amount_group_verified
                        else "金额组的当前独立证据不完整"
                    ),
                    observed=None,
                    expected="三个金额均独立定位、无冲突，再进行勾稽",
                ),
            )
        paths = (
            set(json_values) | set(evidence_by_path) | set(ocr_by_path) | set(comparisons_by_path)
        )
        paths.update(path for path in anomalies_by_path if path is not None)
        ordered_paths: list[str | None] = list(sorted(paths))
        if not ordered_paths or None in anomalies_by_path:
            ordered_paths.append(None)

        decisions = tuple(
            self._decide_field(
                field_path=field_path,
                current_python=python_values.get(field_path) if field_path is not None else None,
                current_json=json_values.get(field_path) if field_path is not None else None,
                schema_valid=schema_valid,
                known_schema_field=field_path in json_values if field_path is not None else False,
                evidence=evidence_by_path.get(field_path) if field_path is not None else None,
                page_quality=result.page_quality,
                ocr=ocr_by_path.get(field_path, ()) if field_path is not None else (),
                ocr_comparison=(
                    comparisons_by_path.get(field_path) if field_path is not None else None
                ),
                current_link_status=(
                    current_field_link_status(result, field_path)
                    if field_path is not None
                    else "no_accepted_ocr"
                ),
                anomalies=anomalies_by_path.get(field_path, ()),
                business_signals=(
                    business_signals.get(field_path, ()) if field_path is not None else ()
                ),
            )
            for field_path in ordered_paths
        )
        return ValidationOutcome(
            route=self._overall_route(decisions),
            field_decisions=decisions,
            issues=self._issues(decisions),
        )

    def _decide_field(
        self,
        *,
        field_path: str | None,
        current_python: object,
        current_json: JsonValue,
        schema_valid: bool,
        known_schema_field: bool,
        evidence: FieldEvidence | None,
        page_quality: tuple[PageQuality, ...],
        ocr: tuple[OCRFieldObservation, ...],
        ocr_comparison: OCRVisionComparison | None,
        current_link_status: str,
        anomalies: tuple[ExtractionAnomaly, ...],
        business_signals: tuple[ValidationSignal, ...],
    ) -> FieldDecision:
        thresholds = self._policy.resolve(field_path)
        signals: list[ValidationSignal] = []
        human_confirmed = (
            evidence is not None and evidence.source is EvidenceSource.HUMAN_CORRECTION
        )

        schema_passed = schema_valid and (known_schema_field or field_path is None)
        signals.append(
            self._signal(
                field_path,
                "schema_validation",
                passed=schema_passed,
                failure_route=ValidationRoute.REVIEW_REQUIRED,
                message=(
                    "InvoiceExtraction Schema 校验通过"
                    if schema_passed
                    else "结果缺失或字段不属于当前 InvoiceExtraction Schema"
                ),
                observed=current_json,
                expected="符合当前 InvoiceExtraction Schema",
            )
        )

        if field_path is not None:
            presence_passed = current_json is not None or human_confirmed
            signals.append(
                self._signal(
                    field_path,
                    "field_presence",
                    passed=presence_passed,
                    failure_route=ValidationRoute.REVIEW_REQUIRED,
                    message=("字段存在或缺失状态已由人工确认" if presence_passed else "字段缺失"),
                    observed=current_json,
                    expected="可从原始文档确认的值；文档未提供时由人工确认 null",
                )
            )

        if not human_confirmed:
            quality = self._quality_for_evidence(evidence, page_quality)
            if quality is not None:
                clarity_passed = quality.clarity_score >= thresholds.min_clarity
                clarity_routing_score = (
                    min(1.0, quality.clarity_score / thresholds.min_clarity)
                    if thresholds.min_clarity > 0
                    else 1.0
                )
                signals.append(
                    ValidationSignal(
                        field_path=field_path,
                        rule="image_clarity",
                        verdict=SignalVerdict.PASSED if clarity_passed else SignalVerdict.FAILED,
                        score=clarity_routing_score,
                        message="图像清晰度达标" if clarity_passed else "图像清晰度不足",
                        observed_value=quality.clarity_score,
                        expected=f">= {thresholds.min_clarity}",
                        failure_route=ValidationRoute.REVIEW_REQUIRED,
                    )
                )
                resolution_score = min(
                    1.0,
                    quality.width / thresholds.min_width,
                    quality.height / thresholds.min_height,
                )
                resolution_passed = (
                    quality.width >= thresholds.min_width
                    and quality.height >= thresholds.min_height
                )
                signals.append(
                    ValidationSignal(
                        field_path=field_path,
                        rule="image_resolution",
                        verdict=(
                            SignalVerdict.PASSED if resolution_passed else SignalVerdict.WARNING
                        ),
                        score=resolution_score,
                        message=(
                            "图像分辨率达到参考尺寸"
                            if resolution_passed
                            else "图像分辨率低于参考尺寸，仅提示；按字段证据判定"
                        ),
                        observed_value={
                            "width": quality.width,
                            "height": quality.height,
                            "page_number": quality.page_number,
                        },
                        expected=f">= {thresholds.min_width}x{thresholds.min_height}",
                        failure_route=ValidationRoute.ACCEPTED,
                    )
                )

            if evidence is not None:
                signals.extend(self._vision_signals(evidence, current_json))
            elif field_path is not None:
                signals.append(
                    ValidationSignal(
                        field_path=field_path,
                        rule="vision_evidence_presence",
                        verdict=SignalVerdict.FAILED,
                        score=0.0,
                        message="字段缺少直接视觉证据",
                        observed_value=None,
                        expected="字段级页面、可读性和直接候选证据",
                        failure_route=ValidationRoute.REVIEW_REQUIRED,
                    )
                )
            if ocr_comparison is not None:
                comparison_signal = self._ocr_comparison_signal(ocr_comparison)
                if comparison_signal is not None:
                    signals.append(comparison_signal)
            elif ocr:
                signals.append(
                    self._ocr_signal(
                        field_path,
                        current_json,
                        evidence,
                        ocr,
                        thresholds.ocr_match_threshold,
                    )
                )
            if field_path is not None:
                signals.append(
                    self._signal(
                        field_path,
                        "current_field_association",
                        passed=current_link_status == "unique_link",
                        failure_route=ValidationRoute.REVIEW_REQUIRED,
                        message=current_field_link_message(current_link_status),
                        observed=current_link_status,
                        expected="当前标签关联、字段竞争、值框竞争及角色排除通过",
                    )
                )
            if field_path in _CORROBORATION_REQUIRED_FIELDS:
                corroborated = (
                    evidence is not None
                    and evidence.source is EvidenceSource.VISUAL
                    and evidence.readability is Readability.READABLE
                    and not evidence.ambiguous
                    and (
                        len(evidence.candidate_values) == 1
                        or field_path in AMOUNT_FIELDS
                        and single_amount(evidence.candidate_values) is not None
                    )
                    and bool(ocr)
                    and (
                        len(ocr) == 1
                        or (
                            (
                                field_path in {"invoice_date", "bookkeeping_datetime"}
                                or field_path in AMOUNT_FIELDS
                            )
                            and current_link_status == "unique_link"
                        )
                    )
                    and all(
                        item.binding_status is FieldBindingStatus.ACCEPTED
                        and item.bounding_box is not None
                        and item.page_number == evidence.page_number
                        and len(item.candidate_values) == 1
                        and not item.anomalies
                        for item in ocr
                    )
                    and ocr_comparison is not None
                    and ocr_comparison.outcome is OCRComparisonOutcome.CORROBORATED
                    and not ocr_comparison.review_required
                    and not ocr_comparison.conflicting_sources
                )
                signals.append(
                    self._signal(
                        field_path,
                        "current_evidence_corroboration",
                        passed=corroborated,
                        failure_route=ValidationRoute.REVIEW_REQUIRED,
                        message=(
                            "当前图片证据已交叉确认"
                            if corroborated
                            else "当前图片证据不足以自动通过"
                        ),
                        observed=None,
                        expected="视觉与已定位 OCR 对同一字段独立印证",
                    )
                )
                current_alignment_verified = corroborated and current_link_status == "unique_link"
                signals.append(
                    self._signal(
                        field_path,
                        "field_label_value_alignment_unverified",
                        passed=current_alignment_verified,
                        failure_route=ValidationRoute.REVIEW_REQUIRED,
                        message=(
                            "当前图片标签、取值区域与多源证据一致"
                            if current_alignment_verified
                            else "当前证据未证明字段标签与取值区域的唯一关联"
                        ),
                        observed=None,
                        expected="可验证的当前图片标签与取值区域关联",
                    )
                )
        else:
            signals.append(
                ValidationSignal(
                    field_path=field_path,
                    rule="human_confirmation",
                    verdict=SignalVerdict.PASSED,
                    score=1.0,
                    message="字段已由人工明确确认",
                    observed_value=current_json,
                    expected="人工提交且 Schema 有效",
                    failure_route=ValidationRoute.ACCEPTED,
                )
            )

        for anomaly in anomalies:
            if human_confirmed:
                continue
            signals.append(
                ValidationSignal(
                    field_path=field_path,
                    rule=f"provider_anomaly.{anomaly.code}",
                    verdict=SignalVerdict.FAILED,
                    score=0.0,
                    message=anomaly.message,
                    observed_value=None,
                    expected="无提取异常",
                    failure_route=ValidationRoute.REVIEW_REQUIRED,
                )
            )

        if not human_confirmed:
            signals.extend(business_signals)
            signals.extend(self._format_signals(field_path, current_python, current_json))
        score = min(
            (signal.score for signal in signals if signal.rule != "image_resolution"), default=1.0
        )
        route = self._field_route(signals, score, thresholds)
        candidates = tuple(
            dict.fromkeys(
                [
                    *(evidence.candidate_values if evidence is not None else ()),
                    *(candidate for item in ocr for candidate in item.candidate_values),
                ]
            )
        )
        return FieldDecision(
            field_path=field_path,
            current_value=current_json,
            candidate_values=candidates,
            signals=tuple(signals),
            score=score,
            route=route,
            user_action=(
                self._user_action(signals) if route is not ValidationRoute.ACCEPTED else None
            ),
        )

    @staticmethod
    def _vision_signals(
        evidence: FieldEvidence,
        current_value: JsonValue,
    ) -> tuple[ValidationSignal, ...]:
        if evidence.readability is Readability.READABLE:
            readability_verdict = SignalVerdict.PASSED
            readability_score = 1.0
        elif evidence.readability is Readability.PARTIALLY_READABLE:
            readability_verdict = SignalVerdict.WARNING
            readability_score = 0.5
        else:
            readability_verdict = SignalVerdict.FAILED
            readability_score = 0.0
        readability_signal = ValidationSignal(
            field_path=evidence.field_path,
            rule="vision_readability",
            verdict=readability_verdict,
            score=readability_score,
            message=f"视觉可读性为 {evidence.readability.value}",
            observed_value=evidence.readability.value,
            expected=Readability.READABLE.value,
            failure_route=ValidationRoute.REVIEW_REQUIRED,
        )

        equivalent_amounts = (
            evidence.field_path in AMOUNT_FIELDS
            and single_amount(evidence.candidate_values) is not None
        )
        ambiguous = evidence.ambiguous or (
            len(evidence.candidate_values) > 1 and not equivalent_amounts
        )
        candidates_present = bool(evidence.candidate_values) or current_value is None
        candidates_passed = not ambiguous and candidates_present
        candidate_signal = ValidationSignal(
            field_path=evidence.field_path,
            rule="vision_candidates",
            verdict=SignalVerdict.PASSED if candidates_passed else SignalVerdict.FAILED,
            score=1.0 if candidates_passed else 0.4,
            message=(
                "视觉候选值唯一且无歧义"
                if candidates_passed
                else "视觉候选值存在歧义或缺少直接证据"
            ),
            observed_value=list(evidence.candidate_values),
            expected="零或一个无歧义直接候选；缺失值由 field_presence 单独判断",
            failure_route=ValidationRoute.REVIEW_REQUIRED,
        )
        return readability_signal, candidate_signal

    @classmethod
    def _ocr_signal(
        cls,
        field_path: str | None,
        current_value: JsonValue,
        evidence: FieldEvidence | None,
        observations: tuple[OCRFieldObservation, ...],
        threshold: float,
    ) -> ValidationSignal:
        vision_values = list(evidence.candidate_values) if evidence is not None else []
        if current_value is not None:
            vision_values.append(cls._text(current_value))
        ocr_values = [candidate for item in observations for candidate in item.candidate_values]
        match_score = max(
            (
                SequenceMatcher(None, cls._normalize(left), cls._normalize(right)).ratio()
                for left in vision_values
                for right in ocr_values
                if cls._normalize(left) and cls._normalize(right)
            ),
            default=0.0,
        )
        passed = bool(vision_values and ocr_values) and match_score >= threshold
        return ValidationSignal(
            field_path=field_path,
            rule="ocr_vision_consistency",
            verdict=SignalVerdict.PASSED if passed else SignalVerdict.FAILED,
            score=match_score,
            message="OCR 与 Vision 结果一致" if passed else "OCR 与 Vision 结果不一致",
            observed_value=cast(
                JsonValue,
                {
                    "vision_candidates": vision_values,
                    "ocr_candidates": ocr_values,
                },
            ),
            expected=f"相似度 >= {threshold}",
            failure_route=ValidationRoute.REVIEW_REQUIRED,
        )

    @staticmethod
    def _ocr_comparison_signal(
        comparison: OCRVisionComparison,
    ) -> ValidationSignal | None:
        if (
            comparison.outcome
            in {
                OCRComparisonOutcome.UNAVAILABLE,
                OCRComparisonOutcome.VISION_ONLY,
            }
            and not comparison.review_required
        ):
            return None
        passed = comparison.outcome in {
            OCRComparisonOutcome.CORROBORATED,
            OCRComparisonOutcome.CONSISTENT,
        }
        return ValidationSignal(
            field_path=comparison.canonical_field_path,
            rule="ocr_multi_source_comparison",
            verdict=SignalVerdict.PASSED if passed else SignalVerdict.FAILED,
            score=1.0 if passed else 0.0,
            message=(
                "当前表达等价已核验；原始多源比较记录保留"
                if passed
                and ("text_review.verified_expression_equivalence" in comparison.reason_codes)
                else "OCR 与 Vision 相互印证；该信号不代表业务真值"
                if passed
                else f"OCR 多源比对结果为 {comparison.outcome.value}"
            ),
            observed_value={
                "outcome": comparison.outcome.value,
                "vision_candidates": list(comparison.vision_candidates),
                "ocr_candidates": list(comparison.ocr_candidates),
                "supporting_sources": list(comparison.supporting_sources),
                "conflicting_sources": list(comparison.conflicting_sources),
                "reason_codes": list(comparison.reason_codes),
            },
            expected="corroborated；一致仅作为正向技术验证信号",
            failure_route=ValidationRoute.REVIEW_REQUIRED,
        )

    def _business_rule_signals(
        self,
        python_values: Mapping[str, object],
        json_values: Mapping[str, JsonValue],
    ) -> dict[str, tuple[ValidationSignal, ...]]:
        signals: dict[str, list[ValidationSignal]] = {}
        rules: list[
            tuple[
                str,
                tuple[str, ...],
                Callable[[tuple[Decimal, ...]], Decimal],
                str,
            ]
        ] = [
            (
                "business_rule.amount_total_consistency",
                ("invoice_total_amount", "invoice_total_tax_amount", "invoice_total_tax_price"),
                lambda values: values[0] + values[1] - values[2],
                "金额 + 税额 = 价税合计",
            ),
        ]
        for rule, fields, difference, expectation in rules:
            if not all(
                field in python_values and python_values[field] is not None for field in fields
            ):
                for field in fields:
                    if python_values.get(field) is not None:
                        signals.setdefault(field, []).append(
                            self._signal(
                                field,
                                rule,
                                passed=False,
                                failure_route=ValidationRoute.REVIEW_REQUIRED,
                                message="金额组缺少当前值，不能完成三项勾稽校验",
                                observed=None,
                                expected=expectation,
                            )
                        )
                continue
            try:
                values = tuple(Decimal(str(python_values[field])) for field in fields)
                delta = abs(difference(values))
            except (InvalidOperation, TypeError, ValueError):
                delta = Decimal("Infinity")
            observed = cast(JsonValue, {field: json_values.get(field) for field in fields})
            for field in fields:
                tolerance = self._policy.resolve(field).amount_tolerance
                passed = delta <= tolerance
                signals.setdefault(field, []).append(
                    ValidationSignal(
                        field_path=field,
                        rule=rule,
                        verdict=SignalVerdict.PASSED if passed else SignalVerdict.FAILED,
                        score=1.0 if passed else 0.0,
                        message=f"{rule} 通过" if passed else f"{rule} 不一致",
                        observed_value=observed,
                        expected=f"{expectation}，误差 <= {tolerance}",
                        failure_route=ValidationRoute.REVIEW_REQUIRED,
                    )
                )
        return {field: tuple(items) for field, items in signals.items()}

    @staticmethod
    def _format_signals(
        field_path: str | None,
        python_value: object,
        json_value: JsonValue,
    ) -> tuple[ValidationSignal, ...]:
        if field_path is None or json_value is None:
            return ()
        leaf_name = field_path.rsplit(".", 1)[-1]
        if leaf_name in {"invoice_date", "bookkeeping_datetime"}:
            passed = isinstance(python_value, (date, datetime))
            return (
                EvidenceBasedExtractionValidator._signal(
                    field_path,
                    "format.date",
                    passed=passed,
                    failure_route=ValidationRoute.REVIEW_REQUIRED,
                    message="日期类型有效" if passed else "日期格式无效",
                    observed=json_value,
                    expected="ISO date/datetime compatible with InvoiceExtraction",
                ),
            )
        if leaf_name == "currency":
            passed = isinstance(python_value, str)
            return (
                EvidenceBasedExtractionValidator._signal(
                    field_path,
                    "format.currency",
                    passed=passed,
                    failure_route=ValidationRoute.REVIEW_REQUIRED,
                    message="币种字符串类型有效" if passed else "币种类型无效",
                    observed=json_value,
                    expected="Schema nullable string",
                ),
            )
        if leaf_name in _IDENTIFIER_FIELDS:
            passed = isinstance(python_value, str)
            return (
                EvidenceBasedExtractionValidator._signal(
                    field_path,
                    "format.identifier",
                    passed=passed,
                    failure_route=ValidationRoute.REVIEW_REQUIRED,
                    message="编号字符串类型有效" if passed else "编号类型无效",
                    observed=json_value,
                    expected="Schema nullable string",
                ),
            )
        return ()

    @staticmethod
    def _field_route(
        signals: list[ValidationSignal],
        score: float,
        thresholds: ValidationThresholds,
    ) -> ValidationRoute:
        signals = [signal for signal in signals if signal.rule != "image_resolution"]
        if any(
            signal.verdict is not SignalVerdict.PASSED
            and signal.failure_route is ValidationRoute.REJECTED
            and signal.score <= thresholds.reject_threshold
            for signal in signals
        ):
            return ValidationRoute.REJECTED
        if score < thresholds.accept_threshold or any(
            signal.verdict is not SignalVerdict.PASSED for signal in signals
        ):
            return ValidationRoute.REVIEW_REQUIRED
        return ValidationRoute.ACCEPTED

    @staticmethod
    def _overall_route(decisions: tuple[FieldDecision, ...]) -> ValidationRoute:
        routes = {decision.route for decision in decisions}
        if ValidationRoute.REJECTED in routes:
            return ValidationRoute.REJECTED
        if ValidationRoute.REVIEW_REQUIRED in routes:
            return ValidationRoute.REVIEW_REQUIRED
        return ValidationRoute.ACCEPTED

    @staticmethod
    def _issues(decisions: tuple[FieldDecision, ...]) -> tuple[ValidationIssue, ...]:
        unique: dict[tuple[str, str, str | None], ValidationIssue] = {}
        for decision in decisions:
            if decision.route is ValidationRoute.ACCEPTED:
                continue
            for signal in decision.signals:
                if signal.verdict is SignalVerdict.PASSED or signal.rule == "image_resolution":
                    continue
                issue = ValidationIssue(
                    code=signal.rule,
                    message=signal.message,
                    field_path=decision.field_path,
                )
                unique[(issue.code, issue.message, issue.field_path)] = issue
        return tuple(unique.values())

    @staticmethod
    def _user_action(signals: list[ValidationSignal]) -> str:
        rules = {
            signal.rule
            for signal in signals
            if signal.verdict is not SignalVerdict.PASSED and signal.rule != "image_resolution"
        }
        if "image_clarity" in rules:
            return "请核对该字段可读性；确实模糊时提供更清晰原件，或人工核对该字段。"
        if "field_presence" in rules:
            return "请查看原始文档并填写该字段；文档未提供时请明确提交 null。"
        if any(rule.startswith("business_rule.") for rule in rules):
            return "请核对原始金额、税额及合计关系，并提交完整修正值。"
        if any(rule.startswith("format.") for rule in rules):
            return "请按原始文档核对字段格式并提交修正值。"
        if rules & {
            "ocr_multi_source_comparison",
            "ocr_vision_consistency",
            "vision_candidates",
            "vision_evidence_presence",
        }:
            return "请在候选值之间核对原始文档，并提交明确的最终值。"
        return "请核对原始文档并提交该字段的明确值和修正原因。"

    @staticmethod
    def _quality_for_evidence(
        evidence: FieldEvidence | None,
        quality: tuple[PageQuality, ...],
    ) -> PageQuality | None:
        if not quality:
            return None
        if evidence is not None and evidence.page_number is not None:
            for page in quality:
                if page.page_number == evidence.page_number:
                    return page
        return min(
            quality,
            key=lambda page: (page.clarity_score, page.width * page.height, page.page_number),
        )

    @staticmethod
    def _group_ocr(
        observations: tuple[OCRFieldObservation, ...],
    ) -> dict[str, tuple[OCRFieldObservation, ...]]:
        grouped: dict[str, list[OCRFieldObservation]] = {}
        for observation in observations:
            grouped.setdefault(observation.field_path, []).append(observation)
        return {path: tuple(items) for path, items in grouped.items()}

    @staticmethod
    def _group_ocr_comparisons(
        comparisons: tuple[OCRVisionComparison, ...],
    ) -> dict[str, OCRVisionComparison]:
        grouped: dict[str, OCRVisionComparison] = {}
        for comparison in sorted(
            comparisons,
            key=lambda item: (
                item.canonical_field_path,
                item.outcome.value,
                item.reason_codes,
            ),
        ):
            grouped.setdefault(comparison.canonical_field_path, comparison)
        return grouped

    @staticmethod
    def _group_anomalies(
        anomalies: tuple[ExtractionAnomaly, ...],
    ) -> dict[str | None, tuple[ExtractionAnomaly, ...]]:
        grouped: dict[str | None, list[ExtractionAnomaly]] = {}
        for anomaly in anomalies:
            # 技术运行／分辨率提示保留在结果中，不参与业务字段评分。
            if anomaly.field_path is None and anomaly.code in {
                "field_pattern.shadow_matching_unavailable",
                "batch_native_resolution_low",
            }:
                continue
            grouped.setdefault(anomaly.field_path, []).append(anomaly)
        return {path: tuple(items) for path, items in grouped.items()}

    @staticmethod
    def _signal(
        field_path: str | None,
        rule: str,
        *,
        passed: bool,
        failure_route: ValidationRoute,
        message: str,
        observed: JsonValue,
        expected: str,
    ) -> ValidationSignal:
        return ValidationSignal(
            field_path=field_path,
            rule=rule,
            verdict=SignalVerdict.PASSED if passed else SignalVerdict.FAILED,
            score=1.0 if passed else 0.0,
            message=message,
            observed_value=observed,
            expected=expected,
            failure_route=failure_route,
        )

    @staticmethod
    def _normalize(value: str) -> str:
        return "".join(character.casefold() for character in value if character.isalnum())

    @staticmethod
    def _text(value: JsonValue) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
