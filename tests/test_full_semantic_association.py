"""基础语义与空表头排除仍依赖当前结构，不借历史框位。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
    OCRComparisonPolicy,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.extraction import RawOCRObservation
from invoice_intelligence.domain.field_semantics import FieldBindingStatus
from invoice_intelligence.infrastructure.serialization.pydantic import (
    PydanticInvoiceSchemaInspector,
)
from tests.test_pattern_requalification import setup_binding


def raw(text, box):
    return RawOCRObservation("page", "mock", "1", "1", 1, text, text, box, 1.0)


@pytest.mark.parametrize(
    "case", ["valid", "single_header", "missing_tax", "has_value", "competing"]
)
def test_unvalued_search_header_needs_complete_current_witnesses(case):
    service = object.__new__(DeterministicMultiSourceOCRComparisonService)
    _, evidence, _, _ = setup_binding()
    evidence = replace(
        evidence,
        current_value_text=None,
        current_value_unique=False,
        association_verified=False,
        association_candidates=(),
    )
    anchor = raw("金额", (200, 20, 250, 40))
    peer = raw("数量", (100, 20, 150, 40))
    later = raw("金额", (100, 100, 150, 120))
    tax = raw("税额", (100, 140, 150, 160))
    value = raw("10.00", (200, 100, 250, 120))
    observations = (anchor, peer, later, tax, value)
    if case == "single_header":
        observations = (anchor, later, tax, value)
    elif case == "missing_tax":
        observations = (anchor, peer, later, value)
    elif case == "has_value":
        evidence = replace(evidence, current_value_text="10.00")
    candidates = (value, value) if case == "competing" else (value,)
    with patch(
        "invoice_intelligence.application.services.multi_source_ocr_comparison.key_value_row",
        return_value=SimpleNamespace(candidates=candidates),
    ):
        assert service._unvalued_repeated_amount_header(anchor, observations, evidence) is (
            case == "valid"
        )


@pytest.mark.asyncio
async def test_semantic_po_label_builds_current_link_without_approved_alias():
    binding, _, definitions, candidate = setup_binding()
    candidate = replace(candidate, canonical_field_path="po_number")

    async def decide(request):
        return binding._decision(
            request=request,
            catalog_version=definitions[0].catalog_version,
            index_version=IndexVersion("synthetic-index"),
            status=FieldBindingStatus.ACCEPTED,
            candidates=(replace(candidate, evidence_id=request.evidence.evidence_id),),
            selected_path="po_number",
            reason_codes=("field_binding.accepted",),
        )

    binder = SimpleNamespace(bind=AsyncMock(side_effect=decide), minimum_candidate_margin=0.15)
    service = DeterministicMultiSourceOCRComparisonService(
        catalog=None,
        binding_service=binder,
        schema_inspector=PydanticInvoiceSchemaInspector(),
        schema_version="4.0.0",
        policy=OCRComparisonPolicy("synthetic"),
    )
    observations, unresolved, links = await service._bind_raw_observations(
        tenant_id="tenant",
        document_id="document",
        document_type="InvoiceExtraction",
        definitions=definitions,
        observations=(raw("采购订单编号: 000123", (20, 20, 250, 40)),),
    )
    assert not unresolved
    assert observations[0].field_path == "po_number"
    assert observations[0].candidate_values == ("000123",)
    assert links[0].association_verified
    assert "current_schema_semantic_label:po_number" in links[0].association_reason_codes
    assert "current_catalog_label:po_number" not in links[0].association_reason_codes
