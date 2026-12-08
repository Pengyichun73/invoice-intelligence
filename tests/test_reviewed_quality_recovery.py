from copy import deepcopy
from dataclasses import replace

import pytest
from test_optional_pattern_review import scenario, validator

from invoice_intelligence.application.services.reviewed_revalidation_contract import (
    reviewed_revalidation_allowed,
)
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionAnomaly,
    PageQuality,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import ValidationRoute


def payload():
    return {
        "invoice": {path: None for path in InvoiceExtraction.model_fields},
        "field_evidence": [
            {"field_path": path, "source": "human_correction", "readability": "readable"}
            for path in InvoiceExtraction.model_fields
        ],
    }


def request():
    return {"fields": [{"field_path": None, "triggered_rules": [
        "image_resolution", "provider_anomaly.batch_native_resolution_low",
    ]}]}


@pytest.mark.parametrize("failure", [None, "missing", "duplicate", "visual", "role", "field"])
def test_quality_recovery_requires_complete_human_facts_and_only_quality_rules(failure):
    saved = payload()
    review = request()
    if failure == "missing":
        saved["field_evidence"].pop()
    elif failure == "duplicate":
        saved["field_evidence"][0] = deepcopy(saved["field_evidence"][1])
    elif failure == "visual":
        saved["field_evidence"][0]["source"] = "visual"
    elif failure == "role":
        review["fields"][0]["triggered_rules"].append("role_conflict")
    elif failure == "field":
        review["fields"][0]["field_path"] = "buyer_name"
    assert reviewed_revalidation_allowed(review, saved) is (failure is None)


def test_all_confirmed_fields_resolve_quality_routing_without_changing_saved_metrics():
    _, result, _, _ = scenario()
    result = replace(result, anomalies=(ExtractionAnomaly(
        "batch_native_resolution_low", "质量告警", None, None,
    ),), page_quality=(PageQuality(1, 680, 1200, 1.0),))
    outcome = validator().validate(result)
    assert outcome.route is ValidationRoute.ACCEPTED
    assert all(item.field_path is not None for item in outcome.field_decisions)
    assert result.page_quality[0].width == 680
    assert result.anomalies[0].code == "batch_native_resolution_low"


def test_partial_confirmation_keeps_unreviewed_field_and_other_document_issues_blocked():
    _, result, _, _ = scenario()
    evidence = tuple(replace(item, source=EvidenceSource.VISUAL)
                     if item.field_path == "buyer_name" else item
                     for item in result.field_evidence)
    result = replace(result, field_evidence=evidence, anomalies=(
        ExtractionAnomaly("batch_clarity_low", "质量告警", None, None),
        ExtractionAnomaly("document_scope_unknown", "范围未知", None, None),
    ), page_quality=(PageQuality(1, 680, 1200, 1.0),))
    outcome = validator().validate(result)
    assert outcome.route is ValidationRoute.REVIEW_REQUIRED
    decisions = {item.field_path: item for item in outcome.field_decisions}
    assert decisions["buyer_name"].route is ValidationRoute.REVIEW_REQUIRED
    assert decisions[None].route is ValidationRoute.REVIEW_REQUIRED
    assert decisions["seller_name"].route is ValidationRoute.ACCEPTED
