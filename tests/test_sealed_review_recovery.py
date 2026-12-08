import json
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, insert, select, update
from sqlalchemy.pool import StaticPool

from invoice_intelligence.application.errors import (
    ResourceConflictError,
    WorkflowIdentityError,
    WorkflowPersistenceError,
)
from invoice_intelligence.application.services.accuracy_publication import (
    AccuracyPublicationService,
)
from invoice_intelligence.application.services.example_index_projection import (
    ExampleIndexProjectionService,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.reviewed_run_recovery import (
    ReviewedRunRecoveryService,
)
from invoice_intelligence.domain.examples import ExampleProjectionContract, IndexVersion
from invoice_intelligence.domain.governance import (
    GovernanceAction,
    GovernanceAuditEvent,
    MemoryPermission,
    TrustedTenantContext,
)
from invoice_intelligence.domain.workflow import WorkflowIdentity
from invoice_intelligence.infrastructure.persistence.sqlalchemy_examples import (
    SQLAlchemyExampleRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExampleIndexProjectionRow,
    IndexVersionRow,
    MemoryGovernanceAuditRow,
)
from invoice_intelligence.workflow.runner import InvoiceWorkflowRunner


@pytest.mark.asyncio
async def test_sealed_index_never_schedules_or_claims_new_approved_cases():
    index = IndexVersion("sealed")
    repository = SimpleNamespace(
        get_active_version=AsyncMock(return_value=index),
        get_index_governance=AsyncMock(
            return_value=SimpleNamespace(
                is_active=True,
                is_valid=True,
                schema_version="5.0.0",
                projection_contract=ExampleProjectionContract.FIELD_PATTERN_V1,
            )
        ),
        schedule=AsyncMock(),
        claim_pending=AsyncMock(),
    )
    service = ExampleIndexProjectionService(
        projection_repository=repository,
        admission_repository=object(),
        redactor=object(),
        index_store=object(),
        dense_embedding_provider=object(),
        sparse_embedding_provider=None,
        redaction_policy_version="v1",
        index_manifests=SimpleNamespace(is_sealed=AsyncMock(return_value=True)),
    )
    assert await service.schedule_approved_example("tenant", "new", "5.0.0") is None
    with pytest.raises(ResourceConflictError, match="Sealed example index"):
        await service.project_pending("tenant", index)
    repository.schedule.assert_not_awaited()
    repository.claim_pending.assert_not_awaited()


def repository_fixture():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (
        IndexVersionRow.__table__,
        ExampleIndexProjectionRow.__table__,
        MemoryGovernanceAuditRow.__table__,
    ):
        table.create(engine)
    now = datetime.now(UTC)
    with engine.begin() as c:
        c.execute(
            insert(IndexVersionRow),
            {
                "index_version_id": "version",
                "tenant_id": "tenant",
                "version": "sealed",
                "schema_version": "5.0.0",
                "dense_model_version_id": "dense",
                "prompt_version_id": "prompt",
                "is_active": True,
                "is_valid": True,
                "created_at": now,
            },
        )
        for name, status, checksum in [
            ("original", "indexed", "a" * 64),
            ("extra", "failed", None),
        ]:
            c.execute(
                insert(ExampleIndexProjectionRow),
                {
                    "projection_id": name,
                    "example_id": name,
                    "tenant_id": "tenant",
                    "index_version_id": "version",
                    "status": status,
                    "projection_checksum": checksum,
                    "attempt_count": 1,
                    "created_at": now,
                    "updated_at": now,
                },
            )
    retained = {"original": "a" * 64}
    digest = sha256(
        json.dumps(["tenant", "sealed", retained], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    audit = GovernanceAuditEvent(
        "audit",
        "tenant",
        GovernanceAction.REBUILD_INDEX,
        "index_version",
        "sealed",
        "admin",
        "compensation",
        "sealed",
        None,
        "b" * 64,
        now,
    )
    return engine, SQLAlchemyExampleRepository(engine), retained, digest, audit


@pytest.mark.asyncio
async def test_compensation_preserves_original_projection_and_writes_atomic_audit():
    engine, repository, retained, digest, audit = repository_fixture()
    extras, snapshot = await repository.compensate_projection_membership(
        "tenant", IndexVersion("sealed"), retained, digest
    )
    assert extras == ("extra",)
    await repository.compensate_projection_membership(
        "tenant", IndexVersion("sealed"), retained, digest, snapshot=snapshot, audit=audit
    )
    with engine.connect() as c:
        assert c.execute(select(ExampleIndexProjectionRow.example_id)).scalars().all() == [
            "original"
        ]
        assert c.execute(select(MemoryGovernanceAuditRow.audit_id)).scalar_one() == "audit"
    assert (
        await repository.compensate_projection_membership(
            "tenant", IndexVersion("sealed"), retained, digest
        )
    )[0] == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["digest", "tenant", "original", "busy", "snapshot"])
async def test_compensation_rejects_drift_and_cross_tenant_without_deletion(failure):
    engine, repository, retained, digest, audit = repository_fixture()
    _, snapshot = await repository.compensate_projection_membership(
        "tenant", IndexVersion("sealed"), retained, digest
    )
    tenant = "other" if failure == "tenant" else "tenant"
    if failure in {"original", "busy", "snapshot"}:
        with engine.begin() as c:
            change = (
                {"projection_checksum": "changed"}
                if failure == "original"
                else {
                    "status": "processing" if failure == "busy" else "pending",
                }
            )
            if failure == "busy":
                change.update(
                    worker_id="worker", lease_token="c" * 64, lease_expires_at=datetime.now(UTC)
                )
            c.execute(
                update(ExampleIndexProjectionRow)
                .where(
                    ExampleIndexProjectionRow.example_id
                    == ("original" if failure == "original" else "extra"),
                )
                .values(**change)
            )
    with pytest.raises(WorkflowPersistenceError):
        await repository.compensate_projection_membership(
            tenant,
            IndexVersion("sealed"),
            retained,
            "bad" if failure == "digest" else digest,
            snapshot=snapshot,
            audit=audit,
        )
    with engine.connect() as c:
        assert len(c.execute(select(ExampleIndexProjectionRow.example_id)).all()) == 2
        assert c.execute(select(MemoryGovernanceAuditRow.audit_id)).first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "field", "checkpoint", "value", "recovery", "binding"])
async def test_revalidation_only_routes_durable_reviewed_snapshot_to_validator(failure):
    identity = WorkflowIdentity("thread", "run", "document")
    state = {
        "thread_id": "thread",
        "run_id": "run",
        "document_id": "document",
        "tenant_id": "tenant",
        "isolated_binding": None,
        "status": "pending_review",
        "extraction": {"saved": True},
        "memory_recovery_id": "recovery",
        "human_correction": None,
        "review_request": {
            "fields": [{"field_path": None, "triggered_rules": ["human_correction_payload"]}]
        },
    }
    if failure == "field":
        state["review_request"]["fields"][0]["field_path"] = "is_seal"
    if failure == "value":
        state["extraction"] = {"saved": False}
    if failure == "recovery":
        state["memory_recovery_id"] = "other"
    if failure == "binding":
        state["isolated_binding"] = {"tenant_id": "tenant"}
    graph = SimpleNamespace(
        aget_state=AsyncMock(
            return_value=SimpleNamespace(
                values=state,
                config={"configurable": {"checkpoint_id": "checkpoint"}},
                interrupts=("review",),
            )
        ),
        aupdate_state=AsyncMock(),
        ainvoke=AsyncMock(return_value={"status": "completed"}),
    )
    runner = InvoiceWorkflowRunner(graph)
    with isolated_binding_scope(None):
        if failure:
            with pytest.raises(WorkflowIdentityError):
                await runner.revalidate_reviewed(
                    identity,
                    "other" if failure == "checkpoint" else "checkpoint",
                    {"saved": True},
                    "recovery",
                )
            graph.aupdate_state.assert_not_awaited()
            graph.ainvoke.assert_not_awaited()
        else:
            assert await runner.revalidate_reviewed(
                identity, "checkpoint", {"saved": True}, "recovery"
            ) == {"status": "completed"}
            assert graph.aupdate_state.await_args.kwargs["as_node"] == "apply_human_correction"
            assert graph.aupdate_state.await_args.args[1]["human_correction"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "permission", "source", "derived", "manifest"])
async def test_application_compensation_is_source_gated_and_preserves_seal(failure):
    service = object.__new__(AccuracyPublicationService)
    binding = {
        "index_version": "sealed",
        "runtime_versions": {"schema_version": "5.0.0"},
        "manifest_checksum": "manifest",
        "projection_checksum": "digest",
        "catalog_version": "catalog",
    }
    service._read_record = AsyncMock(
        return_value={
            "binding": binding,
            "document_id": "doc",
            "sources": [{"example_id": "original"}],
        }
    )
    if failure == "source":
        service._read_record.side_effect = ResourceConflictError("source invalidated")
    service._manifests = SimpleNamespace(
        resolve=AsyncMock(
            return_value=SimpleNamespace(manifest_checksum="manifest", version="catalog")
        )
    )
    service._artifacts = SimpleNamespace(
        load_pattern_index_manifest=AsyncMock(
            return_value=(
                {
                    "manifest_checksum": "manifest",
                    "projection_checksum": "bad" if failure == "manifest" else "digest",
                },
                "ready",
            )
        ),
        store_pattern_acceptance=AsyncMock(return_value=("audit-object", "checksum")),
    )
    service._examples = SimpleNamespace(
        list_example_projections=AsyncMock(
            return_value=(
                SimpleNamespace(
                    status=SimpleNamespace(value="indexed"),
                    projection_checksum="a",
                    last_error_code=None,
                    attempt_count=1,
                ),
            )
        ),
        compensate_projection_membership=AsyncMock(return_value=(("extra",), "snapshot")),
    )
    service.require_record = AsyncMock()
    store = SimpleNamespace(
        delete=AsyncMock(),
        projection_manifest=AsyncMock(
            side_effect=[
                {"original": "bad" if failure == "derived" else "a", "extra": "extra-checksum"},
                {"original": "a"},
            ]
        ),
    )
    context = TrustedTenantContext(
        "tenant",
        "admin",
        frozenset(() if failure == "permission" else (MemoryPermission.REBUILD_INDEX,)),
    )
    reference = {"object_id": "object", "checksum": "checksum"}
    if failure:
        with pytest.raises(ResourceConflictError):
            await service.compensate_sealed_projection(context, reference, store)
        store.delete.assert_not_awaited()
    else:
        assert await service.compensate_sealed_projection(context, reference, store) == ("extra",)
        store.delete.assert_awaited_once_with("tenant", ("extra",), IndexVersion("sealed"))
        assert (
            service._examples.compensate_projection_membership.await_args.kwargs["snapshot"]
            == "snapshot"
        )
        payload = service._artifacts.store_pattern_acceptance.await_args.args[2]
        assert payload["removed_projection_states"][0]["example_id"] == "extra"
        assert binding["projection_checksum"] == "digest"
        service.require_record.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    None, "binding", "facts", "field", "revision", "pending", "quality", "quality_missing",
    "confirmed_only", "confirmed_partial", "missing_confirmed", "missing_unreviewed",
])
async def test_review_recovery_reuses_facts_and_keeps_real_review_unresolved(failure):
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from invoice_intelligence.domain.workflow import FieldReviewDecision, HumanReviewAction

    identity = WorkflowIdentity("thread", "run", "doc")
    saved_payload = {"saved": True}
    quality_modes = {"quality", "quality_missing", "confirmed_only", "confirmed_partial"}
    missing_modes = {"missing_confirmed", "missing_unreviewed"}
    if failure in quality_modes | missing_modes:
        saved_payload = {
            "invoice": {path: None for path in InvoiceExtraction.model_fields},
            "field_evidence": [
                {"field_path": path, "source": "human_correction", "readability": "readable"}
                for path in InvoiceExtraction.model_fields
            ],
        }
        if failure == "quality_missing":
            saved_payload["field_evidence"].pop()
        if failure in missing_modes:
            saved_payload["invoice"]["currency"] = "CNY"
            next(item for item in saved_payload["field_evidence"]
                 if item["field_path"] == "currency")["source"] = "visual"
    recovery = SimpleNamespace(
        identity=identity,
        document=SimpleNamespace(checksum="checksum"),
        review=SimpleNamespace(reviewer_id="admin", fields=("review",)),
        correction_events=("event",),
        reviewed_result_payload=saved_payload,
        original_result_payload=saved_payload,
    )
    if failure in {"confirmed_only", "confirmed_partial"} | missing_modes:
        recovery.correction_events = ()
        recovery.review.fields = tuple(
            FieldReviewDecision(path, HumanReviewAction.CONFIRM_CORRECT, None, None)
            for path in InvoiceExtraction.model_fields
            if failure not in missing_modes or path != "currency"
        )
        if failure == "confirmed_partial":
            recovery.review.fields = recovery.review.fields[:-1]
        if failure == "missing_unreviewed":
            recovery.review.fields = recovery.review.fields[:-1]
    request = {
        "fields": [
            {
                "field_path": "is_seal" if failure == "field" else None,
                "triggered_rules": (["provider_anomaly.MISSING_FIELD"]
                                    if failure in missing_modes else ["image_resolution"]
                                    if failure in quality_modes
                                    else ["human_correction_payload"]),
            }
        ]
    }
    task = SimpleNamespace(
        revision=2,
        request_payload=request,
        status=SimpleNamespace(value="claimed"),
        lease_expires_at=datetime.now(UTC),
    )
    runner = SimpleNamespace(
        get_state=AsyncMock(
            return_value={
                "memory_recovery_id": "recovery",
                "extraction": saved_payload,
                "review_request": request,
            }
        ),
        get_pending_checkpoint_id=AsyncMock(return_value="checkpoint"),
        revalidate_reviewed=AsyncMock(
            return_value={"status": "pending_review" if failure == "pending" else "completed"}
        ),
    )
    bindings = SimpleNamespace(load=AsyncMock(return_value=None))
    if failure == "binding":
        bindings.load.side_effect = ResourceConflictError("binding changed")
    tasks = SimpleNamespace(
        get_task=AsyncMock(return_value=task), claim=AsyncMock(), resume=AsyncMock()
    )
    repository = SimpleNamespace(mark_review_submitted=AsyncMock())
    service = ReviewedRunRecoveryService(
        runner=runner,
        documents=SimpleNamespace(
            get_document=AsyncMock(
                return_value=SimpleNamespace(document_id="doc", checksum="checksum")
            )
        ),
        queries=SimpleNamespace(
            get_run=AsyncMock(
                return_value=SimpleNamespace(
                    identity=identity, status=SimpleNamespace(value="pending_review")
                )
            ),
            get_document=AsyncMock(
                return_value=SimpleNamespace(document_id="doc", checksum="checksum")
            ),
        ),
        recoveries=SimpleNamespace(
            get_memory_recovery=AsyncMock(return_value=None if failure == "facts" else recovery)
        ),
        review_tasks=tasks,
        task_repository=repository,
        bindings=bindings,
        artifacts=SimpleNamespace(
            store_pattern_acceptance=AsyncMock(return_value=("audit", "checksum"))
        ),
    )
    context = TrustedTenantContext("tenant", "admin", frozenset({MemoryPermission.REBUILD_INDEX}))
    if failure in {"binding", "facts", "field", "revision", "quality_missing", "confirmed_partial",
                   "missing_unreviewed"}:
        with pytest.raises(ResourceConflictError):
            await service.revalidate(
                context, "run", expected_revision=1 if failure == "revision" else 2
            )
        runner.revalidate_reviewed.assert_not_awaited()
        repository.mark_review_submitted.assert_not_awaited()
    else:
        result = await service.revalidate(context, "run", expected_revision=2)
        assert result["status"] == ("pending_review" if failure == "pending" else "completed")
        runner.revalidate_reviewed.assert_awaited_once_with(
            identity, "checkpoint", saved_payload, "recovery"
        )
        assert repository.mark_review_submitted.await_count == (failure != "pending")
