from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.api.presenters import present_field_semantic_conflicts
from invoice_intelligence.application.services.memory_governance import (
    FieldSemanticConflictPage,
    MemoryConflictEvidenceSource,
    MemoryGovernanceService,
)
from invoice_intelligence.domain.admission import MemoryConflictRecord, MemoryConflictStatus


@dataclass
class Candidate:
    candidate_id: str
    tenant_id: str = "tenant-a"
    canonical_field_path: str = "buyer_name"
    revision: int = 1
    status: str = "pending"


def conflict():
    return MemoryConflictRecord(
        conflict_id="conflict-a",
        tenant_id="tenant-a",
        example_ids=(),
        document_type="InvoiceExtraction",
        field_path="label",
        schema_version="5.0.0",
        conflict_type="field_alias_competing_binding",
        fingerprint="fingerprint",
        reason_codes=("field_alias.same_label_multiple_fields",),
        evidence_references=("ref",),
        status=MemoryConflictStatus.OPEN,
        detected_at=datetime(2026, 10, 13, tzinfo=UTC),
        resolved_at=None,
        resolution_decision_id=None,
        field_alias_candidate_ids=("candidate-a", "candidate-b"),
        candidate_field_paths=("buyer_name", "seller_name"),
    )


def source():
    return MemoryConflictEvidenceSource(
        candidate_id="candidate-a",
        canonical_field_path="buyer_name",
        run_id="run-a",
        document_id="doc-a",
        example_id="example-a",
        evidence_id="evidence-a",
        binding_decision_id="binding-a",
        source_snapshot_checksum="snapshot",
        observed_label="label",
        semantic_path="group/label",
        page_number=1,
        label_box=(0, 0, 20, 20),
        value_box=(30, 0, 80, 20),
        value_summary="**",
        top1_score=0.9,
        top2_score=0.5,
        score_margin=0.4,
        candidate_field_paths=("buyer_name",),
        candidate_scores=(("buyer_name", 0.8),),
        role_support=("buyer_name",),
        role_conflicts=(),
        reason_codes=(),
        binding_status="accepted",
        document_checksum="document",
        source_scope="scope",
        structure_verified=True,
        qualification_status="eligible",
    )


def service():
    instance = object.__new__(MemoryGovernanceService)
    instance._field_alias_candidates = SimpleNamespace(
        get=AsyncMock(side_effect=lambda tenant, key: Candidate(key)),
        list_sources=AsyncMock(return_value=(SimpleNamespace(),)),
    )
    instance._hydrate_conflict_source = AsyncMock(return_value=source())
    return instance


@pytest.mark.asyncio
async def test_summary_reads_scoped_sources_and_serializes_additive_evidence():
    instance = service()
    summaries = await instance._conflict_evidence_summaries("tenant-a", (conflict(),))
    summary = summaries[0]
    assert summary.evidence_available
    assert summary.selectable_field_paths == ("buyer_name",)
    assert len(summary.snapshot_checksum) == 64
    for call in instance._field_alias_candidates.get.call_args_list:
        assert call.args[0] == "tenant-a"
    response = present_field_semantic_conflicts(
        FieldSemanticConflictPage((conflict(),), None, summaries)
    )
    assert response.items[0].evidence_summary.sources[0].value_summary == "**"
    assert response.items[0].evidence_summary.sources[0].candidate_status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"value_box": None},
        {"role_conflicts": ("seller_name",)},
        {"qualification_status": "blocked"},
        {"structure_verified": False},
        {"document_checksum": None},
        {"source_snapshot_checksum": None},
    ],
)
async def test_incomplete_or_conflicting_source_never_enables_decision(change):
    instance = service()
    instance._hydrate_conflict_source.return_value = replace(source(), **change)
    summary = (await instance._conflict_evidence_summaries("tenant-a", (conflict(),)))[0]
    assert not summary.evidence_available
    assert summary.selectable_field_paths == ()


@pytest.mark.asyncio
async def test_candidate_revision_changes_snapshot_and_missing_candidate_blocks():
    instance = service()
    first = (await instance._conflict_evidence_summaries("tenant-a", (conflict(),)))[0]
    instance._field_alias_candidates.get.side_effect = lambda tenant, key: Candidate(
        key, revision=2
    )
    second = (await instance._conflict_evidence_summaries("tenant-a", (conflict(),)))[0]
    assert first.snapshot_checksum != second.snapshot_checksum
    instance._field_alias_candidates.get.side_effect = lambda tenant, key: None
    missing = (await instance._conflict_evidence_summaries("tenant-a", (conflict(),)))[0]
    assert not missing.evidence_available


@pytest.mark.asyncio
async def test_distinct_contexts_cannot_be_globally_resolved_to_single_field():
    instance = service()
    instance._hydrate_conflict_source.side_effect = [
        source(),
        replace(source(), canonical_field_path="seller_name", candidate_id="candidate-b"),
    ]
    summary = (await instance._conflict_evidence_summaries("tenant-a", (conflict(),)))[0]
    assert summary.evidence_available
    assert not summary.selectable_field_paths


@pytest.mark.asyncio
async def test_hydration_does_not_use_other_document_or_arbitrary_case():
    instance = object.__new__(MemoryGovernanceService)
    instance._documents = SimpleNamespace(get_document=AsyncMock(return_value=None))
    instance._extraction_results = SimpleNamespace(
        get_result=AsyncMock(
            return_value=SimpleNamespace(
                document_id="other-doc",
                payload={"field_binding_evidence": [{"evidence_id": "evidence-a"}]},
            )
        )
    )
    instance._examples = SimpleNamespace(
        list_for_governance=AsyncMock(
            return_value=(
                SimpleNamespace(example_id="one", document_id="doc-a"),
                SimpleNamespace(example_id="two", document_id="doc-a"),
            )
        )
    )
    support = SimpleNamespace(
        run_id="run-a",
        document_id="doc-a",
        evidence_id="evidence-a",
        candidate_id="candidate-a",
        binding_decision_id="binding-a",
    )
    hydrated = await instance._hydrate_conflict_source("tenant-a", "buyer_name", support)
    assert hydrated.example_id is None
    assert hydrated.source_snapshot_checksum is None
    assert hydrated.observed_label is None


def test_mask_never_discloses_short_value_and_legacy_response_remains_valid():
    assert MemoryGovernanceService._mask_conflict_value("1234") == "****"
    assert MemoryGovernanceService._mask_conflict_value("12345678") == "12***78"
    response = present_field_semantic_conflicts(FieldSemanticConflictPage((conflict(),), None))
    assert response.items[0].evidence_summary is None


@pytest.mark.asyncio
async def test_decision_guard_rejects_stale_snapshot_and_unverified_choice():
    from invoice_intelligence.application.errors import (
        ResourceConflictError,
        UnprocessableEntityError,
    )

    instance = service()
    with pytest.raises(ResourceConflictError, match="changed"):
        await instance._require_conflict_evidence(
            "tenant-a", conflict(), MemoryConflictStatus.RESOLVED, "buyer_name", "stale"
        )
    with pytest.raises(UnprocessableEntityError, match="lacks verified"):
        await instance._require_conflict_evidence(
            "tenant-a", conflict(), MemoryConflictStatus.RESOLVED, "seller_name", None
        )
    instance._hydrate_conflict_source.return_value = replace(source(), value_box=None)
    with pytest.raises(ResourceConflictError, match="incomplete"):
        await instance._require_conflict_evidence(
            "tenant-a", conflict(), MemoryConflictStatus.DISMISSED, None, None
        )


@pytest.mark.asyncio
async def test_sqlite_source_read_is_tenant_scoped_and_preserves_facts():
    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    from invoice_intelligence.domain.field_semantics import (
        FieldAliasCandidate,
        FieldAliasCandidateScope,
        FieldAliasCandidateSupport,
        FieldAliasStatus,
        FieldSemanticCatalogVersion,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_field_semantics import (
        SQLAlchemyFieldAliasCandidateRepository,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        Base,
        FieldAliasCandidateRow,
        FieldAliasCandidateSourceRow,
    )

    now = datetime(2026, 10, 13, tzinfo=UTC)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(
        engine, tables=[FieldAliasCandidateRow.__table__, FieldAliasCandidateSourceRow.__table__]
    )
    repo = SQLAlchemyFieldAliasCandidateRepository(engine)
    candidate = FieldAliasCandidate(
        candidate_id="candidate-a",
        scope=FieldAliasCandidateScope.TENANT,
        tenant_id="tenant-a",
        schema_version="5.0.0",
        document_type="InvoiceExtraction",
        canonical_field_path="buyer_name",
        alias_text="label",
        normalized_alias="label",
        policy_version="policy",
        context_anchors=(),
        status=FieldAliasStatus.PENDING,
        canonical_collision=False,
        support_window_days=90,
        revision=1,
        submitted_at=now,
        updated_at=now,
    )
    support = FieldAliasCandidateSupport(
        support_id="support-a",
        candidate_id="candidate-a",
        tenant_id="tenant-a",
        document_id="doc-a",
        run_id="run-a",
        evidence_id="evidence-a",
        binding_decision_id="binding-a",
        reviewer_id="reviewer",
        source_catalog_version=FieldSemanticCatalogVersion("catalog"),
        reason="review",
        template_fingerprint=None,
        occurred_at=now,
    )
    await repo.save_pending(candidate, support)
    assert await repo.list_sources("tenant-a", "candidate-a") == (support,)
    assert await repo.list_sources("tenant-b", "candidate-a") == ()
    assert await repo.get("tenant-a", "candidate-a") == candidate
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(FieldAliasCandidateSourceRow)) == 1
    engine.dispose()
