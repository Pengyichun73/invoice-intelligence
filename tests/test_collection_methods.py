from dataclasses import replace
from types import SimpleNamespace

import pytest

from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingRequest,
    FieldSemanticBindingService,
)
from invoice_intelligence.domain.collection_methods import collection_method_semantics
from invoice_intelligence.domain.field_semantics import (
    FieldBindingCandidate,
    FieldBindingEvidence,
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.scopes import PydanticCorrectionScopeResolver


@pytest.mark.parametrize("label,value,outcome", [
    ("采购方式", "人工递交", "supported"),
    ("上传渠道", "扫描上传", "supported"),
    ("接收方式", "快递", "supported"),
    ("采集方式", "接口导入", "supported"),
    ("采购方式", "公开招标", "purchase_conflict"),
    ("采购方式", "单一来源", "purchase_conflict"),
    ("备注", "扫描上传", "unknown"),
    ("采购方式", "快递费用100元", "unknown"),
    ("采购方式", "未知新方式", "unknown"),
    ("公司名称", "快递", "unknown"),
])
def test_collection_joint_semantics(label, value, outcome):
    assert collection_method_semantics(label, value) == outcome


def test_local_collection_value_supports_context_without_exact_alias():
    definitions = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(), template_feature_fields=(),
    ).read_field_semantics(InvoiceExtraction, "4.0.0", FieldSemanticCatalogVersion("synthetic"))
    definition = next(
        d for d in definitions if d.canonical_field_path == "invoice_collection_type_desc"
    )
    evidence = FieldBindingEvidence(
        evidence_id="synthetic", document_id="synthetic", page_number=1,
        image_reference="page-1", observed_label="接收方式", normalized_label="接收方式",
        nearby_text=(), bounding_box=(10, 10, 80, 30), current_value_source="synthetic-ocr",
        current_value_text="扫描上传", current_value_box=(100, 10, 180, 30),
        current_value_unique=True,
    )
    context = FieldSemanticBindingService._context_assessment(definition, evidence, ())
    assert context.context_score == 1 and not context.required_alias_context_missing
    assert context.position_score == 0.5
    assert not context.matched_anchor_ids
    for ambiguous in (
        replace(evidence, current_value_unique=False),
        replace(evidence, current_value_box=None, current_value_unique=False),
        replace(evidence, role_conflicts=("synthetic-conflict",)),
        replace(evidence, observed_label="备注"),
    ):
        assert FieldSemanticBindingService._context_assessment(
            definition, ambiguous, (),
        ).context_score == 0.5


def test_exact_label_fallback_cannot_accept_purchase_business_value():
    version = FieldSemanticCatalogVersion("synthetic")
    definitions = PydanticCorrectionScopeResolver(
        vendor_feature_fields=(), template_feature_fields=(),
    ).read_field_semantics(InvoiceExtraction, "4.0.0", version)
    path = "invoice_collection_type_desc"
    evidence = FieldBindingEvidence(
        evidence_id="synthetic", document_id="synthetic", page_number=1,
        image_reference="page-1", observed_label="采集方式", normalized_label="采集方式",
        nearby_text=(), current_value_text="公开招标", candidate_field_paths=(path,),
    )
    exact = FieldBindingCandidate(
        evidence_id="synthetic", schema_version="4.0.0", document_type="InvoiceExtraction",
        canonical_field_path=path, catalog_version=version, matched_alias_ids=(),
        matched_context_anchor_ids=(), conflicting_field_paths=(), alias_match_score=1.0,
        context_match_score=0.5, combined_match_score=0.9,
    )
    service = object.__new__(FieldSemanticBindingService)
    service._policy = SimpleNamespace(
        result_limit=4, version="synthetic", require_value_type_for_acceptance=True,
    )
    service._weighted_score = lambda scores: 0.9
    request = FieldSemanticBindingRequest(
        tenant_id="synthetic", document_type="InvoiceExtraction", schema_version="4.0.0",
        evidence=evidence,
    )
    decision = service._fallback_decision(
        request, evidence, definitions, {path: exact}, version, None,
        "field_binding.active_index_unavailable",
    )
    assert decision.status is FieldBindingStatus.REVIEW_REQUIRED
    assert "field_binding.collection_purchase_conflict" in decision.candidates[0].rule_failures
