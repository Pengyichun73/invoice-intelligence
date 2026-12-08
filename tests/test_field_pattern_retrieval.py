import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.example_retrieval import (
    CategoryRetrievalPolicy,
    HybridExampleRetrievalService,
    HybridRetrievalPolicy,
)
from invoice_intelligence.domain.examples import (
    ExampleCandidate,
    ExampleEvidenceReference,
    ExampleLabelType,
    ExampleScope,
    IndexVersion,
    RetrievalPolicyVersion,
    RetrievalRecallSource,
    RetrievalScore,
    RetrievedExample,
)
from invoice_intelligence.domain.field_patterns import FieldPattern, extract_value_shape


def fixture():
    scope = ExampleScope("tenant-1", "InvoiceExtraction", "invoice_number", "4.0.0", "catalog-1")
    pattern = FieldPattern(
        "invoice_number",
        ("发票号",),
        (),
        extract_value_shape("SYNTHETIC-123"),
        ("adjacent",),
        (),
        (),
        "source-document",
        "source-run",
        "a" * 64,
        ("evidence-1",),
        "4.0.0",
        "catalog-1",
    )
    version = IndexVersion("pattern-index")
    candidate = ExampleCandidate(
        "example-1",
        scope,
        ExampleLabelType.CONFIRMED_CORRECT,
        None,
        None,
        None,
        None,
        None,
        ExampleEvidenceReference(document_reference="source-document"),
        "FIELD_PATTERN_V1\n" + json.dumps(pattern.payload()),
        "value-blind-v1",
        version,
        datetime.now(UTC),
    )
    recalled = RetrievedExample(
        candidate,
        RetrievalScore(0.9, None, 0.9, None),
        1,
        (RetrievalRecallSource.DENSE,),
    )
    source = SimpleNamespace(
        example_id=candidate.example_id,
        scope=scope,
        is_reviewed=True,
        is_valid=True,
        label_type=candidate.label_type,
        document_id="source-document",
        run_id="source-run",
    )
    service = object.__new__(HybridExampleRetrievalService)
    policy = CategoryRetrievalPolicy(5, 2, 0.6, 1.0, 0.0)
    service._policy = HybridRetrievalPolicy(
        "weighted",
        dict.fromkeys(ExampleLabelType, policy),
        {},
        RetrievalPolicyVersion("v1"),
    )
    service._index_store = SimpleNamespace(hybrid_search=AsyncMock(return_value=(recalled,)))
    service._admissions = SimpleNamespace(
        filter_approved_example_ids=AsyncMock(return_value=("example-1",)),
    )
    service._projection_repository = SimpleNamespace(
        get_many=AsyncMock(return_value=(source,)),
        excluded_source_example_ids=AsyncMock(return_value=()),
    )
    service._pattern_source = SimpleNamespace(resolve_pattern=AsyncMock(return_value=pattern))
    service._reranker = SimpleNamespace(rerank=AsyncMock(return_value=(("example-1", 0.9),)))
    return service, scope, version, source, recalled


@pytest.mark.asyncio
async def test_catalog_accuracy_validation_does_not_require_or_query_case_index():
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )

    service, scope, _, _, _ = fixture()
    with isolated_binding_scope(
        {
            "tenant_id": scope.tenant_id,
            "purpose": "accuracy_validation",
            "validation_kind": "catalog",
            "catalog_version": "draft",
        }
    ):
        assert await service.retrieve_for_extraction(scope.tenant_id, None, ()) is None
    service._index_store.hybrid_search.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_evaluation_sources_are_excluded_before_search_limit():
    service, scope, version, _, _ = fixture()
    service._projection_repository.excluded_source_example_ids.return_value = ("evaluation-case",)
    await service._retrieve_category(
        scope=scope,
        query="synthetic",
        dense_embedding=(0.1,),
        sparse_embedding=None,
        index_version=version,
        label_type=ExampleLabelType.CONFIRMED_CORRECT,
        template_fingerprint=None,
        not_before=None,
        excluded_document_ids=("evaluation-document-1", "evaluation-document-2"),
        excluded_checksums=("b" * 64, "c" * 64),
    )
    service._projection_repository.excluded_source_example_ids.assert_awaited_once_with(
        scope.tenant_id,
        ("evaluation-document-1", "evaluation-document-2"),
        ("b" * 64, "c" * 64),
    )
    options = service._index_store.hybrid_search.await_args.args[-1]
    assert options.excluded_example_ids == ("evaluation-case",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "candidate_tenant",
        "source_tenant",
        "candidate_category",
        "source_category",
        "source_document",
        "source_run",
        "same_document",
        "same_checksum",
        "unapproved",
        "unreviewed",
        "changed_source",
        "legacy",
    ],
)
async def test_pattern_retrieval_rechecks_scope_source_and_category(failure):
    service, scope, version, source, recalled = fixture()
    excluded_documents, excluded_checksums = (), ()
    if failure == "candidate_tenant":
        recalled = replace(
            recalled,
            candidate=replace(
                recalled.candidate,
                scope=replace(scope, tenant_id="other-tenant"),
            ),
        )
    elif failure == "source_tenant":
        source.scope = replace(scope, tenant_id="other-tenant")
    elif failure == "candidate_category":
        recalled = replace(
            recalled,
            candidate=replace(
                recalled.candidate,
                label_type=ExampleLabelType.CONFIRMED_INCORRECT,
            ),
        )
    elif failure == "source_category":
        source.label_type = ExampleLabelType.CONFIRMED_INCORRECT
    elif failure in {"source_document", "source_run"}:
        setattr(source, "document_id" if failure == "source_document" else "run_id", "wrong")
    elif failure == "same_document":
        excluded_documents = ("source-document",)
    elif failure == "same_checksum":
        excluded_checksums = ("a" * 64,)
    elif failure == "unapproved":
        service._admissions.filter_approved_example_ids.return_value = ()
    elif failure == "unreviewed":
        source.is_reviewed = False
    elif failure == "changed_source":
        service._pattern_source.resolve_pattern.return_value = None
    elif failure == "legacy":
        recalled = replace(
            recalled,
            candidate=replace(
                recalled.candidate,
                redacted_index_text="legacy invoice value",
            ),
        )
    service._index_store.hybrid_search.return_value = (recalled,)
    outcome = await service._retrieve_category(
        scope=scope,
        query="current label",
        dense_embedding=(0.1,),
        sparse_embedding=None,
        index_version=version,
        label_type=ExampleLabelType.CONFIRMED_CORRECT,
        template_fingerprint=None,
        not_before=None,
        excluded_document_ids=excluded_documents,
        excluded_checksums=excluded_checksums,
    )
    assert len(outcome.results) == (1 if failure is None else 0)
    if failure:
        service._reranker.rerank.assert_not_awaited()
    else:
        assert outcome.results[0].score.value_shape == 0.5
        service._pattern_source.resolve_pattern.assert_awaited_once_with(
            source,
            index_version=version,
        )
        reference = service._prompt_reference(outcome.results[0])
        assert reference.model_value is None and reference.reviewed_value is None
        assert reference.field_pattern is not None
