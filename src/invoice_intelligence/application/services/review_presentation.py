"""从保存的审核事实生成只读展示，不重新裁决字段或修改来源。"""

from collections.abc import Mapping

from invoice_intelligence.domain.amounts import AMOUNT_FIELDS
from invoice_intelligence.domain.value_normalization import comparable_value, field_kind

_HARD = (
    "schema_validation", "source_scope_mismatch", "scope_mismatch", "region_mismatch",
    "source_revision_scope_mismatch", "automatic_binding_snapshot_mismatch",
    "selected_ocr_reference_invalid", "selected_label_reference_invalid",
)
_CONFLICT = (
    "role_conflict", "role_conflicting", "source_conflict", "multiple_value_claims",
    "multiple_source_claims", "shared_value_box", "competing_binding",
    "collection_purchase_conflict", "negative_alias_match", "negative_context_anchor",
    "party_role_conflicting", "value_box_competition", "duplicate_field_label",
    "group_header_competition", "summary_competition",
)
_ASSOCIATION = (
    "value_box_missing", "label_observation_missing", "source_not_selected",
    "structure_unverified", "association_unverified", "selected_association_unverified",
    "value_position_unresolved", "layout_evidence_missing", "party_assignment_unverified",
    "role_support_missing", "required_alias_context_missing", "date_label_exact_match_required",
)
_SCORE = (
    "score_below_acceptance", "margin_below_acceptance", "model_score_below_acceptance",
    "model_margin_below_acceptance", "rerank_score_below_threshold", "ambiguous_candidates",
)
_SOURCE_ACTION = '核对原图及保存来源；点击“选择标签与值框”确认唯一关联'


def _objects(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(
        value, (list, tuple)
    ) else []


def _strings(value: object) -> tuple[str, ...]:
    return tuple(item for item in value if isinstance(item, str)) if isinstance(
        value, (list, tuple)
    ) else ()


def _decision(binding: Mapping[str, object]) -> Mapping[str, object]:
    value = binding.get("binding_decision")
    return value if isinstance(value, Mapping) else {}


def _matching_code(codes: tuple[str, ...], ordered: tuple[str, ...]) -> str | None:
    for suffix in ordered:
        for code in codes:
            if code.rsplit(".", 1)[-1] == suffix:
                return code
    return None


def _formatting_only(path: object, evidence: list[Mapping[str, object]]) -> bool:
    values = [value for item in evidence for value in _strings(item.get("candidate_values"))]
    if not isinstance(path, str) or len(values) < 2:
        return False
    keys = {comparable_value(value, field_kind(path)) for value in values}
    return None not in keys and len(keys) == 1


def _whitespace_only(evidence: list[Mapping[str, object]]) -> bool:
    values = [value for item in evidence for value in _strings(item.get("candidate_values"))]
    keys = {"".join(value.split()) for value in values}
    return len(values) > 1 and len(set(values)) > 1 and len(keys) == 1 and "" not in keys


def present_review_request(payload: Mapping[str, object]) -> dict[str, object]:
    """兼容旧 JSON；新增诊断仅用于 API 展示，输入及持久化对象保持不变。"""
    fields = _objects(payload.get("fields"))
    bindings = _objects(payload.get("field_bindings"))
    evidence = _objects(payload.get("evidence_sources"))
    result: list[dict[str, object]] = []
    for field in fields:
        item = dict(field)
        path = field.get("field_path")
        rules = _strings(field.get("triggered_rules"))
        related = [binding for binding in bindings if path is not None and (
            _decision(binding).get("selected_canonical_field_path") == path
            or path in _strings(binding.get("candidate_field_paths"))
        ) and _decision(binding).get("status") != "ignored"
            and _decision(binding).get("selected_canonical_field_path") in (None, path)]
        selected = [binding for binding in related if
                    _decision(binding).get("selected_canonical_field_path") == path]
        related = selected or related
        local_evidence = [source for source in evidence if source.get("field_path") == path]
        codes = (*_strings(field.get("binding_diagnostics")),
                 *_strings(field.get("reasons")), *rules,
                 *((str(field["primary_blocker"]),) if field.get("primary_blocker") else ()),
                 *(code for binding in related
                   for code in (*_strings(_decision(binding).get("reason_codes")),
                                *_strings(binding.get("association_reason_codes")))),
                 *(code for source in local_evidence
                   for code in _strings(source.get("reason_codes"))
                   if code.rsplit(".", 1)[-1] in _HARD))
        blocker = _matching_code(codes, _HARD)
        stage = "source_identity"
        action = _SOURCE_ACTION
        status = "review_required"
        if blocker is None:
            stage = "conflict"
            blocker = _matching_code(codes, _CONFLICT)
            if any(binding.get("role_conflicts") for binding in related):
                blocker = blocker or "role_conflict"
            if (not rules or "ocr_multi_source_comparison" in rules) and any(
                source.get("comparison_outcome") == "conflicting" for source in local_evidence
            ) and not _formatting_only(path, local_evidence):
                blocker = blocker or "source_conflict"
            if blocker:
                status = "conflicting"
                if blocker.rsplit(".", 1)[-1] == "source_conflict" and _whitespace_only(
                    local_evidence,
                ):
                    blocker = "source_whitespace_difference"
                    action = "展开比对证据核对空白位置；当前规则未认定等价，请确认正确值"
        if blocker is None:
            stage = "source_association"
            blocker = _matching_code(codes, _ASSOCIATION)
            # 只有实际关联缺口才优先于评分，不能把评分失败泛化成缺少来源。
            if blocker is None and related and "current_field_association" in rules:
                if all(not binding.get("current_value_box") for binding in related):
                    blocker = "value_box_missing"
                elif all(not binding.get("association_verified") for binding in related):
                    blocker = "structure_unverified"
        if blocker is None:
            stage = "semantic_score"
            blocker = _matching_code(codes, _SCORE)
            if blocker:
                action = "查看标签语义路径、评分分项及别名资格；未批准别名需经现有审批入口处理"
        if blocker is None and set(rules) & {
            "current_field_association", "field_label_value_alignment_unverified",
            "vision_evidence_presence",
        }:
            stage = "source_association"
            blocker = "field_binding_unresolved"
        if blocker is None and rules and set(rules) == {"amount_group_current_evidence"}:
            stage = "amount_dependency"
            blocker = "amount_group_current_evidence"
            dependencies = sorted({str(other["field_path"]) for other in fields
                                   if other.get("field_path") in AMOUNT_FIELDS
                                   and other.get("field_path") != path
                                   and any(rule != "amount_group_current_evidence"
                                           for rule in _strings(other.get("triggered_rules")))})
            item["dependency_fields"] = dependencies
            action = (
                "先核对等待字段，再确认本字段；无需重复选择已核实的框"
                if dependencies else "核对三个金额字段的独立证据及合计关系；无需重复选择已核实的框"
            )
        if blocker:
            item.update(primary_blocker=blocker, blocking_stage=stage,
                        next_action=action, display_status=status)
        result.append(item)
    return {**payload, "fields": result}
