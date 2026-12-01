"""经用户确认的名称标点兼容规则；仅生成比较键，不改写原文。"""

PARTY_NAME_FIELDS = frozenset({"buyer_name", "seller_name", "company_name"})
NAME_COMPARISON_POLICY_VERSION = "name-punctuation-v1"
_NAME_PUNCTUATION = str.maketrans({"（": "(", "）": ")", "，": ","})


def comparable_party_name(value: str) -> str:
    """保留符号、文字、大小写、内部空白；不使用宽泛 Unicode 归一化。"""
    return value.strip().translate(_NAME_PUNCTUATION)
