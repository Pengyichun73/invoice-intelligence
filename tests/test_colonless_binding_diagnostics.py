"""无冒号关联的真实框选择与只读诊断契约。"""

from dataclasses import asdict, replace

import pytest

from invoice_intelligence.api.schemas.workflows import FieldBindingEvidenceResponse
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
    _LabelMatch,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingEvidence,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver
from tests.test_current_layout import observation
from tests.test_pattern_requalification import setup_binding


@pytest.mark.parametrize("duplicate", [False, True])
def test_dncn_nearest_value_uses_current_row_and_never_next_label(duplicate):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    definitions = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(),
        template_feature_fields=(),
    ).read_field_semantics(InvoiceExtraction, "5.0.0", FieldSemanticCatalogVersion("synthetic"))
    items = (
        observation("DN/CN标识", (50, 930, 163, 957)),
        observation("否", (278, 930, 308, 959)),
        observation("附言", (45, 968, 97, 1005)),
        observation("SYNTHETIC", (278, 968, 371, 1000)),
    )
    if duplicate:
        items = (*items, observation("否", (340, 930, 365, 959)))
    selected = service._nearest_value_observation(items[0], (), items, definitions, ("is_seal",))
    assert selected == (None if duplicate else items[1])


@pytest.mark.parametrize(
    "reasons,box,expected",
    [
        (("field_binding.value_type_unavailable",), None, "value_link_missing"),
        (("field_binding.score_below_acceptance",), (200, 10, 250, 30), "score_insufficient"),
        (("ocr_comparison.source_conflict",), (200, 10, 250, 30), "source_competition"),
        ((), (200, 10, 250, 30), "structure_unverified"),
    ],
)
def test_response_adds_typed_diagnostics_without_changing_saved_evidence(reasons, box, expected):
    evidence = FieldBindingEvidence(
        "evidence",
        "document",
        1,
        "page",
        "名称",
        "名称",
        (),
        bounding_box=(10, 10, 100, 30),
        current_value_box=box,
        association_reason_codes=(*reasons, "ocr_comparison.structure:key_value_rows"),
    )
    saved = asdict(evidence)
    response = FieldBindingEvidenceResponse.model_validate(saved)
    assert "diagnostics" not in saved
    assert response.diagnostics.main_reason == expected
    assert response.diagnostics.structure_type == "key_value_rows"
    assert response.diagnostics.label_box == evidence.bounding_box
    assert response.diagnostics.value_box == box
    assert response.diagnostics.top1_score is None
    assert response.model_dump(exclude={"diagnostics"}) == saved


def test_structure_diagnostic_never_turns_verified_association_into_failure():
    _, evidence, _, _ = setup_binding()
    evidence = replace(
        evidence,
        association_reason_codes=(
            "current_association_verified",
            "ocr_comparison.structure:key_value_rows",
        ),
    )
    result = DeterministicMultiSourceOCRComparisonService._check_association_competition([evidence])
    assert result[0].association_verified
    assert "current_association_verified" in result[0].association_reason_codes


def test_structure_explanation_is_not_an_association_failure():
    binding, evidence, definitions, _ = setup_binding()
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    service._binding_service = binding
    items = (
        observation("DN/CN标识", (50, 932, 163, 957)),
        observation("否", (278, 930, 308, 959)),
        observation("附言", (45, 968, 97, 1005)),
        observation("SYNTHETIC NOTE", (278, 968, 371, 1000)),
    )
    label = _LabelMatch(items[0].observed_text, None, ("is_seal",))
    evidence = replace(
        evidence,
        observed_label=items[0].observed_text,
        bounding_box=(50, 932, 163, 957),
        current_value_text="否",
        current_value_box=(278, 930, 308, 959),
        candidate_field_paths=("is_seal",),
    )
    result = service._association_evidence(
        evidence,
        items[0],
        label,
        items,
        definitions,
        None,
        items[1],
    )
    assert result.association_verified
    assert "ocr_comparison.structure:key_value_rows" in result.association_reason_codes
    assert "current_association_verified" in result.association_reason_codes
