"""用户确认的空值占位语义；不解释其他文字、编号或枚举。"""

NULL_SEMANTICS_VERSION = "semantic-null-v1"


def is_null_literal(value: object) -> bool:
    """仅完整的 NULL 标记表示空值，不处理包含标记的业务文字。"""
    return isinstance(value, str) and value.strip().casefold() == "null"


def equivalent_null_values(left: object, right: object) -> bool:
    return (left is None or is_null_literal(left)) and (right is None or is_null_literal(right))
