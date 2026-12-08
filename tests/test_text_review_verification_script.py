"""隔离验证入口的候选快照、只读字段和离线回放保护。"""

import importlib.util
import logging
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.domain.extraction import CurrentEvidenceReview
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec
from tests.test_current_evidence_review import candidate
from tests.test_field_pattern_matching import fixture

scripts = Path(__file__).parents[1] / "scripts"
spec = importlib.util.spec_from_file_location(
    "verification_script", scripts / "verify_controlled_text_review.py"
)
sys.path.insert(0, str(scripts))
try:
    verification = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verification)
finally:
    sys.path.remove(str(scripts))


def test_focus_preserves_accepted_fields_and_rejected_baseline():
    _, _, baseline, _, _, _, _ = fixture()
    gate = SimpleNamespace(
        rejected=False,
        field_decisions=(
            SimpleNamespace(field_path="invoice_number", route=SimpleNamespace(value="accepted")),
            SimpleNamespace(field_path="po_number", route=SimpleNamespace(value="review_required")),
        ),
    )
    validator = SimpleNamespace(validate=lambda _: gate)
    assert "invoice_number" not in verification.focus_paths(validator, baseline)
    assert "po_number" in verification.focus_paths(validator, baseline)
    gate.rejected = True
    assert verification.focus_paths(validator, baseline) == ()


def test_shadow_comparison_ignores_review_diagnostics_but_detects_value_change():
    _, _, baseline, _, _, _, _ = fixture()
    baseline = replace(
        baseline,
        invoice=InvoiceExtraction.model_validate(
            {path: None for path in InvoiceExtraction.model_fields}
        ),
    )
    codec = PydanticExtractionStateCodec()
    observed = replace(
        baseline,
        current_evidence_reviews=(
            CurrentEvidenceReview(
                "invoice_number",
                "selected",
                "r00",
                ("label",),
                "current_structure_support",
            ),
        ),
    )
    assert verification.shadow_facts(codec, observed) == verification.shadow_facts(codec, baseline)
    changed = replace(
        observed, invoice=baseline.invoice.model_copy(update={"invoice_number": "changed"})
    )
    assert verification.shadow_facts(codec, changed) != verification.shadow_facts(codec, baseline)


@pytest.mark.asyncio
async def test_saved_matching_replays_without_provider_and_rejects_candidate_drift():
    _, _, baseline, _, _, _, _ = fixture()
    codec = PydanticExtractionStateCodec()
    artifacts = SimpleNamespace(store_evaluation_evidence=AsyncMock())
    delegate = SimpleNamespace(apply=AsyncMock(return_value=baseline), policy_identity="test")
    capture = verification.CaptureMatcher(delegate, artifacts, codec, "tenant", "doc", "job")
    candidates = (candidate(),)
    first = await capture.apply(review_candidates=candidates)
    artifacts.store_evaluation_evidence.assert_awaited_once()
    replay = verification.CaptureMatcher(
        delegate, artifacts, codec, "tenant", "doc", "job", frozen=capture.payload
    )
    assert codec.dump(await replay.apply(review_candidates=candidates)) == codec.dump(first)
    delegate.apply.assert_awaited_once()
    with pytest.raises(ValueError, match="snapshot changed"):
        await replay.apply(review_candidates=(replace(candidates[0], candidate_id="changed"),))
    delegate.apply.assert_awaited_once()


@pytest.mark.asyncio
async def test_isolated_visual_stage_disables_ocr_artifacts_and_label_calls():
    _, document, baseline, _, _, _, _ = fixture()

    async def execute(**kwargs):
        return await kwargs["execute"]()

    service = SimpleNamespace(
        extract=AsyncMock(return_value=baseline),
        _controlled_text_review=SimpleNamespace(execute=AsyncMock(side_effect=execute)),
        _raw_ocr_providers=(object(),),
        _ocr_provider=object(),
    )
    container = SimpleNamespace(
        vision_extraction_service=service,
        model_call_recorder=SimpleNamespace(bind=lambda *_: nullcontext()),
    )
    baseline = replace(
        baseline,
        invoice=InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields)),
    )
    service.extract.return_value = baseline
    from unittest.mock import patch

    with patch.object(verification, "runtime_fingerprint", return_value={"synthetic": "fixed"}):
        result = await verification.fresh_visual_baseline(
            container, "tenant", document, "isolated-id", baseline, {"tenant_id": "tenant"}
        )
    assert result == baseline
    call = service.extract.await_args.kwargs
    assert call["include_ocr"] is False and call["persist_artifacts"] is False
    assert call["targeted_reread_mode"] == "off"
    assert service._raw_ocr_providers  # 原业务实例未被隔离副本改写。
    claim = service._controlled_text_review.execute.await_args.kwargs
    assert claim["run_id"] == "isolated-id-vision"


@pytest.mark.asyncio
async def test_structured_response_saved_before_reference_validation_without_prompt():
    parsed = SimpleNamespace(model_dump=lambda **_: {"selections": [{"candidate_id": "r99"}]})
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])
    delegate = SimpleNamespace(parse_chat=AsyncMock(return_value=response))
    artifacts = SimpleNamespace(store_evaluation_evidence=AsyncMock())
    recorder = verification.StructuredResponseRecorder(delegate, artifacts, "tenant", "doc", "job")
    assert (
        await recorder.parse_chat(
            messages=(
                {"role": "user", "content": '{"current_evidence": [], "private": "not_saved"}'},
            )
        )
        is response
    )
    payload = artifacts.store_evaluation_evidence.call_args.kwargs["payload"]
    assert payload["structured_output"]["selections"][0]["candidate_id"] == "r99"
    assert "private" not in payload
    delegate.parse_chat.assert_awaited_once()


def test_reference_diagnostics_capture_fixed_codes_only():
    handler = verification.ReferenceDiagnostics()
    record = logging.LogRecord(
        "matcher", logging.WARNING, "file", 1, "field_pattern_output_rejected", (), None
    )
    record.reference_error_code = "unknown_evidence"
    record.private_text = "must_not_be_saved"
    handler.emit(record)
    assert handler.events[0]["reference_error_code"] == "unknown_evidence"
    assert "private_text" not in handler.events[0]


def test_policy_snapshot_ignores_only_set_order_not_membership():
    from invoice_intelligence.application.services.multi_source_ocr_comparison import (
        OCRComparisonRiskLevel,
    )

    values = frozenset({OCRComparisonRiskLevel.HIGH, OCRComparisonRiskLevel.CRITICAL})
    current = {"risk": values, "version": "fixed"}
    saved = {
        "risk": "frozenset({" + ", ".join(repr(v) for v in reversed(sorted(values))) + "})",
        "version": "fixed",
    }
    assert verification.policy_matches(saved, current)
    assert verification.policy_matches(verification.stable_policy(current), current)
    assert not verification.policy_matches(saved, {**current, "version": "changed"})
    assert not verification.policy_matches(
        saved, {**current, "risk": frozenset({OCRComparisonRiskLevel.HIGH})}
    )
