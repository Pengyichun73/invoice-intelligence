"""冒号行的完整竞争与跨栏隔离；仅使用合成 OCR。"""

from dataclasses import replace

import pytest

from invoice_intelligence.application.services.current_layout import key_value_row
from tests.test_current_layout import observation


def rows(scale, shift, *, parallel):
    def item(text, box):
        return observation(text, tuple(n * scale + shift for n in box))

    items = (
        item("发票号：", (40, 100, 120, 120)),
        item("INV-A", (220, 100, 360, 120)),
        item("批次编码：", (40, 145, 120, 165)),
        item("BATCH-A", (220, 145, 360, 165)),
        item("凭证号：", (40, 190, 120, 210)),
        item("INV-B", (400, 100, 530, 120)),
    )
    if parallel:
        items += (
            item("交付说明：", (620, 100, 710, 120)),
            item("DELIVERY-A", (800, 100, 930, 120)),
            item("相关单据：", (620, 145, 710, 165)),
            item("OTHER-A", (800, 145, 930, 165)),
            item("其他：", (620, 190, 680, 210)),
            item("SITE-A", (800, 190, 930, 210)),
        )
    return items


@pytest.mark.parametrize("scale,shift", [(0.5, 0), (1, 60), (3, 270)])
@pytest.mark.parametrize("parallel", [False, True])
def test_colon_row_keeps_real_unaligned_competitor_within_column(scale, shift, parallel):
    items = rows(scale, shift, parallel=parallel)
    row = key_value_row(items[0], items)
    assert row is not None and row.region.kind == "key_value_rows"
    assert row.candidates == (items[1], items[5])
    assert row.region.box[2] == items[5].bounding_box[2]


@pytest.mark.parametrize("scale,shift", [(0.5, 0), (1, 60), (3, 270)])
def test_empty_colon_row_with_proven_columns_blocks_cross_panel_fallback(scale, shift):
    items = rows(scale, shift, parallel=True)
    row = key_value_row(items[4], items)
    assert row is not None
    assert row.region.kind == "key_value_rows_unverified"
    assert row.candidates == ()
    assert row.region.box[2] == items[6].bounding_box[0]


@pytest.mark.parametrize("failure", ["no_peer", "page", "scope", "unaligned"])
def test_colon_competition_does_not_create_missing_structure(failure):
    items = list(rows(1, 0, parallel=False))
    items.pop(4)
    if failure == "no_peer":
        items = [items[0], items[1], items[-1]]
    elif failure == "page":
        items[2] = replace(items[2], page_number=2)
        items[3] = replace(items[3], page_number=2)
    elif failure == "scope":
        items[2] = replace(items[2], source_reference="other-scope")
        items[3] = replace(items[3], source_reference="other-scope")
    else:
        items[3] = replace(items[3], bounding_box=(550, 145, 590, 165))
    assert key_value_row(items[0], tuple(items)) is None
