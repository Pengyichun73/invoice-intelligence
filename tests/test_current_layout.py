from dataclasses import replace

import pytest

from invoice_intelligence.application.services.current_layout import (
    amount_column,
    compose_semantic_context,
    detail_regions,
    header_kind,
    key_value_row,
    label_value_table_row,
    party_region,
    right_value_boundary,
    role_title,
    table_column,
)
from invoice_intelligence.domain.extraction import RawOCRObservation


@pytest.mark.parametrize("scale", [0.5, 1, 3])
def test_right_value_edge_noise_is_scale_invariant_and_still_needs_unique_row(scale):
    def scaled(box):
        return tuple(coordinate * scale for coordinate in box)

    anchor = observation("销货方名称：", scaled((549, 522, 676, 547)))
    value = observation("SYNTHETIC SELLER", scaled((671, 520, 876, 550)))
    peer = observation("批次号：", scaled((549, 565, 676, 590)))
    peer_value = observation("SYNTHETIC-BATCH", scaled((671, 565, 876, 590)))
    row = key_value_row(anchor, (anchor, value, peer, peer_value))
    assert row is not None and row.candidates == (value,)
    assert key_value_row(anchor, (anchor, value)) is None
    competitor = observation("SECOND", scaled((680, 520, 875, 550)))
    row = key_value_row(anchor, (anchor, value, peer, peer_value, competitor))
    assert row is not None and len(row.candidates) == 2
    assert not right_value_boundary(scaled((549, 522, 676, 547)), scaled((666, 520, 876, 550)))
    assert not right_value_boundary(scaled((549, 522, 676, 547)), scaled((540, 520, 665, 550)))


def observation(text, box):
    return RawOCRObservation(
        source_id="synthetic",
        provider_name="stub",
        provider_version="1",
        model_version="1",
        page_number=1,
        observed_text=text,
        normalized_text=text,
        bounding_box=box,
        source_reference="page-a",
        provider_score=1.0,
    )


@pytest.mark.parametrize("scale,shift", [(1, 0), (2, 130)])
def test_vertical_label_value_columns_preserve_row_and_metadata_boundary(scale, shift):
    def item(text, box):
        return observation(text, tuple(n * scale + shift for n in box))

    items = (
        item("指标名称", (10, 10, 100, 30)),
        item("参考代码", (140, 10, 220, 30)),
        item("数值", (260, 10, 310, 30)),
        item("测试甲", (10, 60, 100, 80)),
        item("meta_a", (140, 60, 220, 80)),
        item("0012", (260, 60, 310, 80)),
        item("测试乙", (10, 110, 100, 130)),
        item("meta_b", (140, 110, 220, 130)),
        item("0", (260, 110, 280, 130)),
    )
    row = key_value_row(items[3], items)
    assert row is not None and row.candidates == (items[5],)
    assert row.region.kind == "label_value_table_row"
    context = compose_semantic_context(
        items[3],
        items[5],
        items,
        region=row.region,
        region_verified=True,
    )
    assert context.verified_labels == ("数值",)
    assert context.display_label == "数值／测试甲"
    assert all(c.kind in {"column_header", "row_header"} for c in context.components)
    assert "meta_a" not in context.display_label


@pytest.mark.parametrize("failure", ["one_row", "page", "scope", "unknown", "two_value_heads"])
def test_vertical_table_requires_unique_column_roles_and_independent_rows(failure):
    items = [
        observation("字段名称", (10, 10, 100, 30)),
        observation("值", (200, 10, 250, 30)),
        observation("测试甲", (10, 60, 100, 80)),
        observation("A", (200, 60, 220, 80)),
        observation("测试乙", (10, 110, 100, 130)),
        observation("B", (200, 110, 220, 130)),
    ]
    if failure == "one_row":
        items = items[:4]
    elif failure == "page":
        items[5] = replace(items[5], page_number=2)
    elif failure == "scope":
        items[5] = replace(items[5], source_reference="other-subticket")
    elif failure == "unknown":
        items[1] = observation("未知列", (200, 10, 250, 30))
    else:
        items.append(observation("数值", (300, 10, 350, 30)))
    assert label_value_table_row(items[2], tuple(items)) is None


def test_vertical_table_retains_two_values_and_does_not_cross_repeated_headers():
    items = (
        observation("字段名称", (10, 10, 100, 30)),
        observation("值", (200, 10, 250, 30)),
        observation("测试甲", (10, 60, 100, 80)),
        observation("A", (200, 60, 220, 80)),
        observation("B", (260, 60, 280, 80)),
        observation("测试乙", (10, 110, 100, 130)),
        observation("C", (200, 110, 220, 130)),
        observation("字段名称", (10, 150, 100, 170)),
        observation("值", (200, 150, 250, 170)),
        observation("测试丙", (10, 190, 100, 210)),
        observation("D", (200, 190, 220, 210)),
    )
    row = label_value_table_row(items[2], items)
    assert row is not None and row.candidates == (items[3], items[4])
    assert label_value_table_row(items[9], items) is None


def test_detail_table_needs_multiple_headers_and_aligned_data():
    heads = (
        observation("数量", (100, 100, 160, 120)),
        observation("单价", (200, 100, 260, 120)),
        observation("金额", (300, 100, 360, 120)),
    )
    values = (
        observation("2", (110, 130, 130, 150)),
        observation("5.00", (210, 130, 250, 150)),
    )
    assert not detail_regions(heads)
    assert not detail_regions((*heads[:2], *values))
    regions = detail_regions((*heads, *values))
    assert len(regions) == 1
    assert regions[0].box == (100, 100, 360, 150)
    assert len(regions[0].anchors) == 5
    assert not detail_regions((*heads, values[0], replace(values[1], page_number=2)))
    assert header_kind(observation("金额：5.00", (0, 0, 100, 20))) is None


@pytest.mark.parametrize("scale,shift", [(1, 0), (2, 150)])
def test_parallel_party_regions_are_bounded_by_rows_and_section(scale, shift):
    def item(text, box):
        return observation(text, tuple(v * scale + shift for v in box))

    title = item("购方信息", (10, 10, 100, 30))
    other = item("销方信息", (250, 10, 350, 30))
    anchor = item("名称", (10, 40, 80, 60))
    tax = item("纳税人识别号", (10, 70, 100, 90))
    value = item("Synthetic Buyer", (110, 40, 230, 60))
    boundary = item("发票信息", (10, 110, 100, 130))
    items = (title, other, anchor, tax, value, boundary)
    region = party_region(anchor, items)
    assert region is not None and region.kind == "buyer_name"
    assert region.box[2] <= other.bounding_box[0]
    assert len(region.anchors) == 4
    assert party_region(anchor, items[:-1]) is None
    assert party_region(anchor, (title, anchor, value, boundary)) is None
    assert (
        party_region(
            anchor,
            tuple(
                replace(value, source_reference="page-b") if value is tax else value
                for value in items
            ),
        )
        is None
    )


def test_parallel_seller_region_does_not_claim_buyer_column():
    buyer = observation("购方信息", (10, 10, 100, 30))
    seller = observation("销方信息", (250, 10, 350, 30))
    name = observation("名称", (250, 40, 310, 60))
    tax = observation("纳税人识别号", (250, 70, 350, 90))
    end = observation("发票信息", (250, 110, 350, 130))
    region = party_region(name, (buyer, seller, name, tax, end))
    assert region is not None and region.kind == "seller_name"
    assert region.box[0] > buyer.bounding_box[2]


def amount_table():
    return (
        observation("金额", (300, 100, 380, 120)),
        observation("税额", (500, 100, 580, 120)),
        observation("12.00", (320, 140, 360, 160)),
        observation("0", (520, 140, 560, 160)),
        observation("合计", (100, 600, 160, 620)),
        observation("12.00", (320, 600, 360, 620)),
        observation("零元", (520, 600, 560, 620)),
    )


def test_standalone_amount_label_does_not_cut_distant_summary():
    items = amount_table()
    extra = observation("金额", (100, 250, 180, 270))
    column = amount_column(items[0], (*items, extra))
    assert column is not None and column.summary_rows == 1
    assert column.candidates == (items[5],)
    tax = amount_column(items[1], (*items, extra))
    assert tax is not None and tax.candidates == (items[6],)


@pytest.mark.parametrize("verified", [False, True])
def test_repeated_headers_require_aligned_data_before_cutting(verified):
    items = amount_table()
    heads = (
        observation("金额", (300, 300, 380, 320)),
        observation("税额", (500, 300, 580, 320)),
    )
    data = (
        (
            observation("7.00", (320, 340, 360, 360)),
            observation("1.00", (520, 340, 560, 360)),
        )
        if verified
        else ()
    )
    column = amount_column(items[0], (*items, *heads, *data))
    assert column is not None
    assert column.summary_rows == (0 if verified else 1)
    assert column.candidates == (() if verified else (items[5],))


def test_multiple_summary_rows_and_cross_source_stay_distinct():
    items = amount_table()
    second = (
        observation("合计", (100, 700, 160, 720)),
        observation("15.00", (320, 700, 360, 720)),
    )
    column = amount_column(items[0], (*items, *second))
    assert column is not None and column.summary_rows == 2
    assert column.candidates == (items[5], second[1])
    cross_source = tuple(replace(item, source_reference="other") for item in second)
    column = amount_column(items[0], (*items, *cross_source))
    assert column is not None and column.summary_rows == 1


@pytest.mark.parametrize(
    "text,kind",
    [
        ("金额（不含税）", "amount"),
        ("金额 （CNY）", "amount"),
        ("税额 (CNY)", "tax"),
        ("单价（CNY）", "price"),
        ("金额：12.00", None),
        ("金额(不含税):12.00", None),
    ],
)
def test_header_qualifiers_preserve_parentheses(text, kind):
    assert header_kind(observation(text, (10, 10, 100, 30))) == kind


@pytest.mark.parametrize(
    "text,role",
    [
        ("购方（客户）", "buyer_name"),
        ("销货方 （供应商）", "seller_name"),
        ("公司名称", None),
    ],
)
def test_parenthesized_party_titles_provide_only_explicit_role(text, role):
    assert role_title(observation(text, (10, 10, 100, 30))) == role


@pytest.mark.parametrize("scale,shift", [(1, 0), (2, 150)])
def test_continuous_key_value_rows_are_not_data_columns(scale, shift):
    def item(text, box):
        return observation(text, tuple(value * scale + shift for value in box))

    items = (
        item("自定义主体：", (10, 10, 100, 30)),
        item("Synthetic entity", (115, 10, 220, 30)),
        item("自定义编码：", (10, 50, 100, 70)),
        item("ID-0001", (115, 50, 220, 70)),
        item("自定义币种：", (10, 90, 100, 110)),
        item("CNY", (115, 90, 220, 110)),
    )
    assert table_column(items[0], items) is None


def test_colon_header_with_real_data_rows_keeps_table_structure():
    items = (
        observation("自定义主体：", (10, 10, 100, 30)),
        observation("自定义分组", (120, 10, 220, 30)),
        observation("Synthetic entity", (10, 50, 100, 70)),
        observation("Group-A", (120, 50, 220, 70)),
    )
    column = table_column(items[0], items)
    assert column is not None and column.candidates == (items[2],)


def test_cross_scope_key_value_row_does_not_override_table():
    items = (
        observation("自定义主体：", (10, 10, 100, 30)),
        observation("自定义分组", (120, 10, 220, 30)),
        observation("Synthetic entity", (10, 50, 100, 70)),
        observation("Group-A", (120, 50, 220, 70)),
        replace(observation("其他键：", (10, 90, 100, 110)), source_reference="other-page"),
        replace(observation("Other value", (120, 90, 220, 110)), source_reference="other-page"),
    )
    assert table_column(items[0], items) is not None


@pytest.mark.parametrize("scale", [0.5, 1, 3])
def test_colonless_two_group_form_uses_same_row_and_preserves_references(scale):
    def item(text, box):
        return observation(text, tuple(v * scale for v in box))

    items = (
        item("公司名称", (52, 258, 145, 290)),
        item("SYNTHETIC COMPANY", (276, 258, 597, 287)),
        item("购货方名称", (769, 258, 876, 283)),
        item("SYNTHETIC BUYER", (986, 251, 1226, 285)),
        item("发票编码", (52, 301, 145, 333)),
        item("ID-0001", (274, 301, 516, 330)),
        item("供应商代码", (769, 296, 876, 321)),
        item("000123", (989, 294, 1079, 326)),
    )
    for index in (0, 2, 4, 6):
        row = key_value_row(items[index], items)
        assert row is not None and row.candidates == (items[index + 1],)
        assert row.region.kind == "key_value_rows"
        assert table_column(items[index], items) is None


@pytest.mark.parametrize("failure", ["page", "scope", "section", "only_row"])
def test_colonless_form_requires_independent_same_region_support(failure):
    items = [
        observation("公司名称", (10, 10, 100, 30)),
        observation("SYNTHETIC", (300, 10, 450, 30)),
        observation("发票编码", (10, 70, 100, 90)),
        observation("00001", (300, 70, 450, 90)),
    ]
    if failure == "page":
        items[2:] = [replace(o, page_number=2) for o in items[2:]]
    elif failure == "scope":
        items[2:] = [replace(o, source_reference="other") for o in items[2:]]
    elif failure == "section":
        items.append(observation("其他信息", (10, 40, 180, 60)))
    else:
        items = items[:2]
    assert key_value_row(items[0], tuple(items)) is None


def test_colonless_dncn_uses_right_value_and_retains_same_row_competition():
    items = (
        observation("DN/CN标识", (50, 930, 163, 957)),
        observation("否", (278, 930, 308, 959)),
        observation("附言", (45, 968, 97, 1005)),
        observation("SYNTHETIC NOTE", (278, 968, 371, 1000)),
        observation("发票备注", (48, 1011, 143, 1043)),
        observation("SYNTHETIC.pdf", (281, 1014, 437, 1038)),
    )
    row = key_value_row(items[0], items)
    assert row is not None and row.candidates == (items[1],)
    duplicate = observation("否", (340, 930, 365, 959))
    row = key_value_row(items[0], (*items, duplicate))
    assert row is not None and set(row.candidates) == {items[1], duplicate}


def test_peer_column_boundary_excludes_footer_from_left_remark_row():
    items = (
        observation("DN/CN标识", (50, 932, 163, 957)),
        observation("否", (278, 930, 308, 959)),
        observation("记账凭证", (776, 934, 864, 959)),
        observation("V-0001", (973, 937, 1093, 962)),
        observation("附言", (45, 968, 97, 1005)),
        observation("SYNTHETIC NOTE", (278, 968, 371, 1000)),
        observation("发票备注", (48, 1011, 143, 1043)),
        observation("SYNTHETIC.pdf", (281, 1014, 437, 1038)),
        observation("SYNTHETIC FOOTER", (1124, 984, 1415, 1035)),
    )
    row = key_value_row(items[6], items)
    assert row is not None and row.candidates == (items[7],)


def test_generic_table_stops_before_next_section():
    items = (
        observation("客户名称", (10, 10, 100, 30)),
        observation("分组", (200, 10, 280, 30)),
        observation("SYNTHETIC A", (10, 70, 100, 90)),
        observation("Group-A", (200, 70, 280, 90)),
        observation("其他信息", (10, 110, 280, 130)),
        observation("SYNTHETIC B", (10, 160, 100, 180)),
        observation("Group-B", (200, 160, 280, 180)),
    )
    column = table_column(items[0], items)
    assert column is not None and column.candidates == (items[2],)


@pytest.mark.parametrize("scale", [0.5, 1, 3])
def test_colonless_metadata_columns_do_not_become_table_headers(scale):
    def item(text, box):
        return observation(text, tuple(value * scale for value in box))

    items = (
        item("发票号码", (40, 40, 120, 65)),
        item("00001234", (175, 40, 280, 65)),
        item("凭证号", (555, 40, 620, 65)),
        item("V-0001", (670, 40, 850, 65)),
        item("币种", (40, 85, 85, 110)),
        item("CNY", (175, 85, 260, 110)),
        item("批次编码", (555, 85, 640, 110)),
        item("B-0001", (670, 85, 850, 110)),
        item("收款类型", (40, 130, 125, 155)),
        item("SYNTHETIC", (175, 130, 285, 155)),
    )
    for index in (0, 2, 4, 6, 8):
        row = key_value_row(items[index], items)
        assert row is not None and row.candidates == (items[index + 1],)
        assert table_column(items[index], items) is None


def test_qualified_amount_rows_preserve_summary_column_and_competition():
    items = (
        observation("不含税金额", (650, 40, 780, 65)),
        observation("12.00", (950, 40, 1030, 65)),
        observation("税额（元）", (650, 85, 750, 110)),
        observation("0.00", (950, 85, 1030, 110)),
        observation("价税合计（小写）", (650, 130, 820, 155)),
        observation("12.00", (950, 130, 1030, 155)),
    )
    row = key_value_row(items[2], items)
    assert row is not None and row.candidates == (items[3],)
    competing = observation("1.00", (850, 85, 920, 110))
    row = key_value_row(items[2], (*items, competing))
    assert row is not None and set(row.candidates) == {items[3], competing}


@pytest.mark.parametrize("scale,shift", [(0.5, 0), (1, 80), (3, 240)])
def test_indented_party_titles_do_not_reverse_parallel_name_roles(scale, shift):
    def item(text, box):
        return observation(text, tuple(value * scale + shift for value in box))

    items = (
        item("销售方信息", (110, 100, 220, 125)),
        item("购买方信息", (630, 100, 735, 125)),
        item("名称", (43, 160, 86, 187)),
        item("SYNTHETIC SELLER", (170, 160, 435, 187)),
        item("名称", (561, 160, 604, 187)),
        item("SYNTHETIC BUYER", (688, 160, 925, 187)),
        item("纳税人识别号", (43, 200, 145, 225)),
        item("纳税人识别号", (561, 200, 670, 225)),
        item("其他信息", (40, 300, 1050, 325)),
    )
    for index, role in ((2, "seller_name"), (4, "buyer_name")):
        region = party_region(items[index], items)
        assert region is not None and region.kind == role
        assert region.box[0] <= items[index + 1].bounding_box[0]
        assert items[index + 1].bounding_box[2] <= region.box[2]
    cross_scope = tuple(
        replace(value, source_reference="other") if index == 7 else value
        for index, value in enumerate(items)
    )
    assert party_region(items[4], cross_scope) is None
