from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.field_alias_learning import FieldAliasLearningService
from invoice_intelligence.domain.field_semantics import (
    FieldBindingEvidence,
    FieldSemanticCatalogVersion,
    normalize_field_label,
)
from invoice_intelligence.domain.workflow import WorkflowIdentity


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["入账日期", "入账日期：", "bookkeeping_datetime"])
@pytest.mark.parametrize("explicit_skip", [False, True])
async def test_canonical_label_never_writes_candidate(label, explicit_skip):
    service = object.__new__(FieldAliasLearningService)
    service._catalog = SimpleNamespace(
        list_definitions=AsyncMock(
            return_value=[
                SimpleNamespace(
                    is_valid=True,
                    canonical_field_path="bookkeeping_datetime",
                    display_name="入账日期",
                )
            ]
        )
    )
    service._candidates = SimpleNamespace(get=AsyncMock(), save_pending=AsyncMock())
    kwargs = dict(
        tenant_id="tenant",
        identity=WorkflowIdentity("thread", "run", "document"),
        reviewer_id="reviewer",
        binding_decision_id="binding",
        document_type="InvoiceExtraction",
        canonical_field_path="bookkeeping_datetime",
        catalog_version=FieldSemanticCatalogVersion("catalog"),
        reason="confirmed",
        template_features={},
        skip_canonical_label=explicit_skip,
        evidence=FieldBindingEvidence(
            evidence_id="evidence",
            document_id="document",
            page_number=1,
            image_reference="page",
            observed_label=label,
            normalized_label=normalize_field_label(label),
            nearby_text=(),
        ),
    )
    if explicit_skip:
        with pytest.raises(ResourceConflictError, match="already a canonical"):
            await service.record_human_mapping(**kwargs)
    else:
        assert await service.record_human_mapping(**kwargs) is None
    service._candidates.get.assert_not_awaited()
    service._candidates.save_pending.assert_not_awaited()
