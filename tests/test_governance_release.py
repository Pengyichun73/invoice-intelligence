"""治理凭证使用合成目录和内存对象，不读取发票、不调用模型。"""

import json
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import TypeAdapter

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction


@pytest.fixture
def release_harness():
    from invoice_intelligence.application.services.governance_release import (
        ReleaseVerificationService,
    )

    objects = {}

    async def store(tenant, document, payload):
        import hashlib
        import json

        checksum = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        key = str(len(objects))
        objects[(tenant, key, checksum)] = deepcopy(payload)
        return key, checksum

    artifacts = SimpleNamespace(
        load_pattern_acceptance=AsyncMock(
            side_effect=lambda t, o, c: deepcopy(objects.get((t, o, c)))
        ),
        store_pattern_acceptance=AsyncMock(side_effect=store),
        publication_evidence_scope=lambda *args, **kwargs: nullcontext("evidence-scope"),
        retain_publication_evidence=AsyncMock(return_value=1),
    )
    definitions = tuple(
        SimpleNamespace(
            canonical_field_path=p,
            display_name=f.title,
            description=f.description,
            schema_version="5.0.0",
            tenant_scope="tenant",
            catalog_version=FieldSemanticCatalogVersion("catalog"),
            is_valid=True,
            aliases=(),
            negative_aliases=(),
            value_type=json.dumps(
                TypeAdapter(f.annotation).json_schema(mode="validation"),
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        for p, f in InvoiceExtraction.model_fields.items()
    )
    semantics = SimpleNamespace(
        verified_index_digest=AsyncMock(return_value="s" * 64),
        get_active_index_version=AsyncMock(
            return_value=SimpleNamespace(index_version=IndexVersion("semantic"))
        ),
    )
    accuracy = SimpleNamespace(
        runtime_versions={"schema_version": "5.0.0", "vision_model": "synthetic"},
        require_record=AsyncMock(
            side_effect=ResourceConflictError("Accuracy publication acceptance required")
        ),
        describe_record=AsyncMock(),
        source_facts=AsyncMock(return_value=[]),
    )
    learning = SimpleNamespace(
        preview_catalog_merge=AsyncMock(
            return_value=SimpleNamespace(
                digest="d" * 64, conflicts=(), sources=(), effective_sources=()
            )
        )
    )
    catalog = SimpleNamespace(list_definitions=AsyncMock(return_value=definitions))
    patterns = SimpleNamespace(get_active_version=AsyncMock(return_value=None))
    service = ReleaseVerificationService(
        accuracy=accuracy,
        artifacts=artifacts,
        semantics=semantics,
        manifests=SimpleNamespace(),
        examples=patterns,
        learning=learning,
        catalog=catalog,
    )
    context = TrustedTenantContext("tenant", "operator", frozenset(MemoryPermission))
    return SimpleNamespace(
        service=service,
        context=context,
        accuracy=accuracy,
        artifacts=artifacts,
        semantics=semantics,
        learning=learning,
        catalog=catalog,
        objects=objects,
    )


async def issue(h):
    return await h.service.issue_governance(
        h.context,
        publication_id="publication",
        binding={
            "tenant_id": "tenant",
            "catalog_version": "catalog",
            "semantic_index_version": "semantic",
            "semantic_checksum": "s" * 64,
            "index_version": None,
            "manifest_checksum": None,
            "projection_checksum": None,
            "runtime_versions": h.accuracy.runtime_versions,
        },
        source_versions=("source",),
        source_digest="d" * 64,
        release_scope="field_only",
    )


@pytest.mark.asyncio
async def test_field_only_release_needs_no_gold_or_case_index(release_harness):
    h = release_harness
    reference = await issue(h)
    record = await h.service.require_record("tenant", reference, "memory", require_active=True)
    assert record["validation_mode"] == "governance"
    assert record["release_scope"] == "field_only"
    assert record["accuracy_status"] == "not_run"
    assert "passed" not in record
    assert record["binding"]["index_version"] is None
    h.accuracy.require_record.assert_not_awaited()
    assert h.artifacts.store_pattern_acceptance.await_args.args[1] is None
    h.artifacts.retain_publication_evidence.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tenant", "semantic", "source", "coverage", "runtime"])
async def test_governance_record_rechecks_scope_and_sources(release_harness, failure):
    h = release_harness
    ref = await issue(h)
    if failure == "semantic":
        h.semantics.verified_index_digest.return_value = "changed"
    if failure == "source":
        h.learning.preview_catalog_merge.return_value.digest = "changed"
    if failure == "coverage":
        h.catalog.list_definitions.return_value = h.catalog.list_definitions.return_value[:-1]
    if failure == "runtime":
        h.accuracy.runtime_versions = {"schema_version": "5.0.0", "vision_model": "changed"}
    with pytest.raises(ResourceConflictError):
        await h.service.require_record("other" if failure == "tenant" else "tenant", ref, "memory")


@pytest.mark.asyncio
async def test_legacy_accuracy_reference_is_verified_by_original_service(release_harness):
    h = release_harness
    expected = {"binding": {"legacy": True}}
    h.accuracy.require_record.side_effect = None
    h.accuracy.require_record.return_value = expected
    assert (
        await h.service.require_record("tenant", {"object_id": "old", "checksum": "c"}, "memory")
        is expected
    )


@pytest.mark.asyncio
async def test_unapproved_sources_cannot_get_governance_certificate(release_harness):
    h = release_harness
    h.learning.preview_catalog_merge.return_value.conflicts = ("ambiguous",)
    with pytest.raises(ResourceConflictError):
        await issue(h)
    h.artifacts.store_pattern_acceptance.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["type", "membership"])
async def test_catalog_must_match_schema_type_and_approved_rules(release_harness, failure):
    h = release_harness
    if failure == "type":
        h.catalog.list_definitions.return_value[0].value_type = '{"type":"boolean"}'
    else:
        h.learning.preview_catalog_merge.return_value.effective_sources = (
            SimpleNamespace(
                alias=SimpleNamespace(
                    document_type="InvoiceExtraction",
                    canonical_field_path="attribute_1",
                    normalized_alias="synthetic",
                    is_negative=False,
                    context_anchors=(),
                )
            ),
        )
    with pytest.raises(ResourceConflictError):
        await issue(h)


@pytest.mark.asyncio
async def test_governance_certificate_cannot_be_used_as_accuracy_acceptance(release_harness):
    from invoice_intelligence.application.services.accuracy_publication import (
        AccuracyPublicationService,
    )

    h = release_harness
    ref = await issue(h)
    record = await h.service.describe_record("tenant", ref, "memory")
    with pytest.raises(ResourceConflictError, match="Accuracy publication acceptance required"):
        AccuracyPublicationService._validate_record_metadata("tenant", record, "memory")


@pytest.mark.asyncio
async def test_paired_governance_rechecks_approved_case_facts_without_gold(release_harness):
    h = release_harness
    h.accuracy.verify_pins = AsyncMock()
    h.accuracy.source_facts.return_value = [{"example_id": "case", "admission_revision": 1}]
    h.service._manifests.source_report = AsyncMock(
        return_value={
            "items": [{"example_id": "case", "status": "eligible"}],
        }
    )
    binding = {
        "tenant_id": "tenant",
        "catalog_version": "catalog",
        "semantic_index_version": "semantic",
        "semantic_checksum": "s" * 64,
        "index_version": "cases",
        "manifest_checksum": "m" * 64,
        "projection_checksum": "p" * 64,
        "runtime_versions": h.accuracy.runtime_versions,
    }
    ref = await h.service.issue_governance(
        h.context,
        publication_id="publication",
        binding=binding,
        source_versions=("source",),
        source_digest="d" * 64,
        release_scope="paired",
    )
    await h.service.require_record("tenant", ref, "memory")
    h.accuracy.require_record.assert_not_awaited()
    h.accuracy.source_facts.return_value = [{"example_id": "case", "admission_revision": 2}]
    with pytest.raises(ResourceConflictError):
        await h.service.require_record("tenant", ref, "memory")


@pytest.mark.asyncio
async def test_case_source_scan_chunks_over_one_hundred_sources(release_harness):
    h = release_harness

    async def facts(tenant, binding, ids):
        assert 0 < len(ids) <= 100
        return [{"example_id": identity} for identity in ids]

    h.accuracy.source_facts.side_effect = facts
    ids = tuple(f"case-{i:04}" for i in reversed(range(201)))
    result = await h.service._source_facts("tenant", {}, ids)
    assert [item["example_id"] for item in result] == sorted(ids)
    assert h.accuracy.source_facts.await_count == 3
    with pytest.raises(ResourceConflictError):
        await h.service._source_facts("tenant", {}, ("duplicate", "duplicate"))


@pytest.mark.asyncio
async def test_paired_pins_receive_only_explicit_released_migration_permission(release_harness):
    h = release_harness
    h.accuracy.verify_pins = AsyncMock()
    ref = await issue(h)
    record = await h.service.describe_record("tenant", ref, "memory")
    record["release_scope"] = "paired"
    record["binding"].update(index_version="cases", manifest_checksum="m", projection_checksum="p")
    await h.service._verify("tenant", record, allow_migration=True)
    assert h.accuracy.verify_pins.await_args.kwargs == {"allow_released_model_migration": True}
    await h.service._verify("tenant", record)
    assert h.accuracy.verify_pins.await_args.kwargs == {"allow_released_model_migration": False}
