from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.api.presenters import present_review
from invoice_intelligence.api.routes.reviews import _detail
from invoice_intelligence.api.schemas.workflows import ReviewRequestResponse
from invoice_intelligence.application.ports.business_persistence import ReviewTaskRecord
from invoice_intelligence.application.services.review_presentation import present_review_request
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.review_tasks import ReviewTask, ReviewTaskStatus
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


def field(path="invoice_total_tax_amount", rules=("amount_group_current_evidence",), **extra):
    return dict(field_path=path, current_value=None, candidate_values=[],
                triggered_rules=list(rules), reasons=[], user_action="核对原图", **extra)


def shown(payload):
    return present_review_request(payload)["fields"][0]


@pytest.mark.parametrize(("codes", "stage", "blocker"), [
    (["field_binding.score_below_acceptance", "source.scope_mismatch", "role_conflict"],
     "source_identity", "source.scope_mismatch"),
    (["field_binding.score_below_acceptance", "structure_unverified", "role_conflict"],
     "conflict", "role_conflict"),
    (["field_binding.score_below_acceptance", "value_box_missing"],
     "source_association", "value_box_missing"),
    (["field_binding.score_below_acceptance"],
     "semantic_score", "field_binding.score_below_acceptance"),
    ([], "amount_dependency", "amount_group_current_evidence"),
])
def test_blocker_priority_is_independent_of_input_order(codes, stage, blocker):
    for ordered in (codes, list(reversed(codes))):
        result = shown({"fields": [field(binding_diagnostics=ordered)]})
        assert result["blocking_stage"] == stage
        assert result["primary_blocker"] == blocker
        if stage == "semantic_score":
            assert "别名资格" in result["next_action"]


def test_amount_waits_only_for_other_amounts_with_independent_failures():
    payload = {"fields": [field(), field("invoice_total_amount", ("current_field_association",)),
                          field("invoice_total_tax_price"),
                          field("buyer_name", ("field_presence",))]}
    before = deepcopy(payload)
    response = ReviewRequestResponse.model_validate(present_review_request(payload))
    dumped = response.model_dump(mode="json")
    assert dumped["fields"][0]["dependency_fields"] == ["invoice_total_amount"]
    assert dumped["fields"][0]["blocking_stage"] == "amount_dependency"
    assert "无需重复选择" in dumped["fields"][0]["next_action"]
    assert payload == before
    assert ReviewRequestResponse.model_validate_json(response.model_dump_json()) == response


def test_own_amount_failure_does_not_claim_its_source_has_passed():
    result = shown({"fields": [field(rules=("amount_group_current_evidence",
                                           "current_field_association"))]})
    assert result["blocking_stage"] == "source_association"
    assert not result.get("dependency_fields")
    assert "选择标签与值框" in result["next_action"]


def test_real_comparison_conflict_precedes_amount_dependency():
    result = shown({"fields": [field(rules=("ocr_multi_source_comparison",
                                           "amount_group_current_evidence"))],
                    "evidence_sources": [{"field_path": "invoice_total_tax_amount",
                                          "comparison_outcome": "conflicting"}]})
    assert result["primary_blocker"] == "source_conflict"
    assert result["display_status"] == "conflicting"


@pytest.mark.parametrize("values,blocker", [
    (["示例 公司", "示例公司"], "source_whitespace_difference"),
    (["00 123", "00123"], "source_whitespace_difference"),
    (["示例 公司", "示例公司", "另一公司"], "source_conflict"),
])
def test_whitespace_explanation_never_grants_equivalence(values, blocker):
    result = shown({"fields": [field("buyer_name", ("ocr_multi_source_comparison",))],
                    "evidence_sources": [{"field_path": "buyer_name",
                                          "comparison_outcome": "conflicting",
                                          "candidate_values": values}]})
    assert result["primary_blocker"] == blocker
    assert result["display_status"] == "conflicting"


def test_selected_source_wins_over_search_and_ignored_candidates():
    def binding(selected, codes, status="accepted"):
        return {"candidate_field_paths": ["buyer_name"],
                "binding_decision": {"selected_canonical_field_path": selected,
                                     "status": status, "reason_codes": codes},
                "current_value_box": [1, 1, 2, 2], "association_verified": True}
    payload = {"fields": [field("buyer_name", ("current_field_association",))],
               "field_bindings": [binding(None, ["source.scope_mismatch"]),
                                  binding("buyer_name", ["role_conflict"], "ignored"),
                                  binding("buyer_name", ["field_binding.score_below_acceptance"])]}
    result = shown(payload)
    assert result["blocking_stage"] == "semantic_score"


@pytest.mark.parametrize("code", ["ocr_comparison.value_box_competition",
                                 "ocr_comparison.duplicate_field_label",
                                 "semantic_context.summary_competition"])
def test_actual_competition_codes_precede_structural_and_score_failures(code):
    result = shown({"fields": [field(binding_diagnostics=[
        "structure_unverified", "field_binding.score_below_acceptance", code])]})
    assert result["primary_blocker"] == code
    assert result["display_status"] == "conflicting"


def test_unverified_structure_precedes_binding_score():
    payload = {"fields": [field("buyer_name", ("current_field_association",))],
               "field_bindings": [{"candidate_field_paths": ["buyer_name"],
                                   "current_value_box": [1, 1, 2, 2],
                                   "binding_decision": {"reason_codes": [
                                       "field_binding.score_below_acceptance"]}}]}
    assert shown(payload)["primary_blocker"] == "structure_unverified"


def test_legacy_unknown_reasons_and_optional_fields_remain_compatible():
    payload = {"fields": [field("currency", (), primary_blocker="legacy_reason",
                                next_action="原有操作")]}
    result = ReviewRequestResponse.model_validate(present_review_request(payload)).fields[0]
    assert result.primary_blocker == "legacy_reason"
    assert result.next_action == "原有操作"
    assert result.blocking_stage is None
    assert result.dependency_fields == ()
    assert present_review_request({"fields": []}) == {"fields": []}


def test_currency_formatting_and_resolved_raw_conflicts_are_not_substantive_conflicts():
    payload = {"fields": [field("currency", ("ocr_multi_source_comparison",))],
               "evidence_sources": [{"field_path": "currency", "comparison_outcome": "conflicting",
                                     "candidate_values": ["人民币 (CNY)", "人民币（CNY）"]}]}
    assert shown(payload).get("display_status") != "conflicting"
    payload["fields"] = [field("currency", ("current_field_association",))]
    payload["evidence_sources"][0]["candidate_values"] = ["CNY", "USD"]
    payload["evidence_sources"][0]["reason_codes"] = ["ocr_comparison.source_conflict"]
    assert shown(payload)["blocking_stage"] == "source_association"


@pytest.mark.asyncio
async def test_both_response_assembly_points_serialize_the_same_presentation():
    now = datetime.now(UTC)
    payload = {"fields": [field(), field("invoice_total_amount", ("current_field_association",))]}
    task = ReviewTask("review", "tenant", "run", ReviewTaskStatus.PENDING_REVIEW,
                      payload, 1, 0, None, None, None, 1, now, now, None, None, None)
    invoice = InvoiceExtraction.model_validate(
        {path: None for path in InvoiceExtraction.model_fields}
    )
    extraction = PydanticExtractionStateCodec().dump(ExtractionResult(invoice, (), ()))
    service = SimpleNamespace(get_current_extraction=AsyncMock(return_value=extraction))
    context = SimpleNamespace(actor_id="reviewer")
    detail = await _detail(service, context, task)
    record = ReviewTaskRecord("run", ReviewTaskStatus.PENDING_REVIEW, payload, 1, now, now, None)
    single = present_review(record, extraction)
    assert detail.model_dump(mode="json")["request"] == single.model_dump(mode="json")["request"]
    assert detail.request.fields[0].dependency_fields == ("invoice_total_amount",)
    service.get_current_extraction.assert_awaited_once_with(context, task)
    assert "primary_blocker" not in payload["fields"][0]
