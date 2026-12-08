"""隔离Provider核对单次绑定重排复用，仍执行真实评分与门禁。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.ports.field_label_matching import FieldLabelMatchSuggestion
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingRequest,
    _FieldRerankSnapshot,
)
from invoice_intelligence.domain.examples import IndexVersion, RetrievalScore
from invoice_intelligence.domain.field_semantics import FieldBindingStatus
from tests.test_pattern_requalification import setup_binding


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same", "query", "provider", "definition", "order", "none"])
async def test_rerank_reuse_requires_complete_same_inputs_and_keeps_current_context_gate(change):
    service, evidence, definitions, exact = setup_binding()
    service._label_matching_provider = SimpleNamespace(
        suggest=AsyncMock(
            return_value=FieldLabelMatchSuggestion(
                "equivalent", ("invoice_number",), "model", "prompt"
            )
        )
    )
    service._label_matching_mode = "apply"
    service._label_matching_min_score = 0.5
    service._label_matching_min_margin = 0.1
    service._model_calls = None
    selected = tuple(
        item for item in definitions if item.canonical_field_path in {"invoice_number", "po_number"}
    )
    selected = tuple(
        sorted(
            selected,
            key=lambda item: item.canonical_field_path != "invoice_number",
        )
    )
    request = FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", evidence)
    baseline = service._decision(
        request=request,
        catalog_version=selected[0].catalog_version,
        index_version=IndexVersion("semantic-index"),
        status=FieldBindingStatus.REVIEW_REQUIRED,
        candidates=(exact,),
        selected_path=None,
        reason_codes=("baseline",),
    )
    reranked = (("invoice_number", 0.9), ("po_number", 0.1))
    service._reranker.rerank_field_semantics.return_value = reranked
    snapshot = _FieldRerankSnapshot(service._reranker, "query", selected, reranked)
    if change == "query":
        snapshot = replace(snapshot, query_text="other")
    elif change == "provider":
        snapshot = replace(snapshot, provider=object())
    elif change == "definition":
        snapshot = replace(
            snapshot, definitions=(replace(selected[0], description="changed"), selected[1])
        )
    elif change == "order":
        snapshot = replace(snapshot, definitions=tuple(reversed(selected)))
    elif change == "none":
        snapshot = None
    result = await service._model_decision(
        request=request,
        evidence=evidence,
        definitions=selected,
        catalog_version=selected[0].catalog_version,
        index_version=IndexVersion("semantic-index"),
        baseline=baseline,
        query_text="query",
        retrieved_by_path={
            "invoice_number": SimpleNamespace(score=RetrievalScore(0.9, None, 0.9, None), rank=1),
            "po_number": SimpleNamespace(score=RetrievalScore(0.1, None, 0.1, None), rank=2),
        },
        rerank_snapshot=snapshot,
    )
    assert service._reranker.rerank_field_semantics.await_count == (0 if change == "same" else 1)
    assert result.status is FieldBindingStatus.REVIEW_REQUIRED
    assert "field_binding.current_context_missing" in result.reason_codes
    assert "field_binding.model_unavailable" not in result.reason_codes
    assert len(result.candidates) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        (("unknown", 0.9),),
        (("invoice_number", 0.9), ("invoice_number", 0.8)),
        (("invoice_number", float("nan")),),
        (("invoice_number", float("inf")),),
    ],
)
async def test_invalid_rerank_response_cannot_be_used_as_success(response):
    service, _, definitions, _ = setup_binding()
    service._reranker.rerank_field_semantics.return_value = response
    with pytest.raises(ValueError, match="invalid candidate IDs|non-finite"):
        await service._rerank("query", definitions)
