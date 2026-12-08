"""合成版块与双语标签回归；不调用外部服务。"""

from dataclasses import replace

import pytest

from invoice_intelligence.application.services.current_layout import (
    compose_semantic_context,
    explicit_party_label,
    key_value_row,
)
from invoice_intelligence.application.services.label_fragments import (
    classify_label_suffix,
    core_label_text,
    is_non_target_sequence_label,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService as Comparison,
)
from invoice_intelligence.domain.field_semantics import normalize_field_label
from tests.test_current_layout import observation
from tests.test_pattern_requalification import setup_binding


@pytest.mark.parametrize("text,expected", [
    ("序号", True), ("序号：1", True), ("行号 1", True),
    ("批号", False), ("批次号", False), ("凭证号", False),
    ("序号ABC", False), ("产品序号描述", False),
])
def test_sequence_is_not_a_batch_alias(text, expected):
    assert is_non_target_sequence_label(text) is expected


@pytest.mark.parametrize("suffix,kind", [
    ("（金额合计）", "qualifier"), ("（不含税）", "qualifier"),
    ("Indicator", "description"), ("Invoice Number", "description"),
    ("Gross", "qualifier"), ("Net", "qualifier"), ("Buyer Name", "qualifier"),
    ("Seller", "qualifier"),
    ("001-ABC", "value"), ("CNY", "value"), ("（某家公司）", "ambiguous"),
])
def test_suffix_classification(suffix, kind):
    assert classify_label_suffix(suffix).kind == kind


@pytest.mark.parametrize("text,head,expected", [
    ("未税金额 (金额合计)", "未税金额", None),
    ("DN / CN Indicator", "dn/cn", None),
    ("币种 CNY", "币种", "CNY"),
    ("PO号 001-ABC", "po号", "001-ABC"),
    ("公司名称: 示例公司", "公司名称", "示例公司"),
])
def test_prefix_does_not_turn_metadata_into_value(text, head, expected):
    parts = Comparison._split_label_prefix(text, normalize_field_label(head))
    assert parts is not None
    assert parts[1] == expected


@pytest.mark.parametrize("suffix", ["Gross", "Net", "Buyer Name", "Seller", "Total Amount"])
def test_unapproved_business_modifier_cannot_match_bare_prefix(suffix):
    assert Comparison._split_label_prefix(f"名称 {suffix}", normalize_field_label("名称")) is None
    assert core_label_text(f"名称 {suffix}") == f"名称 {suffix}"


@pytest.mark.parametrize("scale,shift", [(0.5, 0), (1, 60), (3, 270)])
def test_repeated_columns_exclude_other_panel_but_preserve_real_competition(scale, shift):
    def item(text, box):
        return observation(text, tuple(n * scale + shift for n in box))

    items = (
        item("发票备注", (40, 100, 120, 120)),
        item("NOTE-A", (220, 100, 360, 120)),
        item("批次编码", (40, 145, 120, 165)),
        item("BATCH001", (220, 145, 360, 165)),
        item("凭证号", (40, 190, 120, 210)),
        item("交付说明", (620, 110, 710, 130)),
        item("DELIVERY-A", (800, 110, 930, 130)),
        item("相关单据", (620, 145, 710, 165)),
        item("OTHER-001", (800, 145, 930, 165)),
        item("其他", (620, 190, 680, 210)),
        item("SITE", (800, 190, 930, 210)),
    )
    row = key_value_row(items[2], items)
    assert row is not None and row.candidates == (items[3],)
    missing = key_value_row(items[4], items)
    assert missing is not None and missing.candidates == ()
    assert missing.region.kind == "key_value_rows_unverified"
    competing = item("BATCH002", (400, 145, 530, 165))
    row = key_value_row(items[2], (*items, competing))
    assert row is not None and set(row.candidates) == {items[3], competing}


def test_bilingual_description_uses_verified_parent_row_value():
    items = (
        observation("入账日期", (700, 100, 790, 122)),
        observation("2025-01-02", (930, 100, 1070, 122)),
        observation("单据类型", (700, 145, 790, 167)),
        observation("正常发票(INV)", (930, 145, 1090, 167)),
        observation("DN / CN Indicator", (700, 167, 850, 189)),
    )
    row = key_value_row(items[4], items)
    assert row is not None and row.candidates == (items[3],)
    assert row.region.kind == "bilingual_key_value_row"


def test_role_label_support_does_not_guess_from_company_value():
    assert explicit_party_label(observation("销售方名称", (10, 10, 100, 30))) == "seller_name"
    assert explicit_party_label(observation("购买方名称", (10, 10, 100, 30))) == "buyer_name"
    assert explicit_party_label(observation("公司名称", (10, 10, 100, 30))) is None
    assert explicit_party_label(observation("名称", (10, 10, 100, 30))) is None


def test_qualifier_keeps_original_fragment_reference():
    anchor = observation("未税金额（金额合计）", (10, 10, 160, 30))
    value = observation("100.00", (200, 10, 280, 30))
    context = compose_semantic_context(anchor, value, (anchor, value))
    fragments = [c for c in context.components if c.kind in {"label", "qualifier"}]
    assert [c.text for c in fragments] == ["未税金额", "（金额合计）"]
    assert all(c.ocr_reference and c.text_span for c in fragments)


@pytest.mark.parametrize("case", [
    "unique", "different_scope", "independent_claim", "role_conflict",
])
def test_bilingual_label_only_corroboration_requires_unique_current_role(case):
    from invoice_intelligence.application.services.current_layout import scope
    from invoice_intelligence.application.services.field_association_contract import (
        corroborated_label_only_observation,
    )
    from invoice_intelligence.domain.field_semantics import FieldBindingStatus

    _, original, _, _ = setup_binding()
    anchor = observation("购买方名称", (10, 10, 100, 30))
    value = observation("示例采购有限公司", (200, 10, 380, 30))
    path = "buyer_name"
    candidate = replace(original.association_candidates[0], field_path=path,
                        value_text=value.observed_text, value_box=value.bounding_box,
                        source_scope=scope(anchor))
    owner = replace(original, observed_label=anchor.observed_text, bounding_box=anchor.bounding_box,
                    candidate_field_paths=(path,),
                    current_value_text=value.observed_text, current_value_box=value.bounding_box,
                    association_candidates=(candidate,), role_support=(path,),
                    association_verified=True, current_value_unique=True,
                    binding_decision=replace(original.binding_decision,
                                             status=FieldBindingStatus.ACCEPTED,
                                             selected_canonical_field_path=path,
                                             requires_review=False,
                                             reason_codes=("field_binding.accepted",)))
    duplicate = replace(owner, evidence_id="visual-duplicate",
                        observed_label="购买方名称 Name",
                        association_verified=False, current_value_unique=False,
                        current_value_text=None, current_value_box=None, association_candidates=(),
                        association_reason_codes=(), role_support=(),
                        binding_decision=replace(owner.binding_decision,
                            evidence_id="visual-duplicate",
                            status=FieldBindingStatus.REVIEW_REQUIRED,
                            selected_canonical_field_path=None,
                            requires_review=True,
                            reason_codes=("field_binding.score_below_acceptance",)))
    if case == "different_scope":
        anchor = replace(anchor, source_reference="another-scope")
    elif case == "independent_claim":
        duplicate = replace(duplicate, current_value_text="另一主体")
    elif case == "role_conflict":
        duplicate = replace(duplicate, role_conflicts=("seller_name",))
    assert corroborated_label_only_observation(
        duplicate, owner, path, raw_observations=(anchor, value),
    ) is (case == "unique")
