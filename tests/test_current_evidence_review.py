"""当前证据复核不制造值、评分或审批事实。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
    CurrentEvidenceCandidate,
    CurrentEvidenceReferenceError,
    CurrentEvidenceSelection,
    FullEvidenceObservation,
    FullEvidencePackage,
    TextFieldReview,
    validate_selections,
)
from invoice_intelligence.application.services.current_evidence_review import (
    apply_review_choices,
    resolve_observation_reviews,
)
from invoice_intelligence.application.services.field_pattern_matching import (
    FieldPatternMatchingService,
)
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.extraction import CurrentEvidenceReview
from invoice_intelligence.domain.field_semantics import (
    FieldBindingDecisionAuthority,
    FieldBindingDecisionSummary,
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.qwen.field_label_matching import (
    QwenFieldLabelMatchingProvider,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from tests.test_field_pattern_matching import fixture


def candidate():
    return CurrentEvidenceCandidate(
        "r00",
        "invoice_number",
        "label",
        "box-reference",
        "000123",
        ("000123",),
        "发票号",
        1,
        "scope",
        (60, 0, 120, 20),
        "adjacent",
        (),
        (),
        (),
        0.7,
        0.2,
        ("field_binding.score_below_acceptance",),
    )


def selection(**changes):
    return CurrentEvidenceSelection.model_validate(
        {
            "field_path": "invoice_number",
            "outcome": "selected",
            "candidate_id": "r00",
            "evidence_ids": ["label"],
            "reason": "current_structure_support",
            **changes,
        }
    )


@pytest.mark.asyncio
async def test_combined_budget_keeps_complete_competition_groups_and_current_evidence():
    service, document, baseline, context, provider, _, _ = fixture()
    provider.suggest_review_batch = AsyncMock(return_value=CurrentEvidenceBatchResult((), ()))
    paths = tuple(InvoiceExtraction.model_fields)[:12]
    reviews = tuple(
        replace(
            candidate(),
            candidate_id=f"r{index:02d}",
            field_path=path,
            evidence_id=f"source-{index}",
            score=0.9 - index / 100,
            value_box=(100, index * 30, 200, index * 30 + 20),
        )
        for index, path in enumerate(path for path in paths for _ in range(2))
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=context,
        review_candidates=reviews,
    )
    provider.suggest_review_batch.assert_awaited_once()
    payload = provider.suggest_review_batch.await_args.kwargs
    sent = (*payload["review_candidates"], *payload["candidates"])
    assert len(sent) <= 24
    selected = {item.field_path for item in sent}
    assert selected
    for path in selected:
        assert tuple(item for item in payload["review_candidates"] if item.field_path == path) == (
            tuple(item for item in reviews if item.field_path == path)
        )
    assert result.ocr_comparisons == baseline.ocr_comparisons
    assert result.field_binding_evidence[0].association_candidates == (
        baseline.field_binding_evidence[0].association_candidates
    )
    assert "current_evidence.candidates_pruned_by_score" in (
        result.field_binding_evidence[0].association_reason_codes
    )


@pytest.mark.parametrize("change", ["unknown", "field", "no_reference", "duplicate", "new_value"])
def test_selection_rejects_invalid_current_reference(change):
    selections = [selection()]
    if change == "unknown":
        selections = [selection(candidate_id="r01")]
    elif change == "field":
        selections = [selection(field_path="buyer_name")]
    elif change == "no_reference":
        selections = [selection(evidence_ids=[])]
    elif change == "duplicate":
        selections *= 2
    else:
        with pytest.raises(ValidationError):
            selection(value="invented")
        return
    with pytest.raises(ValueError):
        validate_selections((candidate(),), tuple(selections))


@pytest.mark.asyncio
async def test_review_without_memory_uses_one_budgeted_request():
    captured = {}

    async def parse_chat(**kwargs):
        captured.update(kwargs)
        parsed = kwargs["response_format"].model_validate(
            {
                "matches": [],
                "selections": [selection().model_dump()],
            }
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])

    client = SimpleNamespace(parse_chat=AsyncMock(side_effect=parse_chat))
    provider = QwenFieldLabelMatchingProvider(
        client=client,
        payload_guard=SimpleNamespace(validate_redacted_text=lambda s, **kw: s),
        model="qwen3.8-27b",
        prompt_version="test",
    )
    result = await provider.suggest_review_batch(
        document_id="current",
        candidates=(),
        patterns=(),
        review_candidates=(candidate(),),
        schema_fields=(
            {
                "field_path": "invoice_number",
                "display_name": "发票号",
                "description": "发票编号",
                "value_type": "string",
            },
            {
                "field_path": "buyer_name",
                "display_name": "购方",
                "description": "购方名称",
                "value_type": "string",
            },
        ),
    )
    assert result.selections == (selection(),) and not result.matches
    client.parse_chat.assert_awaited_once()
    assert captured["request_budget"].limit is None
    assert captured["request_budget"].identity is not None
    import json

    payload = json.loads(captured["messages"][1]["content"])
    assert [field["field_path"] for field in payload["schema_fields"]] == ["invoice_number"]
    prompt = captured["messages"][0]["content"]
    assert "Each matches item has only" in prompt
    assert "only field_path, outcome, candidate_id, evidence_ids and reason" in prompt
    assert "Do not select fields absent from current_evidence" in prompt
    client.parse_chat.assert_awaited_once()


@pytest.mark.parametrize(
    "output,code",
    [
        ((selection(field_path="buyer_name"),), "unknown_field"),
        ((selection(evidence_ids=["label", "label"]),), "duplicate_evidence"),
        ((selection(evidence_ids=["box-reference"]),), "unknown_evidence"),
        ((selection(candidate_id="r99"),), "unknown_candidate"),
        ((selection(evidence_ids=[]),), "selected_evidence_missing"),
        ((selection(), selection()), "duplicate_field"),
        ((selection(reason="current_conflict"),), "outcome_incompatible"),
    ],
)
def test_selection_rejection_has_fixed_safe_diagnostic(output, code):
    with pytest.raises(CurrentEvidenceReferenceError) as rejected:
        validate_selections((candidate(),), output)
    assert rejected.value.diagnostic_code == code
    assert "box-reference" not in str(rejected.value)
    assert "000123" not in str(rejected.value)


@pytest.mark.asyncio
async def test_amount_review_supplies_literal_renderings_in_existing_batch():
    import json

    captured = {}
    current = replace(
        candidate(),
        field_path="invoice_total_tax_price",
        current_value="壹佰贰拾元伍角",
        vision_values=("120.50",),
        amount_renderings=(("upper-ref", "壹佰贰拾元伍角"), ("lower-ref", "120.50")),
    )

    async def parse_chat(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        parsed=kwargs["response_format"].model_validate(
                            {
                                "matches": [],
                                "selections": [
                                    selection(
                                        field_path="invoice_total_tax_price",
                                    ).model_dump()
                                ],
                            }
                        ),
                    )
                )
            ]
        )

    client = SimpleNamespace(parse_chat=AsyncMock(side_effect=parse_chat))
    provider = QwenFieldLabelMatchingProvider(
        client=client,
        payload_guard=SimpleNamespace(validate_redacted_text=lambda s, **kw: s),
        model="qwen3.8-27b",
        prompt_version="test",
    )
    result = await provider.suggest_review_batch(
        document_id="current",
        candidates=(),
        patterns=(),
        review_candidates=(current,),
        schema_fields=(
            {
                "field_path": "invoice_total_tax_price",
                "display_name": "价税合计",
                "description": "含税金额",
                "value_type": "decimal",
            },
        ),
    )
    payload = json.loads(captured["messages"][1]["content"])
    assert payload["current_evidence"][0]["amount_renderings"] == [
        ["upper-ref", "壹佰贰拾元伍角"],
        ["lower-ref", "120.50"],
    ]
    assert result.selections[0].candidate_id == "r00"
    assert (
        "Equivalent written/numeric formats are not a conflict"
        in (captured["messages"][0]["content"])
    )
    client.parse_chat.assert_awaited_once()


def test_date_only_and_full_time_use_same_authorized_day_precision():
    from invoice_intelligence.domain.temporal import parse_current_datetime

    assert parse_current_datetime("2026/08/11").isoformat() == "2026-08-11T00:00:00"
    assert parse_current_datetime("2026/08/11 09:25") == parse_current_datetime("2026/08/11")


@pytest.mark.asyncio
async def test_service_without_approved_cases_preserves_current_suggestion():
    _, document, baseline, _, _, _, documents = fixture()
    provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(return_value=CurrentEvidenceBatchResult((selection(),), ())),
        suggest_batch=AsyncMock(),
    )
    service = FieldPatternMatchingService(
        provider=provider,
        verify_reference=AsyncMock(),
        documents=documents,
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=None,
        review_candidates=(candidate(),),
        schema_fields=({"field_path": "invoice_number"}, {"field_path": "buyer_name"}),
    )
    assert result.invoice is baseline.invoice
    assert result.current_evidence_reviews[0].applied is False
    provider.suggest_review_batch.assert_awaited_once()
    assert provider.suggest_review_batch.await_args.kwargs["schema_fields"] == (
        {"field_path": "invoice_number"},
    )
    provider.suggest_batch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unknown", "field", "no_reference", "duplicate"])
async def test_invalid_review_output_preserves_baseline_without_another_request(change, caplog):
    _, document, baseline, _, _, _, documents = fixture()
    output = (selection(),)
    if change == "unknown":
        output = (selection(candidate_id="r99"),)
    elif change == "field":
        output = (selection(field_path="buyer_name"),)
    elif change == "no_reference":
        output = (selection(evidence_ids=[]),)
    else:
        output *= 2
    provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(return_value=CurrentEvidenceBatchResult(output, ())),
    )
    service = FieldPatternMatchingService(
        provider=provider,
        verify_reference=None,
        documents=documents,
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=None,
        review_candidates=(candidate(),),
    )
    assert result.invoice is baseline.invoice
    assert result.ocr_comparisons == baseline.ocr_comparisons
    assert result.current_evidence_reviews == baseline.current_evidence_reviews
    assert (
        result.field_binding_evidence[0].pattern_matches
        == baseline.field_binding_evidence[0].pattern_matches
    )
    assert result.anomalies[-1].code == "field_pattern.invalid_output_references"
    assert result.anomalies[-1].field_path == "invoice_number"
    rejected = next(
        record for record in caplog.records if record.message == "field_pattern_output_rejected"
    )
    assert (
        rejected.reference_error_code
        == {
            "unknown": "unknown_candidate",
            "field": "unknown_field",
            "no_reference": "selected_evidence_missing",
            "duplicate": "duplicate_field",
        }[change]
    )
    provider.suggest_review_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_provider_invalid_output_is_typed_and_not_repaired():
    from invoice_intelligence.application.ports.field_label_matching import InvalidPatternSuggestion

    async def parse_chat(**kwargs):
        parsed = kwargs["response_format"].model_validate(
            {
                "matches": [],
                "selections": [selection(candidate_id="r99").model_dump()],
            }
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])

    client = SimpleNamespace(parse_chat=AsyncMock(side_effect=parse_chat))
    provider = QwenFieldLabelMatchingProvider(
        client=client,
        payload_guard=SimpleNamespace(validate_redacted_text=lambda s, **kw: s),
        model="mock",
        prompt_version="test",
    )
    with pytest.raises(InvalidPatternSuggestion):
        await provider.suggest_review_batch(
            document_id="current",
            candidates=(),
            patterns=(),
            review_candidates=(candidate(),),
            schema_fields=(
                {
                    "field_path": "invoice_number",
                    "display_name": "发票号",
                    "description": "发票编号",
                    "value_type": "string",
                },
            ),
        )
    client.parse_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_arbitrary_provider_failure_is_not_misclassified_as_invalid_output():
    _, document, baseline, _, _, _, documents = fixture()
    provider = SimpleNamespace(suggest_review_batch=AsyncMock(side_effect=ValueError("scope")))
    service = FieldPatternMatchingService(
        provider=provider, verify_reference=None, documents=documents
    )
    with pytest.raises(ValueError, match="scope"):
        await service.apply(
            tenant_id="tenant",
            document=document,
            baseline=baseline,
            context=None,
            review_candidates=(candidate(),),
        )


@pytest.mark.parametrize("accepted", [True, False])
async def test_invalid_optional_suggestion_preserves_deterministic_baseline_status(accepted):
    from invoice_intelligence.application.ports.field_label_matching import InvalidPatternSuggestion
    from invoice_intelligence.domain.workflow import ValidationRoute

    _, document, baseline, _, _, _, documents = fixture()
    provider = SimpleNamespace(
        suggest_review_batch=AsyncMock(
            side_effect=InvalidPatternSuggestion("synthetic invalid reference")
        )
    )
    route = ValidationRoute.ACCEPTED if accepted else ValidationRoute.REVIEW_REQUIRED
    service = FieldPatternMatchingService(
        provider=provider,
        verify_reference=None,
        documents=documents,
        validate_baseline=lambda result: SimpleNamespace(
            field_decisions=(SimpleNamespace(field_path="invoice_number", route=route),)
        ),
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=None,
        review_candidates=(candidate(),),
    )
    assert result.invoice is baseline.invoice
    assert result.ocr_comparisons == baseline.ocr_comparisons
    assert result.current_evidence_reviews == baseline.current_evidence_reviews
    assert not result.field_binding_evidence[0].pattern_matches
    assert (
        "field_pattern.invalid_output_references"
        in result.field_binding_evidence[0].association_reason_codes
    )
    assert bool(result.anomalies) is (not accepted)
    provider.suggest_review_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_isolated_matching_keeps_invalid_schema_as_field_diagnostic(monkeypatch, caplog):
    from invoice_intelligence.application.services.vision_extraction import VisionExtractionService

    _, document, baseline, _, _, _, documents = fixture()
    try:
        selection(value="untrusted-output")
    except ValidationError as error:
        output_error = error
    provider = SimpleNamespace(suggest_review_batch=AsyncMock(side_effect=output_error))
    matching = FieldPatternMatchingService(
        provider=provider, verify_reference=None, documents=documents
    )
    extraction = SimpleNamespace(
        _pattern_matching_service=matching,
        _ocr_comparison_service=None,
        _field_semantic_catalog=SimpleNamespace(
            prompt_catalog=AsyncMock(
                return_value=SimpleNamespace(definitions=()),
            )
        ),
    )
    monkeypatch.setattr(
        "invoice_intelligence.application.services.current_evidence_review.review_candidates",
        lambda result, paths: (candidate(),),
    )
    result = await VisionExtractionService.match_baseline_patterns(
        extraction,
        document,
        baseline,
        "tenant",
        None,
        current_run_id="run-test",
        review_paths=("invoice_number",),
    )
    assert result.invoice is baseline.invoice
    assert result.current_evidence_reviews == baseline.current_evidence_reviews
    assert result.anomalies[-1].code == "field_pattern.invalid_output_schema"
    assert result.anomalies[-1].field_path == "invoice_number"
    assert "untrusted-output" not in caplog.text
    provider.suggest_review_batch.assert_awaited_once()


def test_review_round_trip_and_old_state_compatibility():
    _, _, baseline, _, _, _, _ = fixture()
    review = CurrentEvidenceReview(
        "invoice_number", "selected", "r00", ("label",), "current_structure_support"
    )
    codec = PydanticExtractionStateCodec()
    payload = codec.dump(replace(baseline, current_evidence_reviews=(review,)))
    assert codec.load(payload, InvoiceExtraction).current_evidence_reviews == (review,)
    del payload["current_evidence_reviews"]
    assert codec.load(payload, InvoiceExtraction).current_evidence_reviews == ()


def test_v4_observation_can_reconstruct_missing_current_candidate():
    from invoice_intelligence.application.services.current_layout import scope
    from invoice_intelligence.domain.extraction import RawOCRObservation

    _, _, baseline, _, _, _, _ = fixture()
    invoice = InvoiceExtraction.model_validate(
        {
            **{path: None for path in InvoiceExtraction.model_fields},
            "invoice_number": "TEST123",
        }
    )
    label = baseline.field_binding_evidence[0]
    decision = FieldBindingDecisionSummary(
        decision_id="decision",
        evidence_id=label.evidence_id,
        document_type="InvoiceExtraction",
        schema_version="4.0.0",
        status=FieldBindingStatus.REVIEW_REQUIRED,
        selected_canonical_field_path=None,
        reason_codes=("field_binding.score_below_acceptance",),
        catalog_version=FieldSemanticCatalogVersion("catalog"),
        index_version=IndexVersion("index"),
        policy_version="policy",
        authority=FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
        top1_score=0.7,
        top2_score=0.6,
        score_margin=0.1,
        requires_review=True,
    )
    value = RawOCRObservation(
        source_id="synthetic",
        provider_name="stub",
        provider_version="1",
        model_version="1",
        page_number=1,
        observed_text="TEST123",
        normalized_text="TEST123",
        bounding_box=(110, 10, 200, 30),
        source_reference="page-1",
        provider_score=1.0,
    )
    label = replace(label, observed_label="Invoice Number:")
    label_observation = replace(
        baseline.raw_ocr_observations[0],
        observed_text="Invoice Number:",
        normalized_text="Invoice Number:",
    )
    label2 = replace(
        label_observation,
        observed_text="Batch Code:",
        normalized_text="Batch Code:",
        bounding_box=(10, 40, 100, 60),
    )
    value2 = RawOCRObservation(
        source_id="synthetic",
        provider_name="stub",
        provider_version="1",
        model_version="1",
        page_number=1,
        observed_text="BATCH1",
        normalized_text="BATCH1",
        bounding_box=(110, 40, 200, 60),
        source_reference="page-1",
        provider_score=1.0,
    )
    result = replace(
        baseline,
        invoice=invoice,
        raw_ocr_observations=(
            label_observation,
            value,
            label2,
            value2,
        ),
        field_binding_evidence=(replace(label, binding_decision=decision),),
    )
    evidence = FullEvidencePackage(
        contract="current-evidence-review-v4",
        visual=(
            FullEvidenceObservation("v00", "visual", "invoice_number", "TEST123", None, None, None),
        ),
        observations=(
            FullEvidenceObservation(
                "o00",
                "ocr",
                None,
                "Invoice Number:",
                1,
                (10, 10, 100, 30),
                scope(label_observation),
            ),
            FullEvidenceObservation(
                "o01", "ocr", None, "TEST123", 1, (110, 10, 200, 30), scope(value)
            ),
        ),
        candidates=(),
        field_summary=(),
        semantic_index=(),
    )
    review = TextFieldReview(
        field_path="invoice_number",
        outcome="selected",
        candidate_id=None,
        relation="literal",
        expression_references=("v00",),
        selected_observation_refs=("o01",),
    )
    updated, candidates, reviews = resolve_observation_reviews(
        result,
        (),
        (review,),
        evidence,
    )
    assert len(candidates) == 1
    assert candidates[0].current_value == "TEST123"
    assert candidates[0].source_qualified
    assert reviews[0].candidate_id == "r00"
    assert updated.field_binding_evidence[0].current_value_box == value.bounding_box
    assert updated.field_binding_evidence[0].current_value_unique


@pytest.mark.asyncio
async def test_model_selection_alone_cannot_verify_association():
    _, _, baseline, _, _, _, _ = fixture()
    selected = CurrentEvidenceReview(
        "invoice_number", "selected", "r00", ("label",), "current_structure_support"
    )
    service = SimpleNamespace(_binding_service=SimpleNamespace(bind=AsyncMock()))
    result = await apply_review_choices(
        service,
        "tenant",
        replace(baseline, current_evidence_reviews=(selected,)),
        (candidate(),),
    )
    assert result.current_evidence_reviews[0].applied is False
    assert result.invoice is baseline.invoice
    service._binding_service.bind.assert_not_awaited()


@pytest.mark.asyncio
async def test_rebind_keeps_existing_threshold_and_disables_individual_model_calls():
    from tests.test_pattern_requalification import setup_binding

    _, link, _, _ = setup_binding()
    _, _, baseline, _, _, _, _ = fixture()
    review = validate_selections((candidate(),), (selection(),))[0]
    summary = replace(
        link.binding_decision,
        status=FieldBindingStatus.ACCEPTED,
        selected_canonical_field_path="invoice_number",
        requires_review=False,
    )
    bind = AsyncMock(
        return_value=SimpleNamespace(
            status=FieldBindingStatus.ACCEPTED,
            selected_canonical_field_path="invoice_number",
            document_type="InvoiceExtraction",
            to_summary=lambda: summary,
        )
    )
    service = SimpleNamespace(
        _binding_service=SimpleNamespace(bind=bind),
        _schema_version="4.0.0",
        compare_bound=AsyncMock(side_effect=lambda **kw: kw["result"]),
    )
    result = await apply_review_choices(
        service,
        "tenant",
        replace(
            baseline,
            field_binding_evidence=(link,),
            current_evidence_reviews=(review,),
        ),
        (candidate(),),
    )
    assert result.current_evidence_reviews[0].applied
    request = bind.await_args.args[0]
    assert not request.label_matching_budget.reserve(link)
    assert result.invoice is baseline.invoice


@pytest.mark.parametrize("kind", ["candidate_limit", "insufficient", "conflict"])
def test_review_bounds_and_nonselection_outcomes(kind):
    if kind == "candidate_limit":
        with pytest.raises(ValueError):
            validate_selections(
                tuple(replace(candidate(), candidate_id=f"r{i:02d}") for i in range(25)), ()
            )
    else:
        output = selection(
            outcome=kind,
            candidate_id=None,
            evidence_ids=[],
            reason="evidence_insufficient" if kind == "insufficient" else "current_conflict",
        )
        assert validate_selections((candidate(),), (output,))[0].applied is False


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [False, True])
async def test_saved_suggestion_is_reused_or_damaged_evidence_blocks(damage):
    from invoice_intelligence.application.errors import ResourceConflictError
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )
    from tests.test_isolated_extraction_binding import fixture as binding_fixture

    service, _, records, contents = binding_fixture()
    snapshot = await service.snapshot("isolated")
    with isolated_binding_scope(snapshot):
        assert await service.load_suggestion("isolated", "document", "run") is None
        ref = await service.save_stage("isolated", "document", "run", "suggestion", {"saved": True})
        if damage:
            contents[records[ref["object_id"]].storage_uri] = b"damaged"
            with pytest.raises(ResourceConflictError):
                await service.load_suggestion("isolated", "document", "run")
        else:
            assert await service.load_suggestion("isolated", "document", "run") == {"saved": True}
