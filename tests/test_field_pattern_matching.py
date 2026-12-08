from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from invoice_intelligence.application.ports.field_label_matching import (
    FieldPatternMatch,
    FieldPatternMatchCandidate,
    FieldPatternMatchOption,
    validate_pattern_matches,
)
from invoice_intelligence.application.services.field_association_contract import (
    ocr_source_scope,
    pattern_matches_from_state,
    pattern_matches_to_state,
)
from invoice_intelligence.application.services.field_pattern_matching import (
    FieldPatternMatchingService,
)
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import (
    ExampleLabelType,
    IndexVersion,
    RetrievalPolicyVersion,
    ReviewedExamplePromptContext,
    ReviewedExamplePromptReference,
)
from invoice_intelligence.domain.extraction import (
    ExtractionResult,
    OCRComparisonOutcome,
    OCRVisionComparison,
    RawOCRObservation,
)
from invoice_intelligence.domain.field_patterns import FieldPattern, extract_value_shape
from invoice_intelligence.domain.field_semantics import FieldBindingEvidence, FieldValueAssociation
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.qwen.field_label_matching import (
    QwenFieldLabelMatchingProvider,
)


def fixture():
    document = DocumentReference("current", "memory://current", "image/png", "b" * 64)
    pattern = FieldPattern(
        "invoice_number",
        ("发票号",),
        (),
        extract_value_shape("TEST123"),
        ("adjacent",),
        (),
        (),
        "source",
        "source-run",
        "a" * 64,
        ("source-evidence",),
        "4.0.0",
        "catalog",
    )
    reference = ReviewedExamplePromptReference(
        "example",
        "InvoiceExtraction",
        "invoice_number",
        "4.0.0",
        ExampleLabelType.CONFIRMED_CORRECT,
        None,
        None,
        None,
        IndexVersion("isolated"),
        pattern,
        1.0,
    )
    context = ReviewedExamplePromptContext(
        (),
        (reference,),
        (),
        (),
        (),
        RetrievalPolicyVersion("v1"),
    )
    observation = RawOCRObservation(
        source_id="synthetic",
        provider_name="stub",
        provider_version="1",
        model_version="1",
        page_number=1,
        observed_text="发票号",
        normalized_text="发票号",
        bounding_box=(10, 10, 100, 30),
        source_reference="page-1",
        provider_score=1.0,
    )
    scope = ocr_source_scope(
        page_number=1,
        provider_name="stub",
        provider_version="1",
        model_version="1",
        source_id="synthetic",
        source_reference="page-1",
    )
    associations = tuple(
        FieldValueAssociation(
            "invoice_number",
            (110, 10 + index * 30, 200, 30 + index * 30),
            value,
            scope,
            "adjacent",
            score,
        )
        for index, (value, score) in enumerate((("TEST456", 0.9), ("TEST123", 0.8)))
    )
    link = FieldBindingEvidence(
        "label",
        "current",
        1,
        "page-1",
        "发票号",
        "发票号",
        (),
        bounding_box=(10, 10, 100, 30),
        candidate_field_paths=("invoice_number",),
        association_candidates=associations,
    )
    baseline = ExtractionResult(
        None, (), (), field_binding_evidence=(link,), raw_ocr_observations=(observation,)
    )
    provider = SimpleNamespace(
        suggest_batch=AsyncMock(
            return_value=(
                FieldPatternMatch(
                    "c01",
                    "invoice_number",
                    "equivalent",
                    ("p00",),
                    (),
                ),
            )
        )
    )
    verify = AsyncMock(return_value=True)
    documents = SimpleNamespace(get_document=AsyncMock(return_value=document))
    service = FieldPatternMatchingService(
        provider=provider,
        verify_reference=verify,
        documents=documents,
    )
    return service, document, baseline, context, provider, verify, documents


@pytest.mark.asyncio
async def test_checkpoint_document_without_storage_metadata_keeps_matching_scope():
    service, document, baseline, context, provider, _, documents = fixture()
    documents.get_document.return_value = replace(document, size_bytes=1234)
    await service.apply(tenant_id="tenant", document=document, baseline=baseline, context=context)
    documents.get_document.assert_awaited_once_with(document.document_id, "tenant")
    provider.suggest_batch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current_run,prior,excluded",
    [
        (None, True, False),
        ("new-run", True, False),
        ("new-run", False, False),
        ("new-run", True, True),
    ],
)
async def test_same_image_requires_prior_approval_and_keeps_explicit_exclusions(
    current_run, prior, excluded
):
    service, document, baseline, context, provider, _, _ = fixture()
    reference = context.verified_correct_examples[0]
    pattern = replace(
        reference.field_pattern,
        source_document_id=document.document_id,
        source_checksum=document.checksum,
    )
    context = replace(
        context, verified_correct_examples=(replace(reference, field_pattern=pattern),)
    )
    service._verify_prior_reference = AsyncMock(return_value=prior)
    await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=context,
        current_run_id=current_run,
        excluded_checksums=(document.checksum,) if excluded else (),
    )
    assert provider.suggest_batch.await_count == (
        1 if current_run and prior and not excluded else 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["missing", "checksum", "storage_uri", "mime_type", "status", "expired"]
)
async def test_document_scope_failures_block_before_model_send(change):
    service, document, baseline, context, provider, _, documents = fixture()
    replacements = {
        "checksum": {"checksum": "c" * 64},
        "storage_uri": {"storage_uri": "memory://other"},
        "mime_type": {"mime_type": "image/jpeg"},
        "status": {"storage_status": "deleted"},
        "expired": {"retention_until": datetime.now(UTC) - timedelta(seconds=1)},
    }
    documents.get_document.return_value = (
        None if change == "missing" else replace(document, **replacements[change])
    )
    with pytest.raises(ValueError, match="document scope mismatch"):
        await service.apply(
            tenant_id="tenant", document=document, baseline=baseline, context=context
        )
    provider.suggest_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_positive_pattern_reorders_but_never_fills_or_accepts():
    service, document, baseline, context, provider, _, _ = fixture()
    result = await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=context
    )
    link = result.field_binding_evidence[0]
    assert link.association_candidates[0].value_text == "TEST123"
    assert link.pattern_matches[0].applied_to_ranking
    assert not link.association_verified and not link.current_value_unique
    assert result.invoice == baseline.invoice and result.ocr_comparisons == baseline.ocr_comparisons
    provider.suggest_batch.assert_awaited_once()
    assert "TEST123" not in repr(provider.suggest_batch.call_args)
    assert (
        pattern_matches_from_state(pattern_matches_to_state(link.pattern_matches))
        == link.pattern_matches
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("approved,conflict", [(True, False), (False, False), (True, True)])
async def test_approved_variant_needs_catalog_support_and_current_conflict_gate(approved, conflict):
    service, document, baseline, context, provider, _, _ = fixture()
    verifier = AsyncMock(return_value=approved)
    service._verify_current_label = verifier
    link = replace(
        baseline.field_binding_evidence[0],
        observed_label="单据号",
        normalized_label="单据号",
        role_conflicts=("seller_name",) if conflict else (),
    )
    baseline = replace(baseline, field_binding_evidence=(link,))
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=context,
    )
    use = result.field_binding_evidence[0].pattern_matches[0]
    assert use.applied_to_ranking is (approved and not conflict)
    verifier.assert_awaited_once_with("tenant", link, "invoice_number")
    assert not result.field_binding_evidence[0].association_verified
    assert result.invoice == baseline.invoice
    assert result.ocr_comparisons == baseline.ocr_comparisons
    provider.suggest_batch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, "unknown", "negative", "missing_version", "schema", "normalized_mismatch"]
)
async def test_variant_catalog_uses_locked_version_and_rejects_unapproved_labels(failure):
    _, _, baseline, _, _, _, _ = fixture()
    decision = SimpleNamespace(
        schema_version="4.0.0", document_type="InvoiceExtraction", catalog_version="locked-v1"
    )
    link = SimpleNamespace(
        observed_label="单据号", normalized_label="单据号", binding_decision=decision
    )
    if failure == "missing_version":
        link.binding_decision = None
    elif failure == "schema":
        decision.schema_version = "3.0.0"
    elif failure == "normalized_mismatch":
        link.normalized_label = "发票号"
    definition = SimpleNamespace(
        is_valid=True,
        display_name="发票号码",
        canonical_field_path="invoice_number",
        aliases=() if failure == "unknown" else (SimpleNamespace(alias_text="单据号"),),
        negative_aliases=(SimpleNamespace(alias_text="单据号"),) if failure == "negative" else (),
    )
    catalog = SimpleNamespace(
        _schema_version="4.0.0", get_definition=AsyncMock(return_value=definition)
    )
    supported = await FieldSemanticCatalog.is_approved_pattern_label(
        catalog,
        "tenant",
        link,
        "invoice_number",
    )
    assert supported is (failure is None)
    if failure not in {"missing_version", "schema"}:
        catalog.get_definition.assert_awaited_once_with(
            "tenant",
            "InvoiceExtraction",
            "invoice_number",
            catalog_version="locked-v1",
        )
    else:
        catalog.get_definition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_label", [False, True])
async def test_search_guess_is_not_shared_box_proof_but_unknown_label_still_competes(
    explicit_label,
):
    service, document, baseline, context, _, _, _ = fixture()
    link = baseline.field_binding_evidence[0]
    preferred = link.association_candidates[1]
    other = replace(
        link,
        evidence_id="other-label",
        observed_label="PO号",
        normalized_label="PO号",
        association_reason_codes=("current_catalog_label:po_number",) if explicit_label else (),
        association_candidates=(replace(preferred, field_path="batch_code"),),
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=replace(baseline, field_binding_evidence=(link, other)),
        context=context,
    )
    assert result.field_binding_evidence[0].pattern_matches[0].applied_to_ranking == explicit_label
    assert not result.field_binding_evidence[0].association_verified


@pytest.mark.asyncio
async def test_explicit_different_field_sharing_box_still_blocks_pattern():
    service, document, baseline, context, _, _, _ = fixture()
    link = baseline.field_binding_evidence[0]
    other = replace(
        link,
        evidence_id="other-label",
        observed_label="PO号",
        normalized_label="PO号",
        association_reason_codes=("current_catalog_label:po_number",),
        association_candidates=(replace(link.association_candidates[1], field_path="po_number"),),
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=replace(baseline, field_binding_evidence=(link, other)),
        context=context,
    )
    assert not result.field_binding_evidence[0].pattern_matches[0].applied_to_ranking


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "unapproved",
        "same_document",
        "same_checksum",
        "excluded_document",
        "excluded_checksum",
        "no_pattern",
        "no_candidates",
        "candidate_limit",
        "pattern_limit",
    ],
)
async def test_ineligible_inputs_skip_remote_call(failure):
    service, document, baseline, context, provider, verify, _ = fixture()
    documents, checksums = (), ()
    reference = context.verified_correct_examples[0]
    if failure == "unapproved":
        verify.return_value = False
    elif failure in {"same_document", "same_checksum"}:
        pattern = replace(
            reference.field_pattern,
            **{
                "source_document_id"
                if failure == "same_document"
                else "source_checksum": document.document_id
                if failure == "same_document"
                else document.checksum,
            },
        )
        context = replace(
            context, verified_correct_examples=(replace(reference, field_pattern=pattern),)
        )
    elif failure == "excluded_document":
        documents = ("source",)
    elif failure == "excluded_checksum":
        checksums = ("a" * 64,)
    elif failure == "no_pattern":
        context = replace(
            context, verified_correct_examples=(replace(reference, field_pattern=None),)
        )
    elif failure == "no_candidates":
        baseline = replace(baseline, field_binding_evidence=())
    elif failure == "candidate_limit":
        baseline = replace(
            baseline,
            field_binding_evidence=tuple(
                replace(baseline.field_binding_evidence[0], evidence_id=f"label-{i}")
                for i in range(13)
            ),
        )
    elif failure == "pattern_limit":
        context = replace(
            context,
            verified_correct_examples=tuple(
                replace(reference, example_id=f"example-{i}") for i in range(13)
            ),
        )
    await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=context,
        excluded_document_ids=documents,
        excluded_checksums=checksums,
    )
    provider.suggest_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_tenant_document_is_rejected_before_model():
    service, document, baseline, context, provider, _, documents = fixture()
    documents.get_document.return_value = None
    with pytest.raises(ValueError, match="scope"):
        await service.apply(
            tenant_id="other", document=document, baseline=baseline, context=context
        )
    provider.suggest_batch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["role_conflict", "true_conflict", "label_mismatch", "negative"]
)
async def test_model_support_cannot_override_current_or_governance_evidence(failure):
    service, document, baseline, context, provider, _, _ = fixture()
    if failure == "role_conflict":
        baseline = replace(
            baseline,
            field_binding_evidence=(
                replace(
                    baseline.field_binding_evidence[0],
                    role_conflicts=("seller_name",),
                ),
            ),
        )
    elif failure == "true_conflict":
        baseline = replace(
            baseline,
            ocr_comparisons=(
                OCRVisionComparison(
                    "invoice_number",
                    ("TEST123",),
                    ("TEST456",),
                    (),
                    ("visual", "ocr"),
                    OCRComparisonOutcome.CONFLICTING,
                    ("source_conflict",),
                    True,
                ),
            ),
        )
    elif failure == "label_mismatch":
        baseline = replace(
            baseline,
            field_binding_evidence=(
                replace(
                    baseline.field_binding_evidence[0],
                    observed_label="未知标签",
                ),
            ),
        )
    else:
        reference = replace(
            context.verified_correct_examples[0], label_type=ExampleLabelType.CONFIRMED_INCORRECT
        )
        context = replace(
            context, verified_correct_examples=(), reviewed_negative_examples=(reference,)
        )
        result = await service.apply(
            tenant_id="tenant", document=document, baseline=baseline, context=context
        )
        assert result.invoice is baseline.invoice
        assert result.ocr_comparisons == baseline.ocr_comparisons
        assert not result.field_binding_evidence[0].pattern_matches
        assert "field_pattern.invalid_output_references" in (
            result.field_binding_evidence[0].association_reason_codes
        )
        provider.suggest_batch.assert_awaited_once()
        return
    result = await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=context
    )
    assert not result.field_binding_evidence[0].pattern_matches[0].applied_to_ranking
    assert not result.field_binding_evidence[0].association_verified
    assert result.ocr_comparisons == baseline.ocr_comparisons


@pytest.mark.parametrize(
    "failure",
    ["unknown_candidate", "wrong_path", "unknown_pattern", "duplicate", "no_support", "overlap"],
)
def test_output_references_are_validated_even_for_mock_providers(failure):
    _, _, _, context, _, _, _ = fixture()
    candidate = FieldPatternMatchCandidate(
        "c00", "invoice_number", "发票号", (), extract_value_shape("TEST123"), "adjacent", (), ()
    )
    option = FieldPatternMatchOption(
        "p00", "confirmed_correct", context.verified_correct_examples[0].field_pattern
    )
    match = FieldPatternMatch("c00", "invoice_number", "equivalent", ("p00",), ())
    matches = (match,)
    if failure == "unknown_candidate":
        matches = (replace(match, candidate_id="unknown"),)
    elif failure == "wrong_path":
        matches = (replace(match, field_path="po_number"),)
    elif failure == "unknown_pattern":
        matches = (replace(match, support_pattern_ids=("unknown",)),)
    elif failure == "duplicate":
        matches = (match, match)
    elif failure == "no_support":
        matches = (replace(match, support_pattern_ids=()),)
    else:
        matches = (replace(match, conflict_pattern_ids=("p00",)),)
    with pytest.raises(ValueError):
        validate_pattern_matches((candidate,), (option,), matches)


@pytest.mark.asyncio
async def test_provider_payload_is_value_blind_and_uses_one_logical_request():
    _, _, _, context, _, _, _ = fixture()
    captured = {}

    async def parse_chat(**kwargs):
        captured.update(kwargs)
        parsed = kwargs["response_format"].model_validate(
            {
                "matches": [
                    {
                        "candidate_id": "c00",
                        "field_path": "invoice_number",
                        "relation": "equivalent",
                        "support_pattern_ids": ["p00"],
                        "conflict_pattern_ids": [],
                    }
                ]
            }
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])

    client = SimpleNamespace(parse_chat=AsyncMock(side_effect=parse_chat))
    guard = SimpleNamespace(validate_redacted_text=lambda value, **kwargs: value)
    provider = QwenFieldLabelMatchingProvider(
        client=client,
        payload_guard=guard,
        model="qwen3.8-27b",
        prompt_version="pattern-v1",
    )
    pattern = context.verified_correct_examples[0].field_pattern
    matches = await provider.suggest_batch(
        document_id="current",
        candidates=(
            FieldPatternMatchCandidate(
                "c00",
                "invoice_number",
                "发票号",
                (),
                extract_value_shape("TEST123"),
                "adjacent",
                (),
                (),
            ),
        ),
        patterns=(FieldPatternMatchOption("p00", "confirmed_correct", pattern),),
    )
    assert matches[0].support_pattern_ids == ("p00",)
    assert captured["operation"] == "field_pattern_batch_matching"
    assert captured["model"] == "qwen3.8-27b"
    assert captured["request_budget"].limit is None
    assert (
        captured["request_budget"].identity
        == sha256(
            b"vision-v1\0current\0batch_location",
        ).hexdigest()
    )
    system = captured["messages"][0]["content"]
    assert "single top-level key matches" in system
    assert "never return a top-level array, string or null" in system
    payload = captured["messages"][1]["content"]
    assert "TEST123" not in payload and "source-run" not in payload
    assert "source_checksum" not in payload and "bounding_box" not in payload
    client.parse_chat.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [[], None, "invalid", {"matches": [], "unknown": True}])
async def test_provider_does_not_repair_invalid_envelope_or_repeat_call(response):
    _, _, _, context, _, _, _ = fixture()

    async def parse_chat(**kwargs):
        return kwargs["response_format"].model_validate(response)

    client = SimpleNamespace(parse_chat=AsyncMock(side_effect=parse_chat))
    provider = QwenFieldLabelMatchingProvider(
        client=client,
        payload_guard=SimpleNamespace(
            validate_redacted_text=lambda value, **kwargs: value,
        ),
        model="qwen3.8-27b",
        prompt_version="pattern-v1",
    )
    with pytest.raises(ValidationError):
        await provider.suggest_batch(
            document_id="current",
            candidates=(
                FieldPatternMatchCandidate(
                    "c00",
                    "invoice_number",
                    "发票号",
                    (),
                    extract_value_shape("TEST123"),
                    "adjacent",
                    (),
                    (),
                ),
            ),
            patterns=(
                FieldPatternMatchOption(
                    "p00",
                    "confirmed_correct",
                    context.verified_correct_examples[0].field_pattern,
                ),
            ),
        )
    client.parse_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_input_bounds_keep_complete_competition_groups_and_negative_partition():
    service, document, baseline, context, provider, _, _ = fixture()
    original = context.verified_correct_examples[0]
    paths = [
        "invoice_number",
        *sorted(set(InvoiceExtraction.model_fields) - {"invoice_number"})[:12],
    ]
    positives = tuple(
        replace(
            original,
            example_id=f"example-{index}",
            field_path=path,
            field_pattern=replace(original.field_pattern, field_path=path),
        )
        for index, path in enumerate(paths)
    )
    negative = replace(
        positives[0],
        example_id="negative-number",
        label_type=ExampleLabelType.CONFIRMED_INCORRECT,
    )
    context = replace(
        context, verified_correct_examples=positives, reviewed_negative_examples=(negative,)
    )
    source = baseline.field_binding_evidence[0]
    links = tuple(
        replace(
            source,
            evidence_id=f"label-{index}",
            candidate_field_paths=(path,),
            association_candidates=tuple(
                replace(item, field_path=path) for item in source.association_candidates
            ),
        )
        for index, path in enumerate(paths)
    )
    baseline = replace(baseline, field_binding_evidence=links)
    provider.suggest_batch.return_value = ()
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=context,
    )
    provider.suggest_batch.assert_awaited_once()
    payload = provider.suggest_batch.call_args.kwargs
    assert len(payload["patterns"]) <= 12 and len(payload["candidates"]) <= 24
    selected = {item.field_path for item in payload["candidates"]}
    assert selected and len(selected) < len(paths)
    for path in selected:
        assert sum(item.field_path == path for item in payload["candidates"]) == 2
    if "invoice_number" in selected:
        assert {
            item.label_type
            for item in payload["patterns"]
            if item.pattern.field_path == "invoice_number"
        } == {
            "confirmed_correct",
            "confirmed_incorrect",
        }
    assert all(
        new.association_candidates == old.association_candidates
        and new.association_verified == old.association_verified
        for old, new in zip(links, result.field_binding_evidence, strict=True)
    )
    assert result.ocr_comparisons == baseline.ocr_comparisons


@pytest.mark.asyncio
async def test_oversized_single_field_is_not_partially_sent():
    service, document, baseline, context, provider, _, _ = fixture()
    source = baseline.field_binding_evidence[0]
    associations = tuple(
        replace(
            source.association_candidates[0],
            value_box=(110, 30 * index, 200, 30 * index + 20),
        )
        for index in range(25)
    )
    baseline = replace(
        baseline,
        field_binding_evidence=(
            replace(source, association_candidates=associations[:13]),
            replace(source, evidence_id="label-second", association_candidates=associations[13:]),
        ),
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=context,
    )
    provider.suggest_batch.assert_not_awaited()
    assert (
        tuple(
            item for link in result.field_binding_evidence for item in link.association_candidates
        )
        == associations
    )
    assert not result.field_binding_evidence[0].association_verified
    assert "field_pattern.input_group_limit_exceeded" in (
        result.field_binding_evidence[0].association_reason_codes
    )


@pytest.mark.asyncio
async def test_pattern_bound_does_not_drop_same_field_negative_patterns():
    service, document, baseline, context, provider, _, _ = fixture()
    reference = context.verified_correct_examples[0]
    context = replace(
        context,
        reviewed_negative_examples=tuple(
            replace(
                reference,
                example_id=f"negative-{index}",
                label_type=ExampleLabelType.CONFIRMED_INCORRECT,
            )
            for index in range(12)
        ),
    )
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=context,
    )
    provider.suggest_batch.assert_not_awaited()
    assert result.field_binding_evidence[0].association_candidates == (
        baseline.field_binding_evidence[0].association_candidates
    )
    assert not result.field_binding_evidence[0].association_verified


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting", [False, True])
async def test_bounded_matching_prioritizes_review_without_prioritizing_real_conflicts(conflicting):
    service, document, baseline, context, provider, _, _ = fixture()
    reference = context.verified_correct_examples[0]
    paths = [
        *sorted(set(InvoiceExtraction.model_fields) - {"voucher_number"})[:12],
        "voucher_number",
    ]
    references = tuple(
        replace(
            reference,
            example_id=f"example-{index}",
            field_path=path,
            field_pattern=replace(reference.field_pattern, field_path=path),
        )
        for index, path in enumerate(paths)
    )
    source = baseline.field_binding_evidence[0]
    links = tuple(
        replace(
            source,
            evidence_id=f"label-{index}",
            candidate_field_paths=(path,),
            association_candidates=tuple(
                replace(candidate, field_path=path) for candidate in source.association_candidates
            ),
        )
        for index, path in enumerate(paths)
    )
    comparison = OCRVisionComparison(
        canonical_field_path="voucher_number",
        vision_candidates=(),
        ocr_candidates=(),
        supporting_sources=(),
        conflicting_sources=(),
        outcome=(
            OCRComparisonOutcome.CONFLICTING if conflicting else OCRComparisonOutcome.UNRESOLVED
        ),
        reason_codes=(),
        review_required=True,
    )
    baseline = replace(baseline, field_binding_evidence=links, ocr_comparisons=(comparison,))
    provider.suggest_batch.return_value = ()
    result = await service.apply(
        tenant_id="tenant",
        document=document,
        baseline=baseline,
        context=replace(context, verified_correct_examples=references),
    )
    payload = provider.suggest_batch.call_args.kwargs
    selected = {candidate.field_path for candidate in payload["candidates"]}
    assert ("voucher_number" in selected) is not conflicting
    assert len(payload["patterns"]) == 12 and len(payload["candidates"]) == 24
    assert result.ocr_comparisons == baseline.ocr_comparisons
    assert all(
        new.association_candidates == old.association_candidates
        for old, new in zip(links, result.field_binding_evidence, strict=True)
    )
