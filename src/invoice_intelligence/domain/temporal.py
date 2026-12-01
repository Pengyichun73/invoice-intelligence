"""当前年月日解析；时分秒及偏移不参与日期判断。"""

import re
from datetime import date, datetime

CALENDAR_DAY_POLICY_VERSION = "calendar-day-v2"

_CALENDAR_DAY = re.compile(
    r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:(?:[Tt\s]+|(?<=日))\d{1,2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:[Zz]|[+-]\d{2}:?\d{2})?|\s*\d{1,2}[时時]\d{1,2}分(?:\d{1,2}秒)?)?"
)


def parse_current_date(value: str | None) -> date | None:
    if value is None or len(value) > 128:
        return None
    match = _CALENDAR_DAY.fullmatch(value.strip())
    if match is None:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def parse_current_datetime(value: str | None) -> datetime | None:
    """旧技术调用的兼容入口；新业务存储使用parse_current_date。"""
    day = parse_current_date(value)
    return datetime(day.year, day.month, day.day) if day is not None else None
