from dataclasses import replace

import pytest

from invoice_intelligence.api.schemas.workflows import SemanticContextResponse
from invoice_intelligence.application.services.current_layout import (
    compose_semantic_context,
    party_region,
    reference,
    table_column,
)
from invoice_intelligence.application.services.field_association_contract import (
    semantic_context_from_state,
    semantic_context_to_state,
)
from invoice_intelligence.domain.semantic_context import SemanticComponent, SemanticContext
from tests.test_current_layout import observation


def test_retrieval_query_keeps_verified_parent_and_leaf_without_unverified_neighbors():
    from invoice_intelligence.application.services.field_semantic_binding import (
        FieldSemanticBindingService,
    )
    from tests.test_pattern_requalification import setup_binding

    service, link, definitions, _ = setup_binding()
    context = SemanticContext(
        (
            SemanticComponent(
                "parent", "销售方信息", "region_title", (0, 0, 100, 20), "page", True
            ),
            SemanticComponent("leaf", "名称", "label", (0, 25, 50, 45), "page", True, "parent"),
            SemanticComponent(
                "other", "购买方信息", "region_title", (120, 0, 220, 20), "page", False
            ),
        )
    )
    link = replace(link, observed_label="名称", normalized_label="名称", semantic_context=context)
    query = FieldSemanticBindingService._query_text(link, definitions)
    assert "销售方信息" in query
    assert "名称" in query
    assert "购买方信息" not in query
    assert "VERIFIED_SEMANTIC_PATH" in query


def test_unknown_headers_produce_column_candidates_not_nearest_winner():
    items = generic_table()
    column = table_column(items[2], items)
    assert column is not None
    assert column.candidates == (items[4], items[7])
    assert all(
        "12.00" != c.text for c in compose_semantic_context(items[2], items[7], items).components
    )


def test_same_ocr_box_fragments_keep_offsets_and_generic_qualifier():
    anchor = observation("金额（不含税）", (10, 10, 110, 30))
    value = observation("12.00", (120, 10, 160, 30))
    context = compose_semantic_context(anchor, value, (anchor, value))
    assert context.display_label == "金额／（不含税）"
    assert {c.ocr_reference for c in context.components} == {reference(anchor)}
    for c in context.components:
        assert c.bounding_box == anchor.bounding_box
        assert anchor.observed_text[slice(*c.text_span)] == c.text
    assert semantic_context_from_state(semantic_context_to_state(context)) == context


def test_row_head_is_current_context_not_a_fabricated_business_label():
    items = generic_table()
    row_name = replace(items[4], observed_text="Synthetic item", normalized_text="Synthetic item")
    context = compose_semantic_context(items[3], items[5], (*items[:4], row_name, *items[5:]))
    assert context.components[-1].kind == "row_header"
    assert context.components[-1].reference_id == reference(row_name)
    assert "Synthetic item" not in context.verified_labels


@pytest.mark.asyncio
async def test_pattern_structure_is_approved_value_blind_and_versioned():
    from tests.test_field_patterns import source

    provider, example, link = source()
    approved = SemanticComponent("r1", link["observed_label"], "label", (10, 10, 30, 30), "s", True)
    private = replace(approved, reference_id="r2", text="PRIVATE_ROW_VALUE", kind="row_header")
    link["semantic_context"] = semantic_context_to_state(SemanticContext((approved, private)))
    pattern = await provider.resolve_pattern(example)
    assert pattern is not None
    assert pattern.semantic_context == (("label", link["observed_label"]),)
    assert pattern.semantic_context_version == "semantic_context_v1"
    assert "PRIVATE_ROW_VALUE" not in str(pattern.payload())


def test_state_and_association_roundtrip_preserves_semantic_references():
    from invoice_intelligence.application.services.field_association_contract import (
        associations_from_state,
        associations_to_state,
    )
    from invoice_intelligence.domain.field_semantics import FieldValueAssociation
    from invoice_intelligence.workflow.state import (
        field_binding_evidence_from_state,
        field_binding_evidence_to_state,
    )
    from tests.test_field_binding_manual_selection import make_evidence

    context = SemanticContext(
        (SemanticComponent("r", "Header", "label", (0, 0, 10, 10), "s", True),)
    )
    link = replace(make_evidence(), semantic_context=context)
    assert field_binding_evidence_from_state(field_binding_evidence_to_state(link)) == link
    candidate = FieldValueAssociation(
        "invoice_number", (20, 0, 50, 10), "001", "s", "adjacent", 1.0, semantic_context=context
    )
    assert associations_from_state(associations_to_state((candidate,))) == (candidate,)


def generic_table(scale=1, shift=0):
    def item(text, box):
        return observation(text, tuple(n * scale + shift for n in box))

    return (
        item("结算信息", (90, 10, 400, 30)),
        item("本币", (90, 40, 400, 60)),
        item("未知净额", (100, 70, 160, 90)),
        item("未知费用", (300, 70, 360, 90)),
        item("12.00", (110, 110, 150, 130)),
        item("0", (310, 110, 350, 130)),
        item("总计", (10, 300, 60, 320)),
        item("12.00", (110, 300, 150, 320)),
        item("0", (310, 300, 350, 320)),
    )


@pytest.mark.parametrize("scale,shift", [(1, 0), (2, 100)])
def test_generic_multilevel_path_with_distant_summary(scale, shift):
    items = generic_table(scale, shift)
    result = compose_semantic_context(items[2], items[7], items)
    assert result.display_label == "结算信息／本币／未知净额／总计"
    assert result.value_reference == reference(items[7])
    assert [c.kind for c in result.components] == [
        "group_header",
        "group_header",
        "column_header",
        "summary",
    ]
    assert "12.00" not in result.display_label
    assert semantic_context_from_state(semantic_context_to_state(result)) == result
    response = SemanticContextResponse.model_validate(semantic_context_to_state(result))
    assert response.display_label == result.display_label


def test_column_requires_cross_column_witness_and_scope():
    items = generic_table()
    no_witness = (items[2], items[3], items[7])
    result = compose_semantic_context(items[2], items[7], no_witness)
    assert result.display_label == "未知净额"
    assert result.components[0].kind == "label"
    other_scope = tuple(
        replace(o, page_number=2) if o in (items[5], items[8]) else o for o in items
    )
    assert compose_semantic_context(items[2], items[7], other_scope).components[-1].kind == "label"
    with pytest.raises(ValueError, match="source scope"):
        compose_semantic_context(items[2], replace(items[7], page_number=2), items)


def test_repeated_header_and_summary_competition_do_not_compose():
    items = generic_table()
    repeat = observation("未知净额", (100, 180, 160, 200))
    result = compose_semantic_context(items[2], items[7], (*items, repeat))
    assert "semantic_context.repeated_header_boundary" in result.reason_codes
    assert result.display_label == "未知净额"
    duplicate = observation("小计", (65, 300, 100, 320))
    result = compose_semantic_context(items[2], items[7], (*items, duplicate))
    assert "semantic_context.summary_competition" in result.reason_codes
    assert not any(c.verified and c.kind == "summary" for c in result.components)


def test_qualifier_requires_verified_parent_and_keeps_original_box():
    parent = observation("价税合计", (10, 10, 110, 30))
    qualifier = observation("（小写）", (120, 10, 180, 30))
    value = observation("12.00", (190, 10, 240, 30))
    orphan = compose_semantic_context(qualifier, value, (qualifier, value))
    assert not orphan.display_label
    assert "semantic_context.qualifier_parent_unverified" in orphan.reason_codes
    valid = compose_semantic_context(
        qualifier,
        value,
        (parent, qualifier, value),
        parent_labels=(reference(parent),),
    )
    assert valid.display_label == "价税合计／（小写）"
    assert valid.components[-1].bounding_box == qualifier.bounding_box


def test_party_context_requires_container_not_nearest_title():
    title = observation("购方信息", (10, 10, 100, 30))
    name = observation("名称", (10, 40, 80, 60))
    tax = observation("纳税人识别号", (10, 70, 100, 90))
    value = observation("Synthetic Buyer", (110, 40, 230, 60))
    boundary = observation("发票信息", (10, 110, 100, 130))
    items = (title, name, tax, value, boundary)
    region = party_region(name, items)
    result = compose_semantic_context(name, value, items, region=region, region_verified=True)
    assert result.display_label == "购方信息／名称"
    assert compose_semantic_context(name, value, items).display_label == "名称"


def test_party_boundary_title_is_not_a_semantic_parent():
    title = observation("销货方（供应商）", (10, 10, 150, 30))
    name = observation("名称", (10, 40, 80, 60))
    tax = observation("纳税人识别号", (10, 70, 100, 90))
    value = observation("Synthetic Seller", (110, 40, 230, 60))
    boundary = observation("购方（客户）", (10, 110, 150, 130))
    items = (title, name, tax, value, boundary)
    region = party_region(name, items)
    assert region is not None and region.kind == "seller_name"
    result = compose_semantic_context(name, value, items, region=region, region_verified=True)
    assert result.display_label == "销货方（供应商）／名称"
    assert "购方（客户）" not in result.verified_labels


def test_explicit_non_target_financial_labels_do_not_hide_ambiguous_labels():
    from invoice_intelligence.domain.field_semantics import is_non_target_contact_label

    for label in ("开户行及账号", "纳税人识别号", "开户行及账号：示例"):
        assert is_non_target_contact_label(label)
    for label in ("其他", "名称", "采购方式", "供应商编号", "发票唯一编号"):
        assert not is_non_target_contact_label(label)


def test_contract_rejects_forged_path_mixed_scope_and_invalid_parent():
    component = SemanticComponent("r", "Header", "label", (0, 0, 10, 10), "s", True)
    context = SemanticContext((component,))
    payload = semantic_context_to_state(context)
    payload["display_label"] = "Forged"
    with pytest.raises(ValueError, match="display"):
        semantic_context_from_state(payload)
    with pytest.raises(ValueError, match="bounded"):
        SemanticContext((component, replace(component, reference_id="b", source_scope="other")))
    with pytest.raises(ValueError, match="precede"):
        SemanticContext((replace(component, parent_reference="missing"),))
    assert semantic_context_from_state(None) is None
