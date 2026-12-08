"""批准别名准确命中不等于自动通过，同族召回不等于同名冲突。"""
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.extraction_validation import (
    current_field_link_message,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldSemanticBindingRequest,
)
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.domain.examples import RetrievalScore
from invoice_intelligence.domain.field_semantics import (
    FieldAlias,
    FieldAliasStatus,
    FieldBindingStatus,
)
from tests.test_pattern_requalification import setup_binding


@pytest.mark.asyncio
async def test_sequence_cannot_be_mapped_by_semantic_model_or_retrieval():
    service, link, _, _ = setup_binding()
    service._projections = SimpleNamespace(get_active_version=AsyncMock(return_value=None))
    link = replace(link, observed_label="序号", normalized_label="序号",
                   candidate_field_paths=("batch_code",))
    decision = await service.bind(FieldSemanticBindingRequest(
        "tenant", "InvoiceExtraction", "4.0.0", link,
    ))
    assert decision.status is FieldBindingStatus.IGNORED
    assert decision.to_summary().status is FieldBindingStatus.IGNORED
    assert decision.selected_canonical_field_path is None
    service._catalog.find_binding_candidates.assert_not_awaited()


def with_alias(definition, label):
    now = datetime.now(UTC)
    alias = FieldAlias(
        f"alias-{definition.canonical_field_path}", "tenant", definition.schema_version,
        definition.document_type, definition.canonical_field_path, label, label, False, (),
        definition.catalog_version, FieldAliasStatus.APPROVED, "actor", now,
        "reviewer", now, "明确标签",
    )
    return replace(definition, aliases=(alias,))


@pytest.mark.asyncio
@pytest.mark.parametrize("competing", [False, True])
async def test_family_recall_is_not_direct_alias_competition(competing):
    service, link, definitions, _ = setup_binding()
    definitions = tuple(
        with_alias(d, "未税金额") if d.canonical_field_path == "invoice_total_amount"
        or competing and d.canonical_field_path == "invoice_total_tax_amount" else d
        for d in definitions
    )
    catalog = object.__new__(FieldSemanticCatalog)
    catalog.list_definitions = AsyncMock(return_value=definitions)
    link = replace(link, observed_label="未税金额", normalized_label="未税金额",
                   observed_value_type="decimal")
    exact = await catalog.find_binding_candidates("tenant", "InvoiceExtraction", link)
    by_path = {x.canonical_field_path: x for x in exact}
    amount = by_path["invoice_total_amount"]
    tax = by_path["invoice_total_tax_amount"]
    assert amount.alias_match_score == 0.9
    assert bool(amount.conflicting_field_paths) is competing
    assert tax.alias_match_score == (0.9 if competing else 0)
    assert bool(tax.conflicting_field_paths) is competing
    scored = service._score_candidates(
        evidence=link, definitions=tuple(d for d in definitions if d.canonical_field_path
                                       in by_path),
        exact_by_path=by_path, retrieved_by_path={},
        reranked=(("invoice_total_amount", 0.9), ("invoice_total_tax_amount", 0.4)),
    )
    target = next(x for x in scored if x.canonical_field_path == "invoice_total_amount")
    assert ("field_binding.ambiguous_alias_requires_context" in target.rule_failures) is competing


@pytest.mark.parametrize("path", ["invoice_date", "bookkeeping_datetime"])
@pytest.mark.parametrize("failure", [
    None, "missing_alias", "foreign_alias", "wrong_type", "missing_rerank",
])
def test_approved_exact_date_alias_keeps_scoring_and_hard_gates(path, failure):
    service, link, definitions, exact = setup_binding()
    definition = with_alias(next(d for d in definitions if d.canonical_field_path == path),
                            "开具日期" if path == "invoice_date" else "入账日")
    link = replace(link, observed_label=definition.aliases[0].alias_text,
                   normalized_label=definition.aliases[0].alias_text,
                   observed_value_type="boolean" if failure == "wrong_type"
                   else definition.value_type)
    exact = replace(exact, canonical_field_path=path, alias_match_score=0.9,
                    matched_alias_ids=() if failure == "missing_alias"
                    else ("foreign-alias",) if failure == "foreign_alias"
                    else (definition.aliases[0].alias_id,))
    service._context_assessment = lambda *_: SimpleNamespace(
        context_score=0, position_score=0, negative_anchor_matched=False,
        required_alias_context_missing=False, matched_anchor_ids=(),
    )
    scored = service._score_candidates(
        evidence=link, definitions=(definition,), exact_by_path={path: exact},
        retrieved_by_path={path: SimpleNamespace(score=RetrievalScore(
            dense=0.9, sparse=None, fusion=0.9, rerank=None,
        ))},
        reranked=() if failure == "missing_rerank" else ((path, 0.9),),
    )
    assert ("field_binding.date_label_exact_match_required" in scored[0].rule_failures) is (
        failure in {"missing_alias", "foreign_alias"}
    )
    decision = service._final_decision(
        FieldSemanticBindingRequest("tenant", "InvoiceExtraction", "4.0.0", link),
        definition.catalog_version, None, scored,
    )
    assert (decision.status is FieldBindingStatus.ACCEPTED) is (failure is None)
    assert scored[0].alias_match_score == 0.9


def test_unaccepted_binding_message_does_not_claim_value_competition():
    message = current_field_link_message("no_accepted_ocr")
    assert "评分" in message and "竞争" not in message
    assert "竞争" in current_field_link_message("multiple_accepted_ocr")
    assert "角色冲突" in current_field_link_message("role_conflicting")
