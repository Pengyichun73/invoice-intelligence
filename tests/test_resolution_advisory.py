from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_optional_pattern_review import scenario, validator

from invoice_intelligence.application.services.extraction_validation import (
    ValidationPolicy,
    ValidationThresholds,
)
from invoice_intelligence.application.services.memory_quality_validation import (
    DeterministicMemoryQualityValidator,
    FieldRiskLevel,
)
from invoice_intelligence.domain.extraction import EvidenceSource, ExtractionAnomaly, PageQuality
from invoice_intelligence.domain.workflow import SignalVerdict, ValidationRoute
from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes


@pytest.mark.parametrize("width,clarity", [(1200, 1.0), (682, 1.0), (240, 1.0), (682, 0.1)])
def test_memory_resolution_is_unscored_advisory_while_clarity_stays_blocking(width, clarity):
    validator = object.__new__(DeterministicMemoryQualityValidator)
    validator._policy = SimpleNamespace(extraction_validation=ValidationPolicy(
        ValidationThresholds(), {},
    ))
    example = SimpleNamespace(field_path="invoice_number", evidence_reference=SimpleNamespace(
        image_reference="image", page_number=1, evidence_source="visual", readability="readable",
    ))
    context = SimpleNamespace(reviewed_example=example, page_quality=(
        PageQuality(1, width, 1200, clarity),
    ))
    signals = validator._evidence_signals(context, FieldRiskLevel.HIGH, ())
    resolution = next(signal for signal in signals if signal.code == "evidence.image_resolution")
    assert resolution.verdict is (SignalVerdict.WARNING if width < 800 else SignalVerdict.PASSED)
    assert resolution.score is None
    assert all(signal.code != "evidence.image_resolution"
               for signal in signals if signal.verdict is SignalVerdict.FAILED)
    if clarity == 1.0:
        assert validator._quality_score(list(signals)) == 1.0
    else:
        assert any(signal.code == "evidence.image_clarity"
                   and signal.verdict is SignalVerdict.FAILED for signal in signals)


def test_low_resolution_remains_diagnostic_but_not_a_reason_for_other_field_review():
    _, result, _, _ = scenario()
    result = replace(result, field_evidence=tuple(
        replace(item, source=EvidenceSource.VISUAL) if item.field_path == "buyer_name" else item
        for item in result.field_evidence
    ), page_quality=(PageQuality(1, 682, 1206, 1.0),), anomalies=(
        ExtractionAnomaly("batch_native_resolution_low", "分辨率提示", None, None),
    ))
    outcome = validator().validate(result)
    decision = next(item for item in outcome.field_decisions if item.field_path == "buyer_name")
    assert decision.route is ValidationRoute.REVIEW_REQUIRED
    assert any(signal.rule == "image_resolution" and signal.verdict is SignalVerdict.WARNING
               for signal in decision.signals)
    request = InvoiceWorkflowNodes._review_request(outcome.field_decisions, result)
    assert all("image_resolution" not in field.triggered_rules for field in request.fields)
    assert all("provider_anomaly.batch_native_resolution_low" not in field.triggered_rules
               for field in request.fields)
    assert all(issue.code != "image_resolution" for issue in outcome.issues)
    assert result.anomalies[0].code == "batch_native_resolution_low"
