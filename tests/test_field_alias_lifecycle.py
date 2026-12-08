from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.services.field_alias_learning import (
    FieldAliasLearningPolicy,
    FieldAliasLearningService,
)
from invoice_intelligence.domain.field_semantics import (
    FieldAlias,
    FieldAliasCandidate,
    FieldAliasCandidateScope,
    FieldAliasStatus,
    FieldAliasSupportSummary,
    FieldSemanticCatalogVersion,
    FieldSemanticDefinition,
)
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_field_semantics import (
    SQLAlchemyFieldAliasCandidateRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    FieldAliasCandidateRow,
    FieldAliasCandidateSourceRow,
    FieldSemanticAliasRow,
    FieldSemanticCatalogVersionRow,
    FieldSemanticContextAnchorRow,
)

NOW = datetime(2026, 9, 29, tzinfo=UTC)


def test_candidate_presentation_preserves_full_context_for_grouping():
    from invoice_intelligence.api.presenters import _present_field_alias_candidate
    from invoice_intelligence.domain.field_semantics import FieldContextAnchor, FieldContextRelation

    _, _, candidates, _, _ = make_service()
    anchor = FieldContextAnchor("anchor", "ROLE", "ROLE", FieldContextRelation.SAME_LINE, 45, True)
    candidate = replace(candidates.candidate, context_anchors=(anchor,))
    support = FieldAliasSupportSummary(candidate.candidate_id, NOW, NOW, 1, 1, 0, 1)
    result = _present_field_alias_candidate(
        SimpleNamespace(
            candidate=candidate,
            support=support,
            application_count=1,
            source_reviewer_count=1,
            conflict_ids=(),
        )
    )
    actual = result.model_dump(mode="json")["context_anchors"][0]
    assert actual == {
        "anchor_id": "anchor",
        "text": "ROLE",
        "normalized_text": "ROLE",
        "relation": "same_line",
        "max_distance": 45,
        "is_negative": True,
    }
    assert candidate.context_anchors == (anchor,)


@pytest.mark.asyncio
@pytest.mark.parametrize("approved,valid_binding", [(False, True), (True, False), (True, True)])
async def test_catalog_context_replacement_requires_explicit_approved_source(
    approved, valid_binding
):
    from invoice_intelligence.application.ports.field_semantics import CatalogAliasSource
    from invoice_intelligence.application.services.field_alias_learning import (
        CONTEXT_REVISION_POLICY,
    )
    from invoice_intelligence.domain.field_semantics import FieldContextAnchor, FieldContextRelation

    service, context, candidates, catalog, _ = make_service()
    old = replace(
        catalog.aliases[0],
        context_anchors=(
            FieldContextAnchor("legacy", "CURRENT", "CURRENT", FieldContextRelation.SAME_LINE, 45),
        ),
    )
    new_version = FieldSemanticCatalogVersion("replacement")
    new = replace(old, alias_id="new-alias", catalog_version=new_version, context_anchors=())
    candidate = replace(
        candidates.candidate,
        candidate_id=service._context_revision_id(old, ()) if valid_binding else "unbound",
        policy_version=CONTEXT_REVISION_POLICY,
        context_anchors=(),
        status=FieldAliasStatus.APPROVED if approved else FieldAliasStatus.PENDING,
        promoted_catalog_version=new_version if approved else None,
        reviewed_by="governor" if approved else None,
        reviewed_at=NOW if approved else None,
        review_reason="reviewed" if approved else None,
    )
    candidates.list_competing = AsyncMock(return_value=(candidate,))
    sources = (CatalogAliasSource(old, "old-decision"), CatalogAliasSource(new, "new-decision"))
    result, revisions = await service._resolve_context_revisions(context, sources)
    assert result == ((sources[1],) if approved and valid_binding else sources)
    assert bool(revisions) is (approved and valid_binding)
    assert old.context_anchors[0].max_distance == 45


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_proof", [True, False])
async def test_context_revision_follows_history_without_reintroducing_old_rules(valid_proof):
    from invoice_intelligence.application.ports.field_semantics import CatalogAliasSource
    from invoice_intelligence.application.services.field_alias_learning import (
        CONTEXT_REVISION_POLICY,
    )
    from invoice_intelligence.domain.field_semantics import FieldContextAnchor, FieldContextRelation

    service, context, candidates, catalog, _ = make_service()
    old = replace(
        catalog.aliases[0],
        context_anchors=(
            FieldContextAnchor(
                "anchor",
                "ROLE",
                "role",
                FieldContextRelation.SAME_LINE,
                45,
            ),
        ),
    )
    new = replace(
        old,
        alias_id="original-new",
        context_anchors=(),
        catalog_version=FieldSemanticCatalogVersion("approved-revision"),
    )
    candidate = replace(
        candidates.candidate,
        candidate_id=service._context_revision_id(old, ()) if valid_proof else "wrong",
        policy_version=CONTEXT_REVISION_POLICY,
        context_anchors=(),
        promoted_catalog_version=new.catalog_version,
    )
    candidates.list_competing = AsyncMock(return_value=(candidate,))
    service._aliases.aliases = [old, new]
    old_copy = replace(
        old, alias_id="copy-old", catalog_version=FieldSemanticCatalogVersion("old-copy")
    )
    current = replace(
        new, alias_id="copy-new", catalog_version=FieldSemanticCatalogVersion("active-copy")
    )
    sources = (
        CatalogAliasSource(old_copy, "old-copy-decision"),
        CatalogAliasSource(current, "current-decision"),
    )
    result, revisions = await service._resolve_context_revisions(context, sources)
    assert result == (
        (sources[1],)
        if valid_proof
        else tuple(
            sorted(sources, key=lambda item: item.alias.alias_id),
        )
    )
    assert bool(revisions) is valid_proof
    assert all(item.alias.alias_id not in {old.alias_id, new.alias_id} for item in result)


@pytest.mark.asyncio
async def test_context_proposal_is_pending_and_does_not_inherit_prior_approval():
    from invoice_intelligence.domain.field_semantics import FieldContextAnchor, FieldContextRelation

    service, context, candidates, catalog, _ = make_service()
    original = replace(
        catalog.aliases[0],
        context_anchors=(
            FieldContextAnchor("anchor", "CURRENT", "CURRENT", FieldContextRelation.SAME_LINE, 45),
        ),
    )
    definitions = [
        SimpleNamespace(
            aliases=(original,), canonical_field_path="invoice_number", display_name="发票号"
        )
    ]
    catalog.list_definitions = AsyncMock(return_value=definitions)
    candidates.get = AsyncMock(return_value=None)
    candidates.save_context_proposal = AsyncMock(side_effect=lambda candidate, source: candidate)
    evidence = SimpleNamespace(
        binding_decision=SimpleNamespace(
            status=SimpleNamespace(value="accepted"),
            selected_canonical_field_path="invoice_number",
            catalog_version=original.catalog_version,
        ),
        normalized_label=original.normalized_alias,
        association_verified=True,
        current_value_unique=True,
        document_id="doc",
        role_conflicts=(),
        semantic_context=None,
    )
    candidate = await service.stage_context_revision(context, original.alias_id, evidence)
    assert candidate.status is FieldAliasStatus.PENDING and candidate.reviewed_by is None
    assert candidate.context_anchors == ()
    assert original.context_anchors[0].max_distance == 45
    assert candidates.save_context_proposal.await_args.args == (candidate, original.alias_id)
    candidates.get.return_value = candidate
    assert await service.stage_context_revision(context, original.alias_id, evidence) == candidate
    candidates.save_context_proposal.assert_awaited_once()
    candidates.candidate = candidate
    candidates.list_competing = AsyncMock(return_value=(candidate,))
    candidates.summarize_support = AsyncMock(return_value=SimpleNamespace())
    service._conflicts = SimpleNamespace(list_open_for_alias_candidate=AsyncMock(return_value=()))
    catalog.list_definitions.return_value = [
        SimpleNamespace(
            aliases=(replace(original, alias_id="changed"),), canonical_field_path="invoice_number"
        )
    ]
    from invoice_intelligence.application.errors import ResourceConflictError

    with pytest.raises(ResourceConflictError, match="approved source changed"):
        await service.approve_tenant_candidate(
            context, candidate.candidate_id, "人工批准", "key", 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("proposal", ["schema", "context"])
@pytest.mark.parametrize("invalid", [None, "tenant", "status", "catalog", "field"])
async def test_schema_proposal_requires_governed_source_without_human_mapping(invalid, proposal):
    from sqlalchemy import func, select

    from invoice_intelligence.application.errors import WorkflowPersistenceError

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(
        engine,
        tables=[
            item.__table__
            for item in (
                FieldAliasCandidateRow,
                FieldAliasCandidateSourceRow,
                FieldSemanticAliasRow,
                FieldSemanticCatalogVersionRow,
                FieldSemanticContextAnchorRow,
            )
        ],
    )
    _, _, candidates, _, _ = make_service(FieldAliasStatus.PENDING)
    candidate = replace(
        candidates.candidate,
        schema_version="5.0.0",
        policy_version="field-alias-context-revision-v1"
        if proposal == "context"
        else candidates.candidate.policy_version,
    )
    source_schema = "5.0.0" if proposal == "context" else "4.0.0"
    with Session(engine) as session, session.begin():
        session.add(
            FieldSemanticCatalogVersionRow(
                catalog_version_id="catalog",
                tenant_id="tenant-a",
                schema_version=source_schema,
                catalog_version="catalog4",
                is_active=False,
                is_valid=invalid != "catalog",
                created_by="governor",
                created_at=NOW,
                invalidated_at=NOW if invalid == "catalog" else None,
                invalidated_reason="revoked" if invalid == "catalog" else None,
            )
        )
        session.flush()
        session.add(
            FieldSemanticAliasRow(
                alias_id="source",
                tenant_id="tenant-b" if invalid == "tenant" else "tenant-a",
                catalog_version_id="catalog",
                schema_version=source_schema,
                document_type="invoice",
                canonical_field_path="po_number" if invalid == "field" else "invoice_number",
                alias_text=candidate.alias_text,
                normalized_alias=candidate.normalized_alias,
                is_negative=False,
                status="suspended" if invalid == "status" else "approved",
                submitted_by="governor",
                submitted_at=NOW,
                reviewed_by="governor",
                reviewed_at=NOW,
                review_reason="prior governance",
                is_valid=True,
            )
        )
    repository = SQLAlchemyFieldAliasCandidateRepository(engine)
    save_proposal = (
        repository.save_context_proposal
        if proposal == "context"
        else repository.save_schema_proposal
    )
    if invalid:
        with pytest.raises(WorkflowPersistenceError):
            await save_proposal(candidate, "source")
    else:
        first = await save_proposal(candidate, "source")
        second = await save_proposal(candidate, "source")
        assert first == second and first.status is FieldAliasStatus.PENDING
        assert first.reviewed_by is None and first.revision == 1
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(FieldAliasCandidateSourceRow)) == 0
        assert session.scalar(select(func.count()).select_from(FieldAliasCandidateRow)) == (
            0 if invalid else 1
        )
    with pytest.raises(ValueError):
        await repository.save_pending(candidate, None)


class CandidateRepository:
    def __init__(self, candidate):
        self.candidate = candidate
        self.decisions = []

    async def get(self, tenant_id, candidate_id):
        return self.candidate if tenant_id == "tenant-a" and candidate_id == "candidate-a" else None

    async def list_competing(self, tenant_id, schema_version, document_type, normalized_alias):
        return (self.candidate,) if self.candidate is not None else ()

    async def get_decision_by_idempotency_hash(self, tenant_id, candidate_id, key_hash):
        return next(
            (item for item in self.decisions if item.idempotency_key_hash == key_hash),
            None,
        )

    async def decide(self, decision, *, tenant_id, expected_revision, audit_event=None):
        if decision in self.decisions:
            return self.candidate
        assert tenant_id == "tenant-a"
        assert expected_revision == self.candidate.revision
        self.decisions.append(decision)
        self.candidate = replace(
            self.candidate,
            status=decision.status,
            revision=decision.revision,
            reviewed_by=decision.reviewer_id,
            reviewed_at=decision.decided_at,
            review_reason=decision.reason,
            updated_at=decision.decided_at,
            promoted_catalog_version=(
                decision.promoted_catalog_version or self.candidate.promoted_catalog_version
            ),
        )
        return self.candidate


class AliasRepository:
    def __init__(self, aliases):
        self.aliases = aliases

    async def get_alias(self, tenant_id, alias_id):
        return next(
            (
                item
                for item in self.aliases
                if item.alias_id == alias_id and item.tenant_id == tenant_id
            ),
            None,
        )

    async def list_matching_aliases(self, tenant_id, schema_version, document_type, path, label):
        assert (tenant_id, schema_version, document_type, path, label) == (
            "tenant-a",
            "3.0.0",
            "invoice",
            "invoice_number",
            "采票号",
        )
        return tuple(self.aliases)

    async def list_catalog_sources(self, tenant_id, schema_version, versions):
        from invoice_intelligence.application.ports.field_semantics import CatalogAliasSource

        return tuple(
            CatalogAliasSource(a, "synthetic-decision")
            for a in self.aliases
            if a.tenant_id == tenant_id
            and a.schema_version == schema_version
            and a.catalog_version.value in versions
            and a.eligible_for_binding
        )

    async def list_catalog_versions(self, tenant_id, schema_version):
        return tuple(
            SimpleNamespace(catalog_version=v, is_valid=True)
            for v in {
                a.catalog_version.value
                for a in self.aliases
                if a.tenant_id == tenant_id and a.schema_version == schema_version
            }
        )


class Catalog:
    def __init__(self, aliases):
        self.aliases = aliases
        self.transitions = []

    async def decide_alias(self, tenant_id, alias_id, status, reviewer_id, reason, key, when):
        self.transitions.append((alias_id, status))
        index = next(i for i, item in enumerate(self.aliases) if item.alias_id == alias_id)
        self.aliases[index] = replace(
            self.aliases[index],
            status=status,
            is_valid=status is not FieldAliasStatus.INVALIDATED,
            reviewed_by=reviewer_id,
            reviewed_at=when,
            review_reason=reason,
        )


class Projection:
    def __init__(self):
        self.invalidated = []

    async def invalidate_catalog(self, tenant_id, schema_version, version, reason):
        self.invalidated.append(version.value)


def make_service(status=FieldAliasStatus.APPROVED):
    candidate = FieldAliasCandidate(
        candidate_id="candidate-a",
        scope=FieldAliasCandidateScope.TENANT,
        tenant_id="tenant-a",
        schema_version="3.0.0",
        document_type="invoice",
        canonical_field_path="invoice_number",
        alias_text="采票号",
        normalized_alias="采票号",
        policy_version="v1",
        context_anchors=(),
        status=status,
        canonical_collision=False,
        support_window_days=90,
        revision=1,
        submitted_at=NOW,
        updated_at=NOW,
        promoted_catalog_version=(
            FieldSemanticCatalogVersion("catalog-a")
            if status is not FieldAliasStatus.PENDING
            else None
        ),
        reviewed_by="reviewer-a" if status is not FieldAliasStatus.PENDING else None,
        reviewed_at=NOW if status is not FieldAliasStatus.PENDING else None,
        review_reason="prior decision" if status is not FieldAliasStatus.PENDING else None,
    )
    aliases = (
        [
            FieldAlias(
                alias_id=f"alias-{number}",
                tenant_id="tenant-a",
                schema_version="3.0.0",
                document_type="invoice",
                canonical_field_path="invoice_number",
                alias_text="采票号",
                normalized_alias="采票号",
                is_negative=False,
                context_anchors=(),
                catalog_version=FieldSemanticCatalogVersion(f"catalog-{number}"),
                status=status,
                submitted_by="reviewer-a",
                submitted_at=NOW,
                reviewed_by="reviewer-a",
                reviewed_at=NOW,
                review_reason="prior decision",
            )
            for number in (1, 2)
        ]
        if status is not FieldAliasStatus.PENDING
        else []
    )
    catalog = Catalog(aliases)
    candidates = CandidateRepository(candidate)
    projection = Projection()
    service = FieldAliasLearningService(
        catalog=catalog,
        alias_repository=AliasRepository(aliases),
        candidate_repository=candidates,
        conflict_repository=object(),
        index_projection_service=projection,
        policy=FieldAliasLearningPolicy(
            version="v1",
            support_window_days=90,
            min_distinct_documents=2,
            min_distinct_templates=1,
            min_distinct_reviewers=2,
            global_min_distinct_tenants=3,
        ),
        schema_version="3.0.0",
        fingerprint_salt="test-salt",
        template_fingerprint_salt="test-template-salt",
        global_hash_salt=None,
        global_hash_salt_version="v1",
        clock=lambda: NOW,
    )
    context = TrustedTenantContext(
        "tenant-a",
        "reviewer-b",
        frozenset({MemoryPermission.GOVERN_FIELD_ALIAS}),
    )
    return service, context, candidates, catalog, projection


@pytest.mark.asyncio
async def test_lock_affects_all_catalog_copies_and_replays_once():
    service, context, candidates, catalog, projection = make_service()
    result = await service.disable_tenant_alias(context, "candidate-a", "lock", "lock-key", 1)
    assert result.status is FieldAliasStatus.SUSPENDED
    assert {item[0] for item in catalog.transitions} == {"alias-1", "alias-2"}
    assert set(projection.invalidated) == {"catalog-1", "catalog-2"}
    assert len(candidates.decisions) == 1
    await service.disable_tenant_alias(context, "candidate-a", "lock", "lock-key", 1)
    assert len(catalog.transitions) == 2


@pytest.mark.asyncio
async def test_dncn_revision_preserves_old_source_and_replays_after_activation():
    from invoice_intelligence.domain.field_semantics import FieldContextAnchor, FieldContextRelation

    service, context, candidates, catalog, _ = make_service()
    candidates.candidate = replace(
        candidates.candidate,
        canonical_field_path="is_seal",
        alias_text="DN/CN标识",
        normalized_alias="dn/cn标识",
    )
    anchor = FieldContextAnchor(
        anchor_id="anchor",
        text="否",
        normalized_text="否",
        relation=FieldContextRelation.FOLLOWING,
        max_distance=1,
    )
    original = replace(
        catalog.aliases[0],
        canonical_field_path="is_seal",
        alias_text="DN/CN标识",
        normalized_alias="dn/cn标识",
        context_anchors=(anchor,),
    )
    definition = SimpleNamespace(aliases=(original,), negative_aliases=())
    service._catalog = SimpleNamespace(list_definitions=AsyncMock(return_value=(definition,)))
    service._aliases = SimpleNamespace(
        get_catalog_merge=AsyncMock(return_value=None),
        list_catalog_sources=AsyncMock(return_value=()),
        begin_catalog_merge=AsyncMock(),
        complete_catalog_merge=AsyncMock(),
    )
    service._populate_draft_catalog = AsyncMock()
    version = await service.revise_approved_context(context, "candidate-a", 1, "授权修订", "key")
    revised = service._populate_draft_catalog.await_args.kwargs["source_aliases"][0]
    assert not revised.context_anchors and original.context_anchors == (anchor,)
    assert not candidates.decisions
    service._aliases.get_catalog_merge.return_value = SimpleNamespace(status="ready")
    service._catalog.list_definitions.reset_mock()
    assert (
        await service.revise_approved_context(context, "candidate-a", 1, "授权修订", "key")
        == version
    )
    service._catalog.list_definitions.assert_not_awaited()
    service._populate_draft_catalog.assert_awaited_once()


@pytest.mark.asyncio
async def test_lock_recovers_after_aliases_changed_before_candidate_decision():
    service, context, candidates, catalog, projection = make_service()
    for index, alias in enumerate(catalog.aliases):
        catalog.aliases[index] = replace(alias, status=FieldAliasStatus.SUSPENDED)
    result = await service.disable_tenant_alias(context, "candidate-a", "lock", "lock-key", 1)
    assert result.status is FieldAliasStatus.SUSPENDED
    assert not catalog.transitions
    assert set(projection.invalidated) == {"catalog-1", "catalog-2"}
    assert len(candidates.decisions) == 1


@pytest.mark.asyncio
async def test_delete_revokes_copies_but_retains_candidate_decision():
    service, context, candidates, catalog, projection = make_service()
    result = await service.delete_tenant_alias(context, "candidate-a", "remove", "delete-key", 1)
    assert result.status is FieldAliasStatus.INVALIDATED
    assert all(item.status is FieldAliasStatus.INVALIDATED for item in catalog.aliases)
    assert all(not item.is_valid for item in catalog.aliases)
    assert set(projection.invalidated) == {"catalog-1", "catalog-2"}
    assert len(candidates.decisions) == 1


@pytest.mark.asyncio
async def test_delete_pending_candidate_does_not_revoke_other_aliases():
    service, context, candidates, catalog, projection = make_service(FieldAliasStatus.PENDING)
    result = await service.delete_tenant_alias(context, "candidate-a", "remove", "delete-key", 1)
    assert result.status is FieldAliasStatus.INVALIDATED
    assert not catalog.transitions
    assert not projection.invalidated
    assert len(candidates.decisions) == 1


@pytest.mark.asyncio
async def test_legacy_catalog_alias_can_be_revoked_without_candidate():
    service, context, candidates, catalog, projection = make_service()
    candidates.candidate = None
    result = await service.govern_catalog_alias(
        context,
        "alias-1",
        "remove",
        "legacy-delete",
        FieldAliasStatus.INVALIDATED,
    )
    assert result.status is FieldAliasStatus.INVALIDATED
    assert all(not item.is_valid for item in catalog.aliases)
    assert set(projection.invalidated) == {"catalog-1", "catalog-2"}


@pytest.mark.asyncio
async def test_legacy_catalog_lock_replay_and_tenant_scope():
    service, context, candidates, catalog, projection = make_service()
    candidates.candidate = None
    result = await service.govern_catalog_alias(
        context,
        "alias-1",
        "lock",
        "legacy-lock",
        FieldAliasStatus.SUSPENDED,
    )
    assert result.status is FieldAliasStatus.SUSPENDED
    assert all(item.status is FieldAliasStatus.SUSPENDED for item in catalog.aliases)
    await service.govern_catalog_alias(
        context,
        "alias-1",
        "lock",
        "legacy-lock",
        FieldAliasStatus.SUSPENDED,
    )
    assert len(catalog.transitions) == 2
    assert set(projection.invalidated) == {"catalog-1", "catalog-2"}

    from invoice_intelligence.application.errors import ResourceNotFoundError

    other = replace(context, tenant_id="tenant-b")
    with pytest.raises(ResourceNotFoundError):
        await service.govern_catalog_alias(
            other,
            "alias-1",
            "lock",
            "other-lock",
            FieldAliasStatus.SUSPENDED,
        )


@pytest.mark.asyncio
async def test_catalog_alias_with_candidate_uses_candidate_governance():
    service, context, _, _, _ = make_service()
    from invoice_intelligence.application.errors import ResourceConflictError

    with pytest.raises(ResourceConflictError):
        await service.govern_catalog_alias(
            context,
            "alias-1",
            "lock",
            "legacy-lock",
            FieldAliasStatus.SUSPENDED,
        )


@pytest.mark.asyncio
async def test_approval_accepts_one_application_without_diversity_gate():
    service, context, candidates, catalog, _ = make_service(FieldAliasStatus.PENDING)

    async def summarize_support(tenant_id, candidate_id, as_of):
        return FieldAliasSupportSummary(
            candidate_id=candidate_id,
            window_started_at=NOW,
            window_ended_at=as_of,
            source_count=1,
            distinct_documents=1,
            distinct_templates=0,
            distinct_reviewers=1,
        )

    async def list_competing(*args):
        return (candidates.candidate,)

    async def list_definitions(*args):
        return (
            FieldSemanticDefinition(
                schema_version="3.0.0",
                document_type="invoice",
                canonical_field_path="invoice_number",
                display_name="发票号码",
                description="号码",
                value_type="string",
                aliases=(),
                negative_aliases=(),
                context_anchors=(),
                catalog_version=FieldSemanticCatalogVersion("catalog-base"),
                tenant_scope="tenant-a",
                is_valid=True,
            ),
        )

    async def no_conflicts(*args):
        return ()

    async def no_catalog_conflict(*args):
        return None

    async def no_op(*args, **kwargs):
        return None

    candidates.summarize_support = summarize_support
    candidates.list_competing = list_competing
    catalog.list_definitions = list_definitions
    catalog.register_catalog_version = no_op
    service._conflicts = SimpleNamespace(list_open_for_alias_candidate=no_conflicts)
    service._record_catalog_alias_conflict = no_catalog_conflict
    service._populate_draft_catalog = no_op

    result = await service.approve_tenant_candidate(
        context,
        "candidate-a",
        "approve",
        "approval-key",
        1,
    )
    assert result.candidate.status is FieldAliasStatus.APPROVED
    assert result.support.distinct_templates == 0


@pytest.mark.asyncio
async def test_application_count_is_all_time_and_tenant_scoped():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(
        engine,
        tables=[
            FieldAliasCandidateRow.__table__,
            FieldAliasCandidateSourceRow.__table__,
        ],
    )
    with Session(engine) as session, session.begin():
        for tenant in ("tenant-a", "tenant-b"):
            session.add(
                FieldAliasCandidateRow(
                    candidate_id=f"candidate-{tenant}",
                    scope="tenant",
                    tenant_id=tenant,
                    schema_version="3.0.0",
                    document_type="invoice",
                    canonical_field_path="invoice_number",
                    alias_text="采票号",
                    normalized_alias="采票号",
                    policy_version="v1",
                    context_anchors_json=[],
                    status="pending",
                    canonical_collision=False,
                    support_window_days=90,
                    revision=1,
                    submitted_at=NOW,
                    updated_at=NOW,
                )
            )
        session.flush()
        for index in range(3):
            tenant = "tenant-a" if index < 2 else "tenant-b"
            session.add(
                FieldAliasCandidateSourceRow(
                    support_id=f"support-{index}",
                    candidate_id=f"candidate-{tenant}",
                    tenant_id=tenant,
                    document_id=f"document-{index}",
                    run_id=f"run-{index}",
                    evidence_id=f"evidence-{index}",
                    binding_decision_id=f"decision-{index}",
                    reviewer_id="reviewer-a",
                    source_catalog_version="catalog-base",
                    reason="observed label",
                    template_fingerprint=None,
                    occurred_at=NOW,
                )
            )
    repository = SQLAlchemyFieldAliasCandidateRepository(engine)
    assert await repository.count_sources("tenant-a", "candidate-tenant-a") == 2
    assert await repository.count_sources("tenant-b", "candidate-tenant-b") == 1
    from invoice_intelligence.application.errors import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        await repository.count_sources("tenant-a", "candidate-tenant-b")
