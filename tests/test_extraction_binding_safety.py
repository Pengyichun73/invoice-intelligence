"""别名、当前关联与人工确认必须分别保留证据边界。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingRequest,
)
from invoice_intelligence.domain.field_semantics import FieldBindingStatus
from invoice_intelligence.workflow.state import (
    field_binding_evidence_from_state,
    field_binding_evidence_to_state,
)
from tests.test_pattern_requalification import setup_binding


@pytest.mark.parametrize(
    "case",
    [
        "schema",
        "alias",
        "missing_link",
        "wrong_type",
        "negative",
        "existing_failure",
    ],
)
def test_fallback_never_accepts_exact_label_without_retrieval(case):
    service, link, definitions, exact = setup_binding()
    definition = next(d for d in definitions if d.canonical_field_path == "invoice_number")
    link = replace(
        link, observed_label=definition.display_name, normalized_label=definition.display_name
    )
    if case == "alias":
        link = replace(link, observed_label="单据号", normalized_label="单据号")
    elif case == "missing_link":
        link = replace(link, association_verified=False)
    elif case == "wrong_type":
        link = replace(link, observed_value_type="boolean")
    elif case == "existing_failure":
        exact = replace(exact, rule_failures=("field_binding.value_type_incompatible",))
    service._negative_alias_matches = lambda *_: case == "negative"
    reason = "field_binding.retrieval_unavailable"
    decision = service._fallback_decision(
        FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link),
        link,
        definitions,
        {"invoice_number": exact},
        definition.catalog_version,
        None,
        reason,
    )
    assert decision.status is FieldBindingStatus.REVIEW_REQUIRED
    assert decision.selected_canonical_field_path is None
    assert reason in decision.candidates[0].rule_failures
    if case == "existing_failure":
        assert "field_binding.value_type_incompatible" in decision.candidates[0].rule_failures


def test_history_context_cannot_reject_verified_current_link():
    service, link, definitions, exact = setup_binding()
    service._context_assessment = lambda *_: SimpleNamespace(
        context_score=0.0,
        position_score=0.0,
        negative_anchor_matched=False,
        required_alias_context_missing=True,
        matched_anchor_ids=(),
    )
    target = tuple(d for d in definitions if d.canonical_field_path == "invoice_number")
    for verified in (False, True):
        candidate = service._score_candidates(
            evidence=replace(link, association_verified=verified),
            definitions=target,
            exact_by_path={"invoice_number": exact},
            retrieved_by_path={},
            reranked=(("invoice_number", 0.9),),
        )[0]
        assert ("field_binding.required_alias_context_missing" in candidate.rule_failures) is (
            not verified
        )


@pytest.mark.parametrize("failure", ["low_score", "wrong_type", "missing_rerank"])
def test_exact_label_score_cannot_override_acceptance_rules(failure):
    service, link, definitions, exact = setup_binding()
    definition = next(d for d in definitions if d.canonical_field_path == "invoice_number")
    if failure == "wrong_type":
        link = replace(link, observed_value_type="boolean")
    scored = service._score_candidates(
        evidence=link, definitions=(definition,), exact_by_path={"invoice_number": exact},
        retrieved_by_path={}, reranked=() if failure == "missing_rerank" else (
            ("invoice_number", 0.9),
        ),
    )
    decision = service._final_decision(
        FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link),
        definition.catalog_version, None, scored,
    )
    assert scored[0].alias_match_score == 1.0
    assert decision.status is not FieldBindingStatus.ACCEPTED
    if failure == "wrong_type":
        assert "field_binding.value_type_incompatible" in scored[0].rule_failures


@pytest.mark.parametrize("path", ["invoice_date", "bookkeeping_datetime", "po_number"])
def test_only_dates_require_exact_label_in_semantic_scoring(path):
    service, link, definitions, _ = setup_binding()
    definition = next(d for d in definitions if d.canonical_field_path == path)
    link = replace(
        link,
        observed_label="业务信息",
        normalized_label="业务信息",
        observed_value_type=definition.value_type,
    )
    candidate = service._score_candidates(
        evidence=link,
        definitions=(definition,),
        exact_by_path={},
        retrieved_by_path={},
        reranked=((path, 0.9),),
    )[0]
    assert ("field_binding.date_label_exact_match_required" in candidate.rule_failures) is (
        path != "po_number"
    )


def test_nonexact_schema_semantics_need_real_retrieval_not_pattern_rank():
    from invoice_intelligence.domain.examples import RetrievalScore

    service, link, definitions, _ = setup_binding()
    definition = next(d for d in definitions if d.canonical_field_path == "po_number")
    link = replace(link, observed_label="采购订单编号", normalized_label="采购订单编号")
    link = replace(link, candidate_field_paths=("po_number",),
                   association_candidates=tuple(replace(a, field_path="po_number")
                                                for a in link.association_candidates))
    retrieved = SimpleNamespace(
        score=RetrievalScore(dense=0.9, sparse=None, fusion=0.9, rerank=None)
    )
    base = dict(
        evidence=link, definitions=(definition,), exact_by_path={}, reranked=(("po_number", 0.9),)
    )
    semantic = service._score_candidates(**base, retrieved_by_path={"po_number": retrieved})[0]
    historical = service._score_candidates(
        **base, retrieved_by_path={}, pattern_paths=("po_number",)
    )[0]
    assert semantic.combined_match_score >= service._policy.acceptance_score
    assert historical.combined_match_score < service._policy.acceptance_score


def test_nonexact_candidates_do_not_change_exact_schema_scoring():
    from invoice_intelligence.domain.examples import RetrievalScore

    service, link, definitions, exact = setup_binding()
    retrieved = SimpleNamespace(
        score=RetrievalScore(dense=0.9, sparse=None, fusion=0.9, rerank=None)
    )
    candidate = service._score_candidates(
        evidence=link,
        definitions=tuple(d for d in definitions if d.canonical_field_path == "po_number"),
        exact_by_path={"invoice_number": exact},
        retrieved_by_path={"po_number": retrieved},
        reranked=(("po_number", 0.9),),
    )[0]
    assert candidate.combined_match_score < service._policy.acceptance_score


def test_human_confirmation_roundtrip_does_not_promote_machine_verification():
    from invoice_intelligence.api.schemas.workflows import FieldBindingEvidenceResponse
    from invoice_intelligence.application.services.field_association_contract import (
        saved_review_boxes,
    )
    from invoice_intelligence.infrastructure.serialization.pydantic import (
        PydanticExtractionStateCodec,
    )

    _, link, _, _ = setup_binding()
    link = replace(link, association_verified=False, human_association_confirmed=True)
    payload = field_binding_evidence_to_state(link)
    restored = field_binding_evidence_from_state(payload)
    assert restored == link
    assert not restored.association_verified
    payload.pop("human_association_confirmed")
    assert not field_binding_evidence_from_state(payload).human_association_confirmed
    link = replace(link, review_ocr_boxes=saved_review_boxes(link))
    stored = PydanticExtractionStateCodec._field_binding_to_state(link)
    assert PydanticExtractionStateCodec._field_binding_from_state(stored) == link
    response = FieldBindingEvidenceResponse.model_validate(stored)
    assert response.human_association_confirmed and not response.association_verified


@pytest.mark.asyncio
async def test_value_review_does_not_require_label_decision():
    from invoice_intelligence.domain.workflow import WorkflowIdentity
    from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes

    nodes = object.__new__(InvoiceWorkflowNodes)
    nodes._dependencies = SimpleNamespace(field_semantic_binding_service=AsyncMock())
    result = SimpleNamespace()
    correction = SimpleNamespace(field_bindings=())
    request = SimpleNamespace(field_bindings=(SimpleNamespace(evidence_id="optional"),))
    returned = await nodes._apply_field_binding_reviews(
        state={},
        identity=WorkflowIdentity("thread", "run", "document"),
        result=result,
        correction=correction,
        review_request=request,
    )
    assert returned is result
    nodes._dependencies.field_semantic_binding_service.confirm_reviewed_binding.assert_not_called()
