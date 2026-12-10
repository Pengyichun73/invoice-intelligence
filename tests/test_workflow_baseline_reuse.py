from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.extraction import VisionPromptContext
from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes


@pytest.mark.asyncio
@pytest.mark.parametrize("controlled", [False, True])
async def test_progress_checkpoint_is_read_only_and_records_actual_route(monkeypatch, controlled):
    from langgraph.checkpoint.memory import InMemorySaver

    from invoice_intelligence.application.errors import WorkflowIdentityError
    from invoice_intelligence.domain.workflow import WorkflowIdentity
    from invoice_intelligence.workflow.graph import build_invoice_workflow
    from invoice_intelligence.workflow.runner import InvoiceWorkflowRunner

    calls = []

    async def extract(self, state):
        calls.append("extract")
        return {"controlled_text_review_requested": controlled}

    monkeypatch.setattr(InvoiceWorkflowNodes, "prepare_document", lambda self, s, config: {})
    monkeypatch.setattr(InvoiceWorkflowNodes, "extract_invoice", extract)
    monkeypatch.setattr(InvoiceWorkflowNodes, "retrieve_correction_context", lambda self, s: {
        "correction_context_retrieved": True, "reviewed_example_context": None,
        "correction_context": [],
    })
    monkeypatch.setattr(InvoiceWorkflowNodes, "validate_extraction", lambda self, s: {
        "status": "failed", "failure_message": "validate_extraction failed: ValueError",
    })
    graph = build_invoice_workflow(SimpleNamespace(privacy_telemetry=None), InMemorySaver())
    identity = WorkflowIdentity(run_id="run_fixture", document_id="document", thread_id="thread")
    runner = InvoiceWorkflowRunner(graph)
    assert await runner.read_progress(identity, "tenant") is None
    await graph.ainvoke({"thread_id": "thread", "document_id": "document", "run_id": "run_fixture",
                         "tenant_id": "tenant", "status": "processing",
                         "correction_context_retrieved": False}, runner._config("thread"))
    progress = await runner.read_progress(identity, "tenant")
    reason = "controlled_review" if controlled else "no_trigger"
    last_node = "extract_invoice" if controlled else "retrieve_correction_context"
    assert progress["refinement_route_reason"] == reason
    assert progress["last_finished_node"] == last_node
    assert "tenant_id" not in progress and "extraction" not in progress
    with pytest.raises(WorkflowIdentityError):
        await runner.read_progress(identity, "other-tenant")
    assert calls == ["extract"] * (2 if controlled else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "shadow", "apply"])
async def test_refinement_without_focus_never_reads_or_sends(mode):
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = mode
    service._file_storage = SimpleNamespace(read=AsyncMock())
    service._provider = SimpleNamespace(extract=AsyncMock())
    baseline = object()
    assert (
        await service.refine_baseline(
            object(),
            baseline,
            object,
            "tenant-1",
            VisionPromptContext(),
        )
        is baseline
    )
    service._file_storage.read.assert_not_awaited()
    service._provider.extract.assert_not_awaited()


@pytest.mark.asyncio
async def test_online_off_keeps_baseline_even_with_focus():
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = "off"
    baseline = object()
    assert (
        await service.refine_baseline(
            object(),
            baseline,
            object,
            "tenant-1",
            VisionPromptContext(focus_field_paths=("invoice_number",)),
        )
        is baseline
    )


async def test_recovery_cannot_fall_back_to_visual_reread():
    from invoice_intelligence.application.errors import ResourceConflictError
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from tests.test_validation_evidence_recovery import evidence_fixture

    h = evidence_fixture()
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = "shadow"
    service._pattern_matching_service = None
    service._correction_scope_resolver = SimpleNamespace(current_facts=Mock(return_value=object()))
    service._ocr_comparison_service = object()
    service._field_semantic_catalog = SimpleNamespace(prompt_catalog=AsyncMock(return_value=None))
    service._file_storage = SimpleNamespace(read=AsyncMock())
    with isolated_binding_scope(
        {
            "tenant_id": "tenant",
            "purpose": "accuracy_validation",
            "validation_recovery": {"reuse_baseline": True},
        }
    ):
        with pytest.raises(ResourceConflictError):
            await service.refine_baseline(
                object(),
                h.baseline,
                InvoiceExtraction,
                "tenant",
                VisionPromptContext(focus_field_paths=("invoice_number",)),
            )
    service._file_storage.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_first_stage_saves_baseline_without_vision_or_ocr_calls():
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from tests.test_validation_evidence_recovery import evidence_fixture

    h = evidence_fixture()
    bindings = SimpleNamespace(
        verify_current=AsyncMock(),
        load_recovery_baseline=AsyncMock(return_value=h.stage["extraction"]),
        save_stage=AsyncMock(return_value={"stage": "baseline"}),
    )
    service = SimpleNamespace(extract=AsyncMock(), refine_baseline=AsyncMock())
    nodes = InvoiceWorkflowNodes(
        SimpleNamespace(
            extraction_codec=h.codec,
            output_schema=InvoiceExtraction,
            extraction_service=service,
            isolated_bindings=bindings,
        )
    )
    state = {
        "extraction": None,
        "correction_context_retrieved": False,
        "correction_context": [],
        "reviewed_example_context": None,
        "tenant_id": "tenant",
        "document_id": "current",
        "run_id": "new-run",
        "storage_uri": "memory://current",
        "mime_type": "image/png",
        "checksum": "d" * 64,
    }
    result = await nodes.extract_invoice(state)
    assert h.codec.load(result["extraction"], InvoiceExtraction).invoice == h.baseline.invoice
    service.extract.assert_not_awaited()
    service.refine_baseline.assert_not_awaited()
    assert bindings.save_stage.await_args.args[3] == "baseline"


@pytest.mark.asyncio
async def test_business_matching_context_excludes_already_accepted_fields():
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from tests.test_field_pattern_matching import fixture

    _, document, baseline, reviewed, _, _, _ = fixture()
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = "shadow"
    service._correction_scope_resolver = SimpleNamespace(current_facts=Mock(return_value=object()))
    service._ocr_comparison_service = object()
    service._field_semantic_catalog = SimpleNamespace(prompt_catalog=AsyncMock(return_value=None))
    service._pattern_matching_service = object()
    service.match_baseline_patterns = AsyncMock(return_value=baseline)
    await service.refine_baseline(
        document,
        baseline,
        InvoiceExtraction,
        "tenant",
        VisionPromptContext(reviewed_examples=reviewed, focus_field_paths=("buyer_name",)),
    )
    filtered = service.match_baseline_patterns.await_args.args[3]
    assert not filtered.has_examples


@pytest.mark.asyncio
async def test_released_business_evidence_failure_keeps_baseline_without_enhancement():
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from tests.test_field_pattern_matching import fixture

    _, _, baseline, _, _, _, _ = fixture()
    payload = {"synthetic": "baseline"}
    codec = SimpleNamespace(dump=Mock(return_value=payload))
    service = SimpleNamespace(extract=AsyncMock(return_value=baseline), refine_baseline=AsyncMock())
    bindings = SimpleNamespace(
        verify_current=AsyncMock(), save_stage=AsyncMock(side_effect=OSError())
    )
    nodes = InvoiceWorkflowNodes(
        SimpleNamespace(
            extraction_codec=codec,
            output_schema=InvoiceExtraction,
            extraction_service=service,
            isolated_bindings=bindings,
        )
    )
    state = {
        "extraction": None,
        "correction_context_retrieved": False,
        "correction_context": [],
        "reviewed_example_context": None,
        "tenant_id": "tenant",
        "document_id": "current",
        "run_id": "new-run",
        "storage_uri": "memory://current",
        "mime_type": "image/png",
        "checksum": "b" * 64,
    }
    with isolated_binding_scope({"tenant_id": "tenant", "purpose": "released_memory"}):
        outcome = await nodes.extract_invoice(state)
    assert outcome == {"extraction": payload, "memory_evidence_unavailable": True}
    service.extract.assert_awaited_once()
    service.refine_baseline.assert_not_awaited()


@pytest.mark.asyncio
async def test_retrieved_context_reuses_baseline_instead_of_full_extraction():
    baseline = object()
    payload = {"synthetic": "baseline"}
    codec = SimpleNamespace(load=Mock(return_value=baseline), dump=Mock(return_value=payload))
    service = SimpleNamespace(
        extract=AsyncMock(),
        refine_baseline=AsyncMock(return_value=baseline),
    )
    nodes = InvoiceWorkflowNodes(
        SimpleNamespace(
            extraction_codec=codec,
            output_schema=object,
            extraction_service=service,
        )
    )
    state = {
        "extraction": payload,
        "correction_context_retrieved": True,
        "correction_context": [],
        "reviewed_example_context": None,
        "tenant_id": "tenant-1",
        "document_id": "synthetic-document",
        "run_id": "synthetic-run",
        "storage_uri": "local://synthetic",
        "mime_type": "image/png",
        "checksum": "a" * 64,
    }
    assert await nodes.extract_invoice(state) == {"extraction": payload}
    service.extract.assert_not_awaited()
    service.refine_baseline.assert_awaited_once()
    assert service.refine_baseline.await_args.kwargs["baseline"] is baseline


@pytest.mark.asyncio
@pytest.mark.parametrize("has_reviewed_context", [False, True])
async def test_fixed_refinement_restores_raw_scope_from_controlled_baseline(has_reviewed_context):
    from dataclasses import replace

    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )
    from invoice_intelligence.domain.workflow import ValidationRoute
    from invoice_intelligence.workflow.state import reviewed_example_context_to_state
    from tests.test_field_pattern_matching import fixture

    _, _, original, reviewed, _, _, _ = fixture()
    original = replace(
        original,
        field_binding_evidence=tuple(
            replace(
                link,
                binding_decision=SimpleNamespace(
                    requires_review=True,
                    evidence_id=link.evidence_id,
                    selected_canonical_field_path=None,
                ),
            )
            for link in original.field_binding_evidence
        ),
    )
    compact = replace(original, raw_ocr_observations=())
    payload = {"synthetic": "compact"}
    saved = {"synthetic": "controlled"}
    codec = SimpleNamespace(
        load=Mock(side_effect=[compact, original]), dump=Mock(return_value=payload)
    )
    bindings = SimpleNamespace(
        verify_current=AsyncMock(),
        load_stage=AsyncMock(return_value=saved),
        save_stage=AsyncMock(return_value=None),
    )
    service = SimpleNamespace(extract=AsyncMock(), refine_baseline=AsyncMock(return_value=original))
    validator = SimpleNamespace(
        validate=Mock(
            return_value=SimpleNamespace(
                field_decisions=(
                    SimpleNamespace(field_path="invoice_number", route=ValidationRoute.ACCEPTED),
                )
            )
        )
    )
    nodes = InvoiceWorkflowNodes(
        SimpleNamespace(
            extraction_codec=codec,
            output_schema=object,
            extraction_service=service,
            isolated_bindings=bindings,
            extraction_validator=validator,
        )
    )
    state = {
        "extraction": payload,
        "correction_context_retrieved": True,
        "correction_context": [],
        "reviewed_example_context": (
            reviewed_example_context_to_state(reviewed) if has_reviewed_context else None
        ),
        "tenant_id": "tenant",
        "document_id": "current",
        "run_id": "new-run",
        "storage_uri": "memory://current",
        "mime_type": "image/png",
        "checksum": "b" * 64,
    }
    with isolated_binding_scope({"tenant_id": "tenant"}):
        assert await nodes.extract_invoice(state) == {"extraction": payload}
    service.extract.assert_not_awaited()
    assert (
        service.refine_baseline.await_args.kwargs["baseline"].raw_ocr_observations
        == original.raw_ocr_observations
    )
    bindings.load_stage.assert_awaited_once_with("tenant", "current", "new-run", "baseline")
    if has_reviewed_context:
        assert (
            validator.validate.call_args.args[0].raw_ocr_observations
            == original.raw_ocr_observations
        )
        assert service.refine_baseline.await_args.kwargs["context"].focus_field_paths == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ValueError("synthetic-contract"), TimeoutError()])
@pytest.mark.parametrize("mode", ["shadow", "apply"])
async def test_optional_pattern_failure_keeps_baseline_with_mode_specific_routing(failure, mode):
    from dataclasses import replace

    from invoice_intelligence.application.services.extraction_validation import (
        EvidenceBasedExtractionValidator,
        ValidationPolicy,
        ValidationThresholds,
    )
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from invoice_intelligence.domain.workflow import ValidationRoute
    from invoice_intelligence.infrastructure.serialization.pydantic import (
        PydanticInvoiceSchemaInspector,
    )
    from tests.test_field_pattern_matching import fixture

    _, document, baseline, context, _, _, _ = fixture()
    baseline = replace(
        baseline,
        invoice=InvoiceExtraction.model_validate(
            {path: None for path in InvoiceExtraction.model_fields}
        ),
    )
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = mode
    service._online_reread_gate_passed = AsyncMock(return_value=True)
    service._pattern_apply_gate_passed = AsyncMock(return_value=True)
    service._correction_scope_resolver = SimpleNamespace(current_facts=Mock(return_value=object()))
    service._ocr_comparison_service = object()
    service._field_semantic_catalog = SimpleNamespace(prompt_catalog=AsyncMock(return_value=None))
    service._pattern_matching_service = object()
    service.match_baseline_patterns = AsyncMock(side_effect=failure)
    service._file_storage = SimpleNamespace(read=AsyncMock())
    service._provider = SimpleNamespace(extract=AsyncMock())
    result = await service.refine_baseline(
        document,
        baseline,
        InvoiceExtraction,
        "tenant",
        VisionPromptContext(reviewed_examples=context, focus_field_paths=("invoice_number",)),
    )
    assert result.invoice is baseline.invoice and result.field_evidence == baseline.field_evidence
    assert result.ocr_comparisons == baseline.ocr_comparisons
    code = (
        "field_pattern.shadow_matching_unavailable"
        if mode == "shadow"
        else "field_pattern.matching_unavailable"
    )
    assert result.anomalies[-1].code == code
    validator = EvidenceBasedExtractionValidator(
        ValidationPolicy(ValidationThresholds(), {}),
        PydanticInvoiceSchemaInspector(),
    )
    outcome = validator.validate(result)
    assert all(item.route is ValidationRoute.REVIEW_REQUIRED for item in outcome.field_decisions)
    assert outcome.route is ValidationRoute.REVIEW_REQUIRED
    if mode == "shadow":
        assert outcome == validator.validate(baseline)
    else:
        focused_decision = next(
            item for item in outcome.field_decisions if item.field_path == "invoice_number"
        )
        assert any(
            signal.rule == "provider_anomaly.field_pattern.matching_unavailable"
            and signal.failure_route is ValidationRoute.REVIEW_REQUIRED
            for signal in focused_decision.signals
        )
        assert not any(item.field_path is None for item in outcome.field_decisions)
    service.match_baseline_patterns.assert_awaited_once()
    service._file_storage.read.assert_not_awaited()
    service._provider.extract.assert_not_awaited()


@pytest.mark.asyncio
async def test_strict_pattern_matching_failure_is_not_shadow_downgraded():
    from tests.test_field_pattern_matching import fixture

    _, document, baseline, context, _, _, _ = fixture()
    service = object.__new__(VisionExtractionService)
    service._targeted_reread_mode = "shadow"
    service._pattern_matching_service = SimpleNamespace(
        apply=AsyncMock(side_effect=ValueError("synthetic-contract")),
    )
    with pytest.raises(ValueError, match="synthetic-contract"):
        await service.match_baseline_patterns(document, baseline, "tenant", context)
