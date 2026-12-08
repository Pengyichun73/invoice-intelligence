"""模式参与既有评分，但当前证据和 shadow 保持独立。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.field_association_contract import (
    pattern_matches_from_state,
    pattern_matches_to_state,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingPolicy,
    FieldSemanticBindingRequest,
    FieldSemanticBindingService,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
)
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import (
    IndexVersion,
    RetrievalPolicyVersion,
    ReviewedExamplePromptContext,
)
from invoice_intelligence.domain.extraction import ExtractionResult, VisionPromptContext
from invoice_intelligence.domain.field_patterns import FieldPatternMatchReference
from invoice_intelligence.domain.field_semantics import (
    FieldBindingCandidate,
    FieldBindingDecisionAuthority,
    FieldBindingDecisionSummary,
    FieldBindingEvidence,
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
    FieldValueAssociation,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver


def setup_binding():
    version = FieldSemanticCatalogVersion("synthetic")
    definitions = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(), template_feature_fields=(),
    ).read_field_semantics(InvoiceExtraction, "4.0.0", version)
    definitions = tuple(replace(item, tenant_scope="tenant") for item in definitions)
    path = "invoice_number"
    summary = FieldBindingDecisionSummary(
        "decision", "label", "InvoiceExtraction", "4.0.0", FieldBindingStatus.REVIEW_REQUIRED,
        None, ("field_binding.score_below_acceptance",), version, IndexVersion("semantic-index"),
        "synthetic", FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
        0.7, None, 0.7, True,
    )
    link = FieldBindingEvidence(
        "label", "document", 1, "page", "发票号", "发票号", (), "string", (0, 0, 50, 20),
        candidate_field_paths=(path,), binding_decision=summary,
        current_value_text="000123", current_value_box=(60, 0, 120, 20),
        current_value_source="ocr:adjacent", current_value_unique=True,
        association_verified=True,
        association_candidates=(FieldValueAssociation(
            path, (60, 0, 120, 20), "000123", "scope", "adjacent", 0.9,
        ),),
    )
    exact = FieldBindingCandidate(
        "label", "4.0.0", "InvoiceExtraction", path, version, (), (), (), 1.0, 0.0, 0.7,
    )
    service = object.__new__(FieldSemanticBindingService)
    service._schema_version = "4.0.0"
    service._policy = FieldSemanticBindingPolicy(
        4, 4, "weighted", 1.0, 0.0, 0.2, 0.9, 0.15, 0.1,
        0.4, 0.2, 0.2, 0.0, 0.0, 0.2, True, "synthetic",
    )
    service._catalog = SimpleNamespace(
        list_definitions=AsyncMock(return_value=definitions),
        find_binding_candidates=AsyncMock(return_value=(exact,)),
    )
    service._reranker = SimpleNamespace(
        rerank_field_semantics=AsyncMock(return_value=((path, 0.9),)),
    )
    return service, link, definitions, exact


@pytest.mark.asyncio
async def test_verified_pattern_changes_existing_component_without_threshold_change():
    service, link, definitions, exact = setup_binding()
    request = FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link)
    before = service._score_candidates(
        evidence=link, definitions=tuple(d for d in definitions if d.canonical_field_path
                                         == "invoice_number"),
        exact_by_path={"invoice_number": exact}, retrieved_by_path={},
        reranked=(("invoice_number", 0.9),),
    )[0]
    decision = await service.rebind_verified_patterns(request, ("invoice_number",))
    after = decision.candidates[0]
    assert after.retrieval_rank_score == 1 and before.retrieval_rank_score == 0
    assert after.combined_match_score > before.combined_match_score
    assert before.combined_match_score < service._policy.acceptance_score
    assert after.alias_match_score == before.alias_match_score
    assert decision.status is FieldBindingStatus.ACCEPTED
    assert service._policy.acceptance_score == 0.9


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing_association", "role_conflict", "unknown_field"])
async def test_history_cannot_supply_current_evidence(change):
    service, link, _, _ = setup_binding()
    paths = ("invoice_number",)
    if change == "missing_association":
        link = replace(link, association_verified=False)
    elif change == "role_conflict":
        link = replace(link, association_verified=False, role_conflicts=("seller_name",))
    else:
        paths = ("batch_code",)
    with pytest.raises(ValueError, match="verified current"):
        await service.rebind_verified_patterns(
            FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link), paths,
        )
    service._reranker.rerank_field_semantics.assert_not_awaited()


@pytest.mark.asyncio
async def test_verified_pattern_cannot_promote_unknown_label():
    service, link, _, _ = setup_binding()
    link = replace(link, observed_label="未知编号", normalized_label="未知编号")
    service._catalog.find_binding_candidates.return_value = ()
    decision = await service.rebind_verified_patterns(
        FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link),
        ("invoice_number",),
    )
    assert decision.status is not FieldBindingStatus.ACCEPTED
    assert decision.candidates[0].alias_match_score == 0


@pytest.mark.asyncio
async def test_recovered_job_rejects_policy_change_before_loading_data():
    from invoice_intelligence.application.errors import ResourceConflictError
    from invoice_intelligence.application.services.memory_benefit_batch import (
        MemoryBenefitBatchService,
    )

    service = object.__new__(MemoryBenefitBatchService)
    service._evaluator = SimpleNamespace(checkpoint_model_versions=lambda: {"policy": "new"})
    with pytest.raises(ResourceConflictError, match="policies changed"):
        await service.run(
            "tenant", "job", ("document",), "dataset", {}, expected_policy_digest="old",
        )


def test_scoring_metadata_roundtrip_and_legacy_defaults():
    item = FieldPatternMatchReference(
        "c00", "invoice_number", "equivalent", ("example",), applied_to_ranking=True,
        applied_to_scoring=True, proposed_binding_status="accepted",
        rescored_top1=0.9, rescored_margin=0.4,
    )
    assert pattern_matches_from_state(pattern_matches_to_state((item,))) == (item,)
    old = pattern_matches_to_state((item,))[0]
    for key in (
        "applied_to_scoring", "proposed_binding_status", "rescored_top1", "rescored_margin",
    ):
        old.pop(key)
    assert not pattern_matches_from_state([old])[0].applied_to_scoring


@pytest.mark.asyncio
async def test_shadow_preserves_business_and_binding_decision():
    _, link, _, _ = setup_binding()
    baseline = ExtractionResult(None, (), (), field_binding_evidence=(link,))
    proposed = replace(baseline, field_binding_evidence=(replace(
        link, pattern_matches=(FieldPatternMatchReference(
            "c00", "invoice_number", "equivalent", ("example",), applied_to_ranking=True,
            applied_to_scoring=True, proposed_binding_status="accepted", rescored_top1=0.9,
        ),),
    ),))
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = "shadow"
    service._correction_scope_resolver = SimpleNamespace(
        current_facts=lambda _: SimpleNamespace(document_type="InvoiceExtraction"),
    )
    service._ocr_comparison_service = object()
    service._field_semantic_catalog = SimpleNamespace(prompt_catalog=AsyncMock(return_value=None))
    service._pattern_matching_service = object()
    service.match_baseline_patterns = AsyncMock(return_value=proposed)
    result = await service.refine_baseline(
        DocumentReference("document", "memory://d", "image/png", "a" * 64),
        baseline, InvoiceExtraction, "tenant", VisionPromptContext(
            focus_field_paths=("invoice_number",), reviewed_examples=ReviewedExamplePromptContext(
                trace_ids=(), conflicting_field_paths=(),
                retrieval_policy_version=RetrievalPolicyVersion("synthetic"),
                verified_correct_examples=(), reviewed_correction_examples=(),
                reviewed_negative_examples=(),
            ),
        ),
    )
    assert result.invoice is baseline.invoice
    assert result.ocr_comparisons == baseline.ocr_comparisons
    assert result.field_binding_evidence[0].binding_decision == link.binding_decision
    assert "field_pattern.shadow_suggestion" in (
        result.field_binding_evidence[0].pattern_matches[0].reason_codes
    )


@pytest.mark.asyncio
async def test_positive_pattern_keeps_existing_verified_exact_acceptance():
    _, link, _, _ = setup_binding()
    summary = replace(link.binding_decision, status=FieldBindingStatus.ACCEPTED,
                      selected_canonical_field_path="invoice_number", requires_review=False,
                      reason_codes=("field_binding.exact_catalog_match",), top1_score=1.0)
    match = FieldPatternMatchReference(
        "c00", "invoice_number", "equivalent", ("example",), applied_to_ranking=True,
        reason_codes=("field_pattern.selected_current_value",),
    )
    link = replace(link, binding_decision=summary, pattern_matches=(match,))
    baseline = ExtractionResult(None, (), (), field_binding_evidence=(link,))
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    service._binding_service = SimpleNamespace(rebind_verified_patterns=AsyncMock())
    result = await service.requalify_patterns(
        tenant_id="tenant", document_type="InvoiceExtraction", result=baseline,
    )
    service._binding_service.rebind_verified_patterns.assert_not_awaited()
    assert result.field_binding_evidence[0].binding_decision == summary
    assert result.ocr_comparisons == baseline.ocr_comparisons
    updated = result.field_binding_evidence[0].pattern_matches[0]
    assert updated.proposed_binding_status == "accepted"
    assert not updated.applied_to_scoring
    assert "field_pattern.accepted_binding_preserved" in updated.reason_codes


@pytest.mark.parametrize("failure", [None, "ocr_comparison.value_box_competition"])
def test_competition_keeps_input_bound_notice_informational_but_preserves_failures(failure):
    _, link, _, _ = setup_binding()
    link = replace(link, association_reason_codes=(
        "current_association_verified", "field_pattern.input_groups_bounded",
        *((failure,) if failure else ()),
    ))
    result = DeterministicMultiSourceOCRComparisonService._check_association_competition([link])
    assert result[0].association_verified is (failure is None)
    assert "field_pattern.input_groups_bounded" in result[0].association_reason_codes
    if failure:
        assert failure in result[0].association_reason_codes


def test_ocr_competition_does_not_reinterpret_visual_evidence_without_ocr_candidates():
    _, link, _, _ = setup_binding()
    visual = replace(link, association_candidates=(), association_verified=False,
                     current_value_box=None, current_value_text=None, current_value_unique=False)
    result = DeterministicMultiSourceOCRComparisonService._check_association_competition([visual])
    assert result == [visual]


def test_contract_rejects_claimed_verification_without_selected_candidate():
    _, link, _, _ = setup_binding()
    with pytest.raises(ValueError, match="unique current evidence"):
        replace(link, association_candidates=())
