"""纯来源结构可复用，动态资格、来源快照及写入不能复用。"""

import asyncio
import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from test_reviewed_source_validation import fixture

from invoice_intelligence.application.services import reviewed_source_validation as validation
from invoice_intelligence.application.services.execution_optimization import (
    execution_optimization_scope,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus


def validate(validator, example, link, **kwargs):
    return validator.validate(
        example,
        link,
        [link],
        "a" * 64,
        {link["observed_label"]},
        lambda value: value == "SYNTHETIC-123",
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,expected", [(False, 2), (True, 1)])
async def test_structure_singleflight_keeps_live_reads_and_each_persistence(enabled, expected):
    _, example, link, _, _, artifacts, validator = fixture()
    with patch.object(
        validation, "verify_current_structure", wraps=validation.verify_current_structure
    ) as verify:
        async with execution_optimization_scope(example.tenant_id, example.run_id, enabled=enabled):
            first, second = await asyncio.gather(
                validate(validator, example, link),
                validate(validator, example, link),
            )
    assert first.verified and first == second
    assert verify.call_count == expected
    assert artifacts.load_saved_ocr.await_count == 2
    assert validator._queries.get_run.await_count == 2
    assert validator._recoveries.list_run_review_recoveries.await_count == 2
    assert artifacts.store_reviewed_source_validation.await_count == 2
    assert validator._admissions.get.await_count >= 2


@pytest.mark.asyncio
async def test_without_scope_does_not_reuse_structure():
    _, example, link, _, _, _, validator = fixture()
    with patch.object(
        validation, "verify_current_structure", wraps=validation.verify_current_structure
    ) as verify:
        assert (await validate(validator, example, link, persist=False)).verified
        assert (await validate(validator, example, link, persist=False)).verified
    assert verify.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
async def test_disabled_path_never_builds_optimization_snapshots(scoped):
    _, example, link, _, _, _, validator = fixture()
    with (
        patch.object(validation, "asdict", side_effect=AssertionError("unexpected snapshot")),
        patch.object(
            validation,
            "source_snapshot_checksum",
            side_effect=AssertionError("unexpected checksum"),
        ),
        patch.object(validation, "reuse_evidence", side_effect=AssertionError("unexpected reuse")),
    ):
        if scoped:
            async with execution_optimization_scope(
                example.tenant_id, example.run_id, enabled=False
            ):
                result = await validate(validator, example, link, persist=False)
        else:
            result = await validate(validator, example, link, persist=False)
    assert result.verified


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "ocr",
        "ocr_object",
        "source",
        "reviewed",
        "link",
        "admission_revision",
        "catalog",
        "manifest",
    ],
)
async def test_complete_source_snapshot_invalidates_structure_reuse(change):
    _, example, link, recovery, admission, artifacts, validator = fixture()
    kwargs = {"persist": False}
    with patch.object(
        validation, "verify_current_structure", wraps=validation.verify_current_structure
    ) as verify:
        async with execution_optimization_scope(example.tenant_id, example.run_id, enabled=True):
            assert (await validate(validator, example, link, **kwargs)).verified
            if change == "ocr":
                observations, refs = artifacts.load_saved_ocr.return_value
                artifacts.load_saved_ocr.return_value = (
                    (*observations[:-1], replace(observations[-1], observed_text="CHANGED-BATCH")),
                    refs,
                )
            elif change == "ocr_object":
                observations, _ = artifacts.load_saved_ocr.return_value
                artifacts.load_saved_ocr.return_value = (
                    observations,
                    ({"object_id": "new-ocr", "checksum": "d" * 64},),
                )
            elif change == "source":
                recovery.original_result_payload["snapshot_version"] = "changed"
            elif change == "reviewed":
                recovery.reviewed_result_payload["snapshot_version"] = "changed"
            elif change == "link":
                link["association_reason_codes"].append("snapshot_changed")
            elif change == "admission_revision":
                admission.revision += 1
            elif change == "catalog":
                kwargs["validation_catalog_version"] = "new-catalog"
            else:
                kwargs["index_manifest_checksum"] = "new-manifest"
            await validate(validator, example, link, **kwargs)
    assert verify.call_count == 2


@pytest.mark.asyncio
async def test_revalidation_snapshot_changes_do_not_reuse_structure():
    _, example, link, recovery, _, _, validator = fixture()
    snapshot = {
        "scope": {"catalog_version": example.catalog_version},
        "result": recovery.original_result_payload,
        "final_field_gate": {"passed": True},
        "artifact_reference": {"checksum": "a" * 64},
    }
    loader = AsyncMock(return_value=snapshot)
    validator.attach_revalidation_loader(loader)
    with patch.object(
        validation, "verify_current_structure", wraps=validation.verify_current_structure
    ) as verify:
        async with execution_optimization_scope(example.tenant_id, example.run_id, enabled=True):
            assert (
                await validate(
                    validator,
                    example,
                    link,
                    persist=False,
                    validation_catalog_version=example.catalog_version,
                )
            ).verified
            snapshot["artifact_reference"]["checksum"] = "b" * 64
            assert (
                await validate(
                    validator,
                    example,
                    link,
                    persist=False,
                    validation_catalog_version=example.catalog_version,
                )
            ).verified
    assert verify.call_count == 2
    assert loader.await_count >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,reason",
    [
        ("admission", "reviewed_source.not_eligible"),
        ("source_revision", "reviewed_source.source_revision_scope_mismatch"),
        ("revalidation", "reviewed_source.revalidation_catalog_mismatch"),
        ("ocr_deleted", "reviewed_source.saved_ocr_missing"),
        ("label", "reviewed_source.label_not_approved"),
    ],
)
async def test_reuse_never_bypasses_dynamic_revocation(change, reason):
    _, example, link, recovery, admission, artifacts, validator = fixture()
    async with execution_optimization_scope(example.tenant_id, example.run_id, enabled=True):
        assert (await validate(validator, example, link, persist=False)).verified
        if change == "admission":
            admission.status = MemoryAdmissionStatus.SUSPENDED
        elif change == "source_revision":
            artifacts.load_latest_source_evidence_revision.return_value = {"admission_revision": 0}
        elif change == "revalidation":
            validator.attach_revalidation_loader(
                AsyncMock(
                    return_value={
                        "scope": {"catalog_version": "new-catalog"},
                        "result": recovery.original_result_payload,
                    }
                )
            )
        elif change == "ocr_deleted":
            artifacts.load_saved_ocr.return_value = ((), ())
        if change == "label":
            result = await validator.validate(
                example,
                link,
                [link],
                "a" * 64,
                set(),
                lambda value: value == "SYNTHETIC-123",
                persist=False,
            )
        else:
            result = await validate(validator, example, link, persist=False)
    assert not result.verified
    assert reason in result.reason_codes
    artifacts.store_reviewed_source_validation.assert_not_awaited()


@pytest.mark.asyncio
async def test_current_callback_semantics_are_part_of_structure_identity():
    _, example, link, _, _, _, validator = fixture()
    async with execution_optimization_scope(example.tenant_id, example.run_id, enabled=True):
        assert (await validate(validator, example, link, persist=False)).verified
        result = await validator.validate(
            example,
            link,
            [link],
            "a" * 64,
            {link["observed_label"]},
            lambda value: False,
            persist=False,
        )
    assert "reviewed_source.value_reference_missing" in result.reason_codes


@pytest.mark.asyncio
async def test_automatic_final_gate_is_rechecked_even_when_structure_is_reused():
    _, example, link, recovery, _, _, validator = fixture()
    link["association_verified"] = True
    recovery.original_result_payload["field_binding_evidence"] = [copy.deepcopy(link)]
    recovery.review = replace(recovery.review, field_bindings=())
    validator._final_gate = Mock(side_effect=[True, False])
    with patch.object(
        validation, "verify_current_structure", wraps=validation.verify_current_structure
    ) as verify:
        async with execution_optimization_scope(example.tenant_id, example.run_id, enabled=True):
            assert (await validate(validator, example, link, persist=False)).verified
            result = await validate(validator, example, link, persist=False)
    assert not result.verified
    assert "reviewed_source.final_field_gate_unverified" in result.reason_codes
    assert verify.call_count == 1
    assert validator._final_gate.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["catalog", "schema_copy"])
async def test_resolve_pattern_does_not_cache_catalog_or_schema_copy_qualification(change):
    provider, example, _, _, _, _, validator = fixture()
    if change == "schema_copy":
        provider._schema_copies = SimpleNamespace(
            schema_copy_source=AsyncMock(return_value=example),
            schema_copy_checksum=AsyncMock(return_value="copy-checksum"),
        )
        validator.schema_copy_eligible = AsyncMock(side_effect=[True, False])
    async with execution_optimization_scope(example.tenant_id, example.run_id, enabled=True):
        assert await provider.resolve_pattern(example) is not None
        if change == "catalog":
            provider._catalog.list_definitions.return_value = tuple(
                replace(definition, is_valid=False)
                for definition in provider._catalog.list_definitions.return_value
            )
        assert await provider.resolve_pattern(example) is None
    if change == "schema_copy":
        assert validator.schema_copy_eligible.await_count == 2
