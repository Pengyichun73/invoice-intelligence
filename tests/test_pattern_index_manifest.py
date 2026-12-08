import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_field_patterns import source
from test_reviewed_source_artifacts import memory_service

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.field_association_contract import (
    pattern_references_from_state,
    pattern_references_to_state,
)
from invoice_intelligence.application.services.field_patterns import pattern_from_index_text
from invoice_intelligence.application.services.pattern_index_manifest import (
    PatternIndexManifestService,
)
from invoice_intelligence.domain.examples import ExampleProjectionContract, IndexVersion
from invoice_intelligence.domain.field_patterns import FieldPatternReference
from invoice_intelligence.domain.field_semantics import (
    FieldAlias,
    FieldAliasStatus,
    FieldSemanticCatalogVersion,
    normalize_field_label,
)
from invoice_intelligence.domain.governance import IndexProjectionCounts
from invoice_intelligence.domain.storage import StorageObjectMetadata


def fixture():
    provider, example, link = source("is_seal", "DN")
    old = provider._catalog.list_definitions.return_value
    now = datetime.now(UTC)
    version = FieldSemanticCatalogVersion("approved-catalog")
    alias = FieldAlias(
        "alias-1",
        example.tenant_id,
        "4.0.0",
        example.document_type,
        "is_seal",
        "DN/CN标识",
        normalize_field_label("DN/CN标识"),
        False,
        (),
        version,
        FieldAliasStatus.APPROVED,
        "submitter",
        now,
        "governor",
        now,
        "approved",
    )
    new = tuple(
        replace(
            d,
            catalog_version=version,
            tenant_scope=example.tenant_id,
            aliases=(alias,) if d.canonical_field_path == "is_seal" else (),
        )
        for d in old
    )

    async def definitions(tenant, *, document_type, catalog_version):
        if tenant != example.tenant_id:
            raise ValueError("Unknown tenant")
        return old if catalog_version.value == example.catalog_version else new

    provider._catalog.list_definitions.side_effect = definitions
    artifacts, records, contents = memory_service()

    async def head(uri):
        r = next(r for r in records.values() if r.storage_uri == uri)
        return StorageObjectMetadata(uri, r.kind, r.media_type, r.size_bytes, r.checksum)

    artifacts._storage.head = AsyncMock(side_effect=head)
    index = IndexVersion("isolated-new-index")
    record = SimpleNamespace(
        tenant_id=example.tenant_id,
        index_version=index,
        schema_version="4.0.0",
        is_active=False,
        is_valid=True,
        projection_contract=ExampleProjectionContract.FIELD_PATTERN_V1,
        projection_counts=IndexProjectionCounts(),
        dense_model_version=SimpleNamespace(value="dense"),
        sparse_model_version=None,
        rerank_model_version=None,
        prompt_version=SimpleNamespace(value="prompt"),
    )
    repository = SimpleNamespace(get_index_governance=AsyncMock(return_value=record))
    integrity = SimpleNamespace(verified_example_digest=AsyncMock(return_value="b" * 64))
    manifests = PatternIndexManifestService(artifacts, provider._catalog, repository, integrity)
    provider._index_manifests = manifests
    return provider, example, link, manifests, index, record, records, contents


async def register(f):
    _, example, _, manifests, index, *_ = f
    return await manifests.register(
        example.tenant_id,
        example.document_id,
        index,
        example.schema_version,
        example.document_type,
        "approved-catalog",
    )


@pytest.mark.asyncio
async def test_new_manifest_locks_source_validation_policy():
    f = fixture()
    _, example, _, manifests, index, *_ = f
    await register(f)
    payload, checksum = await manifests._artifacts.load_pattern_index_manifest(
        example.tenant_id, index.value
    )
    assert (
        payload["source_validation_policy_version"]
        == "reviewed-source-validation-v5-traceable-layout"
    )
    manifests._artifacts.load_pattern_index_manifest = AsyncMock(
        return_value=({**payload, "source_validation_policy_version": "unknown-policy"}, checksum)
    )
    with pytest.raises(ResourceConflictError, match="incompatible"):
        await manifests.resolve(example.tenant_id, index, "4.0.0", "InvoiceExtraction")


@pytest.mark.asyncio
async def test_old_case_new_approved_catalog_preserves_original_fact_and_roundtrips():
    f = fixture()
    provider, example, link, manifests, index, record, *_ = f
    link["observed_label"] = "DN/CN标识"
    assert await provider.resolve_pattern(example) is None
    digest = await register(f)
    pattern = await provider.resolve_pattern(example, index_version=index)
    assert pattern is not None
    assert pattern.catalog_version == example.catalog_version == "catalog-1"
    assert link["binding_decision"]["catalog_version"] == "catalog-1"
    assert pattern.validation_catalog_version == "approved-catalog"
    assert pattern.index_manifest_checksum == digest
    assert pattern_from_index_text("FIELD_PATTERN_V1\n" + json.dumps(pattern.payload())) == pattern
    with pytest.raises(ResourceConflictError, match="not sealed"):
        await manifests.require_ready(example.tenant_id, index, "4.0.0", example.document_type)
    record.projection_counts = IndexProjectionCounts(indexed=1)
    await manifests.seal(example.tenant_id, index, "4.0.0", example.document_type)
    fixed = await manifests.require_ready(example.tenant_id, index, "4.0.0", example.document_type)
    assert fixed.manifest_checksum == digest
    manifests._integrity.verified_example_digest.return_value = "c" * 64
    with pytest.raises(ResourceConflictError, match="projection changed"):
        await manifests.require_ready(example.tenant_id, index, "4.0.0", example.document_type)


@pytest.mark.asyncio
async def test_manifest_register_is_immutable_idempotent_and_no_remote_providers():
    f = fixture()
    first = await register(f)
    assert await register(f) == first
    manifests = f[3]
    manifests._artifacts._storage.save_object.assert_awaited_once()
    with pytest.raises(ResourceConflictError, match="immutable"):
        await manifests.register(
            "tenant-1", "other-document", f[4], "4.0.0", "InvoiceExtraction", "approved-catalog"
        )


@pytest.mark.asyncio
async def test_governance_manifest_can_seal_without_a_gold_document_parent():
    f = fixture()
    _, example, _, manifests, index, record, records, _ = f
    checksum = await manifests.register(
        example.tenant_id,
        None,
        index,
        example.schema_version,
        example.document_type,
        "approved-catalog",
    )
    record.projection_counts = IndexProjectionCounts(indexed=1)
    await manifests.seal(example.tenant_id, index, example.schema_version, example.document_type)
    ready = await manifests.require_ready(
        example.tenant_id,
        index,
        example.schema_version,
        example.document_type,
    )
    assert ready.manifest_checksum == checksum
    assert all(item.parent_document_id is None for item in records.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["damaged", "expired", "catalog", "index", "schema"])
async def test_fixed_manifest_failures_block_without_active_fallback(failure):
    f = fixture()
    provider, example, _, manifests, index, record, records, contents = f
    await register(f)
    stored = next(iter(records.values()))
    if failure == "damaged":
        contents[stored.storage_uri] = b"damaged"
    elif failure == "expired":
        records[stored.object_id] = replace(
            stored,
            retention_until=datetime.now(UTC) - timedelta(days=1),
        )
    elif failure == "catalog":
        provider._catalog.list_definitions.side_effect = None
        provider._catalog.list_definitions.return_value = ()
    elif failure == "index":
        record.is_valid = False
    else:
        record.schema_version = "incompatible"
    with pytest.raises((ResourceConflictError, ValueError)):
        await manifests.resolve(example.tenant_id, index, "4.0.0", example.document_type)


@pytest.mark.asyncio
async def test_unknown_index_and_cross_tenant_do_not_reuse_manifest():
    f = fixture()
    await register(f)
    manifests, index = f[3:5]
    assert await manifests.resolve("other-tenant", index, "4.0.0", "InvoiceExtraction") is None
    assert (
        await manifests.resolve("tenant-1", IndexVersion("legacy"), "4.0.0", "InvoiceExtraction")
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unknown", "shared", "wrong_value", "role", "wrong_source"])
async def test_new_catalog_does_not_override_current_evidence_gate(failure):
    f = fixture()
    provider, example, link, _, index, *_ = f
    await register(f)
    link["observed_label"] = "DN/CN标识"
    if failure == "unknown":
        link["observed_label"] = "UNKNOWN"
    elif failure == "shared":
        link["current_value_unique"] = False
    elif failure == "wrong_value":
        link["current_value_text"] = "CHANGED"
    elif failure == "role":
        link["role_conflicts"] = ["seller_name"]
    else:
        link["binding_decision"]["catalog_version"] = "approved-catalog"
    assert await provider.resolve_pattern(example, index_version=index) is None


@pytest.mark.asyncio
async def test_human_source_validation_keeps_machine_flag_and_records_both_versions():
    f = fixture()
    provider, example, link, _, index, *_ = f
    await register(f)
    link["observed_label"] = "DN/CN标识"
    link["association_verified"] = False
    provider._reviewed_sources = SimpleNamespace(
        effective_payload=AsyncMock(side_effect=lambda example, payload: payload),
        revalidation=AsyncMock(return_value=None),
        source_revision=AsyncMock(return_value=None),
        validate=AsyncMock(
            return_value=SimpleNamespace(
                verified=True,
                artifact_reference={"checksum": "d" * 64},
            )
        ),
    )
    pattern = await provider.resolve_pattern(example, index_version=index)
    assert pattern is not None and pattern.source_validation_reference == "d" * 64
    assert link["association_verified"] is False
    assert (
        provider._reviewed_sources.validate.await_args.kwargs["validation_catalog_version"]
        == "approved-catalog"
    )
    provider._reviewed_sources.validate.return_value.verified = False
    assert await provider.resolve_pattern(example, index_version=index) is None


def test_validation_metadata_reference_roundtrip_and_legacy_defaults():
    reference = FieldPatternReference(
        "example",
        "is_seal",
        "confirmed_correct",
        "index",
        "document",
        "run",
        "a" * 64,
        ("evidence",),
        0.5,
        validation_catalog_version="new-catalog",
        source_validation_reference="b" * 64,
        index_manifest_checksum="c" * 64,
    )
    assert pattern_references_from_state(pattern_references_to_state((reference,))) == (reference,)
    old = pattern_references_to_state((reference,))[0]
    for key in (
        "validation_catalog_version",
        "source_validation_reference",
        "index_manifest_checksum",
    ):
        del old[key]
    restored = pattern_references_from_state([old])[0]
    assert restored.validation_catalog_version is None
    with pytest.raises(ValueError):
        replace(reference, index_manifest_checksum="invalid")


@pytest.mark.asyncio
async def test_negative_catalog_label_cannot_generate_positive_pattern():
    f = fixture()
    provider, example, link, *_ = f
    definitions = await provider._catalog.list_definitions(
        example.tenant_id,
        document_type=example.document_type,
        catalog_version=FieldSemanticCatalogVersion("approved-catalog"),
    )
    negatives = tuple(
        replace(
            d, aliases=(), negative_aliases=tuple(replace(a, is_negative=True) for a in d.aliases)
        )
        for d in definitions
    )
    original = provider._catalog.list_definitions.side_effect

    async def negative_definitions(tenant, **kwargs):
        return (
            await original(tenant, **kwargs)
            if kwargs["catalog_version"].value == "catalog-1"
            else negatives
        )

    provider._catalog.list_definitions.side_effect = negative_definitions
    await register(f)
    link["observed_label"] = "DN/CN标识"
    assert await provider.resolve_pattern(example, index_version=f[4]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "membership", "damaged_report"])
async def test_preflight_report_is_required_to_match_members_and_remain_intact(failure):
    f = fixture()
    _, example, _, manifests, index, record, records, contents = f
    checksum = await register(f)
    report = {
        "version": "index-source-report-v1",
        "tenant_id": example.tenant_id,
        "index_version": index.value,
        "schema_version": example.schema_version,
        "manifest_checksum": checksum,
        "items": [{"example_id": example.example_id, "status": "eligible"}],
    }
    await manifests.register_source_report(example.tenant_id, example.document_id, index, report)
    from invoice_intelligence.domain.examples import IndexProjectionStatus

    manifests._repository.list_example_projections = AsyncMock(
        return_value=(SimpleNamespace(status=IndexProjectionStatus.INDEXED),)
    )
    record.projection_counts = IndexProjectionCounts(indexed=2 if failure == "membership" else 1)
    if failure == "membership":
        with pytest.raises(ResourceConflictError):
            await manifests.seal(
                example.tenant_id, index, example.schema_version, example.document_type
            )
        assert not await manifests.is_sealed(example.tenant_id, index)
        return
    await manifests.seal(example.tenant_id, index, example.schema_version, example.document_type)
    if failure == "damaged_report":
        reference = (await manifests.source_report(example.tenant_id, index))["artifact_reference"]
        contents[records[reference["object_id"]].storage_uri] = b"damaged"
        with pytest.raises(ResourceConflictError):
            await manifests.require_ready(
                example.tenant_id, index, example.schema_version, example.document_type
            )
    else:
        assert await manifests.require_ready(
            example.tenant_id, index, example.schema_version, example.document_type
        )
