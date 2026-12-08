import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_reviewed_source_artifacts import memory_service
from test_reviewed_source_validation import fixture

from invoice_intelligence.application.errors import (
    BadRequestError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.services.current_layout import reference, scope
from invoice_intelligence.application.services.example_index_projection import (
    ExampleIndexProjectionService,
)
from invoice_intelligence.application.services.source_evidence_revision import (
    SourceEvidenceRevisionService,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import TrustedTenantContext


def revision_fixture():
    provider, example, link, recovery, admission, artifacts, validator = fixture()
    recovery.review = replace(recovery.review, field_bindings=())
    link["human_association_confirmed"] = False
    selected = artifacts.load_saved_ocr.return_value[0][1]
    link["review_ocr_boxes"] = [
        {
            "reference_id": reference(selected),
            "text": selected.observed_text,
            "bounding_box": list(selected.bounding_box),
            "source_scope": scope(selected),
        }
    ]
    definition = next(
        d
        for d in provider._catalog.list_definitions.return_value
        if d.canonical_field_path == example.field_path
    )
    provider._catalog.get_definition = AsyncMock(return_value=definition)
    stored, records, contents = memory_service()
    artifacts.store_source_evidence_revision = stored.store_source_evidence_revision
    artifacts.load_latest_source_evidence_revision = stored.load_latest_source_evidence_revision
    artifacts.verify_original_content = AsyncMock(return_value=True)
    provider._documents.get_document.return_value.storage_uri = "memory://original"
    service = SourceEvidenceRevisionService(
        provider._queries,
        provider._documents,
        validator._admissions,
        artifacts,
        validator,
        provider,
    )
    context = TrustedTenantContext(example.tenant_id, "governor", frozenset())
    request = {
        "expected_revision": admission.revision,
        "document_checksum": "a" * 64,
        "evidence_id": link["evidence_id"],
        "ocr_reference": reference(selected),
        "reason": "确认当前原件标签值关联",
    }
    return service, context, example, link, recovery, artifacts, request, records, contents


@pytest.mark.asyncio
async def test_quarantined_source_revision_is_separate_and_never_authorizes_pattern():
    service, context, example, link, _, artifacts, request, records, _ = revision_fixture()
    stored, _, _ = memory_service()
    artifacts.store_reviewed_source_validation = stored.store_reviewed_source_validation
    artifacts.load_reviewed_source_validation = stored.load_reviewed_source_validation
    admission = service._admissions.get.return_value
    admission.status = MemoryAdmissionStatus.QUARANTINED
    admission.attempt_count = 5
    before = copy.deepcopy(vars(admission))
    summary = await service.summarize(context, example)
    assert summary.status == "needs_source_revision"
    assert summary.admission_gate["stage"] == "pre_admission"
    first = await service.revise(context, example, **request)
    assert first.status == "precheck_passed", first.reason_codes
    assert first.source_precheck["passed"] is True
    assert first == await service.revise(context, example, **request)
    assert vars(admission) == before
    assert not records
    assert await service._validator.source_revision(example) is None
    assert await service._pattern_source.resolve_pattern(example) is None
    admission.status = MemoryAdmissionStatus.APPROVED
    assert (await service.summarize(context, example)).status == "needs_source_revision"


@pytest.mark.asyncio
async def test_revalidation_persists_independent_qualification_and_detail_is_read_only():
    service, context, example, _, _, artifacts, _, _, _ = revision_fixture()
    stored, records, _ = memory_service()
    artifacts.store_reviewed_source_validation = stored.store_reviewed_source_validation
    artifacts.load_reviewed_source_validation = stored.load_reviewed_source_validation
    service._revalidation = SimpleNamespace(revalidate=AsyncMock(return_value={}))
    summary = await service.revalidate(context, example)
    assert summary.qualification_reference is not None
    count = len(records)
    refreshed = await service.summarize(context, example)
    assert (
        refreshed.qualification_reference["object_id"]
        == summary.qualification_reference["object_id"]
    )
    assert len(records) == count


@pytest.mark.asyncio
async def test_unpublished_approved_alias_displays_saved_observation_without_granting_binding():
    from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion

    service, context, example, link, _, _, _, _, _ = revision_fixture()
    link["observed_label"] = "Synthetic alternate label"
    link["candidate_field_paths"] = ["po_number"]
    link["association_candidates"] = []
    link["binding_decision"]["selected_canonical_field_path"] = None
    service._alias_candidates = SimpleNamespace(
        list_for_governance=AsyncMock(
            return_value=[
                SimpleNamespace(
                    alias_text="Synthetic alternate label",
                    revision=2,
                    candidate_id="alias",
                    promoted_catalog_version=FieldSemanticCatalogVersion("draft"),
                )
            ]
        )
    )
    result = await service.summarize(context, example)
    assert result.evidence is None
    assert result.status == "blocked"
    assert result.publication_status["state"] == "approved_not_published"
    assert any(o["observed_label"] == "Synthetic alternate label" for o in result.observations)
    assert result.revision_options["evidence_ids"] == []


@pytest.mark.asyncio
async def test_independent_revision_repairs_text_only_review_without_rewriting_facts():
    service, context, example, link, recovery, artifacts, request, records, _ = revision_fixture()
    original = copy.deepcopy(link)
    before = await service.summarize(context, example)
    assert before.status == "needs_source_revision"
    assert before.observations[0]["revision_value_references"] == [request["ocr_reference"]]
    first = await service.revise(context, example, **request)
    second = await service.revise(context, example, **request)
    assert first.status == second.status == "eligible"
    assert first.revision_reference == second.revision_reference
    assert len(records) == 1
    assert link == original
    assert link["association_verified"] is False
    assert recovery.review.field_bindings == ()
    artifacts.store_reviewed_source_validation.assert_not_awaited()


@pytest.mark.asyncio
async def test_offered_saved_ocr_box_can_be_revised_with_nonempty_unrelated_legacy_boxes():
    service, context, example, link, _, artifacts, request, records, _ = revision_fixture()
    label, _ = artifacts.load_saved_ocr.return_value[0][:2]
    link["review_ocr_boxes"] = [
        {
            "reference_id": reference(label),
            "text": label.observed_text,
            "bounding_box": list(label.bounding_box),
            "source_scope": scope(label),
        }
    ]
    original = copy.deepcopy(link)
    summary = await service.summarize(context, example)
    assert summary.observations[0]["revision_eligible"]
    assert request["ocr_reference"] in summary.observations[0]["revision_value_references"]
    result = await service.revise(
        context,
        example,
        **request,
        label_ocr_reference=reference(label),
        source_snapshot_checksum=summary.source_snapshot_checksum,
    )
    assert result.status == "eligible"
    assert len(records) == 1
    assert link == original


@pytest.mark.asyncio
async def test_saved_ocr_fallback_still_rejects_unknown_reference_without_writing():
    service, context, example, link, _, artifacts, request, records, _ = revision_fixture()
    label = artifacts.load_saved_ocr.return_value[0][0]
    link["review_ocr_boxes"] = [
        {
            "reference_id": reference(label),
            "text": label.observed_text,
            "bounding_box": list(label.bounding_box),
            "source_scope": scope(label),
        }
    ]
    request["ocr_reference"] = "not-saved-reference"
    with pytest.raises(BadRequestError, match="not part of the saved evidence"):
        await service.revise(context, example, **request)
    assert not records


@pytest.mark.asyncio
async def test_status_ocr_reads_are_reused_only_inside_one_request_and_reset_after_failure():
    service, context, example, _, _, artifacts, _, _, _ = revision_fixture()

    async def read_twice(*args, **kwargs):
        first = await service._status_saved_ocr(example)
        second = await service._status_saved_ocr(example)
        assert first is second
        raise ResourceConflictError("synthetic failure")

    service._summarize = AsyncMock(side_effect=read_twice)
    artifacts.load_saved_ocr.reset_mock()
    for _ in range(2):
        with pytest.raises(ResourceConflictError, match="synthetic failure"):
            await service.summarize_status(context, example)
    assert artifacts.load_saved_ocr.await_count == 2
    await service._status_saved_ocr(example)
    assert artifacts.load_saved_ocr.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["base", "revision", "no_binding", "duplicate", "conflict", "null"]
)
async def test_lightweight_status_matches_detail_without_building_observation_options(case):
    service, context, example, link, recovery, _, request, _, _ = revision_fixture()
    if case == "revision":
        await service.revise(context, example, **request)
    elif case == "no_binding":
        link["binding_decision"]["selected_canonical_field_path"] = None
    elif case == "duplicate":
        other = copy.deepcopy(link)
        other["evidence_id"] = "other-observation"
        service._queries.get_result.return_value.payload["field_binding_evidence"].append(other)
    elif case == "conflict":
        link["role_conflicts"] = ["seller_name"]
    elif case == "null":
        example = replace(example, reviewed_value=None, model_value=None)
    full = await service.summarize(context, example)
    service._saved_boxes_for_link = AsyncMock(wraps=service._saved_boxes_for_link)
    lightweight = await service.summarize_status(context, example)
    assert lightweight.status == full.status
    assert lightweight.source_precheck == full.source_precheck
    assert lightweight.observations == ()
    if case == "revision":
        service._saved_boxes_for_link.assert_not_awaited()


@pytest.mark.asyncio
async def test_revision_options_exclude_matching_values_without_verified_structure():
    service, context, example, link, _, _, request, _, _ = revision_fixture()
    invalid = {**link["review_ocr_boxes"][0], "reference_id": "unverified-reference"}
    link["review_ocr_boxes"].append(invalid)
    service._validator.validate = AsyncMock(
        side_effect=[
            SimpleNamespace(verified=True, reason_codes=()),
            SimpleNamespace(verified=False, reason_codes=("reviewed_source.structure_unverified",)),
        ]
    )
    eligible, reasons, references = await service._revision_assessment(
        context,
        example,
        link,
        [link],
        "a" * 64,
        {link["observed_label"]},
    )
    assert eligible
    assert reasons == ()
    assert references == (request["ocr_reference"],)


@pytest.mark.asyncio
async def test_missing_machine_target_can_be_repaired_only_with_saved_structure():
    service, context, example, link, _, _, request, records, _ = revision_fixture()
    link["binding_decision"]["selected_canonical_field_path"] = None
    link["binding_decision"]["status"] = "review_required"
    link["association_candidates"] = []
    link["candidate_field_paths"] = []
    before = copy.deepcopy(link)
    summary = await service.summarize(context, example)
    assert summary.status == "needs_source_revision"
    result = await service.revise(
        context, example, **request, source_snapshot_checksum=summary.source_snapshot_checksum
    )
    assert result.status == "eligible"
    assert result.revision_reference
    assert link == before
    assert len(records) == 1


@pytest.mark.asyncio
async def test_saved_revision_is_read_before_ambiguous_machine_source():
    service, context, example, link, _, _, request, _, _ = revision_fixture()
    link["binding_decision"]["selected_canonical_field_path"] = None
    link["binding_decision"]["status"] = "review_required"
    other = copy.deepcopy(link)
    other["evidence_id"] = "other-observation"
    service._queries.get_result.return_value.payload["field_binding_evidence"].append(other)
    summary = await service.summarize(context, example)
    assert summary.status == "needs_source_revision"
    assert len(summary.revision_options["evidence_ids"]) == 2
    result = await service.revise(
        context, example, **request, source_snapshot_checksum=summary.source_snapshot_checksum
    )
    assert result.status == "eligible"
    assert (
        await service.summarize(context, example)
    ).revision_reference == result.revision_reference


@pytest.mark.asyncio
async def test_stale_source_snapshot_preserves_facts_and_creates_no_revision():
    service, context, example, _, _, _, request, records, _ = revision_fixture()
    with pytest.raises(ResourceConflictError, match="snapshot changed"):
        await service.revise(context, example, **request, source_snapshot_checksum="0" * 64)
    assert not records


@pytest.mark.asyncio
async def test_saved_revision_is_invalidated_by_subsequent_source_change():
    service, context, example, link, _, _, request, _, _ = revision_fixture()
    assert (await service.revise(context, example, **request)).status == "eligible"
    link["role_conflicts"] = ["seller_name"]
    summary = await service.summarize(context, example)
    assert summary.status == "blocked"
    assert "reviewed_source.source_snapshot_changed" in summary.reason_codes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "stale",
        "checksum",
        "field",
        "reference",
        "value",
        "scope",
        "competing",
        "null",
        "conflict",
        "shared",
        "reason",
        "page",
    ],
)
async def test_revision_rejects_invalid_selection_and_real_conflicts(failure):
    service, context, example, link, recovery, artifacts, request, records, _ = revision_fixture()
    if failure == "stale":
        request["expected_revision"] += 1
    elif failure == "checksum":
        request["document_checksum"] = "b" * 64
    elif failure == "field":
        request["evidence_id"] = "unknown"
    elif failure == "reference":
        request["ocr_reference"] = "unknown"
    elif failure == "value":
        link["review_ocr_boxes"][0]["text"] = "DIFFERENT"
    elif failure == "scope":
        link["review_ocr_boxes"][0]["source_scope"] = "other-subinvoice"
    elif failure == "competing":
        link["association_candidates"].append(copy.deepcopy(link["association_candidates"][0]))
    elif failure == "null":
        example = replace(example, reviewed_value=None, model_value=None)
    elif failure == "conflict":
        recovery.original_result_payload["ocr_comparisons"] = [
            {
                "canonical_field_path": example.field_path,
                "conflicting_sources": ["ocr"],
            }
        ]
    elif failure == "shared":
        other = copy.deepcopy(link)
        other["evidence_id"] = "other"
        other["association_candidates"][0]["field_path"] = "batch_code"
        other["binding_decision"]["selected_canonical_field_path"] = "batch_code"
        service._queries.get_result.return_value.payload["field_binding_evidence"].append(other)
    elif failure == "reason":
        request["reason"] = "  "
    elif failure == "page":
        link["page_number"] = 2
    with pytest.raises((BadRequestError, ResourceConflictError)):
        await service.revise(context, example, **request)
    assert not records


@pytest.mark.asyncio
async def test_damaged_revision_is_blocked_and_cannot_fall_back_to_original():
    service, context, example, _, _, _, request, records, contents = revision_fixture()
    result = await service.revise(context, example, **request)
    record = records[result.revision_reference["object_id"]]
    contents[record.storage_uri] = b"damaged"
    assert (await service.summarize(context, example)).reason_codes == (
        "source.revision_unavailable_or_damaged",
    )
    with pytest.raises(ResourceConflictError):
        await service._pattern_source.resolve_pattern(example)


@pytest.mark.asyncio
async def test_legacy_validation_payload_checksum_does_not_gain_optional_revision_key():
    _, example, link, _, _, artifacts, validator = fixture()
    result = await validator.validate(
        example,
        link,
        [link],
        "a" * 64,
        {link["observed_label"]},
        lambda value: value == example.reviewed_value,
    )
    assert result.verified
    assert (
        "source_revision_reference"
        not in artifacts.store_reviewed_source_validation.await_args.args[-1]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [2, 250])
@pytest.mark.parametrize("replay", [False, True])
async def test_preflight_only_schedules_valid_sources_and_keeps_exclusions_out_of_projection(
    total,
    replay,
):
    service, _, example, *_ = revision_fixture()
    other = replace(example, example_id="excluded")
    examples = (example, other) + tuple(
        replace(example, example_id=f"extra-{i:04d}") for i in range(total - 2)
    )
    pages = [examples[offset : offset + 100] for offset in range(0, total, 100)]
    if total % 100 == 0:
        pages.append(())
    projection = object.__new__(ExampleIndexProjectionService)
    projection._projection_repository = SimpleNamespace(
        list_eligible=AsyncMock(side_effect=pages),
        schedule=AsyncMock(),
    )
    projection._admissions = SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(revision=2, status=MemoryAdmissionStatus.APPROVED)
        ),
        filter_approved_example_ids=AsyncMock(return_value=tuple(e.example_id for e in examples)),
    )
    projection._index_manifests = SimpleNamespace(
        is_sealed=AsyncMock(return_value=False),
        resolve=AsyncMock(return_value=SimpleNamespace(manifest_checksum="c" * 64)),
        register_source_report=AsyncMock(return_value={"checksum": "d" * 64}),
    )
    pattern = SimpleNamespace(payload=lambda: {"source": "synthetic-source"})
    projection._pattern_source = SimpleNamespace(
        resolve_pattern=AsyncMock(side_effect=[pattern, None] + [pattern] * (total - 2))
    )
    index = IndexVersion("new-inactive-v2")
    revalidate = AsyncMock() if replay else None
    result = await projection.prepare_sources(
        example.tenant_id,
        index,
        example.schema_version,
        revalidate_source=revalidate,
    )
    if revalidate is not None:
        assert revalidate.await_count == total
    assert result["eligible_count"] == total - 1
    assert result["excluded_count"] == 1
    projection._projection_repository.schedule.assert_awaited_once_with(
        example.tenant_id,
        tuple(e.example_id for e in examples if e.example_id != other.example_id),
        index,
    )
    assert result["items"][1]["status"] == "excluded"
    assert result["items"][1]["reason_codes"]


@pytest.mark.asyncio
async def test_preflight_membership_remains_bounded_before_scheduling():
    projection = object.__new__(ExampleIndexProjectionService)
    rows = tuple(SimpleNamespace(example_id=f"example-{i:04d}") for i in range(1001))
    projection._projection_repository = SimpleNamespace(
        list_eligible=AsyncMock(side_effect=[rows[i : i + 100] for i in range(0, 1001, 100)]),
        schedule=AsyncMock(),
    )
    projection._index_manifests = SimpleNamespace(is_sealed=AsyncMock(return_value=False))
    projection._pattern_source = SimpleNamespace(resolve_pattern=AsyncMock())
    with pytest.raises(ResourceConflictError, match="exceeds bounded membership"):
        await projection.prepare_sources("tenant", IndexVersion("bounded-index"), "5.0.0")
    projection._projection_repository.schedule.assert_not_awaited()
    projection._pattern_source.resolve_pattern.assert_not_awaited()


@pytest.mark.asyncio
async def test_sealed_membership_cannot_be_reprepared():
    projection = object.__new__(ExampleIndexProjectionService)
    projection._index_manifests = SimpleNamespace(is_sealed=AsyncMock(return_value=True))
    projection._pattern_source = SimpleNamespace()
    with pytest.raises(ResourceConflictError):
        await projection.prepare_sources("tenant", IndexVersion("old-sealed-v1"), "5.0.0")


@pytest.mark.asyncio
async def test_cross_tenant_revision_is_not_found_before_reading_saved_evidence():
    service, _, example, _, _, _, request, records, _ = revision_fixture()
    other = TrustedTenantContext("other-tenant", "governor", frozenset())
    with pytest.raises(ResourceNotFoundError):
        await service.revise(other, example, **request)
    service._queries.get_result.assert_not_awaited()
    assert not records


@pytest.mark.asyncio
async def test_original_integrity_failure_rejects_source_revision():
    service, context, example, _, _, artifacts, request, records, _ = revision_fixture()
    artifacts.verify_original_content.return_value = False
    with pytest.raises(ResourceConflictError):
        await service.revise(context, example, **request)
    assert not records


@pytest.mark.asyncio
async def test_source_revision_storage_with_sqlite_preserves_immutable_tenant_scope(tmp_path):
    from sqlalchemy import create_engine

    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import StoredObjectRow
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_stored_objects import (
        SQLAlchemyStoredObjectRepository,
    )

    service, _, _ = memory_service()
    engine = create_engine(f"sqlite:///{tmp_path / 'objects.db'}")
    StoredObjectRow.__table__.create(engine)
    service._repository = SQLAlchemyStoredObjectRepository(engine)
    payload = {
        "version": "source_evidence_revision_v1",
        "tenant_id": "tenant",
        "document_id": "document",
        "example_id": "example",
        "admission_revision": 2,
    }
    reference = await service.store_source_evidence_revision(
        "tenant", "document", "example", "a" * 64, payload
    )
    assert (
        await service.store_source_evidence_revision(
            "tenant", "document", "example", "a" * 64, payload
        )
        == reference
    )
    assert (
        await service.load_latest_source_evidence_revision(
            "other", "document", "example", admission_revision=2
        )
        is None
    )
    with pytest.raises(ResourceConflictError):
        await service.store_source_evidence_revision(
            "tenant", "document", "example", "b" * 64, {**payload, "changed": True}
        )
    loaded = await service.load_latest_source_evidence_revision(
        "tenant", "document", "example", admission_revision=2
    )
    assert loaded["artifact_reference"] == {
        "object_id": reference["object_id"],
        "checksum": reference["checksum"],
    }
    engine.dispose()


@pytest.mark.parametrize("extra", ["tenant_id", "actor_id", "value_box", "association_verified"])
def test_source_revision_http_rejects_client_controlled_identity_coordinates_and_status(extra):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from invoice_intelligence.api.dependencies import (
        get_memory_governance_service,
        get_trusted_tenant_context,
    )
    from invoice_intelligence.api.routes.memory import router

    service = SimpleNamespace(revise_source_evidence=AsyncMock())
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_memory_governance_service] = lambda: service
    context = TrustedTenantContext("tenant", "governor", frozenset())
    app.dependency_overrides[get_trusted_tenant_context] = lambda: context
    request = {
        "expected_revision": 2,
        "document_checksum": "a" * 64,
        "evidence_id": "evidence",
        "ocr_reference": "saved-reference",
        "reason": "确认关联",
        extra: "untrusted",
    }
    with TestClient(app) as client:
        response = client.post(
            "/memory/examples/example/source-evidence-revisions",
            json=request,
            headers={"Idempotency-Key": "synthetic-key"},
        )
    assert response.status_code == 422
    service.revise_source_evidence.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_box_list_is_restored_only_from_real_controlled_ocr():
    service, context, example, link, _, artifacts, request, _, _ = revision_fixture()
    del link["review_ocr_boxes"]
    summary = await service.summarize(context, example)
    assert summary.status == "needs_source_revision"
    assert len(summary.evidence["review_ocr_boxes"]) == len(
        artifacts.load_saved_ocr.return_value[0]
    )
    assert request["ocr_reference"] in {
        box["reference_id"] for box in summary.evidence["review_ocr_boxes"]
    }
    assert (await service.revise(context, example, **request)).status == "eligible"
    assert "review_ocr_boxes" not in link


@pytest.mark.asyncio
async def test_sealed_build_recovery_checks_ready_without_rescheduling():
    projection = object.__new__(ExampleIndexProjectionService)
    projection._index_manifests = SimpleNamespace(
        is_sealed=AsyncMock(return_value=True),
        require_ready=AsyncMock(),
    )
    projection.prepare_sources = AsyncMock()
    index = IndexVersion("new-ready-v2")
    await projection.resume_source_preflight("tenant", index, "5.0.0")
    projection._index_manifests.require_ready.assert_awaited_once_with(
        "tenant",
        index,
        "5.0.0",
        "InvoiceExtraction",
    )
    projection.prepare_sources.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_change_during_confirmation_does_not_save_revision():
    service, context, example, _, _, _, request, records, _ = revision_fixture()
    definition = await service._pattern_source.approved_definition(example)
    from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion

    service._pattern_source.approved_definition = AsyncMock(
        side_effect=[
            definition,
            replace(definition, catalog_version=FieldSemanticCatalogVersion("changed")),
        ]
    )
    with pytest.raises(ResourceConflictError):
        await service.revise(context, example, **request)
    assert not records


@pytest.mark.asyncio
async def test_expired_original_rejects_revision_without_reading_content():
    from datetime import UTC, datetime, timedelta

    service, context, example, _, _, artifacts, request, records, _ = revision_fixture()
    service._documents.get_document.return_value.retention_until = datetime.now(UTC) - timedelta(
        days=1
    )
    with pytest.raises(ResourceConflictError):
        await service.revise(context, example, **request)
    artifacts.verify_original_content.assert_not_awaited()
    assert not records


@pytest.mark.asyncio
async def test_explicit_source_confirmation_can_repair_machine_mapping_without_rewriting_it():
    service, context, example, link, _, _, request, records, _ = revision_fixture()
    link["binding_decision"]["status"] = "pending"
    link["binding_decision"]["selected_canonical_field_path"] = "po_number"
    link["current_value_unique"] = False
    original = copy.deepcopy(link)
    assert (await service.summarize(context, example)).status == "needs_source_revision"
    assert not records
    result = await service.revise(context, example, **request)
    assert result.status == "eligible"
    assert link == original
    assert link["association_verified"] is False


def test_revision_preserves_saved_canonical_value_while_raw_reference_retains_original_format():
    from test_field_patterns import source

    from invoice_intelligence.application.services.reviewed_source_validation import (
        ReviewedSourceValidationService,
    )

    _, example, link = source("invoice_date", "2026-08-10")
    raw = {"value_box": link["current_value_box"], "value_text": "2026/08/10 08:45:00"}
    derived = ReviewedSourceValidationService.revision_link(example, link, raw)
    assert derived["current_value_text"] == "2026-08-10"
    assert raw["value_text"] == "2026/08/10 08:45:00"
