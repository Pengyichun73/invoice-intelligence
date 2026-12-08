"""确认正确直接送审；不要求自动评分或模式资格通过。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_field_patterns import example as make_example

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.admission_alias_learning import (
    AdmissionAliasLearningService,
    alias_source_diagnostic,
    confirmed_alias_source,
)
from invoice_intelligence.application.services.memory_admission import MemoryAdmissionService
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import ExampleLabelType
from invoice_intelligence.domain.field_semantics import (
    FieldAliasStatus,
    FieldBindingDecisionAuthority,
    FieldBindingDecisionSummary,
    FieldBindingEvidence,
    FieldBindingStatus,
    FieldSemanticCatalogVersion,
    FieldValueAssociation,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import WorkflowIdentity


def fixture():
    example = replace(make_example("invoice_number", "SYNTHETIC-123"), schema_version="5.0.0")
    decision = FieldBindingDecisionSummary(
        "binding-1",
        "evidence-1",
        example.document_type,
        example.schema_version,
        FieldBindingStatus.REVIEW_REQUIRED,
        None,
        ("field_binding.score_below_threshold",),
        FieldSemanticCatalogVersion("catalog-1"),
        None,
        "policy",
        FieldBindingDecisionAuthority.DETERMINISTIC_POLICY,
        0.5,
        0.4,
        0.1,
        True,
    )
    link = FieldBindingEvidence(
        "evidence-1",
        example.document_id,
        1,
        "image-1",
        "合成票号",
        "合成票号",
        (),
        bounding_box=(10, 10, 100, 30),
        binding_decision=decision,
        current_value_text="SYNTHETIC-123",
        current_value_box=(110, 10, 180, 30),
        current_value_source="ocr:adjacent",
        current_value_unique=False,
        association_verified=False,
        human_association_confirmed=False,
        association_candidates=(
            FieldValueAssociation(
                example.field_path,
                (110, 10, 180, 30),
                "SYNTHETIC-123",
                "scope-1",
                "adjacent",
                0.2,
            ),
        ),
    )
    admission = SimpleNamespace(
        tenant_id=example.tenant_id,
        example_id=example.example_id,
        status=MemoryAdmissionStatus.APPROVED,
        current_decision_id="admission-1",
    )
    queries = SimpleNamespace(
        get_result=AsyncMock(
            return_value=SimpleNamespace(document_id=example.document_id, payload={})
        ),
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                identity=WorkflowIdentity(
                    "thread-1",
                    example.run_id,
                    example.document_id,
                )
            )
        ),
    )
    documents = SimpleNamespace(
        get_document=AsyncMock(return_value=SimpleNamespace(checksum="a" * 64))
    )
    learning = SimpleNamespace(
        record_human_mapping=AsyncMock(
            return_value=SimpleNamespace(
                candidate=SimpleNamespace(
                    candidate_id="candidate-1", status=FieldAliasStatus.PENDING
                ),
                support=SimpleNamespace(support_id="support-1"),
            )
        )
    )
    outcomes = {}

    async def load(tenant, document, key):
        return outcomes.get((tenant, document, key))

    async def store(tenant, document, key, payload):
        outcomes[(tenant, document, key)] = payload

    artifacts = SimpleNamespace(
        load_admission_alias_outcome=AsyncMock(side_effect=load),
        store_admission_alias_outcome=AsyncMock(side_effect=store),
    )
    codec = SimpleNamespace(load=Mock(return_value=SimpleNamespace(field_binding_evidence=(link,))))
    service = AdmissionAliasLearningService(
        queries, documents, codec, InvoiceExtraction, learning, artifacts
    )
    return service, example, admission, link, learning


@pytest.mark.asyncio
async def test_confirmed_value_submits_low_score_without_another_mapping_review():
    service, example, admission, link, learning = fixture()
    original = replace(link)
    result = await service.reconcile(example, admission)
    assert result["status"] == "submitted" and result["candidate_status"] == "pending"
    kwargs = learning.record_human_mapping.await_args.kwargs
    assert kwargs["reviewer_id"] == example.reviewer_id
    assert kwargs["binding_decision_id"] == "binding-1"
    assert kwargs["canonical_field_path"] == example.field_path
    assert kwargs["evidence"] == original
    assert link == original and admission.status is MemoryAdmissionStatus.APPROVED
    assert await service.reconcile(example, admission) == result
    assert await service.read(example, admission) == result
    learning.record_human_mapping.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "", "  ", "NULL", "null", "None"])
async def test_empty_values_do_not_submit(value):
    service, example, admission, _, learning = fixture()
    example = replace(example, reviewed_value=value, model_value=value)
    assert (await service.reconcile(example, admission))["reason_code"] == "empty_value_excluded"
    learning.record_human_mapping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["invoice_date", "bookkeeping_datetime"])
async def test_dates_do_not_submit(field):
    service, example, admission, _, learning = fixture()
    assert (await service.reconcile(replace(example, field_path=field), admission))[
        "reason_code"
    ] == "date_field_excluded"
    learning.record_human_mapping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("readability", ["missing", "unreadable"])
async def test_unrecognized_values_do_not_submit(readability):
    service, example, admission, _, learning = fixture()
    example = replace(
        example,
        evidence_reference=replace(
            example.evidence_reference,
            readability=readability,
        ),
    )
    assert (await service.reconcile(example, admission))[
        "reason_code"
    ] == "unrecognized_value_excluded"
    learning.record_human_mapping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pending", "corrected", "negative", "invalid"])
async def test_only_valid_admitted_confirmations_submit(kind):
    service, example, admission, _, learning = fixture()
    if kind == "pending":
        admission.status = MemoryAdmissionStatus.PENDING
    elif kind == "corrected":
        example = replace(
            example,
            label_type=ExampleLabelType.CORRECTED,
            source_event_id="event-1",
            correction_reason="synthetic",
            reviewed_value="CORRECTED-123",
        )
    elif kind == "negative":
        example = replace(
            example,
            label_type=ExampleLabelType.CONFIRMED_INCORRECT,
            correction_reason="synthetic",
            reviewed_value=None,
        )
    else:
        example = replace(
            example,
            is_valid=False,
            invalidated_reason="synthetic",
            invalidated_at=example.created_at,
        )
    assert (await service.reconcile(example, admission))["status"] == "skipped"
    learning.record_human_mapping.assert_not_awaited()


@pytest.mark.parametrize("kind", ["multiple", "wrong_value", "search_only", "role", "document"])
def test_saved_field_association_required_but_no_score_gate(kind):
    _, example, _, link, _ = fixture()
    links = (link,)
    if kind == "multiple":
        links = (
            link,
            replace(
                link,
                evidence_id="evidence-2",
                binding_decision=replace(
                    link.binding_decision, evidence_id="evidence-2", decision_id="binding-2"
                ),
            ),
        )
    elif kind == "wrong_value":
        links = (replace(link, current_value_text="OTHER-123"),)
    elif kind == "search_only":
        links = (
            replace(link, association_candidates=(), candidate_field_paths=(example.field_path,)),
        )
    elif kind == "role":
        links = (replace(link, role_conflicts=("seller_name",)),)
    else:
        links = (replace(link, document_id="other-document"),)
    assert confirmed_alias_source(example, links) is None


def test_alias_source_diagnostic_explains_missing_binding_parts():
    _, example, _, link, _ = fixture()
    assert alias_source_diagnostic(example, ())[1] == "label_observation_missing"
    assert (
        alias_source_diagnostic(example, (replace(link, current_value_box=None),))[1]
        == "value_box_missing"
    )
    assert (
        alias_source_diagnostic(example, (replace(link, binding_decision=None),))[1]
        == "binding_decision_missing"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,code",
    [
        ("Alias is rejected, locked, or deleted", "alias_locked"),
        ("Alias already exists in the current field catalog", "already_in_catalog"),
        ("Ambiguous alias requires verified structural context", "label_context_missing"),
    ],
)
async def test_governance_skips_are_explicit(message, code):
    service, example, admission, _, learning = fixture()
    learning.record_human_mapping.side_effect = ResourceConflictError(message)
    assert (await service.reconcile(example, admission))["reason_code"] == code
    assert (await service.read(example, admission))["reason_code"] == code
    assert admission.status is MemoryAdmissionStatus.APPROVED


@pytest.mark.asyncio
async def test_failure_keeps_admission_and_retry_reuses_source():
    service, example, admission, _, learning = fixture()
    learned = learning.record_human_mapping.return_value
    learning.record_human_mapping.side_effect = RuntimeError("synthetic")
    assert (await service.reconcile(example, admission))["status"] == "deferred"
    assert admission.status is MemoryAdmissionStatus.APPROVED
    learning.record_human_mapping.side_effect = None
    learning.record_human_mapping.return_value = learned
    assert (await service.reconcile(example, admission))["status"] == "submitted"


@pytest.mark.asyncio
async def test_cross_tenant_rejected_before_reading_source():
    service, example, admission, _, learning = fixture()
    admission.tenant_id = "other-tenant"
    with pytest.raises(ResourceConflictError):
        await service.reconcile(example, admission)
    service._queries.get_result.assert_not_awaited()
    learning.record_human_mapping.assert_not_awaited()


@pytest.mark.asyncio
async def test_automatic_admission_hook_does_not_depend_on_projection():
    service, example, admission, _, learning = fixture()
    admission_service = object.__new__(MemoryAdmissionService)
    admission_service._admission_alias_learning = service
    admission_service._projection_service = None
    assert await admission_service._reconcile_projection(example, admission)
    learning.record_human_mapping.assert_awaited_once()


@pytest.mark.asyncio
async def test_candidate_support_recovers_after_outcome_write_failure():
    service, example, admission, _, learning = fixture()
    store = service._artifacts.store_admission_alias_outcome.side_effect
    service._artifacts.store_admission_alias_outcome.side_effect = RuntimeError("synthetic")
    assert (await service.reconcile(example, admission))["status"] == "deferred"
    first = learning.record_human_mapping.await_args.kwargs
    service._artifacts.store_admission_alias_outcome.side_effect = store
    assert (await service.reconcile(example, admission))["status"] == "submitted"
    assert learning.record_human_mapping.await_args.kwargs == first


@pytest.mark.asyncio
async def test_outcome_immutable_and_tenant_scoped():
    from test_reviewed_source_artifacts import memory_service

    artifacts, records, _ = memory_service()
    payload = {"status": "submitted", "candidate_id": "synthetic-candidate"}
    await artifacts.store_admission_alias_outcome("tenant", "document", "key", payload)
    await artifacts.store_admission_alias_outcome("tenant", "document", "key", payload)
    assert len(records) == 1
    assert await artifacts.load_admission_alias_outcome("tenant", "document", "key") == payload
    assert await artifacts.load_admission_alias_outcome("other", "document", "key") is None
    with pytest.raises(ResourceConflictError):
        await artifacts.store_admission_alias_outcome(
            "tenant", "document", "key", {"status": "changed"}
        )


def test_admission_detail_exposes_candidate_without_source_qualification():
    from invoice_intelligence.api.presenters import present_memory_admission_detail
    from invoice_intelligence.application.services.memory_governance import (
        MemoryAdmissionDetail,
        MemoryAdmissionGovernanceItem,
    )

    _, example, admission, _, _ = fixture()
    admission.policy_version = "policy"
    admission.created_at = admission.updated_at = example.created_at
    admission.revision = 1
    payload = {"status": "submitted", "candidate_id": "candidate-1", "candidate_status": "pending"}
    detail = MemoryAdmissionDetail(
        MemoryAdmissionGovernanceItem(admission, example),
        (),
        (),
        (),
        alias_candidate_submission=payload,
    )
    presented = present_memory_admission_detail(detail)
    assert presented.alias_candidate_submission == payload
    assert presented.source_evidence_summary is None


@pytest.mark.asyncio
async def test_sqlite_candidate_and_support_are_pending_and_idempotent():
    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    from invoice_intelligence.application.services.field_alias_learning import (
        FieldAliasLearningPolicy,
        FieldAliasLearningService,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_field_semantics import (
        SQLAlchemyFieldAliasCandidateRepository,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        Base,
        FieldAliasCandidateRow,
        FieldAliasCandidateSourceRow,
    )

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
    service, example, admission, link, _ = fixture()
    candidates = SQLAlchemyFieldAliasCandidateRepository(engine)
    catalog = SimpleNamespace(
        list_definitions=AsyncMock(
            return_value=(
                SimpleNamespace(
                    is_valid=True,
                    canonical_field_path=example.field_path,
                    display_name="发票号",
                    schema_version=example.schema_version,
                    aliases=(),
                ),
            )
        )
    )
    service._learning = FieldAliasLearningService(
        catalog=catalog,
        alias_repository=SimpleNamespace(),
        candidate_repository=candidates,
        conflict_repository=SimpleNamespace(),
        index_projection_service=None,
        policy=FieldAliasLearningPolicy("policy", 90, 2, 1, 2, 3),
        schema_version=example.schema_version,
        fingerprint_salt="test-salt",
        template_fingerprint_salt="test-template-salt",
        global_hash_salt=None,
        global_hash_salt_version="v1",
    )
    try:
        first = await service.reconcile(example, admission)
        assert first["status"] == "submitted"
        candidate = await candidates.get(example.tenant_id, first["candidate_id"])
        assert candidate.status is FieldAliasStatus.PENDING
        assert candidate.reviewed_by is None and candidate.promoted_catalog_version is None
        # 模拟候选已持久化但结果对象尚未写入：仍只登记一次支持。
        service._artifacts.load_admission_alias_outcome = AsyncMock(return_value=None)
        assert (await service.reconcile(example, admission))["candidate_id"] == first[
            "candidate_id"
        ]
        supports = await candidates.list_sources(example.tenant_id, first["candidate_id"])
        assert len(supports) == 1 and supports[0].reviewer_id == example.reviewer_id
        assert supports[0].evidence_id == link.evidence_id
        assert await candidates.get("other-tenant", first["candidate_id"]) is None
        with Session(engine) as session:
            assert session.scalar(select(func.count()).select_from(FieldAliasCandidateRow)) == 1
            assert (
                session.scalar(select(func.count()).select_from(FieldAliasCandidateSourceRow)) == 1
            )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_human_approval_and_idempotent_replay_submit_once():
    from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
    from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext

    learning_service, example, admission, _, learning = fixture()
    admission.status = MemoryAdmissionStatus.PENDING
    admission.revision = 1
    decisions = []

    async def append(decision, **kwargs):
        decisions.append(decision)
        admission.status = decision.status
        admission.revision = decision.revision
        admission.current_decision_id = decision.decision_id
        return admission

    governance = object.__new__(MemoryGovernanceService)
    governance._admission_alias_learning = learning_service
    governance._admission_policy_version = "policy"
    governance._require_admission = AsyncMock(return_value=admission)
    governance._get_example = AsyncMock(return_value=example)
    governance._admissions = SimpleNamespace(
        list_decisions=AsyncMock(side_effect=lambda *args: tuple(decisions)),
        list_assessments=AsyncMock(return_value=()),
        append_decision=AsyncMock(side_effect=append),
    )
    governance._conflicts = SimpleNamespace(list_open_for_example=AsyncMock(return_value=()))
    governance._governance = SimpleNamespace(
        get_audit_by_idempotency_hash=AsyncMock(return_value=None)
    )
    governance._model_calls = None
    governance._projection_service = None
    governance._validate_human_approval = Mock()
    context = TrustedTenantContext(
        example.tenant_id, "governor", frozenset({MemoryPermission.GOVERN})
    )
    first = await governance.decide_admission(
        context,
        "admission-1",
        MemoryAdmissionStatus.APPROVED,
        reason="synthetic approval",
        expected_revision=1,
        idempotency_key="synthetic-key",
    )
    assert first.alias_candidate_submission["status"] == "submitted"
    replay = await governance.decide_admission(
        context,
        "admission-1",
        MemoryAdmissionStatus.APPROVED,
        reason="synthetic approval",
        expected_revision=1,
        idempotency_key="synthetic-key",
    )
    assert replay.alias_candidate_submission == first.alias_candidate_submission
    learning.record_human_mapping.assert_awaited_once()
    assert learning.record_human_mapping.await_args.kwargs["reviewer_id"] == example.reviewer_id
