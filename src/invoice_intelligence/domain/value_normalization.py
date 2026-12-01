"""版本化比较与展示规则；不更改原始文字或来源资格。"""

import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal

from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name

NORMALIZATION_VERSION = "field-value-normalization-v1"
FORMAT_RULES = frozenset({"amount_decimal", "calendar_date", "currency_parentheses"})
IDENTIFIER_FIELDS = frozenset(
    {
        "invoice_unique_code",
        "invoice_number",
        "po_number",
        "attribute_1",
        "batch_code",
        "voucher_number",
    }
)
_PUNCTUATION = str.maketrans(
    {
        "，": ",",
        "。": ".",
        "：": ":",
        "；": ";",
        "（": "(",
        "）": ")",
        "【": "[",
        "】": "]",
        "－": "-",
        "—": "-",
        "–": "-",
        "／": "/",
    }
)


def normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).translate(_PUNCTUATION).split())


def comparable_value(value: str, kind: str) -> str | Decimal | date | datetime | None:
    if kind == "amount":
        return parse_amount(value)
    if kind in {"date", "datetime"}:
        parsed = parse_current_datetime(normalize_text(value))
        return parsed.date() if parsed is not None and kind == "date" else parsed
    if kind == "identifier":
        return value.strip() or None
    if kind == "name":
        return comparable_party_name(value) or None
    if kind == "currency":
        return re.sub(r"\s*([()])\s*", r"\1", normalize_text(value).casefold()) or None
    # 自由文本保留内部空白和标点，不将业务文字差异当成排版。
    return value.strip() or None


def field_kind(field_path: str) -> str:
    if field_path in AMOUNT_FIELDS:
        return "amount"
    if field_path in {"invoice_date", "bookkeeping_datetime"}:
        return "date"
    if field_path in IDENTIFIER_FIELDS:
        return "identifier"
    if field_path in PARTY_NAME_FIELDS:
        return "name"
    return "currency" if field_path == "currency" else "text"


def format_candidate(field_path: str, value: str, rule: str | None) -> str | None:
    expected = {
        "amount": "amount_decimal",
        "date": "calendar_date",
        "currency": "currency_parentheses",
    }.get(field_kind(field_path))
    if rule is None or rule != expected:
        return None
    parsed = comparable_value(value, field_kind(field_path))
    if parsed is None:
        return None
    if isinstance(parsed, Decimal):
        return format(parsed, "f")
    if isinstance(parsed, date):
        return parsed.isoformat()
    # 展示保留币种原始大小写，只处理明确括号留白。
    return re.sub(r"\s*([()])\s*", r"\1", normalize_text(value))
