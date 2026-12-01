"""18字段汇总复核的共享预算、载荷及局部引用校验。"""

import json
from collections import Counter
from dataclasses import asdict, dataclass, replace
from typing import Any

from invoice_intelligence.application.ports.current_evidence_review import (
    FULL_EVIDENCE_CONTRACT_VERSION,
    SUMMARY_CONTRACT_VERSION,
    CurrentEvidenceBatchResult,
    CurrentEvidenceCandidate,
    FullEvidencePackage,
    ReviewFieldSummary,
    TextFieldReview,
)
from invoice_intelligence.application.ports.field_label_matching import (
    FieldPatternMatchCandidate,
    FieldPatternMatchOption,
)
from invoice_intelligence.domain.extraction import CurrentEvidenceReview, ExtractionResult
from invoice_intelligence.domain.value_normalization import format_candidate
from invoice_intelligence.domain.workflow import ValidationOutcome

POLICY_VERSION = "text-review-policy-v2-budget-priority-v1"
SEMANTIC_POLICY_VERSION = "text-review-policy-v3-budget-priority-v1"
MAX_CANDIDATES = 64
MAX_PATTERNS = 12
MAX_PAYLOAD_CHARS = 32_000
MAX_FULL_EVIDENCE_PAYLOAD_CHARS = 96_000
MAX_TEXT_CHARS = 512
SchemaFields = tuple[dict[str, str], ...]


def build_field_summary(
    result: ExtractionResult[Any],
    schema_fields: SchemaFields,
    candidates: tuple[CurrentEvidenceCandidate, ...],
    gate: ValidationOutcome | None = None,
) -> tuple[ReviewFieldSummary, ...]:
    from invoice_intelligence.domain.value_normalization import comparable_value, field_kind

    decisions = {d.field_path: d for d in gate.field_decisions} if gate is not None else {}
    summaries = []
    for definition in schema_fields:
        path = definition["field_path"]
        value = getattr(result.invoice, path, None)
        text = str(value) if value is not None else None
        decision = decisions.get(path)
        status = decision.route.value if decision else "review_required"
        readonly = status == "accepted" or value is None or status == "rejected"
        refs = tuple(c.candidate_id for c in candidates if c.field_path == path)
        blockers = (
            tuple(s.rule for s in decision.signals if s.verdict.value != "passed")
            if decision
            else ()
        )
        normalized = comparable_value(text, field_kind(path)) if text is not None else None
        source = "available" if refs else "source_unavailable"
        if not refs:
            links = [
                link for link in result.field_binding_evidence if path in link.candidate_field_paths
            ]
            if any(link.role_conflicts for link in links):
                source = "role_conflict"
            elif not result.raw_ocr_observations:
                source = "raw_ocr_missing"
            elif links:
                source = "no_unique_ocr_source"
            else:
                source = "label_association_missing"
        truncated = text is not None and len(text) > MAX_TEXT_CHARS
        coverage = (
            "text_too_long"
            if truncated
            else "readonly"
            if readonly
            else "included"
            if refs
            else "source_unavailable"
        )
        summaries.append(
            ReviewFieldSummary(
                path,
                text[:MAX_TEXT_CHARS] if text else None,
                str(normalized)[:MAX_TEXT_CHARS] if normalized is not None else None,
                status,
                readonly,
                blockers[0] if blockers else None,
                source,
                refs,
                coverage,
                truncated,
            )
        )
    return tuple(summaries)


def review_payload(
    candidates: tuple[FieldPatternMatchCandidate, ...],
    patterns: tuple[FieldPatternMatchOption, ...],
    review_candidates: tuple[CurrentEvidenceCandidate, ...],
    schema_fields: SchemaFields,
    field_summary: tuple[ReviewFieldSummary, ...],
    *,
    semantic_enabled: bool = False,
    full_evidence: FullEvidencePackage | None = None,
) -> dict[str, Any]:
    """Provider与预算编排使用完全相同的载荷，不投递历史业务值及来源身份。"""
    payload = {
        "contract": (
            FULL_EVIDENCE_CONTRACT_VERSION
            if full_evidence is not None
            else SUMMARY_CONTRACT_VERSION
        ),
        "policy": POLICY_VERSION,
        "schema_fields": list(schema_fields),
        "field_summary": [asdict(item) for item in field_summary],
        "current_evidence": [asdict(item) for item in review_candidates],
        "candidates": [asdict(item) for item in candidates],
        "patterns": [
            {
                "pattern_id": item.pattern_id,
                "label_type": item.label_type,
                "field_path": item.pattern.field_path,
                "label_variants": item.pattern.label_variants,
                "context_anchors": item.pattern.context_anchors,
                "value_shape": asdict(item.pattern.value_shape),
                "local_relations": item.pattern.local_relations,
                "role_support": item.pattern.role_support,
                "role_conflicts": item.pattern.role_conflicts,
                "semantic_context": tuple(
                    (kind, text)
                    for kind, text in item.pattern.semantic_context
                    if kind != "row_header"
                ),
            }
            for item in patterns
        ],
    }
    if semantic_enabled:
        from invoice_intelligence.application.services.semantic_text_review import expression_map

        payload["contract"] = "current-evidence-review-v3"
        payload["policy"] = SEMANTIC_POLICY_VERSION
        payload["expressions"] = [
            {"reference": ref, "field_path": path, "text": text}
            for ref, (path, text) in expression_map(review_candidates).items()
        ]
    if full_evidence is not None:
        payload["full_evidence"] = full_evidence.to_payload()
    return payload


def encode_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True, slots=True)
class ReviewBudgetDiagnostic:
    """去重后的字段组或整体计数；不包含业务值，field_path=None 表示整体。"""

    field_path: str | None
    current_group_size: int
    pattern_candidate_group_size: int
    pattern_group_size: int
    current_sent_count: int
    pattern_candidate_sent_count: int
    pattern_sent_count: int
    unique_candidate_count: int
    sent_unique_candidate_count: int
    current_exclusions: tuple[str, ...] = ()
    pattern_exclusions: tuple[str, ...] = ()
    payload_chars: int | None = None


@dataclass(frozen=True, slots=True)
class PreparedReviewBatch:
    candidates: tuple[FieldPatternMatchCandidate, ...]
    patterns: tuple[FieldPatternMatchOption, ...]
    review_candidates: tuple[CurrentEvidenceCandidate, ...]
    field_summary: tuple[ReviewFieldSummary, ...]
    payload: dict[str, Any]
    budget_diagnostics: tuple[ReviewBudgetDiagnostic, ...] = ()
    full_evidence: FullEvidencePackage | None = None


def prepare_review_batches(
    candidates: tuple[FieldPatternMatchCandidate, ...],
    patterns: tuple[FieldPatternMatchOption, ...],
    review_candidates: tuple[CurrentEvidenceCandidate, ...],
    schema_fields: SchemaFields,
    field_summary: tuple[ReviewFieldSummary, ...],
    pattern_identities: dict[str, tuple[Any, ...]],
    *,
    semantic_enabled: bool = False,
    full_evidence: FullEvidencePackage | None = None,
) -> tuple[PreparedReviewBatch, ...]:
    """超限时分批发送原始观察；每批保留相同的完整字段竞争组和18字段摘要。"""

    def prepare(
        package: FullEvidencePackage | None,
        cs=candidates,
        ps=patterns,
        rs=review_candidates,
        ss=field_summary,
    ) -> PreparedReviewBatch:
        return prepare_batch(
            cs,
            ps,
            rs,
            schema_fields,
            ss,
            pattern_identities,
            semantic_enabled=semantic_enabled,
            full_evidence=package,
        )

    try:
        return (prepare(full_evidence),)
    except ReviewPayloadTooLarge:
        if full_evidence is None:
            raise
    # 这些内容已在顶层按相同契约发送，不能让重复副本挤掉原始观察。
    empty = replace(
        full_evidence,
        visual=(),
        observations=(),
        candidates=(),
        field_summary=(),
        semantic_index=(),
    )
    packages = []
    package = empty
    for kind, items in (
        ("visual", full_evidence.visual),
        ("observations", full_evidence.observations),
    ):
        for item in items:
            proposed = replace(package, **{kind: (*getattr(package, kind), item)})
            if len(encode_payload(proposed.to_payload())) > MAX_PAYLOAD_CHARS:
                if package.visual or package.observations:
                    packages.append(package)
                    package = empty
                proposed = replace(package, **{kind: (item,)})
                if len(encode_payload(proposed.to_payload())) > MAX_PAYLOAD_CHARS:
                    raise ReviewPayloadTooLarge("Single review observation exceeds bounds")
            package = proposed
    if package.visual or package.observations or not packages:
        packages.append(package)
    prepared = tuple(prepare(package) for package in packages)
    # 采用所有批次共同容纳的字段组，禁止某批截掉同字段的竞争候选。
    current_paths = set.intersection(
        *({c.field_path for c in batch.review_candidates} for batch in prepared)
    )
    pattern_paths = set.intersection(
        *({c.field_path for c in batch.candidates} for batch in prepared)
    )
    excluded = {c.field_path for c in review_candidates} - current_paths
    summaries = tuple(
        replace(s, coverage_status="budget_excluded", candidate_ids=())
        if s.field_path in excluded
        else s
        for s in field_summary
    )
    return tuple(
        prepare(
            package,
            tuple(c for c in candidates if c.field_path in pattern_paths),
            tuple(p for p in patterns if p.pattern.field_path in pattern_paths),
            tuple(c for c in review_candidates if c.field_path in current_paths),
            summaries,
        )
        for package in packages
    )


class ReviewPayloadTooLarge(ValueError):
    """可按完整证据观察重新分包的本地预算失败。"""


def merge_review_batches(
    batches: tuple[CurrentEvidenceBatchResult, ...],
    prepared: tuple[PreparedReviewBatch, ...],
) -> CurrentEvidenceBatchResult:
    """所有批次意见一致才保留选择；缺失、重复、跨批引用和分歧均保守待审。"""
    if not batches or len(batches) != len(prepared):
        raise ValueError("Review responses must match prepared batches")

    def signature(review: TextFieldReview) -> tuple[Any, ...]:
        return (
            review.outcome,
            review.candidate_id,
            review.format_rule,
            review.relation,
            review.relation_category,
            tuple(sorted(review.expression_references)),
        )

    reviews = []
    for summary in prepared[0].field_summary:
        items = []
        for batch, sent in zip(batches, prepared, strict=True):
            matches = [r for r in batch.field_reviews if r.field_path == summary.field_path]
            refs = (
                {o.reference for o in sent.full_evidence.observations}
                if sent.full_evidence
                else set()
            )
            if len(matches) != 1 or (
                matches[0].outcome == "selected"
                and (
                    not matches[0].selected_observation_refs
                    or not set(matches[0].selected_observation_refs) <= refs
                )
            ):
                items.append(TextFieldReview(field_path=summary.field_path, outcome="insufficient"))
            else:
                items.append(matches[0])
        first = items[0]
        observation_refs = tuple(
            dict.fromkeys(ref for item in items for ref in item.selected_observation_refs)
        )
        if (
            all(signature(item) == signature(first) for item in items)
            and len(observation_refs) <= 128
        ):
            reviews.append(first.model_copy(update={"selected_observation_refs": observation_refs}))
        else:
            reviews.append(
                TextFieldReview(
                    field_path=summary.field_path,
                    outcome="conflict"
                    if any(r.outcome == "conflict" for r in items)
                    else "insufficient",
                )
            )
    matches = tuple(m for m in batches[0].matches if all(m in b.matches for b in batches[1:]))
    return CurrentEvidenceBatchResult((), matches, tuple(reviews))


def prepare_batch(
    candidates: tuple[FieldPatternMatchCandidate, ...],
    patterns: tuple[FieldPatternMatchOption, ...],
    review_candidates: tuple[CurrentEvidenceCandidate, ...],
    schema_fields: SchemaFields,
    field_summary: tuple[ReviewFieldSummary, ...],
    pattern_identities: dict[str, tuple[Any, ...]],
    *,
    semantic_enabled: bool = False,
    full_evidence: FullEvidencePackage | None = None,
) -> PreparedReviewBatch:
    """零模式分配完整当前竞争组，再用剩余预算补充完整字段模式组。"""
    order = {item["field_path"]: index for index, item in enumerate(schema_fields)}
    if (
        len(order) != 18
        or len(field_summary) != 18
        or {item.field_path for item in field_summary} != set(order)
    ):
        raise ValueError("Text review requires the complete Schema summary")
    reviews = []
    seen = set()
    for item in review_candidates:
        identity = (
            item.evidence_id,
            item.field_path,
            item.source_scope,
            item.value_box,
            item.current_value,
        )
        if identity not in seen:
            reviews.append(item)
            seen.add(identity)
    distinct: list[FieldPatternMatchCandidate] = []
    seen_patterns = set()
    for pattern_candidate in candidates:
        identity = pattern_identities[pattern_candidate.candidate_id]
        if identity not in seen_patterns:
            distinct.append(pattern_candidate)
            seen_patterns.add(identity)
    candidates = tuple(distinct)
    review_paths = {item.field_path for item in reviews}
    selected_paths: set[str] = set()
    selected_pattern_paths: set[str] = set()
    current_exclusions: dict[str, tuple[str, ...]] = {}
    pattern_exclusions: dict[str, tuple[str, ...]] = {}
    # 预留最终排除状态的字符，避免后续失败使已接纳组的摘要超限。
    excluded = dict.fromkeys(review_paths, "budget_excluded")
    for path in review_paths:
        if any(
            len(text) > MAX_TEXT_CHARS
            for c in reviews
            if c.field_path == path
            for text in (c.current_value, *c.vision_values, *(t for _, t in c.amount_renderings))
        ):
            excluded[path] = "text_too_long"
            current_exclusions[path] = ("text_too_long",)

    def summaries() -> tuple[ReviewFieldSummary, ...]:
        return tuple(
            replace(
                item,
                candidate_ids=tuple(
                    c.candidate_id
                    for c in reviews
                    if c.field_path == item.field_path and c.field_path in selected_paths
                ),
                coverage_status=excluded.get(item.field_path, item.coverage_status),
            )
            for item in field_summary
        )

    def assembled() -> tuple[
        tuple[FieldPatternMatchCandidate, ...],
        tuple[FieldPatternMatchOption, ...],
        tuple[CurrentEvidenceCandidate, ...],
        tuple[ReviewFieldSummary, ...],
        dict[str, Any],
    ]:
        cs = tuple(c for c in candidates if c.field_path in selected_pattern_paths)
        rs = tuple(c for c in reviews if c.field_path in selected_paths)
        ps = tuple(p for p in patterns if p.pattern.field_path in selected_pattern_paths)
        ss = summaries()
        return (
            cs,
            ps,
            rs,
            ss,
            review_payload(
                cs,
                ps,
                rs,
                schema_fields,
                ss,
                semantic_enabled=semantic_enabled,
                full_evidence=full_evidence,
            ),
        )

    initial_limit = (
        MAX_FULL_EVIDENCE_PAYLOAD_CHARS if full_evidence is not None else MAX_PAYLOAD_CHARS
    )
    if len(encode_payload(assembled()[-1])) > initial_limit:
        raise ReviewPayloadTooLarge("Text review summary exceeds payload bounds")

    def rank(path: str) -> tuple[int, float, float, int]:
        group: list[CurrentEvidenceCandidate | FieldPatternMatchCandidate] = [
            c for c in reviews if c.field_path == path
        ]
        if not group:
            group = [c for c in candidates if c.field_path == path]
        priority = max(
            (
                int(getattr(c, "source_qualified", False)),
                float(c.score or 0),
                float(getattr(c, "margin", None) or 0),
            )
            for c in group
        )
        return (-priority[0], -priority[1], -priority[2], order.get(path, 18))

    def budget_exclusions() -> tuple[str, ...]:
        cs, ps, rs, _, payload = assembled()
        identities = {
            (c.evidence_id, c.field_path, c.source_scope, c.value_box, c.current_value) for c in rs
        }
        identities.update(pattern_identities[c.candidate_id] for c in cs)
        return tuple(
            reason
            for reason, exceeded in (
                ("candidate_limit", len(identities) > MAX_CANDIDATES),
                ("payload_limit", len(encode_payload(payload)) > initial_limit),
                ("pattern_limit", len(ps) > MAX_PATTERNS),
            )
            if exceeded
        )

    for path in sorted(review_paths, key=rank):
        if excluded[path] == "text_too_long":
            continue
        selected_paths.add(path)
        del excluded[path]
        reasons = budget_exclusions()
        if reasons:
            selected_paths.remove(path)
            excluded[path] = "budget_excluded"
            current_exclusions[path] = reasons

    pattern_paths = {c.field_path for c in candidates} & {p.pattern.field_path for p in patterns}
    for path in sorted(pattern_paths, key=rank):
        # 当前竞争组未完整投递时，禁止借历史模式候选制造唯一竞争值。
        if path in review_paths and path not in selected_paths:
            pattern_exclusions[path] = ("current_group_excluded",)
            continue
        selected_pattern_paths.add(path)
        reasons = budget_exclusions()
        if reasons:
            selected_pattern_paths.remove(path)
            pattern_exclusions[path] = reasons

    cs, ps, rs, ss, payload = assembled()
    if budget_exclusions():
        raise ValueError("Text review payload exceeds bounds")

    def diagnostic(path: str | None) -> ReviewBudgetDiagnostic:
        current = [c for c in reviews if path is None or c.field_path == path]
        pattern_candidates = [c for c in candidates if path is None or c.field_path == path]
        options = [p for p in patterns if path is None or p.pattern.field_path == path]
        current_ids = {
            (c.evidence_id, c.field_path, c.source_scope, c.value_box, c.current_value)
            for c in current
        }
        sent_ids = {identity for identity in current_ids if identity[1] in selected_paths}
        sent_pattern_candidates = [
            c for c in pattern_candidates if c.field_path in selected_pattern_paths
        ]
        sent_ids.update(pattern_identities[c.candidate_id] for c in sent_pattern_candidates)
        identities = current_ids | {pattern_identities[c.candidate_id] for c in pattern_candidates}
        return ReviewBudgetDiagnostic(
            field_path=path,
            current_group_size=len(current),
            pattern_candidate_group_size=len(pattern_candidates),
            pattern_group_size=len(options),
            current_sent_count=sum(c.field_path in selected_paths for c in current),
            pattern_candidate_sent_count=len(sent_pattern_candidates),
            pattern_sent_count=sum(p.pattern.field_path in selected_pattern_paths for p in options),
            unique_candidate_count=len(identities),
            sent_unique_candidate_count=len(sent_ids),
            current_exclusions=tuple(
                sorted(
                    {
                        reason
                        for field, reasons in current_exclusions.items()
                        if path is None or field == path
                        for reason in reasons
                    }
                )
            ),
            pattern_exclusions=tuple(
                sorted(
                    {
                        reason
                        for field, reasons in pattern_exclusions.items()
                        if path is None or field == path
                        for reason in reasons
                    }
                )
            ),
            payload_chars=len(encode_payload(payload)) if path is None else None,
        )

    diagnostics = tuple(diagnostic(path) for path in order) + (diagnostic(None),)
    return PreparedReviewBatch(cs, ps, rs, ss, payload, diagnostics, full_evidence)


def validate_field_reviews(
    candidates: tuple[CurrentEvidenceCandidate, ...],
    summaries: tuple[ReviewFieldSummary, ...],
    items: tuple[TextFieldReview, ...],
    *,
    semantic_enabled: bool = False,
    full_evidence: FullEvidencePackage | None = None,
) -> tuple[CurrentEvidenceReview, ...]:
    """顶层契约有效后逐字段降级；原始竞争始终保留在快照内。"""
    counts = Counter(item.field_path for item in items)
    by_field = {item.field_path: item for item in items}
    by_candidate = {item.candidate_id: item for item in candidates}
    reviews = []
    from invoice_intelligence.application.services.semantic_text_review import expression_map

    expressions = expression_map(candidates)
    observation_refs = (
        {item.reference for item in full_evidence.observations}
        if full_evidence is not None
        else set()
    )
    for summary in summaries:
        item = by_field.get(summary.field_path)
        error = None
        candidate = None
        if item is None:
            error = "missing_field"
        elif counts[summary.field_path] > 1:
            error = "duplicate_field"
        elif item.outcome not in {"selected", "consistent", "insufficient", "conflict"}:
            error = "outcome_incompatible"
        elif item.outcome == "selected":
            candidate = by_candidate.get(item.candidate_id or "")
            if summary.readonly or summary.coverage_status != "included":
                error = "readonly_field"
            elif candidate is None:
                error = "unknown_candidate"
            elif candidate.field_path != summary.field_path:
                error = "candidate_field_mismatch"
            elif full_evidence is not None and (
                not item.selected_observation_refs
                or any(ref not in observation_refs for ref in item.selected_observation_refs)
            ):
                error = "unknown_observation"
            elif (
                item.format_rule is not None
                and format_candidate(
                    candidate.field_path, candidate.current_value, item.format_rule
                )
                is None
            ):
                error = "format_rule_incompatible"
        elif item.candidate_id is not None or item.format_rule is not None:
            error = "outcome_incompatible"
        if (
            (semantic_enabled or full_evidence is not None)
            and item is not None
            and item.outcome == "selected"
            and not error
        ):
            expected_refs = {
                ref for ref, (path, _) in expressions.items() if path == summary.field_path
            }
            if (
                item.relation not in {"literal", "format", "semantic"}
                or (full_evidence is None and item.candidate_id not in expected_refs)
                or set(item.expression_references) != expected_refs
                or len(set(item.expression_references)) != len(item.expression_references)
                or item.relation_category not in {None, "abbreviation", "context", "unit"}
                or item.relation == "semantic"
                and item.relation_category is None
            ):
                error = "outcome_incompatible"
        outcome = "insufficient" if error or item is None else item.outcome
        selected_candidate = candidate if outcome == "selected" else None
        reason = {
            "selected": "current_structure_support",
            "consistent": "readonly_context",
            "insufficient": "evidence_insufficient",
            "conflict": "current_conflict",
        }[outcome]
        reviews.append(
            CurrentEvidenceReview(
                field_path=summary.field_path,
                outcome=outcome,
                candidate_id=selected_candidate.candidate_id if selected_candidate else None,
                evidence_ids=(selected_candidate.evidence_id,) if selected_candidate else (),
                reason=reason,
                version=(
                    FULL_EVIDENCE_CONTRACT_VERSION
                    if full_evidence is not None
                    else "current-evidence-review-v3"
                    if semantic_enabled
                    else SUMMARY_CONTRACT_VERSION
                ),
                trigger_reason="field_summary_review",
                coverage_status=summary.coverage_status,
                source_status=summary.source_status,
                reference_error=error,
                format_rule=item.format_rule if selected_candidate and item else None,
                relation=item.relation
                if (semantic_enabled or full_evidence is not None) and selected_candidate
                else None,
                relation_category=(
                    item.relation_category
                    if (semantic_enabled or full_evidence is not None) and selected_candidate
                    else None
                ),
                expression_references=item.expression_references
                if (semantic_enabled or full_evidence is not None) and selected_candidate
                else (),
                selected_observation_refs=(
                    item.selected_observation_refs
                    if full_evidence is not None and selected_candidate
                    else ()
                ),
                application_reason="invalid_reference"
                if error
                else (
                    summary.coverage_status
                    if summary.coverage_status
                    in {"budget_excluded", "text_too_long", "source_unavailable"}
                    else "readonly_context"
                    if outcome == "consistent"
                    else None
                ),
            )
        )
    return tuple(reviews)
