"""失败恢复只使用合成数据，验证来源门禁及事务防重。"""

import json
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, insert, select, update
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import ResourceConflictError, WorkflowPersistenceError
from invoice_intelligence.application.ports.examples import ProjectionRecoveryAuthorization
from invoice_intelligence.application.services.example_index_projection import (
    ExampleIndexProjectionService,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import (
    ExampleIndexProjectionState,
    ExampleProjectionContract,
    IndexProjectionStatus,
    IndexVersion,
)
from invoice_intelligence.domain.governance import GovernanceAction, GovernanceAuditEvent
from invoice_intelligence.infrastructure.persistence.sqlalchemy_examples import (
    SQLAlchemyExampleRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExampleIndexProjectionRow as P,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    IndexVersionRow as V,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryAdmissionRecordRow as A,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    MemoryGovernanceAuditRow as G,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ReviewedExampleRow as E,
)

NOW = datetime(2026, 10, 19, tzinfo=UTC)
INDEX = IndexVersion("candidate")


def projection():
    return ExampleIndexProjectionState(
        "a" * 64, "tenant", "example", INDEX, IndexProjectionStatus.FAILED, 1,
        None, "projection_source_pattern_unverified", None, NOW, NOW, None, None,
    )


@pytest.fixture
def service():
    source = SimpleNamespace(resolve_pattern=AsyncMock(return_value=SimpleNamespace(
        payload=lambda: {"version": "synthetic"},
    )))
    report = {"artifact_reference": {"object_id": "fixed", "checksum": "b" * 64},
              "items": [{"example_id": "example", "status": "eligible",
                         "field_path": "attribute_1", "run_id": "synthetic",
                         "admission_revision": 1, "example_fingerprint": "fingerprint",
                         "pattern_checksum": sha256(json.dumps(
                             {"version": "synthetic"}, sort_keys=True,
                         ).encode()).hexdigest()}]}
    manifests = SimpleNamespace(
        is_sealed=AsyncMock(return_value=False), source_report=AsyncMock(return_value=report),
    )
    repository = SimpleNamespace(
        get_index_governance=AsyncMock(return_value=SimpleNamespace(
            is_valid=True, is_active=False, schema_version="5.0.0",
            projection_contract=ExampleProjectionContract.FIELD_PATTERN_V1,
        )),
        list_failed_projections=AsyncMock(return_value=((projection(), True),)),
        get_eligible_by_ids=AsyncMock(return_value=(SimpleNamespace(
            example_id="example", fingerprint="fingerprint",
        ),)),
        requeue_verified_failures=AsyncMock(return_value=1),
    )
    admissions = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(
        revision=1, status=MemoryAdmissionStatus.APPROVED,
    )))
    result = ExampleIndexProjectionService(
        projection_repository=repository, admission_repository=admissions,
        redactor=SimpleNamespace(), index_store=SimpleNamespace(),
        dense_embedding_provider=SimpleNamespace(), sparse_embedding_provider=None,
        redaction_policy_version="synthetic", pattern_source=source, index_manifests=manifests,
    )
    return result, repository, admissions, source, manifests


@pytest.mark.asyncio
async def test_recovery_preview_does_not_write_and_commit_revalidates(service):
    s, repository, admissions, source, _ = service
    preview = await s.preview_failed_recovery("tenant", INDEX)
    assert preview["items"][0]["eligible"] is True
    repository.requeue_verified_failures.assert_not_awaited()
    source.resolve_pattern.assert_awaited_once_with(
        repository.get_eligible_by_ids.return_value[0], index_version=INDEX,
        persist_validation=False,
    )
    result = await s.recover_failed_projections(
        "tenant", INDEX, preview["expected_digest"], "operator", "synthetic", None,
    )
    assert result["requeued"] == 1
    assert admissions.get.await_count == 2
    authorization = repository.requeue_verified_failures.await_args.args[2][0]
    assert authorization.projection.attempt_count == 1
    audit = repository.requeue_verified_failures.await_args.args[3]
    assert "projection_source_pattern_unverified" in audit.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revision", "suspended", "pattern", "budget", "checksum"])
async def test_recovery_refuses_changed_or_unverified_sources(service, change):
    s, repository, admissions, source, _ = service
    if change == "revision":
        admissions.get.return_value.revision = 2
    elif change == "suspended":
        admissions.get.return_value.status = MemoryAdmissionStatus.SUSPENDED
    elif change == "pattern":
        source.resolve_pattern.return_value = None
    elif change == "budget":
        repository.list_failed_projections.return_value = ((projection(), False),)
    else:
        source.resolve_pattern.return_value.payload = lambda: {"changed": True}
    preview = await s.preview_failed_recovery("tenant", INDEX)
    assert preview["items"][0]["eligible"] is False
    assert (await s.recover_failed_projections(
        "tenant", INDEX, preview["expected_digest"], "operator", "synthetic", None,
    ))["requeued"] == 0
    repository.requeue_verified_failures.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_rejects_stale_preview_and_authorization_read_failure(service):
    s, repository, admissions, _, _ = service
    preview = await s.preview_failed_recovery("tenant", INDEX)
    admissions.get.return_value.revision = 2
    with pytest.raises(ResourceConflictError, match="preview changed"):
        await s.recover_failed_projections(
            "tenant", INDEX, preview["expected_digest"], "operator", "synthetic", None,
        )
    admissions.get.side_effect = TimeoutError("synthetic")
    with pytest.raises(TimeoutError):
        await s.preview_failed_recovery("tenant", INDEX)
    repository.requeue_verified_failures.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed", [True, False])
async def test_recovery_blocks_sealed_and_active_indexes(service, sealed):
    s, repository, _, _, manifests = service
    manifests.is_sealed.return_value = sealed
    repository.get_index_governance.return_value.is_active = not sealed
    with pytest.raises(ResourceConflictError):
        await s.preview_failed_recovery("tenant", INDEX)


@pytest.fixture
def database():
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine, tables=[V.__table__, P.__table__, E.__table__,
                                            A.__table__, G.__table__])
    with engine.begin() as c:
        version_id = SQLAlchemyExampleRepository._version_id("index", "tenant", "candidate")
        c.execute(insert(V), dict(index_version_id=version_id, tenant_id="tenant",
                                 version="candidate", schema_version="5.0.0",
                                 dense_model_version_id="dense", prompt_version_id="prompt",
                                 is_active=False, is_valid=True, created_at=NOW))
        c.execute(insert(E), dict(
            example_id="example", tenant_id="tenant", replay_key="replay",
            semantic_fingerprint="fingerprint", source_feedback_id="feedback",
            document_id="document", run_id="synthetic", document_type="InvoiceExtraction",
            field_path="attribute_1", schema_version="5.0.0", catalog_version="catalog",
            model_version_id="model", prompt_version_id="prompt", label_type="confirmed_correct",
            evidence_reference_json={}, reviewer_id="operator", is_reviewed=True, is_valid=True,
            occurrence_count=1, created_at=NOW, updated_at=NOW, last_seen_at=NOW,
        ))
        c.execute(insert(A), dict(example_id="example", tenant_id="tenant",
                                 schema_version="5.0.0", status="approved",
                                 current_decision_id="decision", policy_version="policy",
                                 revision=1, attempt_count=0, created_at=NOW, updated_at=NOW))
        c.execute(insert(P), dict(projection_id="a" * 64, tenant_id="tenant",
                                 example_id="example", index_version_id=version_id, status="failed",
                                 attempt_count=1,
                                 last_error_code="projection_source_pattern_unverified",
                                 created_at=NOW, updated_at=NOW))
    repository = SQLAlchemyExampleRepository(engine)
    yield engine, repository
    engine.dispose()


def audit():
    return GovernanceAuditEvent("audit", "tenant", GovernanceAction.REBUILD_INDEX,
                                "index_version", "candidate", "operator", "synthetic failure audit",
                                "candidate", None, "c" * 64, NOW)


@pytest.mark.asyncio
async def test_sqlite_recovery_preserves_attempt_and_rejects_replay(database):
    engine, repository = database
    snapshot = (await repository.list_failed_projections("tenant", INDEX))[0][0]
    authorization = ProjectionRecoveryAuthorization(snapshot, "fingerprint", 1)
    assert await repository.requeue_verified_failures(
        "tenant", INDEX, (authorization,), audit(),
    ) == 1
    with engine.connect() as c:
        row = c.execute(select(P.status, P.attempt_count)).one()
        assert tuple(row) == ("pending", 1)
        assert c.execute(select(G.audit_id)).scalar_one() == "audit"
    with pytest.raises(WorkflowPersistenceError, match="snapshot changed"):
        await repository.requeue_verified_failures("tenant", INDEX, (authorization,), audit())


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revision", "tenant", "active", "exhausted"])
async def test_sqlite_recovery_cas_rejects_dynamic_changes(database, change):
    engine, repository = database
    snapshot = (await repository.list_failed_projections("tenant", INDEX))[0][0]
    authorization = ProjectionRecoveryAuthorization(snapshot, "fingerprint", 1)
    with engine.begin() as c:
        if change == "revision":
            c.execute(update(A).values(revision=2))
        elif change == "tenant":
            c.execute(update(P).values(tenant_id="other"))
        elif change == "active":
            c.execute(update(V).values(is_active=True))
        else:
            c.execute(update(P).values(attempt_count=5))
    with pytest.raises(WorkflowPersistenceError):
        await repository.requeue_verified_failures("tenant", INDEX, (authorization,), audit())
    with engine.connect() as c:
        assert c.execute(select(P.status)).scalar_one() == "failed"
        assert c.execute(select(G.audit_id)).first() is None
