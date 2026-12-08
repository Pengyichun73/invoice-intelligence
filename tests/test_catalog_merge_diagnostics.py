"""目录预览返回真实上下文及有效来源，不修改合并门禁。"""

from types import SimpleNamespace

import pytest

from invoice_intelligence.api.routes.field_semantics import preview_catalog_merge
from invoice_intelligence.api.schemas.memory import (
    CatalogMergePreviewResponse,
    CatalogMergeSelection,
)
from invoice_intelligence.domain.field_semantics import FieldContextRelation


@pytest.mark.asyncio
async def test_preview_preserves_source_references_and_effective_constraints():
    anchor = SimpleNamespace(anchor_id="anchor", text="synthetic", normalized_text="synthetic",
                             relation=FieldContextRelation.SAME_BLOCK, max_distance=45,
                             is_negative=False)
    alias = SimpleNamespace(alias_id="alias", catalog_version=SimpleNamespace(value="catalog"),
                            document_type="InvoiceExtraction", canonical_field_path="buyer_name",
                            alias_text="synthetic", normalized_alias="synthetic", is_negative=False,
                            context_anchors=(anchor,), source_run_id="run",
                            source_document_id="doc",
                            source_evidence_id="evidence")
    source = SimpleNamespace(alias=alias, decision_id="decision")

    class Service:
        async def preview_field_catalog_merge(self, context, versions):
            assert context == "trusted-context"
            assert versions == ("catalog",)
            return SimpleNamespace(digest="digest", projected_alias_count=1,
                                   conflicts=("context_anchor_conflict",), sources=(source,),
                                   effective_sources=(source,))

    result = await preview_catalog_merge(CatalogMergeSelection(source_versions=("catalog",)),
                                         Service(), "trusted-context")
    assert result.conflicts == ("context_anchor_conflict",)
    assert result.effective_sources == result.sources
    assert result.sources[0].context_anchors[0].max_distance == 45
    assert result.sources[0].source_evidence_id == "evidence"
    assert result.sources[0].source_run_id == "run"
    assert result.sources[0].decision_id == "decision"


def test_old_preview_response_remains_readable():
    response = CatalogMergePreviewResponse(digest="digest", sources=(), projected_alias_count=0,
                                          conflicts=())
    assert response.effective_sources == ()
