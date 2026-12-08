"""模型返回后发布组合漂移，必须退回原始基线而不再次发送。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from invoice_intelligence.application.services.execution_optimization import (
    execution_optimization_scope,
)
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.extraction import VisionPromptContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from tests.test_field_pattern_matching import fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_publication_is_rechecked_after_one_model_result(enabled):
    _, document, baseline, context, _, _, _ = fixture()
    baseline = replace(baseline, invoice=InvoiceExtraction.model_validate({
        path: None for path in InvoiceExtraction.model_fields
    }))
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = "apply"
    service._pattern_apply_gate_passed = AsyncMock(side_effect=[True, False])
    service._correction_scope_resolver = SimpleNamespace(current_facts=Mock(return_value=object()))
    service._ocr_comparison_service = object()
    service._field_semantic_catalog = SimpleNamespace(prompt_catalog=AsyncMock(return_value=None))
    service._pattern_matching_service = object()
    service.match_baseline_patterns = AsyncMock(return_value=baseline)
    async with execution_optimization_scope("tenant", "run", enabled=enabled):
        result = await service.refine_baseline(
            document, baseline, InvoiceExtraction, "tenant",
            VisionPromptContext(reviewed_examples=context, focus_field_paths=("invoice_number",)),
        )
    service.match_baseline_patterns.assert_awaited_once()
    assert service._pattern_apply_gate_passed.await_count == (2 if enabled else 1)
    assert result.invoice == baseline.invoice
    assert any(a.code == "field_pattern.matching_unavailable" for a in result.anomalies) is enabled
