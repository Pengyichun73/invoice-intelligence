"""跨版式、值盲的字段模式；不包含历史值或定位坐标。"""

import math
import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Literal

PATTERN_RANKING_POLICY_VERSION = "readonly-pattern-ranking-v1"


@dataclass(frozen=True, slots=True)
class ValueShape:
    value_type: Literal["unknown", "text", "numeric", "date", "uuid"]
    length_bucket: Literal["empty", "1-4", "5-8", "9-16", "17-32", "33+"]
    character_classes: tuple[str, ...]
    pattern_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.value_type not in {"unknown", "text", "numeric", "date", "uuid"}:
            raise ValueError("Invalid value shape type")
        if self.length_bucket not in {"empty", "1-4", "5-8", "9-16", "17-32", "33+"}:
            raise ValueError("Invalid value shape length")
        if (len(set(self.character_classes)) != len(self.character_classes)
                or not set(self.character_classes) <= {"digit", "latin", "han", "other"}):
            raise ValueError("Invalid value shape character classes")
        if (len(set(self.pattern_codes)) != len(self.pattern_codes)
                or not set(self.pattern_codes) <= {
                    "digit_string", "alphanumeric", "decimal", "date_like",
                    "uuid", "organization_like", "filename_like",
                }):
            raise ValueError("Invalid value shape pattern codes")


def extract_value_shape(value: str | None) -> ValueShape:
    """仅在本地读取值，返回不可还原原值的粗粒度特征。"""
    text = unicodedata.normalize("NFKC", value or "").strip()
    length = len(text)
    bucket: Literal["empty", "1-4", "5-8", "9-16", "17-32", "33+"] = (
        "empty" if not length else "1-4" if length <= 4 else "5-8" if length <= 8
        else "9-16" if length <= 16 else "17-32" if length <= 32 else "33+"
    )
    classes: set[str] = set()
    for char in text:
        classes.add(
            "digit" if char.isdecimal() else "latin" if char.isascii() and char.isalpha()
            else "han" if "\u4e00" <= char <= "\u9fff" else "other"
        )
    codes: list[str] = []
    kind: Literal["unknown", "text", "numeric", "date", "uuid"] = "text" if text else "unknown"
    if re.fullmatch(r"\d+", text):
        codes.append("digit_string")
        kind = "numeric"
    elif re.fullmatch(r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?", text):
        codes.append("decimal")
        kind = "numeric"
    if re.fullmatch(r"[A-Za-z0-9]+", text) and {"digit", "latin"} <= classes:
        codes.append("alphanumeric")
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T ].*)?", text):
        codes.append("date_like")
        kind = "date"
    if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", text):
        codes.append("uuid")
        kind = "uuid"
    if any(word in text.casefold() for word in (
        "公司", "集团", "供应部", "销售中心", "ltd", "inc", "corporation",
    )):
        codes.append("organization_like")
    if re.fullmatch(r".+\.(?:pdf|png|jpe?g|xlsx?)", text, re.IGNORECASE):
        codes.append("filename_like")
    return ValueShape(kind, bucket, tuple(sorted(classes)), tuple(codes))


@dataclass(frozen=True, slots=True)
class FieldPattern:
    field_path: str
    label_variants: tuple[str, ...]
    context_anchors: tuple[str, ...]
    value_shape: ValueShape
    local_relations: tuple[str, ...]
    role_support: tuple[str, ...]
    role_conflicts: tuple[str, ...]
    source_document_id: str
    source_run_id: str
    source_checksum: str
    source_evidence_ids: tuple[str, ...]
    schema_version: str
    catalog_version: str
    version: Literal["field_pattern_v1"] = "field_pattern_v1"
    semantic_context: tuple[tuple[str, str], ...] = ()
    semantic_context_version: Literal["semantic_context_v1"] | None = None
    validation_catalog_version: str | None = None
    source_validation_reference: str | None = None
    index_manifest_checksum: str | None = None

    def __post_init__(self) -> None:
        if self.version != "field_pattern_v1":
            raise ValueError("Unsupported field pattern version")
        metadata = (self.validation_catalog_version, self.index_manifest_checksum)
        if any(v is not None for v in metadata):
            if (not isinstance(self.validation_catalog_version, str)
                    or not self.validation_catalog_version.strip()
                    or len(self.validation_catalog_version) > 256
                    or not isinstance(self.index_manifest_checksum, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", self.index_manifest_checksum)):
                raise ValueError("Invalid fixed pattern validation catalog")
        if self.source_validation_reference is not None and not re.fullmatch(
            r"[0-9a-f]{64}", self.source_validation_reference,
        ):
            raise ValueError("Invalid reviewed source reference")
        from invoice_intelligence.domain.semantic_context import KINDS

        if (len(self.semantic_context) > 16 or any(
            len(c) != 2 or c[0] not in KINDS or not isinstance(c[1], str)
            or not c[1].strip() or len(c[1]) > 128 for c in self.semantic_context
        )):
            raise ValueError("Invalid pattern semantic context")
        if (self.semantic_context and self.semantic_context_version != "semantic_context_v1"
                or self.semantic_context_version not in {None, "semantic_context_v1"}):
            raise ValueError("Invalid pattern semantic version")
        if not isinstance(self.source_checksum, str) or not re.fullmatch(
            r"[0-9a-f]{64}", self.source_checksum,
        ):
            raise ValueError("Field pattern requires verified SHA-256 source")
        for value in (
            self.field_path, self.source_document_id, self.source_run_id,
            self.schema_version, self.catalog_version,
        ):
            if (not isinstance(value, str) or not value.strip()
                    or value != value.strip() or len(value) > 256):
                raise ValueError("Invalid field pattern source metadata")
        for values in (self.label_variants, self.context_anchors, self.local_relations,
                       self.role_support, self.role_conflicts, self.source_evidence_ids):
            if (len(values) > 16 or len(values) != len(set(values))
                    or any(not isinstance(item, str) or not item.strip()
                           or len(item) > 128 for item in values)):
                raise ValueError("Invalid bounded field pattern")
        if not self.label_variants or not self.source_evidence_ids or not self.local_relations:
            raise ValueError("Field pattern requires current label association")
        if not set(self.local_relations) <= {"inline", "adjacent", "summary"}:
            raise ValueError("Invalid field pattern local relation")
        if not set((*self.role_support, *self.role_conflicts)) <= {
            "buyer_name", "seller_name", "company_name",
        }:
            raise ValueError("Invalid field pattern role")

    def payload(self) -> dict[str, object]:
        payload = asdict(self)
        for key in (
            "validation_catalog_version", "source_validation_reference", "index_manifest_checksum",
        ):
            if payload[key] is None:
                del payload[key]
        return payload


def shape_similarity(current: ValueShape, prior: ValueShape) -> float:
    """未知形态中性；此分量不能决定字段归属或拒绝字段。"""
    if "unknown" in {current.value_type, prior.value_type}:
        return 0.5
    return sum((
        current.value_type == prior.value_type,
        current.length_bucket == prior.length_bucket,
        current.character_classes == prior.character_classes,
        current.pattern_codes == prior.pattern_codes,
    )) / 4


@dataclass(frozen=True, slots=True)
class FieldPatternReference:
    """可追溯的模式使用记录；不表示当前字段已验证。"""

    example_id: str
    field_path: str
    label_type: str
    index_version: str
    source_document_id: str
    source_run_id: str
    source_checksum: str
    source_evidence_ids: tuple[str, ...]
    value_shape_score: float
    version: Literal["field_pattern_v1"] = "field_pattern_v1"
    validation_catalog_version: str | None = None
    source_validation_reference: str | None = None
    index_manifest_checksum: str | None = None

    def __post_init__(self) -> None:
        if self.version != "field_pattern_v1":
            raise ValueError("Unsupported pattern reference version")
        if self.validation_catalog_version is not None and (
            not isinstance(self.validation_catalog_version, str)
            or not self.validation_catalog_version.strip()
            or len(self.validation_catalog_version) > 256
        ):
            raise ValueError("Invalid pattern validation catalog")
        for digest in (self.source_validation_reference, self.index_manifest_checksum):
            if digest is not None and (
                not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            ):
                raise ValueError("Invalid pattern validation digest")
        if (self.validation_catalog_version is None) != (self.index_manifest_checksum is None):
            raise ValueError("Incomplete pattern validation catalog")
        for value in (
            self.example_id, self.field_path, self.index_version,
            self.source_document_id, self.source_run_id,
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError("Invalid pattern reference")
        if self.label_type not in {"confirmed_correct", "corrected", "confirmed_incorrect"}:
            raise ValueError("Invalid pattern category")
        if not re.fullmatch(r"[0-9a-f]{64}", self.source_checksum):
            raise ValueError("Invalid pattern source checksum")
        if (
            not self.source_evidence_ids or len(self.source_evidence_ids) > 16
            or any(not isinstance(item, str) or not item.strip() or len(item) > 128
                   for item in self.source_evidence_ids)
            or len(set(self.source_evidence_ids)) != len(self.source_evidence_ids)
        ):
            raise ValueError("Invalid pattern source evidence")
        if not math.isfinite(self.value_shape_score) or not 0 <= self.value_shape_score <= 1:
            raise ValueError("Invalid shape ranking component")


@dataclass(frozen=True, slots=True)
class FieldPatternMatchReference:
    """模型建议及本地复核记录；不赋予放行权限。"""

    candidate_id: str
    field_path: str
    relation: Literal["equivalent", "ambiguous", "unrelated"]
    supporting_example_ids: tuple[str, ...] = ()
    conflicting_example_ids: tuple[str, ...] = ()
    applied_to_ranking: bool = False
    reason_codes: tuple[str, ...] = ()
    applied_to_scoring: bool = False
    proposed_binding_status: str | None = None
    rescored_top1: float | None = None
    rescored_margin: float | None = None

    def __post_init__(self) -> None:
        if self.applied_to_scoring and not self.applied_to_ranking:
            raise ValueError("Scoring requires verified ranking support")
        if self.proposed_binding_status not in {None, "accepted", "review_required", "unresolved"}:
            raise ValueError("Invalid proposed binding status")
        for score in (self.rescored_top1, self.rescored_margin):
            if score is not None and (not math.isfinite(score) or not 0 <= score <= 1):
                raise ValueError("Invalid rescored component")
        if self.relation not in {"equivalent", "ambiguous", "unrelated"}:
            raise ValueError("Invalid pattern match relation")
        if (not re.fullmatch(r"c\d{2}", self.candidate_id)
                or not self.field_path.strip() or len(self.field_path) > 64):
            raise ValueError("Invalid pattern match identifier")
        references = (*self.supporting_example_ids, *self.conflicting_example_ids)
        if (len(references) > 12 or len(set(references)) != len(references)
                or any(not item.strip() or len(item) > 256 for item in references)
                or len(self.reason_codes) > 12
                or any(not item.strip() or len(item) > 128 for item in self.reason_codes)):
            raise ValueError("Invalid pattern match references")
        if self.applied_to_ranking and (
            self.relation != "equivalent" or not self.supporting_example_ids
            or self.conflicting_example_ids
        ):
            raise ValueError("Ranking requires unopposed positive pattern support")
