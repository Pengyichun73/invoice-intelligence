"""构建当前证据复核输入，并以既有确定性门禁核验模型选择。"""

import re
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from invoice_intelligence.application.services.multi_source_ocr_comparison import (
        DeterministicMultiSourceOCRComparisonService,
    )

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceCandidate,
    FullEvidencePackage,
    TextFieldReview,
)
from invoice_intelligence.application.services.field_association_contract import (
    accepted_box_owners,
    competition_candidates,
    ocr_source_scope,
    verified_current_candidates,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
    FieldSemanticBindingRequest,
)
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS
from invoice_intelligence.domain.extraction import ExtractionResult, OCRComparisonOutcome
from invoice_intelligence.domain.field_semantics import FieldBindingStatus, FieldValueAssociation
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.domain.value_normalization import (
    comparable_value,
    field_kind,
    format_candidate,
)


def review_candidates[InvoiceT](
    result: ExtractionResult[InvoiceT],
    paths: tuple[str, ...],
) -> tuple[CurrentEvidenceCandidate, ...]:
    groups: dict[str, list[CurrentEvidenceCandidate]] = {}
    for link in result.field_binding_evidence:
        decision = link.binding_decision
        if decision is None:
            continue
        for candidate in competition_candidates(link):
            if candidate.field_path not in paths:
                continue
            if (
                candidate.field_path == "bookkeeping_datetime"
                and parse_current_datetime(candidate.value_text) is None
            ):
                continue
            raw = [
                o
                for o in result.raw_ocr_observations
                if o.page_number == link.page_number
                and o.bounding_box == candidate.value_box
                and (
                    o.observed_text.strip() == candidate.value_text
                    or field_kind(candidate.field_path) == "date"
                    and comparable_value(o.observed_text, "date") is not None
                    and comparable_value(o.observed_text, "date")
                    == comparable_value(candidate.value_text, "date")
                    or candidate.relation == "inline"
                    and o.bounding_box == link.bounding_box
                    and len(parts := re.split(r"[:：=]", o.observed_text, maxsplit=1)) == 2
                    and parts[1].strip() == candidate.value_text
                )
                and ocr_source_scope(
                    page_number=o.page_number,
                    provider_name=o.provider_name,
                    provider_version=o.provider_version,
                    model_version=o.model_version,
                    source_id=o.source_id,
                    source_reference=o.source_reference,
                )
                == candidate.source_scope
            ]
            if len(raw) != 1:
                continue
            context = candidate.semantic_context
            renderings: tuple[tuple[str, str], ...] = ()
            if candidate.field_path in AMOUNT_FIELDS:
                from invoice_intelligence.application.services.current_layout import (
                    amount_rendering_row,
                    reference,
                    scope,
                )

                for anchor in result.raw_ocr_observations:
                    if (
                        scope(anchor) != candidate.source_scope
                        or anchor.bounding_box != link.bounding_box
                    ):
                        continue
                    row = amount_rendering_row(anchor, result.raw_ocr_observations)
                    if row is not None and len(row.candidates) == 1:
                        refs = {*row.region.anchors, reference(row.candidates[0])}
                        renderings = tuple(
                            (reference(o), o.observed_text)
                            for o in result.raw_ocr_observations
                            if reference(o) in refs
                        )
            comparison = next(
                (
                    c
                    for c in result.ocr_comparisons
                    if c.canonical_field_path == candidate.field_path
                ),
                None,
            )
            groups.setdefault(candidate.field_path, []).append(
                CurrentEvidenceCandidate(
                    "",
                    candidate.field_path,
                    link.evidence_id,
                    sha256(
                        repr((candidate.source_scope, candidate.value_box)).encode()
                    ).hexdigest(),
                    candidate.value_text,
                    comparison.vision_candidates if comparison else (),
                    link.observed_label,
                    link.page_number,
                    candidate.source_scope,
                    candidate.value_box,
                    candidate.relation,
                    tuple((c.kind, c.text) for c in context.components if c.verified)
                    if context
                    else (),
                    link.role_support,
                    link.role_conflicts,
                    decision.top1_score,
                    decision.score_margin,
                    tuple(
                        dict.fromkeys(
                            (
                                *decision.reason_codes,
                                *link.association_reason_codes,
                                *(comparison.reason_codes if comparison else ()),
                            )
                        )
                    ),
                    renderings,
                    source_qualified=candidate in verified_current_candidates(link),
                )
            )
    # 生成阶段保留全部真实竞争；统一编排器负责整组预算。
    selected = [candidate for group in groups.values() for candidate in group]
    return tuple(replace(c, candidate_id=f"r{i:02d}") for i, c in enumerate(selected))


def resolve_observation_reviews[InvoiceT](
    result: ExtractionResult[InvoiceT],
    candidates: tuple[CurrentEvidenceCandidate, ...],
    reviews: tuple[TextFieldReview, ...],
    full_evidence: FullEvidencePackage | None,
) -> tuple[
    ExtractionResult[InvoiceT], tuple[CurrentEvidenceCandidate, ...], tuple[TextFieldReview, ...]
]:
    """将 v4 OCR 观察收敛到临时结构候选；不创建业务值或坐标。"""
    if full_evidence is None:
        return result, candidates, reviews
    from invoice_intelligence.application.services.current_layout import key_value_row, scope

    by_ref = {item.reference: item for item in full_evidence.observations}
    raw = tuple(result.raw_ocr_observations)
    added: list[CurrentEvidenceCandidate] = []
    next_id = len(candidates)
    resolved: list[TextFieldReview] = []
    links = list(result.field_binding_evidence)

    def equivalent(field_path: str, value: str) -> bool:
        expected = getattr(result.invoice, field_path, None)
        if expected is None:
            return False
        actual = comparable_value(value, field_kind(field_path))
        wanted = comparable_value(str(expected), field_kind(field_path))
        return actual is not None and wanted is not None and actual == wanted

    def field_paths(link: object) -> set[str]:
        decision = getattr(link, "binding_decision", None)
        paths = set(getattr(link, "candidate_field_paths", ()))
        selected = getattr(decision, "selected_canonical_field_path", None)
        if selected is not None:
            paths.add(selected)
        return paths

    def label_observation(link: object) -> object | None:
        box = getattr(link, "bounding_box", None)
        if box is None:
            return None
        matches = tuple(
            item
            for item in raw
            if item.page_number == link.page_number
            and item.bounding_box is not None
            and tuple(int(value) for value in item.bounding_box) == tuple(box)
        )
        return matches[0] if len(matches) == 1 else None

    def structural_value(
        link: object, observation: object, field_path: str
    ) -> tuple[object, str] | None:
        anchor = label_observation(link)
        if anchor is None or scope(anchor) != observation.source_scope:
            return None
        row = key_value_row(anchor, raw)
        if row is None:
            return None
        matches = tuple(
            item
            for item in row.candidates
            if item.bounding_box is not None
            and tuple(int(value) for value in item.bounding_box) == tuple(observation.bounding_box)
            and item.observed_text.strip() == observation.text.strip()
            and scope(item) == observation.source_scope
        )
        if len(matches) != 1 or not equivalent(field_path, matches[0].observed_text):
            return None
        if field_path in AMOUNT_FIELDS and row.region.kind == "key_value_rows":
            # The row has already been proven by the layout service. A separate
            # amount-column witness is optional for a labelled summary row.
            pass
        elif field_path in AMOUNT_FIELDS and row.region.kind != "amount_rendering_row":
            return None
        return matches[0], row.region.kind

    for review in reviews:
        if review.outcome != "selected" or review.candidate_id is not None:
            resolved.append(review)
            continue
        observations = [by_ref[ref] for ref in review.selected_observation_refs if ref in by_ref]
        if len(observations) != len(review.selected_observation_refs) or len(observations) != 1:
            resolved.append(review)
            continue
        observation = observations[0]
        if observation.bounding_box is None or observation.page_number is None:
            resolved.append(review)
            continue
        box = tuple(int(value) for value in observation.bounding_box)
        matches = [
            candidate
            for candidate in candidates
            if candidate.field_path == review.field_path
            and candidate.page_number == observation.page_number
            and candidate.value_box == box
        ]
        if len(matches) == 1:
            resolved.append(review.model_copy(update={"candidate_id": matches[0].candidate_id}))
            continue
        # OCR may have been excluded before review. Reconstruct only from a
        # unique, structurally proven label/value relation in this snapshot.
        structural = []
        for link in links:
            if (
                review.field_path not in field_paths(link)
                or link.page_number != observation.page_number
                or link.role_conflicts
            ):
                continue
            proof = structural_value(link, observation, review.field_path)
            if proof is not None:
                structural.append((link, proof[0], proof[1]))
        if len(structural) != 1:
            resolved.append(review)
            continue
        link, value_observation, relation_kind = structural[0]
        decision = link.binding_decision
        if decision is None:
            resolved.append(review)
            continue
        existing_same_field = tuple(
            item
            for item in competition_candidates(link)
            if item.field_path == review.field_path
            and item.value_box != box
            and any(
                raw_item.bounding_box is not None
                and tuple(int(value) for value in raw_item.bounding_box) == item.value_box
                and scope(raw_item) == item.source_scope
                and raw_item.observed_text.strip() == item.value_text
                for raw_item in raw
            )
        )
        if existing_same_field or any(
            path != review.field_path
            for path in accepted_box_owners(
                tuple(links),
                page_number=observation.page_number,
                source_scope=observation.source_scope or "",
                value_box=box,
            )
        ):
            # A model reference cannot erase a same-field alternative or an
            # already accepted owner of the selected box.
            resolved.append(review)
            continue
        value = value_observation.observed_text.strip()
        association = FieldValueAssociation(
            field_path=review.field_path,
            value_box=box,
            value_text=value,
            source_scope=observation.source_scope or "",
            relation="summary" if review.field_path in AMOUNT_FIELDS else "adjacent",
            ranking_score=1.0,
            reason_codes=("current_evidence.observation_reference",),
            semantic_context=link.semantic_context,
            geometry_score=1.0,
            text_match_score=1.0,
            type_compatibility_score=1.0,
            structure_score=1.0,
            region_score=1.0,
            layout_association_score=1.0,
        )
        updated_link = replace(
            link,
            current_value_text=value,
            current_value_box=box,
            current_value_source="ocr:adjacent",
            current_value_unique=True,
            association_verified=True,
            association_reason_codes=tuple(
                dict.fromkeys(
                    (
                        *link.association_reason_codes,
                        "current_evidence.observation_reference",
                    )
                )
            ),
            association_candidates=(*link.association_candidates, association),
        )
        links = [updated_link if item.evidence_id == link.evidence_id else item for item in links]
        candidate_id = f"r{next_id:02d}"
        added.append(
            CurrentEvidenceCandidate(
                candidate_id=candidate_id,
                field_path=review.field_path,
                evidence_id=link.evidence_id,
                value_reference=sha256(
                    repr((observation.source_scope, box, value)).encode()
                ).hexdigest(),
                current_value=value,
                vision_values=(),
                label=link.observed_label,
                page_number=observation.page_number,
                source_scope=observation.source_scope or "",
                value_box=box,
                relation=association.relation,
                semantic_path=tuple(
                    (item.kind, item.text)
                    for item in association.semantic_context.components
                    if item.verified
                )
                if association.semantic_context
                else (),
                role_support=link.role_support,
                role_conflicts=link.role_conflicts,
                score=decision.top1_score,
                margin=decision.score_margin,
                blockers=tuple(
                    dict.fromkeys((*decision.reason_codes, *link.association_reason_codes))
                ),
                source_qualified=True,
            )
        )
        resolved.append(
            review.model_copy(
                update={
                    "candidate_id": candidate_id,
                    "expression_references": tuple(
                        dict.fromkeys(
                            (
                                *review.expression_references,
                                candidate_id,
                            )
                        )
                    ),
                }
            )
        )
        next_id += 1
    return (
        replace(result, field_binding_evidence=tuple(links)),
        (*candidates, *added),
        tuple(resolved),
    )


async def apply_review_choices[InvoiceT](
    service: "DeterministicMultiSourceOCRComparisonService[InvoiceT]",
    tenant_id: str,
    result: ExtractionResult[InvoiceT],
    candidates: tuple[CurrentEvidenceCandidate, ...],
) -> ExtractionResult[InvoiceT]:
    by_id = {c.candidate_id: c for c in candidates}
    current = result
    reviews = []
    for review in result.current_evidence_reviews:
        if review.outcome == "consistent" or review.reference_error is not None:
            reviews.append(review)
            continue
        candidate = by_id.get(review.candidate_id or "")
        if review.outcome != "selected" or candidate is None:
            reviews.append(
                replace(
                    review,
                    application_reason=(
                        "candidate_unavailable" if review.outcome == "selected" else review.reason
                    ),
                )
            )
            continue
        link = next(
            (e for e in current.field_binding_evidence if e.evidence_id == candidate.evidence_id),
            None,
        )
        from invoice_intelligence.application.services.semantic_text_review import (
            SEMANTIC_REVIEW_VERSION,
            comparison_checksum,
            equivalent_expressions,
            expression_map,
        )

        comparison = next(
            (c for c in current.ocr_comparisons if c.canonical_field_path == candidate.field_path),
            None,
        )
        verified_comparison = comparison
        semantic_version = review.version in {SEMANTIC_REVIEW_VERSION, "current-evidence-review-v4"}
        rebound_decision = None
        # A newly reconstructed association may still carry the original
        # unresolved label decision. Re-run the existing deterministic binder
        # before comparison; this does not call a model or change thresholds.
        invoice_value = (
            getattr(current.invoice, candidate.field_path, None) if link is not None else None
        )
        comparable_candidate = comparable_value(
            candidate.current_value, field_kind(candidate.field_path)
        )
        comparable_invoice = (
            comparable_value(str(invoice_value), field_kind(candidate.field_path))
            if invoice_value is not None
            else None
        )
        can_rebind = (
            link is not None
            and link.binding_decision is not None
            and not link.role_conflicts
            and (
                review.normalization_version is None
                or comparable_candidate is not None
                and comparable_candidate == comparable_invoice
            )
        )
        if can_rebind:
            rebound_decision = await service._binding_service.bind(
                FieldSemanticBindingRequest(
                    tenant_id,
                    link.binding_decision.document_type,
                    service._schema_version,
                    link,
                    FieldLabelMatchingBudget(0),
                )
            )
            if rebound_decision.status is FieldBindingStatus.ACCEPTED:
                link = replace(link, binding_decision=rebound_decision.to_summary())
                current = replace(
                    current,
                    field_binding_evidence=tuple(
                        link if item.evidence_id == link.evidence_id else item
                        for item in current.field_binding_evidence
                    ),
                )
        if comparison is not None and semantic_version:
            checked = (
                await service.compare_bound(
                    tenant_id=tenant_id,
                    document_type=link.binding_decision.document_type,
                    result=current,
                    field_path=candidate.field_path,
                )
                if link is not None and link.binding_decision is not None
                else current
            )
            verified_comparison = next(
                (
                    c
                    for c in checked.ocr_comparisons
                    if c.canonical_field_path == candidate.field_path
                ),
                None,
            )
        semantic_proof = False
        if semantic_version and comparison is not None:
            from invoice_intelligence.application.services.extraction_validation import (
                current_field_link_status,
            )

            expressions = expression_map(candidates)
            expected = {
                ref for ref, (path, _) in expressions.items() if path == candidate.field_path
            }
            contexts = tuple(text for _, text in candidate.semantic_path)
            semantic_proof = (
                set(review.expression_references) == expected
                and candidate.source_qualified
                and verified_comparison is not None
                and verified_comparison.outcome
                in {
                    OCRComparisonOutcome.CORROBORATED,
                    OCRComparisonOutcome.CONSISTENT,
                    OCRComparisonOutcome.CONFLICTING,
                }
                and current_field_link_status(current, candidate.field_path) == "unique_link"
                and equivalent_expressions(
                    candidate.field_path,
                    (
                        *(
                            text
                            for path, text in expressions.values()
                            if path == candidate.field_path
                        ),
                        *comparison.vision_candidates,
                        *comparison.ocr_candidates,
                        str(getattr(current.invoice, candidate.field_path, "")),
                    ),
                    review.relation,
                    review.relation_category,
                    contexts,
                )
            )
        conflicts = {
            c.canonical_field_path
            for c in current.ocr_comparisons
            if c.outcome is OCRComparisonOutcome.CONFLICTING
        }
        shared = any(
            path != candidate.field_path
            for path in accepted_box_owners(
                current.field_binding_evidence,
                page_number=candidate.page_number,
                source_scope=candidate.source_scope,
                value_box=candidate.value_box,
            )
        )
        reason = None
        if link is None:
            reason = "candidate_unavailable"
        elif link.role_conflicts:
            reason = "role_conflict"
        elif shared:
            reason = "shared_box"
        elif semantic_version and not semantic_proof:
            reason = "source_conflict"
        elif candidate.field_path in conflicts and not semantic_proof:
            reason = "source_conflict"
        elif (
            not link.association_verified
            or not link.current_value_unique
            or link.role_conflicts
            or shared
            or candidate.field_path in conflicts
            and not semantic_proof
            or link.current_value_box != candidate.value_box
            or link.current_value_text != candidate.current_value
            or (
                len(
                    [
                        c
                        for c in competition_candidates(link)
                        if c.field_path == candidate.field_path
                        and (
                            "current_evidence.observation_reference"
                            not in link.association_reason_codes
                            or any(
                                raw.bounding_box is not None
                                and tuple(int(value) for value in raw.bounding_box) == c.value_box
                                and ocr_source_scope(
                                    page_number=raw.page_number,
                                    provider_name=raw.provider_name,
                                    provider_version=raw.provider_version,
                                    model_version=raw.model_version,
                                    source_id=raw.source_id,
                                    source_reference=raw.source_reference,
                                )
                                == c.source_scope
                                and comparable_value(raw.observed_text, field_kind(c.field_path))
                                is not None
                                and comparable_value(c.value_text, field_kind(c.field_path))
                                is not None
                                and comparable_value(raw.observed_text, field_kind(c.field_path))
                                == comparable_value(c.value_text, field_kind(c.field_path))
                                for raw in current.raw_ocr_observations
                            )
                        )
                    ]
                )
                != 1
            )
            or link.binding_decision is None
        ):
            reason = "structure_unverified"
        if reason is not None:
            reviews.append(replace(review, applied=False, application_reason=reason))
            continue
        assert link is not None and link.binding_decision is not None
        if (
            review.format_rule is not None
            and format_candidate(candidate.field_path, candidate.current_value, review.format_rule)
            is None
        ):
            reviews.append(
                replace(
                    review,
                    applied=False,
                    application_reason="format_rule_incompatible",
                )
            )
            continue
        # 候选必须与当前业务值无损一致，模型不能把记忆值或另一个值写进结果。
        if review.normalization_version is not None:
            invoice_value = getattr(current.invoice, candidate.field_path, None)
            kind = field_kind(candidate.field_path)
            normalized = comparable_value(candidate.current_value, kind)
            if (
                invoice_value is None
                or normalized is None
                or normalized != comparable_value(str(invoice_value), kind)
                and not semantic_proof
            ):
                reviews.append(replace(review, applied=False, application_reason="source_conflict"))
                continue
        decision = rebound_decision or await service._binding_service.bind(
            FieldSemanticBindingRequest(
                tenant_id,
                link.binding_decision.document_type,
                service._schema_version,
                link,
                FieldLabelMatchingBudget(0),
            )
        )
        if (
            decision.status is not FieldBindingStatus.ACCEPTED
            or decision.selected_canonical_field_path != candidate.field_path
        ):
            reviews.append(
                replace(
                    review,
                    applied=False,
                    application_reason="binding_score_insufficient",
                )
            )
            continue
        # 模型没有独立加分，也没有删除其他竞争；仅同步重新验证的当前决定。
        updated = replace(link, binding_decision=decision.to_summary())
        observations = tuple(
            replace(
                o,
                binding_status=decision.status,
                binding_reason_codes=decision.reason_codes,
                anomalies=tuple(
                    code for code in o.anomalies if code != "ocr_field_binding_unresolved"
                ),
            )
            if o.field_path == candidate.field_path
            and o.page_number == candidate.page_number
            and o.bounding_box == candidate.value_box
            and o.candidate_values == (candidate.current_value,)
            and ocr_source_scope(
                page_number=o.page_number,
                provider_name=o.provider_name,
                provider_version=o.provider_version,
                model_version=o.model_version,
                source_id=o.source_id,
                source_reference=o.source_reference,
            )
            == candidate.source_scope
            else o
            for o in current.ocr_observations
        )
        current = replace(
            current,
            field_binding_evidence=tuple(
                updated if e.evidence_id == updated.evidence_id else e
                for e in current.field_binding_evidence
            ),
            ocr_observations=observations,
        )
        if not semantic_version:
            current = await service.compare_bound(
                tenant_id=tenant_id,
                document_type=decision.document_type,
                result=current,
                field_path=candidate.field_path,
            )
        if semantic_version:
            if not semantic_proof:
                reviews.append(replace(review, applied=False, application_reason="source_conflict"))
                continue
            # 只采用当前候选，格式转换由服务端执行并重新验证Schema。
            selected_value = (
                format_candidate(candidate.field_path, candidate.current_value, review.format_rule)
                if review.format_rule
                else candidate.current_value
            )
            values = current.invoice.model_dump()
            values[candidate.field_path] = selected_value
            invoice = type(current.invoice).model_validate(values)
            current = replace(current, invoice=invoice)
            updated_comparison = next(
                c for c in current.ocr_comparisons if c.canonical_field_path == candidate.field_path
            )
            reviews.append(
                replace(
                    review,
                    applied=True,
                    application_reason="verified",
                    comparison_checksum=comparison_checksum(updated_comparison),
                )
            )
        else:
            reviews.append(replace(review, applied=True, application_reason="verified"))
    return replace(current, current_evidence_reviews=tuple(reviews))
