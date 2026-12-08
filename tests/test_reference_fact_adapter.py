"""只用内存事实及对象替身核对参考采集，不连接数据库或模型。"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import (
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from invoice_intelligence.application.ports.memory_gold import GoldCaseFact
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import ExampleLabelType
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from scripts.knowledge_abc_references import (
    COMPARISON_POLICY,
    ReferenceFactAdapter,
    bind_reference_reads,
    field_value_digest,
)

NOW = datetime(2026, 12, 8, tzinfo=UTC)
DOC = DocumentReference("doc", "isolated://doc", "image/png", "a" * 64)
CONTEXT = TrustedTenantContext(
    "tenant",
    "actor",
    frozenset(
        {
            MemoryPermission.READ_EVALUATION,
            MemoryPermission.GOVERN,
        }
    ),
)


def setup():
    fields = {name: {"state": "absent", "value": None} for name in InvoiceExtraction.model_fields}
    fields["invoice_number"] = {
        "state": "present",
        "value": "INV-001",
        "page_number": 1,
        "bounding_box": [0, 0, 0.5, 0.5],
        "observed_text": "INV-001",
    }
    versions = {
        "schema_version": "5.0.0",
        "model_version": "model",
        "prompt_version": "prompt",
        "catalog_version": "catalog",
        "index_version": "",
    }
    payload = {
        "case_id": "doc",
        "document_checksum": DOC.checksum,
        "template_group": "template",
        "gold_complete": True,
        "fields": fields,
        **versions,
    }
    content = json.dumps(payload).encode()
    fact = GoldCaseFact(
        "doc",
        DOC.checksum,
        "template",
        versions,
        "frozen",
        (),
        "isolated://gold",
        sha256(content).hexdigest(),
        "human",
        {},
        NOW,
    )
    gold = SimpleNamespace(get_case=AsyncMock(return_value=fact))
    objects = SimpleNamespace(get=AsyncMock(return_value=content))
    documents = SimpleNamespace(get_document=AsyncMock(return_value=DOC))
    example = SimpleNamespace(
        example_id="example",
        tenant_id="tenant",
        document_id="doc",
        schema_version="5.0.0",
        is_reviewed=True,
        is_valid=True,
        label_type=ExampleLabelType.CONFIRMED_CORRECT,
        field_path="invoice_number",
        reviewed_value="INV-001",
        reviewer_id="human",
        created_at=NOW,
        fingerprint="f" * 64,
    )
    examples = SimpleNamespace(get_for_governance=AsyncMock(return_value=example))
    adapter = ReferenceFactAdapter(
        documents=documents, gold=gold, objects=objects, examples=examples
    )
    return adapter, gold, objects, documents, examples


@pytest.mark.asyncio
async def test_frozen_gold_rechecks_same_fact_and_emits_only_value_digests():
    adapter, gold, objects, documents, _ = setup()
    result = await adapter.frozen_gold(CONTEXT, "doc", expected_checksum=DOC.checksum)
    claim = result.claim
    assert claim.source_kind == "frozen_gold" and len(claim.fields) == 18
    assert claim.fields["invoice_number"].state == "present"
    assert claim.fields["po_number"].state == "absent"
    assert "INV-001" not in result.model_dump_json() and "human" not in result.model_dump_json()
    assert result.fact_snapshot_rechecked is True and result.independence_verified is False
    assert gold.get_case.await_count == 2 and documents.get_document.await_count == 2
    objects.get.assert_awaited_once_with("tenant", "isolated://gold", claim.source_checksum)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["checksum", "legacy", "not_frozen", "object", "drift", "missing"]
)
async def test_gold_drift_or_unqualified_source_is_not_silently_accepted(fault):
    adapter, gold, objects, documents, _ = setup()
    fact = gold.get_case.return_value
    if fault == "checksum":
        documents.get_document.return_value = replace(DOC, checksum="b" * 64)
    elif fault == "legacy":
        gold.get_case.return_value = replace(
            fact, versions={**fact.versions, "schema_version": "4.0.0"}
        )
    elif fault == "not_frozen":
        gold.get_case.return_value = replace(fact, status="open")
    elif fault == "object":
        objects.get.return_value = b"invalid-object"
    elif fault == "drift":
        gold.get_case.side_effect = [fact, replace(fact, gold_checksum="b" * 64)]
    else:
        gold.get_case.return_value = None
    with pytest.raises((ResourceConflictError, ResourceNotFoundError)):
        await adapter.frozen_gold(CONTEXT, "doc", expected_checksum=DOC.checksum)


@pytest.mark.asyncio
async def test_permission_checked_before_any_repository_read():
    adapter, gold, _, documents, _ = setup()
    with pytest.raises(ForbiddenError):
        await adapter.frozen_gold(
            TrustedTenantContext("tenant", "actor", frozenset()),
            "doc",
            expected_checksum=DOC.checksum,
        )
    gold.get_case.assert_not_awaited()
    documents.get_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_is_partial_and_negative_or_null_does_not_invent_correct_truth():
    adapter, _, _, _, examples = setup()
    result = await adapter.reviewed_example(CONTEXT, "example", expected_checksum=DOC.checksum)
    assert tuple(result.claim.fields) == ("invoice_number",)
    assert result.claim.source_kind == "confirmed_correct"
    original = examples.get_for_governance.return_value
    examples.get_for_governance.return_value = SimpleNamespace(
        **{
            **vars(original),
            "reviewed_value": None,
        }
    )
    result = await adapter.reviewed_example(CONTEXT, "example", expected_checksum=DOC.checksum)
    assert result.claim is None and result.exclusion_code == "review_null_presence_unknown"
    examples.get_for_governance.return_value = SimpleNamespace(
        **{
            **vars(original),
            "label_type": ExampleLabelType.CONFIRMED_INCORRECT,
        }
    )
    result = await adapter.reviewed_example(CONTEXT, "example", expected_checksum=DOC.checksum)
    assert result.claim is None and result.exclusion_code == "negative_reference_has_no_truth"


@pytest.mark.asyncio
async def test_foreign_review_is_indistinguishable_from_missing():
    adapter, _, _, _, examples = setup()
    original = examples.get_for_governance.return_value
    for value in (None, SimpleNamespace(**{**vars(original), "tenant_id": "other"})):
        examples.get_for_governance.return_value = value
        with pytest.raises(ResourceNotFoundError, match="Reference source was not found"):
            await adapter.reviewed_example(CONTEXT, "example", expected_checksum=DOC.checksum)


def test_value_digest_keeps_identifier_differences_and_normalizes_only_declared_semantics():
    assert field_value_digest("invoice_number", "INV-001") != field_value_digest(
        "invoice_number", "INV-002"
    )
    assert field_value_digest("invoice_number", "INV-001") != field_value_digest(
        "invoice_number", "INV - 001"
    )
    assert field_value_digest("is_seal", " NULL ") == field_value_digest("is_seal", None)
    assert field_value_digest("invoice_total_tax_price", "100.00") == field_value_digest(
        "invoice_total_tax_price", "100"
    )


@pytest.mark.asyncio
async def test_review_drift_is_rejected_and_provider_error_is_sanitized():
    adapter, _, _, _, examples = setup()
    original = examples.get_for_governance.return_value
    examples.get_for_governance.side_effect = [
        original,
        SimpleNamespace(
            **{
                **vars(original),
                "reviewed_value": "changed",
            }
        ),
    ]
    with pytest.raises(ResourceConflictError, match="reference_fact_changed"):
        await adapter.reviewed_example(CONTEXT, "example", expected_checksum=DOC.checksum)
    examples.get_for_governance.side_effect = RuntimeError("private-value")
    with pytest.raises(ServiceUnavailableError) as error:
        await adapter.reviewed_example(CONTEXT, "example", expected_checksum=DOC.checksum)
    assert "private-value" not in str(error.value) and error.value.__cause__ is None


@pytest.mark.asyncio
async def test_collected_candidates_bind_existing_manifest_without_changing_authority():
    from test_knowledge_abc import manifest_data

    from scripts.knowledge_abc import ABCManifest, preflight

    data = manifest_data()
    data["tenant_id"] = "tenant"
    data["common"]["comparison_policy_version"] = COMPARISON_POLICY
    data["cases"][0]["document_checksum"] = DOC.checksum
    data["cases"][0]["references"] = []
    manifest = ABCManifest.model_validate(data)
    adapter, _, _, _, _ = setup()
    read = await adapter.frozen_gold(CONTEXT, "doc", expected_checksum=DOC.checksum)
    bound = bind_reference_reads(manifest, {"case-1": (read,)})
    assert manifest.cases[0].references == () and len(bound.cases[0].references) == 1
    assert bind_reference_reads(bound, {"case-1": (read,)}) == bound
    assert preflight(bound)["reference_authority_verified"] is False
    assert bound.frozen_at == manifest.frozen_at
    with pytest.raises(ValueError, match="reference_scope_or_snapshot_mismatch"):
        bind_reference_reads(
            manifest, {"case-1": (read.model_copy(update={"tenant_id": "other"}),)}
        )


@pytest.mark.asyncio
async def test_nested_gold_choices_cannot_change_during_object_read():
    adapter, gold, objects, _, _ = setup()
    content = objects.get.return_value

    async def mutate(*args):
        gold.get_case.return_value.field_choices["invoice_number"] = "second"
        return content

    objects.get.side_effect = mutate
    with pytest.raises(ResourceConflictError, match="reference_fact_changed"):
        await adapter.frozen_gold(CONTEXT, "doc", expected_checksum=DOC.checksum)


def test_invalid_field_digest_does_not_expose_input():
    with pytest.raises(ValueError) as error:
        field_value_digest("invoice_total_tax_price", "private-invalid-value")
    assert str(error.value) == "reference_field_value_invalid"
