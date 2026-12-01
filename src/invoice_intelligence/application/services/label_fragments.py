"""标签尾部的确定性分类；说明文字不能直接成为业务值。"""

import re
import unicodedata
from dataclasses import dataclass


def is_non_target_sequence_label(text: str) -> bool:
    """明细行的序号不是发票业务字段，不能靠模型相似度映射为批次号。"""
    normalized = unicodedata.normalize("NFKC", text).strip()
    return re.fullmatch(r"(?:序号|行号|行序号)(?:\s*[:=]?\s*[0-9]+)?[:=]?", normalized) is not None

LABEL_FRAGMENT_POLICY_VERSION = "label-fragments-v1"

_QUALIFIER = re.compile(
    r"(?:不含税|含税|未税|税前|税后|大\s*写|小\s*写|金额合计|合计金额|"
    r"[A-Z]{3}|元|人民币)", re.I,
)
_DESCRIPTION_WORDS = frozenset(
    "indicator number no code name date time invoice booking batch voucher "
    "collection method".split()
)
_SEMANTIC_MODIFIERS = frozenset(
    "gross net buyer seller supplier company total tax currency".split()
)


@dataclass(frozen=True, slots=True)
class LabelSuffix:
    kind: str
    text: str


def classify_label_suffix(text: str) -> LabelSuffix:
    normalized = unicodedata.normalize("NFKC", text).strip()
    bracket = re.fullmatch(r"\(\s*(.*?)\s*\)", normalized)
    if bracket and _QUALIFIER.fullmatch(bracket.group(1)):
        return LabelSuffix("qualifier", text)
    words = re.findall(r"[A-Za-z]+", normalized)
    if (words and re.fullmatch(r"[A-Za-z .\-/]+", normalized)
            and any(word.casefold() in _SEMANTIC_MODIFIERS for word in words)):
        return LabelSuffix("qualifier", text)
    if (words and re.fullmatch(r"[A-Za-z .\-/]+", normalized)
            and all(word.casefold() in _DESCRIPTION_WORDS for word in words)):
        return LabelSuffix("description", text)
    if normalized and (any(c.isdigit() for c in normalized)
                       or re.fullmatch(r"[A-Z]{2,8}", normalized)):
        return LabelSuffix("value", text)
    return LabelSuffix("ambiguous", text)


def core_label_text(text: str) -> str:
    """只剥离已识别的双语说明；保留括号限定词和业务表达。"""
    for split in re.finditer(r"\s+", text):
        kind = classify_label_suffix(text[split.end():]).kind
        if kind == "qualifier":
            return text.strip()
        if kind == "description":
            return text[:split.start()].strip()
    return text.strip()
