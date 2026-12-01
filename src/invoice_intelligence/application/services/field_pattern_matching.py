"""文档级值盲模式匹配；建议只参与排序，当前证据门禁保持独立。"""

import logging
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
    CurrentEvidenceCandidate,
    CurrentEvidenceReferenceError,
    FullEvidencePackage,
    ReviewFieldSummary,
    validate_selections,
)
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.field_label_matching import (
    FieldLabelMatchingProvider,
    FieldPatternMatch,
    FieldPatternMatchCandidate,
    FieldPatternMatchOption,
    InvalidPatternSuggestion,
    validate_pattern_matches,
)
from invoice_intelligence.application.services.execution_optimization import (
    optimization_enabled,
    verification_batch,
)
from invoice_intelligence.application.services.field_association_contract import (
    ASSOCIATION_POLICY_VERSION,
    competition_candidates,
    ocr_source_scope,
)
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import (
    ReviewedExamplePromptContext,
    ReviewedExamplePromptReference,
)
from invoice_intelligence.domain.extraction import (
    ExtractionAnomaly,
    ExtractionResult,
    OCRComparisonOutcome,
)
from invoice_intelligence.domain.field_patterns import (
    PATTERN_RANKING_POLICY_VERSION,
    FieldPatternMatchReference,
    extract_value_shape,
)
from invoice_intelligence.domain.field_semantics import FieldBindingEvidence, compact_field_label
from invoice_intelligence.domain.workflow import ValidationOutcome, ValidationRoute

if TYPE_CHECKING:
    from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
    from invoice_intelligence.application.services.text_review_batch import PreparedReviewBatch

_LOGGER = logging.getLogger(__name__)


class FieldPatternMatchingService:
    @property
    def policy_identity(self) -> str:
        provider = getattr(self._provider, "policy_identity", "field-pattern-provider-v1")
        return (
            f"{provider}:{ASSOCIATION_POLICY_VERSION}:{PATTERN_RANKING_POLICY_VERSION}"
            f":semantic-review-{int(self._semantic_review_enabled)}"
        )

    def __init__(
        self,
        *,
        provider: FieldLabelMatchingProvider,
        verify_reference: Callable[[str, ReviewedExamplePromptReference], Awaitable[bool]] | None,
        documents: DocumentReferenceRepository,
        verify_current_label: (
            Callable[[str, FieldBindingEvidence, str], Awaitable[bool]] | None
        ) = None,
        verify_prior_reference: (
            Callable[[str, ReviewedExamplePromptReference, str], Awaitable[bool]] | None
        ) = None,
        validate_baseline: Callable[[ExtractionResult[Any]], ValidationOutcome] | None = None,
        artifacts: "DocumentArtifactService | None" = None,
        semantic_review_enabled: bool = False,
    ) -> None:
        self._provider = provider
        self._verify_reference = verify_reference
        self._documents = documents
        self._verify_current_label = verify_current_label
        self._verify_prior_reference = verify_prior_reference
        self._validate_baseline = validate_baseline
        self._artifacts = artifacts
        self._semantic_review_enabled = semantic_review_enabled

    async def apply[InvoiceT](
        self,
        *,
        tenant_id: str,
        document: DocumentReference,
        baseline: ExtractionResult[InvoiceT],
        context: ReviewedExamplePromptContext | None,
        excluded_document_ids: tuple[str, ...] = (),
        excluded_checksums: tuple[str, ...] = (),
        current_run_id: str | None = None,
        review_candidates: tuple[CurrentEvidenceCandidate, ...] = (),
        schema_fields: tuple[dict[str, str], ...] = (),
        field_summary: tuple[ReviewFieldSummary, ...] = (),
        full_evidence: FullEvidencePackage | None = None,
    ) -> ExtractionResult[InvoiceT]:
        if (
            (context is None or not context.has_examples)
            and not review_candidates
            and not field_summary
        ):
            return baseline
        if field_summary and self._artifacts is not None and not current_run_id:
            raise ValueError("Text review requires an execution identity before sending")
        protect = getattr(self._provider, "prepare_review_inputs", None)
        if field_summary and protect is not None:
            review_candidates, field_summary = protect(review_candidates, field_summary)
        readonly_paths = {s.field_path for s in field_summary if s.readonly}
        accepted_readonly_paths = {
            s.field_path
            for s in field_summary
            if s.readonly
            and s.gate == "accepted"
            and s.current_value is not None
            and not s.truncated
            and s.source_status != "remote_data_restricted"
        }
        stored_document = await self._documents.get_document(document.document_id, tenant_id)
        if (
            stored_document is None
            or stored_document.storage_status != "available"
            or any(
                getattr(stored_document, field) != getattr(document, field)
                for field in ("document_id", "storage_uri", "mime_type", "checksum")
            )
            or (
                stored_document.retention_until is not None
                and stored_document.retention_until <= datetime.now(UTC)
            )
        ):
            raise ValueError("Pattern matching document scope mismatch")
        references = (
            (
                *context.verified_correct_examples,
                *context.reviewed_correction_examples,
                *context.reviewed_negative_examples,
            )
            if context is not None
            else ()
        )
        verified = []
        async with verification_batch(tenant_id):
            for reference in references:
                pattern = reference.field_pattern
                if (
                    pattern is None
                    or pattern.source_document_id
                    in (
                        excluded_document_ids
                        if current_run_id
                        else (document.document_id, *excluded_document_ids)
                    )
                    or pattern.source_checksum
                    in (
                        excluded_checksums
                        if current_run_id
                        else (document.checksum, *excluded_checksums)
                    )
                    or self._verify_reference is None
                    or not await self._verify_reference(tenant_id, reference)
                ):
                    continue
                if current_run_id is not None and (
                    self._verify_prior_reference is None
                    or not await self._verify_prior_reference(tenant_id, reference, current_run_id)
                ):
                    continue
                verified.append(reference)
        if not verified and not review_candidates and not field_summary:
            return self._skip(baseline, "field_pattern.no_verified_sources")
        selected = self._bounded_references(
            baseline,
            document.document_id,
            tuple(verified),
            max_candidates=64 if field_summary else 24,
        )
        if not selected and not review_candidates and not field_summary:
            return self._skip(baseline, "field_pattern.input_group_limit_exceeded")
        if selected != tuple(verified):
            baseline = self._skip(baseline, "field_pattern.input_groups_bounded")
        verified = list(selected)
        patterns = tuple(
            FieldPatternMatchOption(
                pattern_id=f"p{index:02d}",
                label_type=ref.label_type.value,
                pattern=ref.field_pattern,
            )
            for index, ref in enumerate(verified)
            if ref.field_pattern is not None
        )
        candidates: list[FieldPatternMatchCandidate] = []
        locations: dict[str, tuple[int, int]] = {}
        for link_index, link in enumerate(baseline.field_binding_evidence):
            if link.document_id != document.document_id or link.bounding_box is None:
                continue
            eligible = competition_candidates(link)
            for association_index, association in enumerate(link.association_candidates):
                if association not in eligible:
                    continue
                if (
                    association.field_path in readonly_paths
                    and association.field_path not in accepted_readonly_paths
                ):
                    continue
                if association.field_path not in {item.pattern.field_path for item in patterns}:
                    continue
                candidate_id = f"c{len(candidates):02d}"
                locations[candidate_id] = (link_index, association_index)
                candidates.append(
                    FieldPatternMatchCandidate(
                        candidate_id=candidate_id,
                        field_path=association.field_path,
                        observed_label=link.observed_label,
                        context_labels=tuple(
                            sorted(
                                {
                                    anchor
                                    for pattern in patterns
                                    for anchor in pattern.pattern.context_anchors
                                    if compact_field_label(anchor)
                                    in {
                                        compact_field_label(item.text)
                                        for item in link.context_observations
                                    }
                                }
                            )
                        ),
                        value_shape=extract_value_shape(association.value_text),
                        local_relation=association.relation,
                        role_support=link.role_support,
                        role_conflicts=link.role_conflicts,
                        semantic_context=tuple(
                            (c.kind, c.text)
                            for c in association.semantic_context.components
                            if c.verified
                            and c.kind != "row_header"
                            and compact_field_label(c.text)
                            in {
                                compact_field_label(text)
                                for option in patterns
                                for text in (
                                    *option.pattern.label_variants,
                                    *option.pattern.context_anchors,
                                    *(segment[1] for segment in option.pattern.semantic_context),
                                )
                            }
                        )[:16]
                        if association.semantic_context
                        else (),
                        score=(
                            association.layout_association_score
                            if association.layout_association_score > 0
                            else association.ranking_score
                        ),
                    )
                )
        if not candidates and not review_candidates and not field_summary:
            return self._skip(baseline, "field_pattern.no_current_candidates")
        if len(candidates) > 24 and not field_summary:
            return self._skip(baseline, "field_pattern.candidate_limit_exceeded")
        identities = {
            (
                baseline.field_binding_evidence[link_index].evidence_id,
                association.field_path,
                association.source_scope,
                association.value_box,
                association.value_text,
            )
            for link_index, association_index in locations.values()
            for association in (
                baseline.field_binding_evidence[link_index].association_candidates[
                    association_index
                ],
            )
        }
        identities.update(
            (
                item.evidence_id,
                item.field_path,
                item.source_scope,
                item.value_box,
                item.current_value,
            )
            for item in review_candidates
        )
        if field_summary:
            from invoice_intelligence.application.services.text_review_batch import (
                prepare_review_batches,
            )

            identities_by_id = {
                key: (
                    baseline.field_binding_evidence[li].evidence_id,
                    association.field_path,
                    association.source_scope,
                    association.value_box,
                    association.value_text,
                )
                for key, (li, ai) in locations.items()
                for association in (baseline.field_binding_evidence[li].association_candidates[ai],)
            }
            prepared_batches = prepare_review_batches(
                tuple(candidates),
                patterns,
                review_candidates,
                schema_fields,
                field_summary,
                identities_by_id,
                semantic_enabled=self._semantic_review_enabled,
                full_evidence=full_evidence,
            )
            prepared = prepared_batches[0]
            candidates = list(prepared.candidates)
            patterns = prepared.patterns
            review_candidates = prepared.review_candidates
            field_summary = prepared.field_summary
            selected_pattern_ids = {p.pattern_id for p in patterns}
            verified = [
                ref for index, ref in enumerate(verified) if f"p{index:02d}" in selected_pattern_ids
            ]
        elif len(identities) > 24:
            # 按字段竞争组排序；整组装不下则保留待审，不截掉第二个真实值。
            def rank(item: object) -> tuple[float, float, int, str]:
                score = getattr(item, "score", None)
                margin = getattr(item, "margin", None)
                blockers = getattr(item, "blockers", ())
                field_path = str(getattr(item, "field_path", ""))
                return (
                    float(score) if score is not None else 0.0,
                    float(margin) if margin is not None else 0.0,
                    -len(blockers),
                    field_path,
                )

            grouped: dict[str, list[CurrentEvidenceCandidate | FieldPatternMatchCandidate]] = (
                defaultdict(list)
            )
            all_items: list[CurrentEvidenceCandidate | FieldPatternMatchCandidate] = [
                *review_candidates,
                *candidates,
            ]
            for item in all_items:
                grouped[item.field_path].append(item)
            review_paths = {item.field_path for item in review_candidates}
            selected_paths: set[str] = set()
            remaining = 24
            for path in sorted(
                grouped,
                key=lambda path: (
                    path not in review_paths,
                    tuple(-value for value in max(rank(item)[:3] for item in grouped[path])),
                    path,
                ),
            ):
                if len(grouped[path]) <= remaining:
                    selected_paths.add(path)
                    remaining -= len(grouped[path])
            candidates = [item for item in candidates if item.field_path in selected_paths]
            candidate_ids = {item.candidate_id for item in candidates}
            locations = {key: value for key, value in locations.items() if key in candidate_ids}
            review_candidates = tuple(
                item for item in review_candidates if item.field_path in selected_paths
            )
            if not candidates and not review_candidates:
                return self._skip(baseline, "current_evidence.batch_candidate_limit")
            bounded_ids = {
                item.candidate_id for item in all_items if item.field_path in selected_paths
            }
            if len(bounded_ids) > 24:
                return self._skip(baseline, "current_evidence.batch_candidate_limit")
            baseline = self._skip(baseline, "current_evidence.candidates_pruned_by_score")
        try:
            if field_summary:
                responses = []
                for call_number, prepared in enumerate(prepared_batches, start=1):
                    progress = {
                        "document_id": document.document_id,
                        "run_id": current_run_id,
                        "stage": "text_review",
                        "call_number": call_number,
                        "case_count": len(prepared_batches),
                    }
                    _LOGGER.info("text_review_batch_started", extra=progress)
                    batch = await self._provider.suggest_review_batch(
                        document_id=document.document_id,
                        candidates=prepared.candidates,
                        patterns=prepared.patterns,
                        review_candidates=prepared.review_candidates,
                        schema_fields=schema_fields,
                        field_summary=prepared.field_summary,
                        full_evidence=prepared.full_evidence,
                    )
                    await self._save_summary_response(
                        tenant_id,
                        document,
                        current_run_id,
                        prepared,
                        batch,
                    )
                    _LOGGER.info("text_review_batch_completed", extra=progress)
                    responses.append(batch)
                if len(responses) > 1:
                    from invoice_intelligence.application.services.text_review_batch import (
                        merge_review_batches,
                    )

                    batch = merge_review_batches(tuple(responses), prepared_batches)
                if full_evidence is not None:
                    from invoice_intelligence.application.services.current_evidence_review import (
                        resolve_observation_reviews,
                    )

                    baseline, review_candidates, batch_reviews = resolve_observation_reviews(
                        baseline,
                        review_candidates,
                        batch.field_reviews,
                        full_evidence,
                    )
                    batch = replace(batch, field_reviews=batch_reviews)
                from invoice_intelligence.application.services.text_review_batch import (
                    validate_field_reviews,
                )

                reviews = validate_field_reviews(
                    review_candidates,
                    field_summary,
                    batch.field_reviews,
                    semantic_enabled=self._semantic_review_enabled,
                    full_evidence=full_evidence,
                )
                matches, invalid_paths = self._valid_summary_matches(
                    tuple(candidates),
                    patterns,
                    batch.matches,
                )
                # 模式与当前来源独立校验；无效模式不得撤销独立的字段选择。
                reviews = tuple(
                    replace(review, pattern_error="invalid_pattern")
                    if review.field_path in invalid_paths
                    else review
                    for review in reviews
                )
            elif review_candidates:
                batch = await self._provider.suggest_review_batch(
                    document_id=document.document_id,
                    candidates=tuple(candidates),
                    patterns=patterns if candidates else (),
                    review_candidates=review_candidates,
                    schema_fields=tuple(
                        field
                        for field in schema_fields
                        if field["field_path"] in {item.field_path for item in review_candidates}
                    ),
                )
                matches = batch.matches
            else:
                matches = await self._provider.suggest_batch(
                    document_id=document.document_id,
                    candidates=tuple(candidates),
                    patterns=patterns,
                )
            # 替代 Provider 也必须经过同一输出契约，完整验证后才写入建议。
            try:
                if not field_summary:
                    reviews = (
                        validate_selections(review_candidates, batch.selections)
                        if review_candidates
                        else ()
                    )
                if candidates and patterns and not field_summary:
                    validate_pattern_matches(tuple(candidates), patterns, matches)
                elif matches and not field_summary:
                    raise ValueError("Current evidence review has unexpected pattern matches")
            except ValueError as exc:
                raise InvalidPatternSuggestion(
                    "Pattern matching output references rejected",
                ) from exc
        except (InvalidPatternSuggestion, ValidationError) as exc:
            reason = (
                "field_pattern.invalid_output_schema"
                if isinstance(exc, ValidationError)
                else exc.reason_code
            )
            source_error = exc.__cause__ or exc
            frame = source_error.__traceback__
            while frame is not None and frame.tb_next is not None:
                frame = frame.tb_next
            _LOGGER.warning(
                "field_pattern_output_rejected",
                extra={
                    "document_id": document.document_id,
                    "run_id": current_run_id,
                    "stage": "field_pattern_matching",
                    "error_type": type(exc).__name__,
                    "error_code": reason,
                    "reference_error_code": (
                        source_error.diagnostic_code
                        if isinstance(source_error, CurrentEvidenceReferenceError)
                        else None
                    ),
                    "error_source_function": frame.tb_frame.f_code.co_name if frame else None,
                    "error_source_line": frame.tb_lineno if frame else None,
                },
            )
            skipped = self._skip(baseline, reason)
            if field_summary:
                from invoice_intelligence.application.services.text_review_batch import (
                    validate_field_reviews,
                )

                skipped = replace(
                    skipped,
                    current_evidence_reviews=validate_field_reviews(
                        review_candidates,
                        field_summary,
                        (),
                    ),
                )
            accepted_paths = (
                {
                    decision.field_path
                    for decision in self._validate_baseline(baseline).field_decisions
                    if decision.route is ValidationRoute.ACCEPTED
                    and decision.field_path is not None
                }
                if self._validate_baseline is not None
                else set()
            )
            return replace(
                skipped,
                anomalies=(
                    *skipped.anomalies,
                    *(
                        ExtractionAnomaly(
                            code=reason,
                            message="模型关联建议未通过输出契约，保留当前证据并等待审核。",
                            field_path=path,
                            page_number=None,
                        )
                        for path in sorted(
                            {item.field_path for item in review_candidates} - accepted_paths,
                        )
                    ),
                ),
            )
        if review_candidates or field_summary:
            baseline = replace(baseline, current_evidence_reviews=reviews)
        by_pattern = {
            item.pattern_id: (item, ref) for item, ref in zip(patterns, verified, strict=True)
        }
        if optimization_enabled(tenant_id):
            used_pattern_ids = {
                key
                for match in matches
                for key in (*match.support_pattern_ids, *match.conflict_pattern_ids)
            }
            invalid_pattern_ids: set[str] = set()
            try:
                async with verification_batch(tenant_id):
                    for pattern_id, (_, reference) in by_pattern.items():
                        if pattern_id not in used_pattern_ids:
                            continue
                        try:
                            valid = bool(
                                self._verify_reference is not None
                                and await self._verify_reference(tenant_id, reference)
                            )
                            if valid and current_run_id is not None:
                                valid = bool(
                                    self._verify_prior_reference is not None
                                    and await self._verify_prior_reference(
                                        tenant_id,
                                        reference,
                                        current_run_id,
                                    )
                                )
                        except Exception:
                            valid = False
                            _LOGGER.warning(
                                "field_pattern_source_recheck_failed",
                                extra={
                                    "document_id": document.document_id,
                                    "run_id": current_run_id,
                                    "stage": "field_pattern_matching",
                                    "error_code": "field_pattern.source_recheck_failed",
                                },
                            )
                        if not valid:
                            invalid_pattern_ids.add(pattern_id)
            except Exception:
                invalid_pattern_ids.update(used_pattern_ids)
                _LOGGER.warning(
                    "field_pattern_source_batch_recheck_failed",
                    extra={
                        "document_id": document.document_id,
                        "run_id": current_run_id,
                        "stage": "field_pattern_matching",
                        "error_code": "field_pattern.source_recheck_failed",
                    },
                )
            # 丢弃整条建议，不剥离冲突引用；保留原始 ID 映射和独立的当前证据复核。
            matches = tuple(
                match
                for match in matches
                if not invalid_pattern_ids.intersection(
                    (*match.support_pattern_ids, *match.conflict_pattern_ids),
                )
            )
        conflicting_paths = {
            item.canonical_field_path
            for item in baseline.ocr_comparisons
            if item.outcome is OCRComparisonOutcome.CONFLICTING
        }
        conflicting_paths.update(
            item.field_path
            for item in baseline.current_evidence_reviews
            if item.outcome == "conflict"
        )
        scopes_by_page: dict[int, set[str]] = {}
        for observation in baseline.raw_ocr_observations:
            if observation.page_number is not None:
                scopes_by_page.setdefault(observation.page_number, set()).add(
                    ocr_source_scope(
                        page_number=observation.page_number,
                        provider_name=observation.provider_name,
                        provider_version=observation.provider_version,
                        model_version=observation.model_version,
                        source_id=observation.source_id,
                        source_reference=observation.source_reference,
                    )
                )
        boxes: dict[tuple[int, str, tuple[int, int, int, int]], set[str]] = {}
        for link in baseline.field_binding_evidence:
            for candidate in competition_candidates(link):
                boxes.setdefault(
                    (link.page_number, candidate.source_scope, candidate.value_box), set()
                ).add(candidate.field_path)
        links = list(baseline.field_binding_evidence)
        approved_labels: dict[tuple[int, str], bool] = {}
        for link_index, original in enumerate(links):
            uses = []
            preferred: set[int] = set()
            opposed = False
            selected_path = (
                original.binding_decision.selected_canonical_field_path
                if original.binding_decision is not None
                else None
            )
            protected_binding = bool(
                original.binding_decision is not None
                and original.binding_decision.status.value == "accepted"
                and selected_path in readonly_paths
            )
            for match in matches:
                current_link, association_index = locations[match.candidate_id]
                if current_link != link_index:
                    continue
                association = original.association_candidates[association_index]
                supported = tuple(
                    by_pattern[key][1].example_id for key in match.support_pattern_ids
                )
                conflicts = tuple(
                    by_pattern[key][1].example_id for key in match.conflict_pattern_ids
                )
                # 模式标签只能来自已批准目录；仍要求当前角色、局部关系一致。
                historical_label_matches = all(
                    compact_field_label(original.observed_label)
                    in {
                        compact_field_label(label)
                        for label in by_pattern[key][0].pattern.label_variants
                    }
                    for key in match.support_pattern_ids
                )
                label_key = (link_index, association.field_path)
                if supported and not historical_label_matches and label_key not in approved_labels:
                    approved_labels[label_key] = bool(
                        self._verify_current_label is not None
                        and await self._verify_current_label(
                            tenant_id,
                            original,
                            association.field_path,
                        )
                    )
                approved_variant = approved_labels.get(label_key, False)
                compatible = (
                    bool(supported)
                    and (historical_label_matches or approved_variant)
                    and all(
                        association.relation in by_pattern[key][0].pattern.local_relations
                        and not by_pattern[key][0].pattern.role_conflicts
                        and (
                            not by_pattern[key][0].pattern.role_support
                            or original.role_support == by_pattern[key][0].pattern.role_support
                        )
                        for key in match.support_pattern_ids
                    )
                )
                applied = bool(
                    match.relation == "equivalent"
                    and compatible
                    and not conflicts
                    and not original.role_conflicts
                    and not (
                        association.semantic_context
                        and any(
                            reason.endswith(("competition", "boundary", "limit_exceeded"))
                            for reason in association.semantic_context.reason_codes
                        )
                    )
                    and association.field_path not in conflicting_paths
                    and association.source_scope in scopes_by_page.get(original.page_number, set())
                    and boxes.get(
                        (original.page_number, association.source_scope, association.value_box),
                        set(),
                    )
                    == {association.field_path}
                    and (
                        association.field_path not in {"buyer_name", "seller_name", "company_name"}
                        or original.role_support == (association.field_path,)
                    )
                    and (
                        association.field_path not in readonly_paths
                        or protected_binding
                        and selected_path == association.field_path
                        and original.association_verified
                        and original.current_value_unique
                        and association.value_box == original.current_value_box
                        and association.value_text == original.current_value_text
                    )
                )
                if applied:
                    preferred.add(association_index)
                # 模型意见不得撤销已通过字段的确定性关联。
                opposed |= bool(conflicts) and not protected_binding
                uses.append(
                    FieldPatternMatchReference(
                        candidate_id=match.candidate_id,
                        field_path=match.field_path,
                        relation=match.relation,
                        supporting_example_ids=supported,
                        conflicting_example_ids=conflicts,
                        applied_to_ranking=applied,
                        reason_codes=(
                            "field_pattern.ranking_applied"
                            if applied
                            else "field_pattern.current_evidence_not_resolved",
                            *(
                                ("field_pattern.approved_label_variant",)
                                if applied and not historical_label_matches and approved_variant
                                else ()
                            ),
                            *(
                                ("field_pattern.selected_current_value",)
                                if applied
                                and original.association_verified
                                and original.current_value_unique
                                and association.value_box == original.current_value_box
                                and association.value_text == original.current_value_text
                                else ()
                            ),
                            *(
                                ("field_pattern.readonly_binding_preserved",)
                                if protected_binding
                                else ()
                            ),
                        ),
                    )
                )
            ordered = tuple(
                item
                for _, item in sorted(
                    enumerate(original.association_candidates),
                    key=lambda pair: (pair[0] not in preferred, -pair[1].ranking_score, pair[0]),
                )
            )
            links[link_index] = replace(
                original,
                association_candidates=ordered,
                pattern_matches=tuple(uses),
                association_verified=original.association_verified and not opposed,
                association_reason_codes=tuple(
                    dict.fromkeys(
                        (
                            *original.association_reason_codes,
                            *(("field_pattern.model_conflict",) if opposed else ()),
                        )
                    )
                ),
            )
        return replace(baseline, field_binding_evidence=tuple(links))

    @staticmethod
    def _bounded_references[InvoiceT](
        baseline: ExtractionResult[InvoiceT],
        document_id: str,
        references: tuple[ReviewedExamplePromptReference, ...],
        *,
        max_candidates: int = 24,
    ) -> tuple[ReviewedExamplePromptReference, ...]:
        """按完整字段组限额，不截断竞争候选或移除同字段负例。"""
        counts: Counter[str] = Counter()
        verified_paths: set[str] = set()
        for link in baseline.field_binding_evidence:
            if link.document_id != document_id or link.bounding_box is None:
                continue
            for candidate in competition_candidates(link):
                counts[candidate.field_path] += 1
                if (
                    link.association_verified
                    and link.current_value_unique
                    and not link.role_conflicts
                    and candidate.value_box == link.current_value_box
                    and candidate.value_text == link.current_value_text
                ):
                    verified_paths.add(candidate.field_path)
        groups: dict[str, list[ReviewedExamplePromptReference]] = defaultdict(list)
        for ref in references:
            if counts[ref.field_path]:
                groups[ref.field_path].append(ref)
        if len(references) <= 12 and (
            max_candidates > 24 or sum(counts[path] for path in groups) <= 24
        ):
            return references
        conflicts = {
            item.canonical_field_path
            for item in baseline.ocr_comparisons
            if item.outcome is OCRComparisonOutcome.CONFLICTING
        }
        review_paths = {
            item.canonical_field_path for item in baseline.ocr_comparisons if item.review_required
        }
        selected_paths: set[str] = set()
        pattern_count = candidate_count = 0
        for path in sorted(
            groups,
            key=lambda path: (
                path in conflicts,
                path not in review_paths,
                path not in verified_paths,
                path,
            ),
        ):
            if (
                pattern_count + len(groups[path]) > 12
                or max_candidates == 24
                and candidate_count + counts[path] > 24
            ):
                continue
            selected_paths.add(path)
            pattern_count += len(groups[path])
            candidate_count += counts[path]
        return tuple(ref for ref in references if ref.field_path in selected_paths)

    async def _save_summary_response(
        self,
        tenant_id: str,
        document: DocumentReference,
        run_id: str | None,
        prepared: "PreparedReviewBatch",
        batch: CurrentEvidenceBatchResult,
    ) -> None:
        from invoice_intelligence.application.services.current_layout import LOCAL_LAYOUT_POLICY
        from invoice_intelligence.application.services.label_fragments import (
            LABEL_FRAGMENT_POLICY_VERSION,
        )
        from invoice_intelligence.application.services.text_review_batch import encode_payload

        if len(batch.field_reviews) > 36 or len(batch.matches) > 64:
            raise InvalidPatternSuggestion("Text review output exceeds bounds")
        if self._artifacts is None:
            return
        if not run_id:
            raise ValueError("Text review audit requires an execution identity")
        checksum = sha256(encode_payload(prepared.payload).encode()).hexdigest()
        contract = str(prepared.payload.get("contract", "current-evidence-review-v2"))
        await self._artifacts.store_evaluation_evidence(
            tenant_id=tenant_id,
            document_id=document.document_id,
            job_id=sha256(f"text-review:{contract}:{run_id}:{checksum}".encode()).hexdigest(),
            payload={
                "contract": contract,
                "run_id": run_id,
                "document_checksum": document.checksum,
                "input_checksum": checksum,
                "policy_identity": self.policy_identity,
                "processing_policy": {
                    "label_fragments": LABEL_FRAGMENT_POLICY_VERSION,
                    "layout": asdict(LOCAL_LAYOUT_POLICY),
                    "association": ASSOCIATION_POLICY_VERSION,
                },
                "budget_diagnostics": [asdict(item) for item in prepared.budget_diagnostics],
                "coverage": [
                    {
                        "field_path": s.field_path,
                        "coverage_status": s.coverage_status,
                        "source_status": s.source_status,
                        "primary_blocker": s.primary_blocker,
                        "candidate_ids": list(s.candidate_ids),
                    }
                    for s in prepared.field_summary
                ],
                "sent_references": [
                    {
                        "candidate_id": c.candidate_id,
                        "field_path": c.field_path,
                        "evidence_id": c.evidence_id,
                        "value_reference": c.value_reference,
                    }
                    for c in prepared.review_candidates
                ],
                "sent_expression_references": [
                    {"reference": item["reference"], "field_path": item["field_path"]}
                    for item in prepared.payload.get("expressions", [])
                ],
                "sent_observation_references": [
                    item.reference for item in prepared.full_evidence.observations
                ]
                if prepared.full_evidence is not None
                else [],
                "field_reviews": [item.model_dump(mode="json") for item in batch.field_reviews],
                "matches": [asdict(item) for item in batch.matches],
            },
        )

    @staticmethod
    def _valid_summary_matches(
        candidates: tuple[FieldPatternMatchCandidate, ...],
        patterns: tuple[FieldPatternMatchOption, ...],
        matches: tuple[FieldPatternMatch, ...],
    ) -> tuple[tuple[FieldPatternMatch, ...], set[str]]:
        by_id = {c.candidate_id: c for c in candidates}
        counts = Counter(m.candidate_id for m in matches)
        invalid = set()
        valid = []
        for match in matches:
            try:
                if counts[match.candidate_id] != 1:
                    raise ValueError("Duplicate pattern candidate")
                validate_pattern_matches(candidates, patterns, (match,), max_candidates=64)
            except ValueError:
                invalid.add(match.field_path)
                if match.candidate_id in by_id:
                    invalid.add(by_id[match.candidate_id].field_path)
            else:
                valid.append(match)
        return tuple(m for m in valid if m.field_path not in invalid), invalid

    @staticmethod
    def _skip[InvoiceT](
        baseline: ExtractionResult[InvoiceT], reason: str
    ) -> ExtractionResult[InvoiceT]:
        return replace(
            baseline,
            field_binding_evidence=tuple(
                replace(
                    link,
                    association_reason_codes=tuple(
                        dict.fromkeys((*link.association_reason_codes, reason))
                    ),
                )
                for link in baseline.field_binding_evidence
            ),
        )
