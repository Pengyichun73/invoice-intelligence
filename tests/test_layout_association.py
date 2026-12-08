from invoice_intelligence.application.services.layout_association import (
    score_layout_association,
)
from invoice_intelligence.domain.extraction import RawOCRObservation


def observation(text: str, box: tuple[int, int, int, int]) -> RawOCRObservation:
    return RawOCRObservation(
        source_id="layout-test", provider_name="paddleocr", provider_version="1",
        model_version="1", page_number=1, observed_text=text,
        normalized_text=text.casefold(), bounding_box=box, provider_score=0.99,
    )


def test_layout_score_uses_relative_geometry_and_structure():
    label = observation("公司名", (100, 100, 150, 130))
    value = observation("示例公司", (220, 100, 420, 130))
    metrics = score_layout_association(
        label, value, (label, value), relation="adjacent",
        structure_verified=True, value_type_compatible=True,
        text_matches=True, region_verified=True,
    )
    assert metrics.layout_association_score > 0.6
    assert metrics.geometry_score > 0.5


def test_layout_score_penalizes_competing_value_boxes():
    label = observation("金额", (100, 100, 150, 130))
    first = observation("100.00", (220, 100, 300, 130))
    second = observation("100.00", (220, 150, 300, 180))
    clean = score_layout_association(
        label, first, (label, first), relation="summary",
        structure_verified=True, value_type_compatible=True,
        text_matches=True, region_verified=True,
    )
    competing = score_layout_association(
        label, first, (label, first, second), relation="summary",
        structure_verified=True, value_type_compatible=True,
        text_matches=True, region_verified=True, competing_values=1,
    )
    assert competing.competition_penalty > clean.competition_penalty
    assert competing.layout_association_score < clean.layout_association_score
