from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_reviewed_source_validation import fixture

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.memory import MemoryRecoveryStatus
from invoice_intelligence.application.services.memory_admission import MemoryAdmissionService
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    FieldEvidence,
    Readability,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


def scenario():
    _, example, _, _, _, _, _ = fixture()
    example = replace(
        example,
        evidence_reference=replace(
            example.evidence_reference,
            evidence_source="human_correction",
            validation_signals=("review_revision_requires_human_admission",),
        ),
    )
    invoice = InvoiceExtraction.model_validate(
        {
            **dict.fromkeys(InvoiceExtraction.model_fields),
            example.field_path: example.reviewed_value,
        }
    )
    evidence = FieldEvidence(
        example.field_path,
        EvidenceSource.VISUAL,
        1,
        (str(example.reviewed_value),),
        Readability.READABLE,
        (),
    )
    original = ExtractionResult(invoice, (evidence,), ())
    baseline = replace(
        original, field_evidence=(replace(evidence, source=EvidenceSource.HUMAN_CORRECTION),)
    )
    codec = PydanticExtractionStateCodec()
    now = datetime.now(UTC)
    document = SimpleNamespace(document_id=example.document_id, checksum="a" * 64)
    identity = SimpleNamespace(run_id=example.run_id, document_id=example.document_id)
    first = SimpleNamespace(
        recovery_id="original",
        tenant_id=example.tenant_id,
        identity=identity,
        document=document,
        created_at=now - timedelta(minutes=1),
        status=MemoryRecoveryStatus.COMPLETED,
        example_ids=(),
        review=SimpleNamespace(review_revision_id=None),
        original_result_payload=codec.dump(original),
    )
    latest = SimpleNamespace(
        recovery_id="revision",
        tenant_id=example.tenant_id,
        identity=identity,
        document=document,
        created_at=now,
        status=MemoryRecoveryStatus.COMPLETED,
        example_ids=(example.example_id,),
        review=SimpleNamespace(
            review_revision_id="revision", fields=(SimpleNamespace(field_path=example.field_path),)
        ),
        original_result_payload=codec.dump(baseline),
        reviewed_result_payload=codec.dump(baseline),
    )
    service = object.__new__(MemoryAdmissionService)
    service._recoveries = SimpleNamespace(
        list_run_review_recoveries=AsyncMock(return_value=(latest, first))
    )
    service._extraction_codec, service._output_schema = codec, InvoiceExtraction
    return service, example, document, original, baseline, first, latest


@pytest.mark.asyncio
async def test_revised_quality_reads_original_visual_without_rewriting_example():
    service, example, doc, _, baseline, first, _ = scenario()
    quality, source, current = await service._revision_quality_inputs(
        example, doc, baseline, baseline
    )
    service._recoveries.list_run_review_recoveries.assert_awaited_once_with(
        example.tenant_id, example.run_id, example.document_id
    )
    assert quality.evidence_reference.evidence_source == "visual"
    assert quality.evidence_reference.page_number == 1
    assert source.field_evidence[0].source is EvidenceSource.VISUAL
    assert current.field_evidence[0].source is EvidenceSource.HUMAN_CORRECTION
    assert example.evidence_reference.evidence_source == "human_correction"
    assert any(first.recovery_id in s for s in quality.evidence_reference.validation_signals)
    assert quality.evidence_reference.ambiguous == example.evidence_reference.ambiguous


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tenant", "checksum", "run", "value", "member"])
async def test_revised_quality_rejects_stale_or_cross_scope_chain(failure):
    service, example, doc, _, baseline, _, latest = scenario()
    if failure == "tenant":
        latest.tenant_id = "other"
    elif failure == "checksum":
        latest.document = SimpleNamespace(document_id=doc.document_id, checksum="b" * 64)
    elif failure == "run":
        latest.identity = SimpleNamespace(run_id="other", document_id=example.document_id)
    elif failure == "value":
        latest.reviewed_result_payload["invoice"][example.field_path] = "OTHER"
    else:
        latest.example_ids = ()
    with pytest.raises(ResourceConflictError):
        await service._revision_quality_inputs(example, doc, baseline, baseline)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_foreign_original_visual_is_not_fabricated(missing):
    service, example, doc, _, baseline, first, _ = scenario()
    if missing:
        first.original_result_payload = service._extraction_codec.dump(baseline)
    else:
        first.document = SimpleNamespace(document_id=doc.document_id, checksum="b" * 64)
    quality, _, _ = await service._revision_quality_inputs(example, doc, baseline, baseline)
    assert quality.evidence_reference.evidence_source == "human_correction"
