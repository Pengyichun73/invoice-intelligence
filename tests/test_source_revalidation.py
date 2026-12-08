"""独立重评分保留旧来源、准入事实与硬冲突。"""

import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError, ServiceUnavailableError
from invoice_intelligence.application.services.source_evidence_resolution import (
    source_snapshot_checksum,
)
from invoice_intelligence.application.services.source_revalidation import SourceRevalidationService
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.extraction import ExtractionResult, RawOCRObservation
from invoice_intelligence.domain.governance import TrustedTenantContext


def fixture():
    example = SimpleNamespace(
        tenant_id="tenant",
        example_id="case",
        run_id="run",
        document_id="doc",
        document_type="InvoiceExtraction",
        schema_version="5.0.0",
        field_path="invoice_number",
        fingerprint="fingerprint",
        is_reviewed=True,
        is_valid=True,
        reviewed_value="SYNTHETIC",
    )
    example.created_at = datetime.now(UTC)
    payload = dict(
        invoice={"invoice_number": "SYNTHETIC"},
        field_binding_evidence=[],
        raw_ocr_observations=[{"synthetic": True}],
        ocr_comparisons=[dict(canonical_field_path="invoice_number", outcome="conflicting")],
    )
    queries = SimpleNamespace(
        get_result=AsyncMock(return_value=SimpleNamespace(document_id="doc", payload=payload)),
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(value="completed"),
                identity=SimpleNamespace(document_id="doc"),
            )
        ),
    )
    documents = SimpleNamespace(
        get_document=AsyncMock(
            return_value=SimpleNamespace(
                checksum="a" * 64, storage_uri="memory://original", storage_status="available"
            )
        )
    )
    admissions = SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(status=MemoryAdmissionStatus.APPROVED, revision=2)
        )
    )
    catalog = SimpleNamespace(
        list_definitions=AsyncMock(
            return_value=[
                SimpleNamespace(is_valid=True, catalog_version=SimpleNamespace(value="catalog"))
                for _ in range(18)
            ]
        )
    )
    projections = SimpleNamespace(
        get_active_version=AsyncMock(
            return_value=SimpleNamespace(
                ready_for_activation=True,
                catalog_version=SimpleNamespace(value="catalog"),
                index_version=SimpleNamespace(value="semantics"),
            )
        )
    )
    artifacts = SimpleNamespace(
        load_source_revalidation=AsyncMock(return_value=None),
        load_saved_ocr=AsyncMock(return_value=((), ())),
        store_source_revalidation=AsyncMock(),
        verify_original_content=AsyncMock(return_value=True),
    )
    binding = SimpleNamespace(_policy=SimpleNamespace(version="scored-labels"), bind=AsyncMock())
    comparison = SimpleNamespace(_policy=SimpleNamespace(version="comparison"), compare=AsyncMock())
    baseline = ExtractionResult(
        None,
        (),
        (),
        raw_ocr_observations=(
            RawOCRObservation(
                "ocr", "mock", "1", "1", 1, "SYNTHETIC", "SYNTHETIC", (10, 10, 100, 30), 0.9
            ),
        ),
    )
    codec = SimpleNamespace(
        load=Mock(return_value=baseline), dump=Mock(return_value={**payload, "ocr_comparisons": []})
    )
    service = SourceRevalidationService(
        queries,
        documents,
        admissions,
        artifacts,
        catalog,
        projections,
        binding,
        comparison,
        codec,
        object,
        local_providers=True,
    )
    comparison.compare.return_value = baseline
    stored = {}

    async def save(tenant, doc, key, evidence):
        stored[key] = copy.deepcopy(evidence)

    artifacts.store_source_revalidation.side_effect = save
    artifacts.load_source_revalidation.side_effect = lambda tenant, doc, key: stored.get(key)
    context = TrustedTenantContext("tenant", "reviewer", frozenset())
    request = dict(
        expected_revision=2,
        document_checksum="a" * 64,
        source_snapshot_checksum=source_snapshot_checksum([]),
    )
    return service, example, context, request, payload, stored


@pytest.mark.asyncio
async def test_revalidation_is_independent_idempotent_and_preserves_real_conflict():
    service, example, context, request, payload, stored = fixture()
    before = copy.deepcopy(payload)
    first = await service.revalidate(context, example, **request)
    second = await service.revalidate(context, example, **request)
    assert first == second
    assert payload == before
    assert first["result"]["ocr_comparisons"] == before["ocr_comparisons"]
    assert len(stored) == 1
    service._comparison.compare.assert_awaited_once()
    budget = service._comparison.compare.call_args.kwargs["label_matching_budget"]
    assert budget._limit == 0
    assert service._admissions.get.return_value.status is MemoryAdmissionStatus.APPROVED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["revision", "checksum", "snapshot", "index", "admission", "remote", "ocr"]
)
async def test_invalid_scope_does_not_store_or_override(change):
    service, example, context, request, _, stored = fixture()
    if change == "revision":
        request["expected_revision"] = 1
    if change == "checksum":
        request["document_checksum"] = "b" * 64
    if change == "snapshot":
        request["source_snapshot_checksum"] = "b" * 64
    if change == "index":
        service._projections.get_active_version.return_value.catalog_version.value = "other"
    if change == "admission":
        service._admissions.get.return_value.status = MemoryAdmissionStatus.REJECTED
    if change == "remote":
        service._local_providers = False
    if change == "ocr":
        service._codec.load.return_value = ExtractionResult(None, (), ())
    with pytest.raises((ResourceConflictError, ServiceUnavailableError)):
        await service.revalidate(context, example, **request)
    assert not stored


@pytest.mark.asyncio
async def test_invalidated_active_index_has_specific_blocker_without_replay():
    service, example, context, request, _, stored = fixture()
    service._projections.get_active_version.return_value = None
    with pytest.raises(ResourceConflictError, match="active semantic index unavailable"):
        await service.revalidate(context, example, **request)
    assert not stored
    service._binding.bind.assert_not_awaited()


@pytest.mark.asyncio
async def test_quarantined_precheck_is_idempotent_and_never_loads_as_formal_qualification():
    service, example, context, request, payload, stored = fixture()
    admission = service._admissions.get.return_value
    admission.status = MemoryAdmissionStatus.QUARANTINED
    admission.attempt_count = 5
    admission.last_error_code = "retry_exhausted.admission_remains_pending"
    before = copy.deepcopy(vars(admission))
    first = await service.revalidate(context, example, **request)
    assert first == await service.revalidate(context, example, **request)
    assert first["scope"]["purpose"] == "admission_source_precheck"
    assert await service.load(example) is None
    assert await service.load_precheck(example) == first
    assert vars(admission) == before
    admission.status = MemoryAdmissionStatus.APPROVED
    assert await service.load(example) is None
    assert await service.load_precheck(example) is None


@pytest.mark.asyncio
async def test_stale_ocr_without_value_source_is_regenerated_by_saved_observation_identity():
    from dataclasses import replace

    from invoice_intelligence.application.services.multi_source_ocr_comparison import (
        ocr_binding_evidence_id,
    )

    service, example, context, request, _, _ = fixture()
    baseline = service._codec.load.return_value
    stale = SimpleNamespace(
        evidence_id=ocr_binding_evidence_id(example.document_id, baseline.raw_ocr_observations[0]),
        current_value_source=None,
    )
    service._codec.load.return_value = replace(baseline, field_binding_evidence=(stale,))
    await service.revalidate(context, example, **request)
    assert service._comparison.compare.await_args.kwargs["result"].field_binding_evidence == ()
    service._binding.bind.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_catalog_does_not_reuse_old_qualification():
    service, example, context, request, _, _ = fixture()
    await service.revalidate(context, example, **request)
    for d in service._catalog.list_definitions.return_value:
        d.catalog_version.value = "new-catalog"
    service._projections.get_active_version.return_value.catalog_version.value = "new-catalog"
    assert await service.load(example) is None


@pytest.mark.asyncio
async def test_concurrent_revision_change_rejects_registration():
    service, example, context, request, _, stored = fixture()

    async def compare(**kwargs):
        service._admissions.get.return_value.revision += 1
        return service._codec.load.return_value

    service._comparison.compare.side_effect = compare
    with pytest.raises(ResourceConflictError, match="snapshot changed"):
        await service.revalidate(context, example, **request)
    assert not stored


@pytest.mark.asyncio
async def test_saved_revalidation_never_replaces_a_business_value():
    service, example, context, request, _, stored = fixture()
    await service.revalidate(context, example, **request)
    next(iter(stored.values()))["result"]["invoice"] = {"invoice_number": "forged"}
    with pytest.raises(ResourceConflictError, match="cannot change"):
        await service.load(example)


@pytest.mark.asyncio
async def test_policy_or_catalog_content_change_invalidates_saved_revalidation():
    service, example, context, request, _, _ = fixture()
    await service.revalidate(context, example, **request)
    service._catalog.list_definitions.return_value[0].approved_alias = "new-alias"
    assert await service.load(example) is None


def test_request_cannot_supply_tenant_actor_catalog_or_scores():
    from pydantic import ValidationError

    from invoice_intelligence.api.schemas.memory import SourceRevalidationRequest

    for name in ("tenant_id", "actor_id", "catalog_version", "score", "result"):
        with pytest.raises(ValidationError):
            SourceRevalidationRequest(
                expected_revision=2,
                document_checksum="a" * 64,
                source_snapshot_checksum="b" * 64,
                **{name: "forged"},
            )


@pytest.mark.asyncio
async def test_publication_preview_is_locked_idempotent_and_never_loaded_as_active():
    service, example, context, _, payload, stored = fixture()
    before = copy.deepcopy(payload)
    service._preview_verifier = AsyncMock(return_value="c" * 64)
    service._projections.get_version = AsyncMock(
        return_value=SimpleNamespace(
            ready_for_activation=True,
            catalog_version=SimpleNamespace(value="draft"),
            index_version=SimpleNamespace(value="draft-semantics"),
        )
    )
    active_definitions = service._catalog.list_definitions.return_value
    draft_definitions = [
        SimpleNamespace(is_valid=True, catalog_version=SimpleNamespace(value="draft"))
        for _ in range(18)
    ]
    service._catalog.list_definitions.side_effect = lambda *args, **kwargs: (
        draft_definitions if kwargs.get("catalog_version") else active_definitions
    )
    pins = dict(
        tenant_id="tenant",
        schema_version="5.0.0",
        catalog_version="draft",
        semantic_index_version="draft-semantics",
        semantic_checksum="c" * 64,
    )
    first = await service.preview_publication(context, example, pins)
    assert await service.preview_publication(context, example, pins) == first
    assert first["scope"]["purpose"] == "publication_preflight"
    assert await service.load(example) is None
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )

    with isolated_binding_scope(pins):
        assert await service.load(example) == first
        service._projections.get_version.return_value.is_active = True
        service._projections.get_version.return_value.activated_at = datetime.now(UTC)
        assert await service.load(example) == first
    assert payload == before
    assert len(stored) == 1
    service._comparison.compare.assert_awaited_once()
    other = copy.copy(example)
    other.example_id = "other-case"
    other.field_path = "invoice_date"
    service._final_gate = lambda result, path: path == "invoice_number"
    second_case = await service.preview_publication(context, other, pins)
    assert second_case["final_field_gate"] == {"field_path": "invoice_date", "passed": False}
    assert len(stored) == 2
    service._comparison.compare.assert_awaited_once()
    payload["anomalies"] = []
    await service.preview_publication(context, other, pins)
    assert service._comparison.compare.await_count == 2
    service._preview_verifier.return_value = "d" * 64
    with pytest.raises(ResourceConflictError, match="index changed"):
        await service.preview_publication(context, example, pins)


@pytest.mark.asyncio
async def test_publication_preview_rejects_other_tenant_and_missing_verifier():
    service, example, context, _, _, stored = fixture()
    pins = dict(
        tenant_id="other",
        schema_version="5.0.0",
        catalog_version="draft",
        semantic_index_version="draft-semantics",
        semantic_checksum="c" * 64,
    )
    with pytest.raises(ResourceConflictError, match="binding invalid"):
        await service.preview_publication(context, example, pins)
    assert not stored


@pytest.mark.asyncio
async def test_reviewed_result_restores_saved_ocr_without_new_recognition():
    from invoice_intelligence.domain.extraction import RawOCRObservation

    service, example, context, request, payload, stored = fixture()
    payload["raw_ocr_observations"] = []
    service._codec.load.return_value = ExtractionResult(None, (), ())
    observation = RawOCRObservation(
        "ocr", "stub", "1", "1", 1, "SYNTHETIC", "SYNTHETIC", (1, 1, 20, 10), 0.9, "scope"
    )
    service._artifacts.load_saved_ocr.return_value = (
        (observation,),
        ({"object_id": "saved-ocr", "checksum": "f" * 64},),
    )
    saved = await service.revalidate(context, example, **request)
    assert saved["scope"]["saved_ocr_checksum"]
    assert service._comparison.compare.call_args.kwargs["raw_results"][0].observations == (
        observation,
    )
    assert len(stored) == 1
    service._artifacts.load_saved_ocr.return_value = (
        (observation,),
        ({"object_id": "saved-ocr", "checksum": "e" * 64},),
    )
    assert await service.load(example) is None


@pytest.mark.asyncio
async def test_recomputation_cannot_save_changed_current_values():
    service, example, context, request, _, stored = fixture()
    service._codec.dump.return_value["invoice"] = {"invoice_number": "FORGED"}
    with pytest.raises(ResourceConflictError, match="cannot change"):
        await service.revalidate(context, example, **request)
    assert not stored


@pytest.mark.asyncio
@pytest.mark.parametrize("same_day", [True, False])
async def test_calendar_day_read_view_preserves_original_datetime_representation(same_day):
    service, example, context, request, payload, stored = fixture()
    payload["invoice"]["bookkeeping_datetime"] = "2026-08-10T12:34:56"
    changed = copy.deepcopy(payload)
    changed["invoice"]["bookkeeping_datetime"] = "2026-08-10" if same_day else "2026-08-11"
    service._codec.dump.return_value = changed
    if not same_day:
        with pytest.raises(ResourceConflictError, match="cannot change"):
            await service.revalidate(context, example, **request)
        assert not stored
        return
    saved = await service.revalidate(context, example, **request)
    assert saved["result"]["invoice"] == payload["invoice"]
    assert saved["result"]["invoice"]["bookkeeping_datetime"] == "2026-08-10T12:34:56"


def test_policy_digest_is_stable_across_process_hash_seeds():
    import os
    import subprocess
    import sys

    command = (
        "from types import SimpleNamespace; "
        "from invoice_intelligence.application.services.source_revalidation "
        "import _technical_digest; "
        "print(_technical_digest(SimpleNamespace(fields=frozenset({'buyer_name','seller_name',"
        "'invoice_number','invoice_date','is_seal'}))))"
    )
    digests = [
        subprocess.check_output(
            [sys.executable, "-c", command],
            env={**os.environ, "PYTHONHASHSEED": seed},
            text=True,
        ).strip()
        for seed in ("1", "2", "3")
    ]
    assert len(set(digests)) == 1
