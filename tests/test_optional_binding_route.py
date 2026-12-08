from types import SimpleNamespace

import pytest

from invoice_intelligence.domain.workflow import ValidationOutcome, ValidationRoute
from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes


@pytest.mark.parametrize("route", list(ValidationRoute))
def test_optional_labels_preserve_actual_validator_route(route):
    nodes = object.__new__(InvoiceWorkflowNodes)
    nodes._dependencies = SimpleNamespace(field_semantic_binding_service=object())
    result = SimpleNamespace(field_binding_evidence=(
        SimpleNamespace(binding_decision=None),
    ))
    outcome = ValidationOutcome(route=route, field_decisions=(), issues=())
    assert nodes._with_field_binding_validation(result, outcome) is outcome
