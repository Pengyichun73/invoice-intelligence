"""当前标签与值的采集方式语义；未知词不构成硬失败。"""

import re
from typing import Literal

from invoice_intelligence.domain.field_semantics import compact_field_label

COLLECTION_METHOD_POLICY_VERSION = "collection-local-semantics-v1"

_METHOD_LABEL = re.compile(
    r"(?:采集|收集|上传|提交|递交|接收|送达|采购).*(?:方式|渠道)|^(?:来源渠道|上传来源)$"
)
_DELIVERY_VALUE = re.compile(
    r"^(?:通过|采用|由)?(?:人工|手工|系统|自动|电子|线上|线下|网页|接口|扫描)?"
    r"(?:递交|提交|递送|上传|导入|传输|快递|邮寄|送达)(?:方式)?$"
)
_PURCHASE_VALUE = re.compile(r"(?:招标|询价|竞价|谈判|单一来源|协议采购|集中采购|分散采购)")


def collection_method_semantics(label: str, value: str | None) -> Literal[
    "supported", "purchase_conflict", "unknown"
]:
    if not value or len(label) > 64 or len(value) > 64:
        return "unknown"
    label_key = compact_field_label(label)
    value_key = value.strip().replace(" ", "")
    if not _METHOD_LABEL.fullmatch(label_key):
        return "unknown"
    if _PURCHASE_VALUE.search(value_key):
        return "purchase_conflict"
    return "supported" if _DELIVERY_VALUE.fullmatch(value_key) else "unknown"
