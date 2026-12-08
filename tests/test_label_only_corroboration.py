"""重复标签支持只来自当前独立、唯一、同范围的真实关联。"""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.field_association_contract import (
    corroborated_label_only_observation,
    ocr_source_scope,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
)
from invoice_intelligence.domain.extraction import ExtractionResult, OCRFieldObservation
from invoice_intelligence.domain.field_patterns import FieldPatternMatchReference
from invoice_intelligence.domain.field_semantics import FieldBindingStatus
from tests.test_current_layout import observation
from tests.test_pattern_requalification import setup_binding


@pytest.mark.parametrize(
    "case",
    [
        "unique",
        "budget_note",
        "second_summary",
        "different_value",
        "wrong_scope",
        "wrong_page",
        "raw_anomaly",
        "has_value",
        "type_failure",
        "structural_failure",
    ],
)
def test_summary_label_requires_unique_saved_row(case):
    from invoice_intelligence.application.services.current_layout import scope

    _, link, _, _ = setup_binding()
    raw = (
        observation("不含税金额", (10, 100, 100, 120)),
        observation("¥ 1,200.00", (200, 100, 290, 120)),
        observation("税额", (10, 150, 100, 170)),
        observation("0.00", (200, 150, 290, 170)),
    )
    path = "invoice_total_amount"
    owner = replace(
        link,
        observed_label="不含税金额",
        bounding_box=raw[0].bounding_box,
        current_value_text=raw[1].observed_text,
        current_value_box=raw[1].bounding_box,
        candidate_field_paths=(path,),
        binding_decision=replace(
            link.binding_decision,
            status=FieldBindingStatus.ACCEPTED,
            selected_canonical_field_path=path,
            requires_review=False,
        ),
        association_candidates=(
            replace(
                link.association_candidates[0],
                field_path=path,
                source_scope=scope(raw[0]),
                value_box=raw[1].bounding_box,
                value_text=raw[1].observed_text,
            ),
        ),
    )
    label = replace(
        owner,
        evidence_id="old-label",
        current_value_text=None,
        current_value_box=None,
        current_value_source=None,
        current_value_unique=False,
        association_verified=False,
        association_candidates=(),
        association_reason_codes=(),
        binding_decision=replace(
            owner.binding_decision,
            evidence_id="old-label",
            status=FieldBindingStatus.REVIEW_REQUIRED,
            requires_review=True,
            selected_canonical_field_path=None,
            reason_codes=("field_binding.score_below_acceptance",),
        ),
    )
    if case == "budget_note":
        label = replace(label, association_reason_codes=("field_pattern.input_groups_bounded",))
    elif case == "second_summary":
        raw += (
            observation("不含税金额", (10, 200, 100, 220)),
            observation("¥ 1,200.00", (200, 200, 290, 220)),
        )
    elif case == "different_value":
        raw = (raw[0], replace(raw[1], observed_text="¥ 1,300.00"), *raw[2:])
    elif case == "wrong_scope":
        raw = tuple(replace(item, source_reference="other") for item in raw)
    elif case == "wrong_page":
        raw = tuple(replace(item, page_number=2) for item in raw)
    elif case == "raw_anomaly":
        raw = (raw[0], replace(raw[1], anomalies=("source_corrupt",)), *raw[2:])
    elif case == "has_value":
        label = replace(label, current_value_text="1200")
    elif case == "type_failure":
        label = replace(
            label,
            binding_decision=replace(
                label.binding_decision, reason_codes=("field_binding.value_type_incompatible",)
            ),
        )
    elif case == "structural_failure":
        label = replace(label, association_reason_codes=("field_binding.structure_unverified",))
    assert corroborated_label_only_observation(label, owner, path, raw_observations=raw) is (
        case in {"unique", "budget_note"}
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("¥ 1,200.00", "number"),
        ("￥0.00", "number"),
        ("1,234.50", "number"),
        ("2026-10-17", "date"),
        ("000123", "number"),
        ("PO-0012", "string"),
        (None, None),
        ("", None),
    ],
)
def test_unknown_label_value_type_uses_existing_parsers_without_changing_text(value, expected):
    assert (
        DeterministicMultiSourceOCRComparisonService._infer_observed_type(
            value,
            (),
            (),
        )
        == expected
    )


@pytest.mark.parametrize(
    "case",
    [
        "resolved",
        "wrong_scope",
        "different_page",
        "has_value",
        "type_failure",
        "label_without_type",
        "value_without_type",
        "provider_anomaly",
        "multiple_owners",
        "unverified_owner",
    ],
)
def test_duplicate_label_requires_exact_current_corroboration(case):
    _, link, definitions, _ = setup_binding()
    observation = OCRFieldObservation(
        field_path="invoice_number",
        page_number=1,
        candidate_values=(link.current_value_text,),
        source_id="ocr",
        provider_name="mock",
        provider_version="1",
        model_version="1",
        source_reference="page:1",
        bounding_box=link.current_value_box,
        binding_status=FieldBindingStatus.ACCEPTED,
    )
    scope = ocr_source_scope(
        page_number=1,
        source_id="ocr",
        provider_name="mock",
        provider_version="1",
        model_version="1",
        source_reference="page:1",
    )
    owner = replace(
        link,
        binding_decision=replace(
            link.binding_decision,
            status=FieldBindingStatus.ACCEPTED,
            selected_canonical_field_path="invoice_number",
            requires_review=False,
        ),
        association_candidates=tuple(
            replace(c, source_scope=scope) for c in link.association_candidates
        ),
    )
    duplicate = replace(
        owner,
        evidence_id="duplicate",
        current_value_text=None,
        current_value_box=None,
        current_value_source=None,
        current_value_unique=False,
        association_verified=False,
        association_candidates=(),
        association_reason_codes=(),
        binding_decision=replace(
            owner.binding_decision,
            evidence_id="duplicate",
            status=FieldBindingStatus.REVIEW_REQUIRED,
            selected_canonical_field_path=None,
            requires_review=True,
            reason_codes=("field_binding.score_below_acceptance",),
        ),
    )
    if case == "wrong_scope":
        observation = replace(observation, source_id="other")
    elif case == "different_page":
        duplicate = replace(duplicate, page_number=2)
    elif case == "has_value":
        duplicate = replace(duplicate, current_value_text="DIFFERENT")
    elif case == "type_failure":
        duplicate = replace(
            duplicate,
            binding_decision=replace(
                duplicate.binding_decision,
                reason_codes=("field_binding.value_type_incompatible",),
            ),
        )
    elif case in {"label_without_type", "value_without_type"}:
        duplicate = replace(
            duplicate,
            observed_value_type=None,
            current_value_text="OTHER" if case == "value_without_type" else None,
            binding_decision=replace(
                duplicate.binding_decision,
                reason_codes=("field_binding.value_type_unavailable",),
            ),
        )
    elif case == "provider_anomaly":
        observation = replace(observation, anomalies=("source_corrupt",))
    elif case == "unverified_owner":
        owner = replace(owner, association_verified=False)
    links = (duplicate, owner)
    if case == "multiple_owners":
        links += (
            replace(
                owner,
                evidence_id="second",
                binding_decision=replace(
                    owner.binding_decision,
                    evidence_id="second",
                ),
            ),
        )
    unresolved = {}
    DeterministicMultiSourceOCRComparisonService._merge_visual_binding_uncertainty(
        links,
        {d.canonical_field_path: d for d in definitions},
        unresolved,
        observations=(observation,),
    )
    assert ("invoice_number" not in unresolved) is (case in {"resolved", "label_without_type"})


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_anomaly", [None, "ocr_value_unresolved", "provider_corrupt"])
async def test_exact_requalification_clears_only_obsolete_binding_anomaly(extra_anomaly):
    binding, link, _, _ = setup_binding()
    scope = ocr_source_scope(
        page_number=1,
        source_id="ocr",
        provider_name="mock",
        provider_version="1",
        model_version="1",
        source_reference="page:1",
    )
    link = replace(
        link,
        association_candidates=tuple(
            replace(c, source_scope=scope) for c in link.association_candidates
        ),
        pattern_matches=(
            FieldPatternMatchReference(
                "c00",
                "invoice_number",
                "equivalent",
                ("example",),
                applied_to_ranking=True,
                reason_codes=("field_pattern.selected_current_value",),
            ),
        ),
    )
    observation = OCRFieldObservation(
        field_path="invoice_number",
        page_number=1,
        candidate_values=(link.current_value_text,),
        source_id="ocr",
        provider_name="mock",
        provider_version="1",
        model_version="1",
        source_reference="page:1",
        bounding_box=link.current_value_box,
        anomalies=("ocr_field_binding_unresolved", *((extra_anomaly,) if extra_anomaly else ())),
        binding_status=FieldBindingStatus.REVIEW_REQUIRED,
    )
    result = ExtractionResult(
        None, (), (), ocr_observations=(observation,), field_binding_evidence=(link,)
    )
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    service._schema_version = "4.0.0"
    service._binding_service = binding
    service.compare_bound = AsyncMock(side_effect=lambda **kwargs: kwargs["result"])
    updated = await service.requalify_patterns(
        tenant_id="tenant", document_type="InvoiceExtraction", result=result
    )
    assert updated.ocr_observations[0].binding_status is FieldBindingStatus.ACCEPTED
    assert updated.ocr_observations[0].anomalies == ((extra_anomaly,) if extra_anomaly else ())
