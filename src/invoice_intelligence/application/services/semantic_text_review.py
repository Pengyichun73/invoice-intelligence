"""当前证据表达的受控等价证明；不使用历史值或币种字典。"""

import json
import re
from dataclasses import replace
from hashlib import sha256

from invoice_intelligence.application.ports.current_evidence_review import CurrentEvidenceCandidate
from invoice_intelligence.domain.extraction import (
    ExtractionResult,
    OCRComparisonOutcome,
    OCRVisionComparison,
)
from invoice_intelligence.domain.value_normalization import (
    comparable_value,
    field_kind,
    normalize_text,
)

SEMANTIC_REVIEW_VERSION = "current-evidence-review-v3"


def expression_map(
    candidates: tuple[CurrentEvidenceCandidate, ...],
) -> dict[str, tuple[str, str]]:
    expressions: dict[str, tuple[str, str]] = {}
    seen: set[tuple[str, str]] = set()
    for candidate in candidates:
        if candidate.source_qualified:
            expressions[candidate.candidate_id] = (
                candidate.field_path, candidate.current_value,
            )
        for index, value in enumerate(candidate.vision_values):
            key = (candidate.field_path, value)
            if key not in seen:
                expressions[f"v{candidate.candidate_id[1:]}_{index:02d}"] = key
                seen.add(key)
    return expressions


def comparison_checksum(comparison: OCRVisionComparison) -> str:
    return sha256(json.dumps({
        "field": comparison.canonical_field_path,
        "vision": comparison.vision_candidates,
        "ocr": comparison.ocr_candidates,
        "outcome": comparison.outcome.value,
        "reasons": comparison.reason_codes,
    }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def equivalent_expressions(
    field_path: str, values: tuple[str, ...], relation: str | None,
    category: str | None, contexts: tuple[str, ...] = (),
) -> bool:
    if not values or any(not isinstance(v, str) or not v.strip() for v in values):
        return False
    kind = field_kind(field_path)
    parsed = [comparable_value(v, kind) for v in values]
    if relation in {"literal", "format", "semantic"} and (
        all(v is not None for v in parsed) and len(set(parsed)) == 1
    ):
        return True
    if relation != "semantic" or kind in {"identifier", "date", "amount", "name"}:
        return False
    # 备注等长文本不允许删减；语义展开必须是有界、完整的当前表达。
    if any(len(v) > 128 for v in values):
        return False
    normalized = [normalize_text(v) for v in values]
    if any(re.search(r"(?:不|未|无|非|否|\bnot\b|\bno\b)", v, re.I) for v in normalized):
        return False
    if category == "abbreviation":
        anchors = []
        for value in normalized:
            if re.fullmatch(r"[A-Za-z]{2,12}", value):
                anchors.append(value.upper())
            else:
                match = re.fullmatch(r"([^()\d]+?)\s*\(([A-Za-z]{2,12})\)", value)
                if match is None:
                    return False
                anchors.append(match[2].upper())
        # 全称不能互相替换；只允许一个完整表达和其显式缩写。
        expansions = {v for v in normalized if "(" in v}
        return len(set(anchors)) == 1 and len(expansions) == 1
    if category == "context":
        shortest = min(normalized, key=len)
        return all(v == shortest or any(
            v == normalize_text(context) + separator + shortest
            for context in contexts for separator in (":", "/", " ")
        ) for v in normalized)
    # 单位不能由模型推算倍率；只有共享解析已证明等价时才允许。
    return False


def effective_review_result[InvoiceT](
    result: ExtractionResult[InvoiceT],
) -> ExtractionResult[InvoiceT]:
    """只生成Validator视图；原始比较及保存事实保持不变。"""
    from invoice_intelligence.application.services.field_association_contract import (
        accepted_box_owners,
        verified_current_candidates,
    )

    comparisons = []
    for comparison in result.ocr_comparisons:
        path = comparison.canonical_field_path
        proofs = [r for r in result.current_evidence_reviews
                  if r.field_path == path and r.version == SEMANTIC_REVIEW_VERSION
                  and r.applied and r.application_reason == "verified"
                  and r.comparison_checksum == comparison_checksum(comparison)]
        valid = False
        if len(proofs) == 1:
            review = proofs[0]
            links = [link for link in result.field_binding_evidence
                     if link.evidence_id in review.evidence_ids]
            if len(links) == 1:
                link = links[0]
                selected = verified_current_candidates(link)
                if len(selected) == 1 and selected[0].field_path == path:
                    candidate = selected[0]
                    contexts = tuple(c.text for c in candidate.semantic_context.components
                                     if c.verified) if candidate.semantic_context else ()
                    valid = (
                        not any(p != path for p in accepted_box_owners(
                            result.field_binding_evidence, page_number=link.page_number,
                            source_scope=candidate.source_scope, value_box=candidate.value_box,
                        ))
                        and getattr(result.invoice, path, None) is not None
                        and equivalent_expressions(path, (
                            *comparison.vision_candidates, *comparison.ocr_candidates,
                            candidate.value_text, str(getattr(result.invoice, path)),
                        ), review.relation, review.relation_category, contexts)
                    )
        comparisons.append(replace(
            comparison, outcome=OCRComparisonOutcome.CORROBORATED,
            review_required=False, conflicting_sources=(),
            reason_codes=(*comparison.reason_codes, "text_review.verified_expression_equivalence"),
        ) if valid else comparison)
    return replace(result, ocr_comparisons=tuple(comparisons))
