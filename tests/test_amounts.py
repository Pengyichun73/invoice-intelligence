from decimal import Decimal

import pytest

from invoice_intelligence.domain.amounts import parse_amount, single_amount


@pytest.mark.parametrize("raw,expected", [
    ("人民币壹仟贰佰叁拾肆元伍角陆分", "1234.56"),
    ("一千二百三十四元五角六分", "1234.56"),
    ("壹佰零贰元零伍分", "102.05"),
    ("壹万元整", "10000"),
    ("壹亿零贰万零叁元正", "100020003"),
    ("零元整", "0"), ("零元伍分", "0.05"),
    ("负壹拾元整", "-10"), ("(1,234.50)", "-1234.50"),
    ("￥1,234.50", "1234.50"), ("12，345.67元", "12345.67"),
])
def test_explicit_amounts_are_lossless(raw, expected):
    assert parse_amount(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", [
    "一百二元", "一万二元", "壹壹元整", "壹拾佰元整", "一百零零二元",
    "壹佰", "壹佰元/200", "人民币", "13%", "NaN", "Infinity",
    "12,34.50", "1.234,50", "壹佰元约", "元伍角", "壹万亿元",
])
def test_ambiguous_incomplete_and_non_amounts_remain_unresolved(raw):
    assert parse_amount(raw) is None


def test_multiple_representations_require_exact_equality():
    assert single_amount(("1234.56", "壹仟贰佰叁拾肆元伍角陆分")) == Decimal("1234.56")
    assert single_amount(("1234.56", "壹仟贰佰叁拾肆元伍角伍分")) is None
    assert single_amount(("0", "不可辨认")) is None


def test_review_request_accepts_explicit_amount_text_without_changing_entity_or_input():
    from invoice_intelligence.api.schemas.workflows import HumanCorrectionRequest
    from invoice_intelligence.domain.invoice import InvoiceExtraction

    invoice = {**dict.fromkeys(InvoiceExtraction.model_fields),
               "invoice_total_amount": "壹仟贰佰元整", "invoice_number": "000aB"}
    request = HumanCorrectionRequest.model_validate({
        "corrected_invoice": invoice,
        "fields": [{
            "field_path": "invoice_total_amount", "action": "correct", "reason": "核对原件",
        }],
    })
    assert request.corrected_invoice.invoice_total_amount == Decimal("1200")
    assert request.corrected_invoice.invoice_number == "000aB"
    assert invoice["invoice_total_amount"] == "壹仟贰佰元整"
