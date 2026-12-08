"""从保存的审核事实生成只读展示，不重新裁决字段或修改来源。"""

from collections.abc import Mapping

from invoice_intelligence.domain.amounts import AMOUNT_FIELDS
from invoice_intelligence.domain.value_normalization import (
    IDENTIFIER_LAYOUT_HINT_VERSION,
    comparable_value,
    field_kind,
    identifier_layout_hint_key,
)

REVIEW_PRESENTATION_VERSION = "review-diagnostics-v1"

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


def _identifier_layout_only(path: object, evidence: list[Mapping[str, object]]) -> bool:
    if not isinstance(path, str):
        return False
    values = tuple(
        value for source in evidence for value in _strings(source.get("candidate_values"))
    )
    keys = {identifier_layout_hint_key(path, value) for value in values}
    return (
        len(set(values)) > 1
        and None not in keys
        and len(keys) == 1
        and any(identifier_layout_hint_key(path, value) != value.strip() for value in values)
    )


def _reported_readability(field: Mapping[str, object]) -> str | None:
    # 兼容保存任务里的原验证消息；没有明确记录时不推断原图是否存在字段。
    reported = {
        value for value in ("readable", "partially_readable", "unreadable", "missing")
        if f"视觉可读性为 {value}" in _strings(field.get("reasons"))
    }
    return next(iter(reported)) if len(reported) == 1 else None


def present_review_request(payload: Mapping[str, object]) -> dict[str, object]:
    """兼容旧 JSON；新增诊断仅用于 API 展示，输入及持久化对象保持不变。"""
    fields = _objects(payload.get("fields"))
    bindings = _objects(payload.get("field_bindings"))
    evidence = _objects(payload.get("evidence_sources"))
    result: list[dict[str, object]] = []
    for field in fields:
        item = dict(field)
        if field.get("display_status") == "passed" or field.get("status") == "passed":
            result.append(item)
            continue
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
                if blocker.rsplit(".", 1)[-1] == "source_conflict":
                    if _identifier_layout_only(path, local_evidence):
                        blocker = "source_hyphen_spacing_difference"
                        action = (
                            "编号仅检测到连字符两侧排版空白差异；原冲突及审核门禁保留，"
                            "请对照原图确认，不需要仅因此重提发票。"
                        )
                    elif _whitespace_only(local_evidence):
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
        if blocker is None and "field_presence" in rules and (
            "current_value" in field and field["current_value"] is None
        ):
            stage = "field_presence"
            readability = _reported_readability(field)
            blocker = (
                "value_unreadable_unconfirmed"
                if readability in {"unreadable", "partially_readable"}
                else "missing_value_unconfirmed"
            )
            action = (
                "当前视觉报告不清或仅部分可读，不能据此判断正常缺失；核对原图，无法辨认时保留待审。"
                if blocker == "value_unreadable_unconfirmed"
                else ("先核对原图：有值则填写，确实未提供或不适用时明确确认null；"
                      "无法判断时保留待审。")
            )
        if blocker is None and set(rules) & {
            "current_field_association", "field_label_value_alignment_unverified",
            "vision_evidence_presence",
        }:
            stage = "source_association"
            blocker = "field_binding_unresolved"
        if blocker is None and path in AMOUNT_FIELDS and rules and set(rules) <= {
            "amount_group_current_evidence", "business_rule.amount_total_consistency",
        }:
            stage = "amount_dependency"
            blocker = (
                "amount_total_unverified" if "business_rule.amount_total_consistency" in rules
                else "amount_group_current_evidence"
            )
            dependencies = sorted({
                str(other["field_path"]) for other in fields
                if other.get("field_path") in AMOUNT_FIELDS
                and other.get("field_path") != path
                and any(
                    rule not in {
                        "amount_group_current_evidence", "business_rule.amount_total_consistency",
                    }
                    for rule in _strings(other.get("triggered_rules"))
                )
            })
            item["dependency_fields"] = dependencies
            action = (
                "先核对关联金额字段的缺失或冲突，再联合确认三项金额；无需重复选择已核实的框"
                if dependencies else (
                    "联合核对三项金额的当前证据及金额＋税额＝价税合计；"
                    "不会由其他金额自动代填。"
                )
            )
        if blocker:
            item.update(primary_blocker=blocker, blocking_stage=stage,
                        next_action=action, display_status=status)
        if field.get("evidence_summary") is None:
            # 只补已有可选展示结构，原候选、原因、规则及持久化请求不改写。
            item["evidence_summary"] = {
                "version": REVIEW_PRESENTATION_VERSION,
                "requires_review": True,
                "missing_state": (
                    "unconfirmed" if "current_value" in field and field["current_value"] is None
                    else "not_reported" if "current_value" not in field else "value_present"
                ),
                "reported_readability": _reported_readability(field),
                "source_types": sorted({
                    source_type for source in local_evidence
                    if isinstance(source_type := source.get("source_type"), str)
                    and source_type in {"visual", "human_correction", "ocr"}
                }),
                "candidate_count": len(_strings(field.get("candidate_values"))),
                "triggered_rules": list(dict.fromkeys(rules)),
                "presentation_only": True,
                "format_hint_version": (
                    IDENTIFIER_LAYOUT_HINT_VERSION
                    if blocker == "source_hyphen_spacing_difference" else None
                ),
            }
        result.append(item)
    return {**payload, "fields": result}
