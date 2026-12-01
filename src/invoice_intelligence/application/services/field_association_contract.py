"""技术证据的共享 JSON 投影，不接触业务实体或历史值。"""

import json
import re
import unicodedata
from dataclasses import asdict
from hashlib import sha256
from typing import Literal, cast

from invoice_intelligence.domain.extraction import RawOCRObservation
from invoice_intelligence.domain.field_patterns import (
    FieldPatternMatchReference,
    FieldPatternReference,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingEvidence,
    FieldBindingStatus,
    FieldValueAssociation,
    ReviewOCRBox,
    compact_field_label,
)
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.semantic_context import SemanticComponent, SemanticContext

ASSOCIATION_POLICY_VERSION = "field-association-v4-fragments-regions"


def semantic_context_to_state(context: SemanticContext | None) -> JsonValue:
    if context is None:
        return None
    return cast(
        JsonValue,
        {
            **asdict(context),
            "components": [
                {
                    **asdict(c),
                    "bounding_box": list(c.bounding_box),
                    "text_span": list(c.text_span) if c.text_span else None,
                }
                for c in context.components
            ],
            "reason_codes": list(context.reason_codes),
            "display_label": context.display_label,
        },
    )


def semantic_context_from_state(value: JsonValue) -> SemanticContext | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {
        "version",
        "components",
        "value_reference",
        "reason_codes",
        "display_label",
    }:
        raise ValueError("Invalid semantic context object")
    raw = value.get("components")
    if not isinstance(raw, list) or len(raw) > 24:
        raise ValueError("Invalid semantic components")
    components = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {
            "reference_id",
            "text",
            "kind",
            "bounding_box",
            "source_scope",
            "verified",
            "parent_reference",
            "ocr_reference",
            "text_span",
        }:
            raise ValueError("Invalid semantic component object")
        if any(
            not isinstance(item.get(k), str)
            for k in ("reference_id", "text", "kind", "source_scope")
        ):
            raise ValueError("Invalid semantic text")
        box = optional_region_box(item.get("bounding_box"))
        verified, parent = item.get("verified", False), item.get("parent_reference")
        ocr_ref, span = item.get("ocr_reference"), item.get("text_span")
        if (
            ocr_ref is not None
            and not isinstance(ocr_ref, str)
            or span is not None
            and (
                not isinstance(span, (list, tuple))
                or len(span) != 2
                or any(type(n) is not int for n in span)
            )
        ):
            raise ValueError("Invalid semantic OCR fragment")
        if (
            box is None
            or type(verified) is not bool
            or parent is not None
            and not isinstance(parent, str)
        ):
            raise ValueError("Invalid semantic relationship")
        components.append(
            SemanticComponent(
                cast(str, item["reference_id"]),
                cast(str, item["text"]),
                cast(str, item["kind"]),
                box,
                cast(str, item["source_scope"]),
                verified,
                parent,
                ocr_ref,
                cast(tuple[int, int], tuple(span)) if span else None,
            )
        )
    reasons, ref, version = (
        value.get("reason_codes", []),
        value.get("value_reference"),
        value.get("version"),
    )
    if (
        not isinstance(reasons, list)
        or any(not isinstance(r, str) for r in reasons)
        or ref is not None
        and not isinstance(ref, str)
        or not isinstance(version, str)
    ):
        raise ValueError("Invalid semantic metadata")
    result = SemanticContext(tuple(components), ref, tuple(cast(list[str], reasons)), version)
    if "display_label" in value and value["display_label"] != result.display_label:
        raise ValueError("Semantic display does not match verified path")
    return result


def review_boxes_to_state(boxes: tuple[ReviewOCRBox, ...]) -> list[JsonValue]:
    return [
        {
            "reference_id": b.reference_id,
            "text": b.text,
            "bounding_box": list(b.bounding_box),
            "source_scope": b.source_scope,
            "kind": b.kind,
            "verified": b.verified,
        }
        for b in boxes
    ]


def saved_review_boxes(evidence: FieldBindingEvidence) -> tuple[ReviewOCRBox, ...]:
    """旧记录只复用已保存的关联框，不从审核值补造坐标。"""
    if evidence.review_ocr_boxes:
        return evidence.review_ocr_boxes
    boxes: dict[str, ReviewOCRBox] = {}
    scopes = {c.source_scope for c in evidence.association_candidates}
    if len(scopes) != 1:
        return ()
    for c in evidence.association_candidates:
        ref = sha256(f"{c.source_scope}:{c.value_box}:{c.value_text}".encode()).hexdigest()
        boxes[ref] = ReviewOCRBox(ref, c.value_text, c.value_box, c.source_scope)
    return tuple(boxes.values())


def inline_review_value(
    evidence: FieldBindingEvidence,
    box: ReviewOCRBox,
    candidate: FieldValueAssociation,
) -> bool:
    """同框值片段必须逐字追溯到真实标签后的文本，不按审核值裁剪。"""
    if (
        candidate.relation != "inline"
        or candidate.value_box != box.bounding_box
        or candidate.source_scope != box.source_scope
        or evidence.bounding_box != box.bounding_box
    ):
        return False
    parts = re.split(r"[:：]", box.text, maxsplit=1)
    if len(parts) != 2 or not compact_field_label(parts[0]):
        return False
    return (
        compact_field_label(parts[0])
        in {
            compact_field_label(evidence.observed_label),
            compact_field_label(evidence.normalized_label),
        }
        and parts[1].strip() == candidate.value_text
    )


def review_boxes_from_state(value: JsonValue, *, limit: int = 256) -> tuple[ReviewOCRBox, ...]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError("Invalid bounded review OCR boxes")
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Invalid review OCR box")
        if any(not isinstance(item.get(k), str) for k in ("reference_id", "text", "source_scope")):
            raise ValueError("Invalid review OCR box text")
        box = optional_region_box(item.get("bounding_box"))
        kind, verified = item.get("kind", "text"), item.get("verified", False)
        if box is None or not isinstance(kind, str) or type(verified) is not bool:
            raise ValueError("Invalid review OCR box metadata")
        result.append(
            ReviewOCRBox(
                cast(str, item["reference_id"]),
                cast(str, item["text"]),
                box,
                cast(str, item["source_scope"]),
                kind,
                verified,
            )
        )
    return tuple(result)


def competition_candidates(evidence: FieldBindingEvidence) -> tuple[FieldValueAssociation, ...]:
    """目录或已验证角色限定竞争；搜索命中不代表当前框的实际归属。"""
    paths = {
        reason.removeprefix("current_catalog_label:")
        for reason in evidence.association_reason_codes
        if reason.startswith("current_catalog_label:")
    }
    if (
        not paths
        and evidence.association_verified
        and evidence.local_region_verified
        and not evidence.role_conflicts
        and len(evidence.role_support) == 1
    ):
        semantic_paths = {
            reason.removeprefix("current_schema_semantic_label:")
            for reason in evidence.association_reason_codes
            if reason.startswith("current_schema_semantic_label:")
        }
        if semantic_paths == set(evidence.role_support):
            paths = semantic_paths
    return tuple(
        candidate
        for candidate in evidence.association_candidates
        if not paths or candidate.field_path in paths
    )


def verified_current_candidates(
    evidence: FieldBindingEvidence,
) -> tuple[FieldValueAssociation, ...]:
    """仅当前已核实关联参与放行；搜索候选不取得此资格。"""
    decision = evidence.binding_decision
    if (
        decision is None
        or decision.status is not FieldBindingStatus.ACCEPTED
        or not evidence.association_verified
        or not evidence.current_value_unique
        or evidence.role_conflicts
    ):
        return ()
    return tuple(
        c
        for c in competition_candidates(evidence)
        if c.field_path == decision.selected_canonical_field_path
        and c.value_box == evidence.current_value_box
        and c.value_text == evidence.current_value_text
    )


def accepted_box_owners(
    evidence: tuple[FieldBindingEvidence, ...],
    *,
    page_number: int,
    source_scope: str,
    value_box: tuple[int, int, int, int],
) -> tuple[str, ...]:
    """只有通过字段门禁的实际关联才能占用值框，未决候选仍由竞争门禁检查。"""
    return tuple(
        sorted(
            {
                candidate.field_path
                for owner in evidence
                if owner.page_number == page_number
                for candidate in verified_current_candidates(owner)
                if candidate.source_scope == source_scope and candidate.value_box == value_box
            }
        )
    )


def corroborated_label_only_observation(
    label: FieldBindingEvidence,
    owner: FieldBindingEvidence,
    field_path: str,
    *,
    raw_observations: tuple[RawOCRObservation, ...] = (),
) -> bool:
    """同页重复标签没有第二个取值主张；不能消除类型、角色或结构异常。"""
    from invoice_intelligence.application.services.label_fragments import core_label_text
    from invoice_intelligence.domain.field_semantics import compact_field_label

    decision = label.binding_decision
    harmless = {
        "field_binding.ambiguous_candidates",
        "field_binding.score_below_acceptance",
        "field_binding.margin_below_acceptance",
        "field_binding.fixed_catalog_scoring",
    }
    if (
        label.current_value_text is None
        and label.current_value_box is None
        and not label.association_candidates
    ):
        # 无取值主张的类型提示不构成第二个值；仍须由唯一真实来源互证。
        harmless.add("field_binding.value_type_unavailable")
    rendering = corroborated_amount_rendering(label, owner, field_path, raw_observations)
    summary = corroborated_summary_label(label, owner, field_path, raw_observations)
    if rendering:
        # 当前完整表达行独立支持小写归属，不把别名缺上下文设为全局可忽略。
        harmless.add("field_binding.required_alias_context_missing")
    if field_path == "invoice_collection_type_desc" and raw_observations:
        from invoice_intelligence.application.services.current_layout import key_value_row, scope

        candidates = verified_current_candidates(owner)
        if len(candidates) == 1:
            candidate = candidates[0]
            anchors = [
                o
                for o in raw_observations
                if o.bounding_box == owner.bounding_box
                and o.page_number == owner.page_number
                and scope(o) == candidate.source_scope
                and not o.anomalies
            ]
            if len(anchors) == 1:
                row = key_value_row(anchors[0], raw_observations)
                if (
                    row is not None
                    and len(row.candidates) == 1
                    and row.candidates[0].bounding_box == candidate.value_box
                    and row.candidates[0].observed_text == candidate.value_text
                    and not row.candidates[0].anomalies
                ):
                    harmless.add("field_binding.required_alias_context_missing")
    if (
        label.document_id != owner.document_id
        or label.page_number != owner.page_number
        or label.current_value_text is not None
        or label.current_value_box is not None
        or label.association_candidates
        or not set(label.association_reason_codes)
        <= {
            "field_pattern.input_groups_bounded",
            "current_evidence.batch_candidate_limit",
            "current_evidence.candidates_pruned_by_score",
        }
        or label.role_conflicts
        or decision is None
        or not set(decision.reason_codes) <= harmless
        or (
            not rendering
            and compact_field_label(core_label_text(label.observed_label))
            != compact_field_label(core_label_text(owner.observed_label))
        )
        or len(verified_current_candidates(owner)) != 1
        or verified_current_candidates(owner)[0].field_path != field_path
    ):
        return False
    if field_path in {"buyer_name", "seller_name", "company_name"}:
        if label.role_support == owner.role_support == (field_path,):
            return True
        if label.role_support or owner.role_support != (field_path,):
            return False
        from invoice_intelligence.application.services.current_layout import explicit_party_label

        anchors = tuple(
            o
            for o in raw_observations
            if o.bounding_box == owner.bounding_box
            and o.page_number == owner.page_number
            and not o.anomalies
            and ocr_source_scope(
                page_number=o.page_number,
                provider_name=o.provider_name,
                provider_version=o.provider_version,
                model_version=o.model_version,
                source_id=o.source_id,
                source_reference=o.source_reference,
            )
            == verified_current_candidates(owner)[0].source_scope
            and compact_field_label(o.observed_text)
            == compact_field_label(core_label_text(label.observed_label))
        )
        return len(anchors) == 1 and explicit_party_label(anchors[0]) == field_path
    if field_path in {"invoice_date", "bookkeeping_datetime"}:
        return (
            label.semantic_context is not None
            and owner.semantic_context is not None
            and label.semantic_context == owner.semantic_context
        )
    if field_path in {
        "invoice_total_amount",
        "invoice_total_tax_amount",
        "invoice_total_tax_price",
    }:
        return (
            rendering
            or summary
            or (
                label.semantic_context is not None
                and owner.semantic_context is not None
                and label.semantic_context == owner.semantic_context
            )
        )
    return True


def corroborated_summary_label(
    label: FieldBindingEvidence,
    owner: FieldBindingEvidence,
    field_path: str,
    raw: tuple[RawOCRObservation, ...],
) -> bool:
    """纯标签不提供第二个值；只由唯一真实汇总行消歧，明细列不能冒充汇总。"""
    from invoice_intelligence.application.services.current_layout import (
        amount_column,
        detail_regions,
        key_value_row,
        reference,
        scope,
    )
    from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
    from invoice_intelligence.domain.field_semantics import compact_field_label

    if field_path not in AMOUNT_FIELDS or len(raw) > 512 or label.semantic_context is not None:
        return False
    candidates = verified_current_candidates(owner)
    if len(candidates) != 1 or candidates[0].field_path != field_path:
        return False
    candidate = candidates[0]
    if compact_field_label(label.observed_label) != compact_field_label(owner.observed_label):
        return False
    anchors = tuple(
        item
        for item in raw
        if scope(item) == candidate.source_scope
        and item.page_number == owner.page_number
        and compact_field_label(item.observed_text) == compact_field_label(owner.observed_label)
    )
    selected = tuple(item for item in anchors if item.bounding_box == owner.bounding_box)
    if len(selected) != 1:
        return False
    anchor = selected[0]
    row = key_value_row(anchor, raw)
    if row is None or len(row.candidates) != 1:
        return False
    value = row.candidates[0]
    if (
        value.bounding_box != candidate.value_box
        or scope(value) != candidate.source_scope
        or parse_amount(value.observed_text) is None
        or parse_amount(value.observed_text) != parse_amount(candidate.value_text)
    ):
        return False
    witness_ids = {*row.region.anchors, reference(value)}
    if any(item.anomalies for item in raw if reference(item) in witness_ids):
        return False
    detail_headers = {ref for region in detail_regions(raw) for ref in region.anchors}
    for other in anchors:
        if other is anchor:
            continue
        column = amount_column(other, raw)
        if (
            other.anomalies
            or reference(other) not in detail_headers
            or column is None
            or column.summary_rows != 0
            or column.candidates
        ):
            return False
    return True


def corroborated_amount_rendering(
    label: FieldBindingEvidence,
    owner: FieldBindingEvidence,
    field_path: str,
    raw: tuple[RawOCRObservation, ...],
) -> bool:
    """以真实同范围大小写表达行证明关系，不把限定词差异当成金额冲突。"""
    from invoice_intelligence.application.services.current_layout import (
        amount_rendering_row,
        reference,
        scope,
        structured_label,
    )
    from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount

    if field_path not in AMOUNT_FIELDS or len(raw) > 512:
        return False
    candidates = verified_current_candidates(owner)
    if len(candidates) != 1 or candidates[0].field_path != field_path:
        return False
    candidate = candidates[0]
    normalized_label = re.sub(r"\s+", "", unicodedata.normalize("NFKC", label.observed_label))
    proofs = []
    for anchor in raw:
        if (
            anchor.anomalies
            or scope(anchor) != candidate.source_scope
            or anchor.page_number != owner.page_number
            or anchor.bounding_box != owner.bounding_box
        ):
            continue
        row = amount_rendering_row(anchor, raw)
        if row is None or len(row.candidates) != 1:
            continue
        numeric = row.candidates[0]
        related_refs = {*row.region.anchors, reference(numeric)}
        if any(o.anomalies for o in raw if reference(o) in related_refs):
            continue
        markers = [o for o in raw if reference(o) == row.value_header_reference]
        if len(markers) != 1 or numeric.anomalies or markers[0].anomalies:
            continue
        parent = structured_label(anchor).removesuffix("(大写)")
        if normalized_label != parent + structured_label(markers[0]):
            continue
        amount = parse_amount(candidate.value_text)
        if amount is not None and amount == parse_amount(numeric.observed_text):
            proofs.append(row)
    return len(proofs) == 1


def pattern_matches_to_state(
    matches: tuple[FieldPatternMatchReference, ...],
) -> list[JsonValue]:
    return [
        {
            "candidate_id": item.candidate_id,
            "field_path": item.field_path,
            "relation": item.relation,
            "supporting_example_ids": list(item.supporting_example_ids),
            "conflicting_example_ids": list(item.conflicting_example_ids),
            "applied_to_ranking": item.applied_to_ranking,
            "reason_codes": list(item.reason_codes),
            "applied_to_scoring": item.applied_to_scoring,
            "proposed_binding_status": item.proposed_binding_status,
            "rescored_top1": item.rescored_top1,
            "rescored_margin": item.rescored_margin,
        }
        for item in matches
    ]


def pattern_matches_from_state(value: JsonValue) -> tuple[FieldPatternMatchReference, ...]:
    if not isinstance(value, list) or len(value) > 24:
        raise ValueError("Invalid bounded pattern matches")
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Invalid pattern match object")
        for key in ("candidate_id", "field_path", "relation"):
            if not isinstance(item.get(key), str):
                raise ValueError("Invalid pattern match text")
        for key in ("supporting_example_ids", "conflicting_example_ids", "reason_codes"):
            values = item.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise ValueError("Invalid pattern match references")
        applied = item.get("applied_to_ranking", False)
        if type(applied) is not bool:
            raise ValueError("Invalid pattern match application status")
        scoring = item.get("applied_to_scoring", False)
        proposed = item.get("proposed_binding_status")
        if type(scoring) is not bool or proposed is not None and not isinstance(proposed, str):
            raise ValueError("Invalid pattern scoring status")
        scores = []
        for key in ("rescored_top1", "rescored_margin"):
            score = item.get(key)
            if score is not None and (
                isinstance(score, bool) or not isinstance(score, (int, float))
            ):
                raise ValueError("Invalid rescored component")
            scores.append(float(score) if score is not None else None)
        result.append(
            FieldPatternMatchReference(
                candidate_id=cast(str, item["candidate_id"]),
                field_path=cast(str, item["field_path"]),
                relation=cast("Literal['equivalent', 'ambiguous', 'unrelated']", item["relation"]),
                supporting_example_ids=tuple(
                    cast(list[str], item.get("supporting_example_ids", []))
                ),
                conflicting_example_ids=tuple(
                    cast(list[str], item.get("conflicting_example_ids", []))
                ),
                applied_to_ranking=applied,
                reason_codes=tuple(cast(list[str], item.get("reason_codes", []))),
                applied_to_scoring=scoring,
                proposed_binding_status=proposed,
                rescored_top1=scores[0],
                rescored_margin=scores[1],
            )
        )
    return tuple(result)


def optional_region_box(value: JsonValue) -> tuple[int, int, int, int] | None:
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or len(value) != 4
        or any(type(coordinate) is not int for coordinate in value)
    ):
        raise ValueError("Invalid local region box")
    return cast(tuple[int, int, int, int], tuple(value))


def ocr_source_scope(
    *,
    page_number: int | None,
    provider_name: str,
    provider_version: str,
    model_version: str,
    source_id: str,
    source_reference: str | None,
) -> str:
    return sha256(
        json.dumps(
            [
                page_number,
                provider_name,
                provider_version,
                model_version,
                source_id,
                source_reference,
            ],
            ensure_ascii=True,
        ).encode("utf-8")
    ).hexdigest()


def associations_to_state(
    candidates: tuple[FieldValueAssociation, ...],
) -> list[JsonValue]:
    return [
        {
            "field_path": item.field_path,
            "value_box": list(item.value_box),
            "value_text": item.value_text,
            "source_scope": item.source_scope,
            "relation": item.relation,
            "ranking_score": item.ranking_score,
            "reason_codes": list(item.reason_codes),
            "semantic_context": semantic_context_to_state(item.semantic_context),
            "geometry_score": item.geometry_score,
            "text_match_score": item.text_match_score,
            "type_compatibility_score": item.type_compatibility_score,
            "structure_score": item.structure_score,
            "region_score": item.region_score,
            "competition_penalty": item.competition_penalty,
            "layout_association_score": item.layout_association_score,
        }
        for item in candidates
    ]


def associations_from_state(value: JsonValue) -> tuple[FieldValueAssociation, ...]:
    if not isinstance(value, list) or len(value) > 24:
        raise ValueError("Invalid bounded association candidates")
    result: list[FieldValueAssociation] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Association candidate must be an object")
        strings = ("field_path", "value_text", "source_scope", "relation")
        if any(not isinstance(item.get(key), str) for key in strings):
            raise ValueError("Invalid association candidate text")
        box = item.get("value_box")
        if (
            not isinstance(box, list)
            or len(box) != 4
            or any(
                not isinstance(coordinate, int) or isinstance(coordinate, bool)
                for coordinate in box
            )
        ):
            raise ValueError("Invalid association candidate box")
        score = item.get("ranking_score")
        if not isinstance(score, (float, int)) or isinstance(score, bool):
            raise ValueError("Invalid association candidate ranking score")
        reasons = item.get("reason_codes", [])
        if not isinstance(reasons, list) or any(not isinstance(code, str) for code in reasons):
            raise ValueError("Invalid association reason codes")
        result.append(
            FieldValueAssociation(
                field_path=cast(str, item["field_path"]),
                value_text=cast(str, item["value_text"]),
                source_scope=cast(str, item["source_scope"]),
                relation=cast(str, item["relation"]),
                value_box=cast(tuple[int, int, int, int], tuple(box)),
                ranking_score=float(score),
                reason_codes=cast(tuple[str, ...], tuple(reasons)),
                semantic_context=semantic_context_from_state(item.get("semantic_context")),
                geometry_score=float(item.get("geometry_score", 0.0)),
                text_match_score=float(item.get("text_match_score", 0.0)),
                type_compatibility_score=float(item.get("type_compatibility_score", 0.0)),
                structure_score=float(item.get("structure_score", 0.0)),
                region_score=float(item.get("region_score", 0.0)),
                competition_penalty=float(item.get("competition_penalty", 0.0)),
                layout_association_score=float(item.get("layout_association_score", 0.0)),
            )
        )
    return tuple(result)


def pattern_references_to_state(
    references: tuple[FieldPatternReference, ...],
) -> list[JsonValue]:
    return [
        {
            "example_id": item.example_id,
            "field_path": item.field_path,
            "label_type": item.label_type,
            "index_version": item.index_version,
            "source_document_id": item.source_document_id,
            "source_run_id": item.source_run_id,
            "source_checksum": item.source_checksum,
            "source_evidence_ids": list(item.source_evidence_ids),
            "value_shape_score": item.value_shape_score,
            "version": item.version,
            "validation_catalog_version": item.validation_catalog_version,
            "source_validation_reference": item.source_validation_reference,
            "index_manifest_checksum": item.index_manifest_checksum,
        }
        for item in references
    ]


def pattern_references_from_state(value: JsonValue) -> tuple[FieldPatternReference, ...]:
    if not isinstance(value, list) or len(value) > 12:
        raise ValueError("Invalid bounded pattern references")
    references = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Invalid pattern reference object")
        keys = (
            "example_id",
            "field_path",
            "label_type",
            "index_version",
            "source_document_id",
            "source_run_id",
            "source_checksum",
            "version",
        )
        if any(not isinstance(item.get(key), str) for key in keys):
            raise ValueError("Invalid pattern reference text")
        score = item.get("value_shape_score")
        ids = item.get("source_evidence_ids")
        if (
            isinstance(score, bool)
            or not isinstance(score, (float, int))
            or not isinstance(ids, list)
            or any(not isinstance(key, str) for key in ids)
        ):
            raise ValueError("Invalid pattern reference components")
        references.append(
            FieldPatternReference(
                example_id=cast(str, item["example_id"]),
                field_path=cast(str, item["field_path"]),
                label_type=cast(str, item["label_type"]),
                index_version=cast(str, item["index_version"]),
                source_document_id=cast(str, item["source_document_id"]),
                source_run_id=cast(str, item["source_run_id"]),
                source_checksum=cast(str, item["source_checksum"]),
                source_evidence_ids=cast(tuple[str, ...], tuple(ids)),
                value_shape_score=float(score),
                version=cast("Literal['field_pattern_v1']", item["version"]),
                validation_catalog_version=cast(str | None, item.get("validation_catalog_version")),
                source_validation_reference=cast(
                    str | None, item.get("source_validation_reference")
                ),
                index_manifest_checksum=cast(str | None, item.get("index_manifest_checksum")),
            )
        )
    return tuple(references)
