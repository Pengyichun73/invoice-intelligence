"""有界金额解析；只转换明确数值，不推算字段或修复模糊文本。"""

import re
from decimal import Decimal, InvalidOperation

AMOUNT_FIELDS = frozenset({
    "invoice_total_amount", "invoice_total_tax_amount", "invoice_total_tax_price",
})
CURRENT_EVIDENCE_POLICY_VERSION = "date-label-calendar-day-table-amount-v4"
_HAN_TRANSLATION = str.maketrans(
    "壹贰貳叁參肆伍陆陸柒捌玖拾佰仟萬億圆圓两兩〇",
    "一二二三三四五六六七八九十百千万亿元元二二零",
)
_DIGITS = {char: index for index, char in enumerate("零一二三四五六七八九")}
_UNITS = {"十": 10, "百": 100, "千": 1000}


def _section(text: str) -> int | None:
    if not text:
        return 0
    if text == "零":
        return 0
    total = 0
    pending: int | None = None
    previous_unit = 10000
    zero = False
    pending_zero = False
    for char in text:
        if char == "零":
            if pending is not None or zero:
                return None
            zero = True
        elif char in _DIGITS:
            if pending is not None:
                return None
            pending = _DIGITS[char]
            pending_zero, zero = zero, False
        elif char in _UNITS:
            unit = _UNITS[char]
            if unit >= previous_unit or zero:
                return None
            if pending is None:
                if unit != 10 or total:
                    return None
                pending = 1
            total += pending * unit
            pending, previous_unit = None, unit
        else:
            return None
        if char != "零" and char in _UNITS:
            zero = False
    if zero and pending is None:
        return None
    if pending is not None:
        if previous_unit > 10 and total and not pending_zero:
            return None
        total += pending
    return total


def _han_integer(text: str) -> int | None:
    total = 0
    previous_unit = 10**12
    remaining = text
    while re.search("[亿万]", remaining):
        match = re.search("[亿万]", remaining)
        assert match is not None
        unit = 10**8 if match.group() == "亿" else 10**4
        part = _section(remaining[:match.start()])
        if unit >= previous_unit or part is None or part == 0:
            return None
        total += part * unit
        previous_unit = unit
        remaining = remaining[match.end():]
    part = _section(remaining)
    if part is None:
        return None
    # “一万二”等口语缩略金额不能无损确定数位。
    if total and len(remaining) == 1 and part:
        return None
    return total + part


def parse_amount(value: str) -> Decimal | None:
    if len(value) > 256:
        return None
    text = value.strip().translate(str.maketrans("，（）－", ",()-"))
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1].strip()
    text = re.sub(r"^(?:人民币|[¥￥$€£])\s*", "", text).strip()
    if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?(?:元)?", text):
        text = text.replace(",", "")
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?(?:元)?", text):
        try:
            parsed = Decimal(text.removesuffix("元"))
        except InvalidOperation:
            return None
        return -parsed if negative else parsed
    text = text.translate(_HAN_TRANSLATION)
    if text.startswith("负"):
        if negative:
            return None
        negative, text = True, text[1:]
    match = re.fullmatch(
        r"([零一二三四五六七八九十百千万亿]+)元"
        r"(?:(?:整|正)|(?:零?([一二三四五六七八九])角)?"
        r"(?:零?([一二三四五六七八九])分)?(?:整|正)?)", text,
    )
    if match is None:
        return None
    integer = _han_integer(match[1])
    if integer is None:
        return None
    cents = _DIGITS.get(match[2], 0) * 10 + _DIGITS.get(match[3], 0)
    parsed = Decimal(integer) + Decimal(cents) / 100
    return -parsed if negative else parsed


def single_amount(values: tuple[str, ...]) -> Decimal | None:
    parsed = tuple(parse_amount(value) for value in values)
    if not parsed or any(value is None for value in parsed) or len(set(parsed)) != 1:
        return None
    return parsed[0]
