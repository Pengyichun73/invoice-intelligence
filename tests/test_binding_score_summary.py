"""分值摘要只保留现有计算结果，不改变候选排序与判定。"""

from dataclasses import replace
from datetime import UTC, datetime

from invoice_intelligence.api.schemas.workflows import FieldBindingEvidenceResponse
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.field_semantics import (
    FieldBindingCandidate,
    FieldBindingDecision,
    FieldBindingDecisionAuthority,
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from invoice_intelligence.workflow.state import (
    field_binding_evidence_from_state,
    field_binding_evidence_to_state,
)
from tests.test_field_binding_manual_selection import make_evidence


def test_saved_score_components_roundtrip_without_changing_result():
    catalog = FieldSemanticCatalogVersion("catalog-1")
    candidate = FieldBindingCandidate(
        "evidence-1",
        "3.0.0",
        "InvoiceExtraction",
        "invoice_number",
        catalog,
        ("alias-1",),
        (),
        (),
        1.0,
        0.8,
        0.9,
        position_match_score=0.7,
        value_type_match_score=1.0,
        retrieval_rank_score=0.6,
        rerank_rank_score=0.5,
    )
    decision = FieldBindingDecision(
        decision_id="decision-1",
        tenant_id="tenant",
        evidence_id="evidence-1",
        document_type="InvoiceExtraction",
        schema_version="3.0.0",
        status=FieldBindingStatus.ACCEPTED,
        selected_canonical_field_path="invoice_number",
        candidates=(candidate,),
        catalog_version=catalog,
        index_version=None,
        policy_version="v1",
        authority=FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
        decided_by="policy",
        reason_codes=("synthetic",),
        requires_review=False,
        top1_score=0.9,
        top2_score=None,
        score_margin=0.9,
        decided_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    summary = decision.to_summary()
    assert dict(summary.component_scores) == {
        "alias": 1.0,
        "context": 0.8,
        "position": 0.7,
        "value_type": 1.0,
        "retrieval": 0.6,
        "rerank": 0.5,
    }
    assert summary.top1_score == decision.top1_score == 0.9
    evidence = replace(make_evidence(), binding_decision=summary)
    payload = field_binding_evidence_to_state(evidence)
    assert field_binding_evidence_from_state(payload) == evidence
    codec = PydanticExtractionStateCodec()
    result = ExtractionResult(None, (), (), field_binding_evidence=(evidence,))
    assert codec.load(codec.dump(result), InvoiceExtraction).field_binding_evidence == (evidence,)
    assert FieldBindingEvidenceResponse.model_validate(payload).binding_decision.component_scores


def test_old_summary_keeps_its_serialized_shape_and_checksum_inputs():
    evidence = make_evidence()
    raw = field_binding_evidence_to_state(evidence)
    assert "component_scores" not in raw["binding_decision"]
    assert "score_candidate_path" not in raw["binding_decision"]
    codec = PydanticExtractionStateCodec()
    raw = codec.dump(ExtractionResult(None, (), (), field_binding_evidence=(evidence,)))
    assert "component_scores" not in raw["field_binding_evidence"][0]["binding_decision"]
