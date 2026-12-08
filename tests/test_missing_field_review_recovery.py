from copy import deepcopy
from dataclasses import replace

import pytest
from test_optional_pattern_review import scenario, validator

from invoice_intelligence.application.services.reviewed_revalidation_contract import (
    missing_review_confirmations,
    reviewed_revalidation_allowed,
)
from invoice_intelligence.domain.extraction import EvidenceSource, ExtractionAnomaly
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import (
    FieldReviewDecision,
    HumanCorrection,
    HumanReviewAction,
    ValidationRoute,
)


def test_global_missing_notice_resolves_to_null_field_reviews_and_preserves_original():
    _, result, _, _ = scenario()
    anomaly = ExtractionAnomaly("MISSING_FIELD", "原件未提供部分字段", None, None)
    result = replace(result, anomalies=(anomaly,))
    outcome = validator().validate(result)
    assert outcome.route is ValidationRoute.ACCEPTED
    assert all(field.field_path is not None for field in outcome.field_decisions)
    assert result.anomalies == (anomaly,)


@pytest.mark.parametrize("code", ["MISSING_FIELD", "document_scope_unknown"])
def test_unconfirmed_null_and_other_document_failures_remain_blocking(code):
    _, result, _, _ = scenario()
    result = replace(result, anomalies=(ExtractionAnomaly(code, "需核对", None, None),),
                     field_evidence=tuple(
                         replace(item, source=EvidenceSource.VISUAL)
                         if item.field_path == "invoice_unique_code" else item
                         for item in result.field_evidence))
    outcome = validator().validate(result)
    assert outcome.route is ValidationRoute.REVIEW_REQUIRED
    decisions = {field.field_path: field for field in outcome.field_decisions}
    assert decisions["invoice_unique_code"].route is ValidationRoute.REVIEW_REQUIRED
    assert (None in decisions) is (code != "MISSING_FIELD")


@pytest.mark.parametrize("failure", [None, "unreviewed_null", "changed", "duplicate", "hard_rule"])
def test_missing_recovery_accepts_exact_confirmations_without_requiring_automatic_field(failure):
    invoice = {path: None for path in InvoiceExtraction.model_fields}
    invoice["currency"] = "CNY"
    payload = {"invoice": invoice, "field_evidence": [
        {"field_path": path, "source": "visual" if path == "currency" else "human_correction",
         "readability": "readable"}
        for path in invoice
    ]}
    original = deepcopy(payload)
    review = HumanCorrection(None, tuple(
        FieldReviewDecision(path, HumanReviewAction.CONFIRM_CORRECT, None, None)
        for path in invoice if path != "currency"
    ), "synthetic-reviewer", None)
    request = {"fields": [{"field_path": None,
                           "triggered_rules": ["provider_anomaly.MISSING_FIELD"]}]}
    if failure == "unreviewed_null":
        payload["field_evidence"][0]["source"] = "visual"
    elif failure == "changed":
        original["invoice"]["currency"] = "USD"
    elif failure == "duplicate":
        payload["field_evidence"].append(deepcopy(payload["field_evidence"][0]))
    elif failure == "hard_rule":
        request["fields"][0]["triggered_rules"].append("role_conflict")
    assert (reviewed_revalidation_allowed(request, payload)
            and missing_review_confirmations(review, payload, original)) is (failure is None)
