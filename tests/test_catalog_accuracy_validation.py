"""目录验收隔离、快照门禁及崩溃恢复；不调用远程服务。"""

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    IdempotencyConflictError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.ports.business_persistence import IdempotencyStatus
from invoice_intelligence.application.services.accuracy_publication import (
    AccuracyPublicationService,
)
from invoice_intelligence.application.services.catalog_accuracy_validation import (
    CatalogAccuracyValidationService,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.extraction_workflow import ExtractionWorkflowService
from invoice_intelligence.application.services.isolated_extraction_binding import (
    IsolatedExtractionBindingService,
)
from invoice_intelligence.application.services.memory_accuracy_validation import (
    MemoryAccuracyValidationService,
)
from invoice_intelligence.domain.document import DocumentReference
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import WorkflowStatus
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    DocumentRow,
    ExtractionRunRow,
    IdempotencyRequestRow,
    MemoryReviewRecoveryRow,
    StoredObjectRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)


@pytest.mark.parametrize(
    "service", [CatalogAccuracyValidationService, MemoryAccuracyValidationService]
)
def test_retry_scope_is_bounded_and_isolates_snapshots(service):
    context = TrustedTenantContext("tenant", "actor", frozenset())
    limit = IdempotencyRequestRow.__table__.c.operation.type.length
    scope = service._scope(context, "index", "retry", snapshot_checksum="a" * 64)
    assert len(scope) <= limit
    assert scope == service._scope(context, "index", "retry", snapshot_checksum="a" * 64)
    assert scope != service._scope(context, "index", "retry", snapshot_checksum="b" * 64)
    assert scope != service._scope(context, "other-index", "retry", snapshot_checksum="a" * 64)
    assert scope != service._scope(
        replace(context, tenant_id="other-tenant"), "index", "retry", snapshot_checksum="a" * 64
    )


PERMISSIONS = frozenset(
    {
        MemoryPermission.READ,
        MemoryPermission.READ_EVALUATION,
        MemoryPermission.REBUILD_INDEX,
    }
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, expected",
    [
        ("completed", "awaiting_issue_check"),
        ("pending_review", "review_required"),
        ("failed", "failed"),
        ("received", "running"),
    ],
)
async def test_read_saved_progress_does_not_assess_or_send(state, expected):
    service = object.__new__(CatalogAccuracyValidationService)
    context = TrustedTenantContext("tenant", "actor", PERMISSIONS)
    service._index = AsyncMock()
    service._load = AsyncMock(return_value={"status": "ready"})
    service._fields = lambda: []
    service._idempotency = SimpleNamespace(
        get_idempotency=AsyncMock(
            side_effect=[SimpleNamespace(resource_id="run"), None],
        )
    )
    service._queries = SimpleNamespace(
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(value=state),
            )
        )
    )
    service._assess = AsyncMock(side_effect=AssertionError("no evidence scan"))
    service._verify_status = AsyncMock(side_effect=AssertionError("no full scan"))
    result = await service.read_status(context, "index", {"object_id": "p", "checksum": "c"})
    assert result["status"] == expected
    assert result["verification_scope"] == "saved_metadata"
    service._assess.assert_not_awaited()
    service._verify_status.assert_not_awaited()


async def test_failed_read_progress_exposes_known_reason_without_raw_message():
    service = object.__new__(CatalogAccuracyValidationService)
    context = TrustedTenantContext("tenant", "actor", PERMISSIONS)
    service._index = AsyncMock()
    service._load = AsyncMock(return_value={"status": "ready"})
    service._fields = lambda: []
    service._idempotency = SimpleNamespace(
        get_idempotency=AsyncMock(
            return_value=SimpleNamespace(resource_id="run"),
        )
    )
    service._queries = SimpleNamespace(
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(value="failed"),
                failure_message="PRIVATE [vision.remote.request_rejected] PRIVATE",
            )
        )
    )
    result = await service.read_status(context, "index", {"object_id": "p", "checksum": "c"})
    assert result["status"] == "failed"
    assert result["failure_code"] == "validation_run_failed"
    assert result["provider_failure_code"] == "vision.remote.request_rejected"
    assert result["fresh_submission_allowed"] is False
    assert "PRIVATE" not in str(result)


TARGETS = ("invoice_number", "is_seal")


@pytest.mark.parametrize(
    "active, valid, verified, allowed",
    [
        (False, True, True, True),
        (True, True, True, False),
        (False, False, True, False),
        (False, True, False, False),
    ],
)
@pytest.mark.parametrize(
    "code,proof",
    [
        ("vision.remote.access_denied", "failed_access_execution"),
        ("vision.remote.unavailable", "failed_transient_execution"),
        ("vision.remote.error", "failed_transient_execution"),
        ("vision.remote.circuit_open", "failed_transient_execution"),
        ("vision.qwen.unavailable", "failed_transient_execution"),
        ("vision.openai.remote_error", "failed_transient_execution"),
    ],
)
@pytest.mark.parametrize(
    "service_type",
    [
        CatalogAccuracyValidationService,
        MemoryAccuracyValidationService,
    ],
)
async def test_remote_failure_read_exposes_only_verified_fresh_submission(
    active,
    valid,
    verified,
    allowed,
    code,
    proof,
    service_type,
):
    service = object.__new__(service_type)
    context = TrustedTenantContext("tenant", "actor", PERMISSIONS)
    service._index = AsyncMock(return_value=SimpleNamespace(is_active=active, is_valid=valid))
    service._load = AsyncMock(return_value={"status": "ready", "attempt_number": 12})
    service._fields = lambda: []
    service._idempotency = SimpleNamespace(
        get_idempotency=AsyncMock(
            return_value=SimpleNamespace(resource_id="failed-run"),
        )
    )
    service._queries = SimpleNamespace(
        get_run=AsyncMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(value="failed"),
                failure_message=f"PRIVATE [{code}] PRIVATE",
            )
        )
    )
    service._retry_queue = SimpleNamespace(
        failed_access_execution=AsyncMock(return_value=verified),
        failed_transient_execution=AsyncMock(return_value=verified),
    )
    service._verify_status = AsyncMock(side_effect=AssertionError("no full source scan"))
    result = await service.read_status(context, "index", {"object_id": "p", "checksum": "c"})
    assert result["fresh_submission_allowed"] is allowed
    assert result["attempt_number"] == 12
    assert result["status"] == "failed" and "PRIVATE" not in str(result)
    if not active and valid:
        getattr(service._retry_queue, proof).assert_awaited_once_with("tenant", "failed-run")
    else:
        getattr(service._retry_queue, proof).assert_not_awaited()
    other = (
        "failed_transient_execution"
        if proof == "failed_access_execution"
        else "failed_access_execution"
    )
    getattr(service._retry_queue, other).assert_not_awaited()
    service._verify_status.assert_not_awaited()


class MemoryArtifacts:
    def __init__(self):
        self.acceptances = {}
        self.bindings = {}
        self.original_valid = True
        self.writes = []
        self.crash = None

    async def verify_original_content(self, uri, checksum):
        return self.original_valid and uri == "memory://original" and checksum == "d" * 64

    async def store_pattern_acceptance(self, tenant, document, payload):
        checksum = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        key = (tenant, checksum, checksum)
        self.acceptances[key] = deepcopy(payload)
        self.writes.append(("acceptance", key))
        return checksum, checksum

    async def load_pattern_acceptance(self, tenant, object_id, checksum):
        return deepcopy(self.acceptances.get((tenant, object_id, checksum)))

    async def store_run_binding(self, tenant, document, run, payload):
        if self.crash == "binding_before":
            self.crash = None
            raise RuntimeError("stub_binding_before")
        key = (tenant, document, run)
        if key in self.bindings:
            if self.bindings[key] != payload:
                raise ResourceConflictError("Immutable binding changed")
        else:
            self.bindings[key] = deepcopy(payload)
            self.writes.append(("binding", key))
        if self.crash == "binding_after":
            self.crash = None
            raise RuntimeError("stub_binding_after")

    async def load_run_binding(self, tenant, document, run):
        return deepcopy(self.bindings.get((tenant, document, run)))


class QueueStub:
    def __init__(self, repository):
        self.repository = repository
        self.crash = None
        self.enqueued = []
        self.lock = asyncio.Lock()

    async def enqueue_start(self, identity, tenant, **kwargs):
        async with self.lock:
            existing = await self.repository.get_run(identity.run_id, tenant)
            if existing is not None:
                return existing
            return await self._enqueue(identity, tenant, **kwargs)

    async def _enqueue(self, identity, tenant, **kwargs):
        if self.crash == "queue_before":
            self.crash = None
            raise RuntimeError("stub_queue_before")
        assert kwargs["actor_id"] == "operator"
        assert kwargs["trace_id"] == "trace-test"
        await self.repository.upsert_status(identity, WorkflowStatus.RECEIVED, tenant)
        self.enqueued.append(identity.run_id)
        if self.crash == "queue_after":
            self.crash = None
            raise RuntimeError("stub_queue_after")
        return await self.repository.get_run(identity.run_id, tenant)


@pytest.fixture
def harness(tmp_path):
    engine = create_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'catalog.sqlite').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(
        engine,
        tables=[
            StoredObjectRow.__table__,
            DocumentRow.__table__,
            ExtractionRunRow.__table__,
            IdempotencyRequestRow.__table__,
            MemoryReviewRecoveryRow.__table__,
        ],
    )
    repository = SQLAlchemyBusinessRepository(engine, object())
    artifacts = MemoryArtifacts()
    context = TrustedTenantContext("tenant-a", "operator", PERMISSIONS, trace_id="trace-test")
    index = SimpleNamespace(
        catalog_version=IndexVersion("catalog"),
        schema_version="5.0.0",
        is_valid=True,
        is_active=False,
    )
    projection = SimpleNamespace(
        get_index_version=AsyncMock(
            side_effect=lambda tenant, _: index if tenant == context.tenant_id else None
        ),
        verified_index_digest=AsyncMock(return_value="s" * 64),
        activate=AsyncMock(),
    )
    gold_payload = {
        "document_checksum": "d" * 64,
        "gold_checksum": "g" * 64,
        "versions": {"schema_version": "5.0.0"},
        "fields": {
            "invoice_number": {"state": "present", "value": "stub-number"},
            "is_seal": {"state": "present", "value": False},
        },
    }

    async def frozen_detail(ctx, document):
        if ctx.tenant_id != context.tenant_id or document != "document":
            raise ResourceNotFoundError("Gold was not found")
        return deepcopy(gold_payload)

    gold = SimpleNamespace(frozen_detail=AsyncMock(side_effect=frozen_detail))
    catalog = SimpleNamespace(catalog_version="catalog", is_valid=True)
    merge = SimpleNamespace(status="ready")
    aliases = SimpleNamespace(
        get_catalog_merge=AsyncMock(return_value=merge),
        list_catalog_versions=AsyncMock(return_value=[catalog]),
        approve=AsyncMock(),
        activate=AsyncMock(),
    )
    runtime = {"schema_version": "5.0.0", "strategy": "stub-policy"}

    async def verify_pins(tenant, binding, *, kind):
        assert kind == "catalog"
        if (
            tenant != binding["tenant_id"]
            or binding["runtime_versions"] != runtime
            or not index.is_valid
            or binding["catalog_version"] != index.catalog_version.value
            or binding["semantic_checksum"] != projection.verified_index_digest.return_value
        ):
            raise ResourceConflictError("Pins changed")

    async def issue(ctx, *, persist=True, **kwargs):
        assert kwargs["kind"] == "catalog"
        assert kwargs["expected_semantic_index_version"] == "semantic"
        payload = {
            "kind": "catalog",
            "run_id": kwargs["run_id"],
            "gold_document_id": kwargs["gold_document_id"],
            "targets": list(kwargs["targets"]),
        }
        if not persist:
            return {}
        object_id, checksum = await artifacts.store_pattern_acceptance(
            ctx.tenant_id, kwargs["gold_document_id"], payload
        )
        return {"object_id": object_id, "checksum": checksum}

    accuracy = SimpleNamespace(
        runtime_versions=runtime,
        verify_pins=AsyncMock(side_effect=verify_pins),
        issue=AsyncMock(side_effect=issue),
        require_record=AsyncMock(),
    )
    accuracy._gold_service = gold
    accuracy._queries = repository

    async def verify_preview_source(tenant, payload):
        await AccuracyPublicationService.verify_catalog_preview_source(accuracy, tenant, payload)

    accuracy.verify_catalog_preview_source = AsyncMock(side_effect=verify_preview_source)
    bindings = IsolatedExtractionBindingService(
        artifacts,
        SimpleNamespace(require_ready=AsyncMock()),
        {},
        (),
        runtime,
        accuracy_publication=accuracy,
    )
    queue = QueueStub(repository)
    extraction = object.__new__(ExtractionWorkflowService)
    extraction._isolated_bindings = bindings
    extraction._extraction_queue = queue
    extraction._document_repository = repository
    extraction._query_repository = repository
    audit = SimpleNamespace(save_audit=AsyncMock())
    model_calls = SimpleNamespace(
        summarize=AsyncMock(return_value=[{"attempt_count": 2}]),
        publication_budget_for_run=AsyncMock(return_value=None),
    )
    dependencies = dict(
        gold=gold,
        projection=projection,
        aliases=aliases,
        artifacts=artifacts,
        queries=repository,
        idempotency=repository,
        extraction=extraction,
        accuracy=accuracy,
        validator=object(),
        codec=object(),
        audit=audit,
        model_calls=model_calls,
        ocr_readiness=SimpleNamespace(check_ready=AsyncMock(return_value=True)),
    )
    h = SimpleNamespace(
        **dependencies,
        engine=engine,
        repository=repository,
        context=context,
        index=index,
        catalog=catalog,
        merge=merge,
        gold_payload=gold_payload,
        bindings=bindings,
        queue=queue,
        dependencies=dependencies,
    )
    h.service = CatalogAccuracyValidationService(**dependencies)
    yield h
    engine.dispose()


async def preview(h, targets=TARGETS):
    await h.repository.save_document(
        DocumentReference("document", "memory://original", "image/png", "d" * 64, 10),
        h.context.tenant_id,
    )
    return await h.service.preview(h.context, "semantic", "document", targets)


async def start(h, reference, key="key-one"):
    return await h.service.start(h.context, "semantic", reference, "验收测试", key)


def assert_no_publication(h):
    h.projection.activate.assert_not_awaited()
    h.aliases.activate.assert_not_awaited()
    h.aliases.approve.assert_not_awaited()
    assert not h.index.is_active
    assert h.merge.status == "ready"


async def test_ocr_unavailable_preview_has_no_run_or_immutable_preview(harness):
    h = harness
    h.dependencies["ocr_readiness"].check_ready.return_value = False
    result = await preview(h)
    assert result["status"] == "ready"
    assert {item["code"]: item["passed"] for item in result["checks"]}["ocr_optional"] is True
    assert result["preview_reference"] is not None
    assert h.queue.enqueued == []


async def test_ocr_down_after_preview_does_not_block_visual_validation(harness):
    h = harness
    result = await preview(h)
    h.dependencies["ocr_readiness"].check_ready.return_value = False
    started = await start(h, result["preview_reference"])
    assert started["run_id"]
    assert len(h.queue.enqueued) == 1


@pytest.mark.parametrize("method", ["preview", "start", "status", "issue"])
@pytest.mark.parametrize("missing", list(PERMISSIONS))
async def test_each_entry_requires_all_operator_permissions(harness, method, missing):
    h = harness
    ctx = replace(h.context, permissions=PERMISSIONS - {missing})
    args = {
        "preview": ("document", TARGETS),
        "start": ({}, "reason", "key"),
        "status": (),
        "issue": (),
    }[method]
    kwargs = (
        dict(run_id="run", gold_document_id="document", targets=TARGETS)
        if method == "issue"
        else {}
    )
    with pytest.raises(ForbiddenError):
        await getattr(h.service, method)(ctx, "semantic", *args, **kwargs)
    h.projection.get_index_version.assert_not_awaited()
    assert h.artifacts.writes == []
    assert h.queue.enqueued == []


@pytest.mark.parametrize(
    "failure,code",
    [
        ("invalid", "index_complete"),
        ("digest", "index_complete"),
        ("active", "index_inactive"),
        ("catalog", "catalog_governed"),
        ("merge", "catalog_governed"),
        ("schema", "schema_matches"),
        ("gold_schema", "schema_matches"),
        ("checksum", "original_matches"),
        ("original", "original_matches"),
    ],
)
async def test_preflight_failures_never_store_artifacts(harness, failure, code):
    h = harness
    if failure == "invalid":
        h.index.is_valid = False
    elif failure == "digest":
        h.projection.verified_index_digest.return_value = None
    elif failure == "active":
        h.index.is_active = True
    elif failure == "catalog":
        h.catalog.is_valid = False
    elif failure == "merge":
        h.merge.status = "pending"
    elif failure == "schema":
        h.index.schema_version = "old"
    elif failure == "gold_schema":
        h.gold_payload["versions"]["schema_version"] = "old"
    elif failure == "checksum":
        h.gold_payload["document_checksum"] = "e" * 64
    else:
        h.artifacts.original_valid = False
    result = await preview(h)
    assert result["status"] == "blocked"
    assert {item["code"] for item in result["checks"] if not item["passed"]} == {code}
    assert result["preview_reference"] is None
    assert h.artifacts.writes == []
    assert (
        await h.repository.list_idempotency(
            h.service._scope(h.context, "semantic", "preview"), limit=10
        )
        == ()
    )
    h.accuracy.verify_pins.assert_not_awaited()


@pytest.mark.parametrize("targets", [(), ("unknown",), ("is_seal", "is_seal")])
async def test_invalid_targets_rejected_before_gold(harness, targets):
    with pytest.raises(BadRequestError):
        await preview(harness, targets)
    harness.gold.frozen_detail.assert_not_awaited()
    assert harness.artifacts.writes == []


async def test_ready_preview_is_complete_and_sqlite_listing_restores_latest(harness):
    h = harness
    assert (await h.service.status(h.context, "semantic"))["status"] == "idle"
    first = await preview(h, tuple(reversed(TARGETS)))
    assert first["targets"] == list(TARGETS)
    assert all(check["passed"] for check in first["checks"])
    assert [item["field_path"] for item in first["fields"]] == list(InvoiceExtraction.model_fields)
    h.projection.verified_index_digest.assert_awaited_once_with(
        "tenant-a", IndexVersion("semantic"), catalog_version="catalog", schema_version="5.0.0"
    )
    h.gold_payload["gold_checksum"] = "h" * 64
    second = await preview(h)
    assert second["preview_reference"] != first["preview_reference"]
    operation = h.service._scope(h.context, "semantic", "preview")
    await h.repository.claim_idempotency(operation, "unfinished", "unfinished", "uncommitted")
    restored = SQLAlchemyBusinessRepository(h.engine, object())
    rows = await restored.list_idempotency(operation, limit=10)
    assert len(rows) == 2
    assert rows[0].response_payload["preview_reference"] == second["preview_reference"]
    h.dependencies.update(idempotency=restored, queries=restored)
    service = CatalogAccuracyValidationService(**h.dependencies)
    assert (await service.status(h.context, "semantic"))["preview_reference"] == second[
        "preview_reference"
    ]
    assert_no_publication(h)


@pytest.mark.parametrize("failure", ["gold", "checksum", "original", "catalog", "merge", "pins"])
async def test_changed_snapshot_blocks_start_and_status_without_writes(harness, failure):
    h = harness
    ref = (await preview(h))["preview_reference"]
    if failure == "gold":
        h.gold_payload["gold_checksum"] = "h" * 64
    elif failure == "checksum":
        with Session(h.engine) as session, session.begin():
            session.get(DocumentRow, "document").checksum = "e" * 64
    elif failure == "original":
        h.artifacts.original_valid = False
    elif failure == "catalog":
        h.catalog.is_valid = False
    elif failure == "merge":
        h.merge.status = "pending"
    else:
        h.projection.verified_index_digest.return_value = "t" * 64
    writes = deepcopy(h.artifacts.writes)
    with pytest.raises(ResourceConflictError):
        await start(h, ref)
    result = await h.service.status(h.context, "semantic", ref)
    assert (result["status"], result["failure_code"]) == ("blocked", "snapshot_changed")
    assert h.artifacts.writes == writes
    assert h.queue.enqueued == []
    h.audit.save_audit.assert_not_awaited()


@pytest.mark.parametrize("failure", ["index", "artifact", "document", "run"])
async def test_cross_tenant_resources_are_hidden(harness, failure):
    h = harness
    ref = (await preview(h))["preview_reference"]
    run = await start(h, ref)
    ctx = replace(h.context, tenant_id="tenant-b")
    if failure != "index":
        h.projection.get_index_version.return_value = h.index
        h.projection.get_index_version.side_effect = None
    writes = deepcopy(h.artifacts.writes)
    with pytest.raises(ResourceNotFoundError):
        if failure in {"index", "artifact"}:
            await h.service.start(ctx, "semantic", ref, "reason", "key")
        elif failure == "document":
            await h.service.preview(ctx, "semantic", "document", TARGETS)
        else:
            await h.service.issue(
                ctx, "semantic", run_id=run["run_id"], gold_document_id="document", targets=TARGETS
            )
    assert await h.repository.get_document("document", "tenant-b") is None
    assert await h.repository.get_run(run["run_id"], "tenant-b") is None
    if failure != "index":
        assert (await h.service.status(ctx, "semantic"))["status"] == "idle"
    assert h.artifacts.writes == writes


@pytest.mark.parametrize(
    "crash", [None, "binding_before", "binding_after", "queue_before", "queue_after"]
)
async def test_repeated_start_and_crash_recovery_keep_single_run(harness, crash):
    h = harness
    ref = (await preview(h))["preview_reference"]
    if crash:
        if crash.startswith("binding"):
            h.artifacts.crash = crash
        else:
            h.queue.crash = crash
        with pytest.raises(RuntimeError, match="stub_"):
            await start(h, ref)
        claim = await h.repository.get_idempotency(
            h.service._scope(h.context, "semantic", "run"), ref["checksum"]
        )
        assert claim.status is IdempotencyStatus.IN_PROGRESS
        interim = await h.service.status(h.context, "semantic")
        assert interim["run_id"] == claim.resource_id
        assert interim["failure_code"] == (None if crash == "queue_after" else "enqueue_incomplete")
    restored = SQLAlchemyBusinessRepository(h.engine, object())
    h.dependencies.update(queries=restored, idempotency=restored)
    h.service = CatalogAccuracyValidationService(**h.dependencies)
    results = [await start(h, ref, key) for key in ("key-one", "key-one", "different-key")]
    run_ids = {result["run_id"] for result in results}
    assert len(run_ids) == 1
    assert h.queue.enqueued == list(run_ids)
    assert len(h.artifacts.bindings) == 1
    assert len([write for write in h.artifacts.writes if write[0] == "binding"]) == 1
    with Session(h.engine) as session:
        assert len(session.scalars(select(ExtractionRunRow)).all()) == 1
        rows = session.scalars(select(IdempotencyRequestRow)).all()
        assert len(rows) == 4
        assert all(row.status == IdempotencyStatus.COMPLETED.value for row in rows)
        request_rows = [
            row
            for row in rows
            if row.operation == h.service._scope(h.context, "semantic", "request")
        ]
        assert {row.idempotency_key for row in request_rows} == {
            sha256(key.encode()).hexdigest() for key in ("key-one", "different-key")
        }
        assert {row.resource_id for row in request_rows} == run_ids
    saved = next(iter(h.artifacts.bindings.values()))
    assert saved["binding"]["validation_preview_reference"] == ref
    assert saved["binding"]["semantic_index_version"] == "semantic"
    assert_no_publication(h)


@pytest.mark.parametrize(
    "state,expected",
    [
        (WorkflowStatus.RECEIVED, "running"),
        (WorkflowStatus.PROCESSING, "running"),
        (WorkflowStatus.PENDING_REVIEW, "review_required"),
        (WorkflowStatus.COMPLETED, "ready_to_issue"),
        (WorkflowStatus.FAILED, "failed"),
    ],
)
async def test_status_is_read_only_and_reports_run_failures(harness, state, expected):
    h = harness
    ref = (await preview(h))["preview_reference"]
    result = await start(h, ref)
    run = await h.repository.get_run(result["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, state, h.context.tenant_id)
    writes = deepcopy(h.artifacts.writes)
    for _ in range(2):
        status = await h.service.status(h.context, "semantic")
        assert status["status"] == expected
        assert status["run_status"] == state.value
        assert status["send_count"] == 2
        assert status["failure_code"] == (
            "validation_run_failed" if state is WorkflowStatus.FAILED else None
        )
    assert h.artifacts.writes == writes
    if state is WorkflowStatus.COMPLETED:
        assert h.accuracy.issue.await_count == 2
        assert all(call.kwargs["persist"] is False for call in h.accuracy.issue.await_args_list)
    else:
        h.accuracy.issue.assert_not_awaited()
    assert_no_publication(h)


@pytest.mark.parametrize(
    "message,code",
    [
        (
            "Accuracy publication wrong automatic field: invoice_number",
            "wrong_automatic_field.invoice_number",
        ),
        ("Accuracy publication wrong automatic field: unknown", "accuracy_gate_failed"),
        ("Incomplete baseline", "accuracy_gate_failed"),
        ("Extraction stage unavailable", "stage_evidence_missing"),
        ("Extraction stage missing", "stage_evidence_missing"),
        ("Baseline target regressed", "target_or_baseline_regressed"),
        ("Binding changed", "validation_evidence_changed"),
        ("Evidence mismatch", "validation_evidence_changed"),
    ],
)
async def test_completed_status_reports_accuracy_gate_failure(harness, message, code):
    h = harness
    ref = (await preview(h))["preview_reference"]
    result = await start(h, ref)
    run = await h.repository.get_run(result["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, WorkflowStatus.COMPLETED, h.context.tenant_id)
    h.accuracy.issue.side_effect = ResourceConflictError(message)
    writes = deepcopy(h.artifacts.writes)
    status = await h.service.status(h.context, "semantic", ref)
    assert (status["status"], status["failure_code"]) == ("acceptance_failed", code)
    assert status["acceptance_reference"] is None
    assert h.artifacts.writes == writes


@pytest.mark.parametrize(
    "targets,document",
    [
        (("is_seal",), "document"),
        (TARGETS + ("is_seal",), "document"),
        (("buyer_name", "is_seal"), "document"),
        (TARGETS, "other-document"),
    ],
)
async def test_issue_rejects_changed_target_set_or_gold(harness, targets, document):
    h = harness
    ref = (await preview(h))["preview_reference"]
    result = await start(h, ref)
    writes = deepcopy(h.artifacts.writes)
    with pytest.raises(ResourceConflictError, match="targets or Gold changed"):
        await h.service.issue(
            h.context,
            "semantic",
            run_id=result["run_id"],
            gold_document_id=document,
            targets=targets,
        )
    h.accuracy.issue.assert_not_awaited()
    assert h.artifacts.writes == writes


async def test_issue_binds_targets_and_never_approves_or_activates(harness):
    h = harness
    ref = (await preview(h))["preview_reference"]
    result = await start(h, ref)
    run = await h.repository.get_run(result["run_id"], h.context.tenant_id)
    await h.repository.upsert_status(run.identity, WorkflowStatus.COMPLETED, h.context.tenant_id)
    acceptance = await h.service.issue(
        h.context,
        "semantic",
        run_id=result["run_id"],
        gold_document_id="document",
        targets=tuple(reversed(TARGETS)),
    )
    stored = await h.artifacts.load_pattern_acceptance(h.context.tenant_id, **acceptance)
    assert stored == {
        "kind": "catalog",
        "run_id": result["run_id"],
        "gold_document_id": "document",
        "targets": list(TARGETS),
    }
    assert h.accuracy.issue.await_args.kwargs["persist"] is True
    writes = deepcopy(h.artifacts.writes)
    restored = CatalogAccuracyValidationService(**h.dependencies)
    h.accuracy.issue.reset_mock()
    status = await restored.status(h.context, "semantic")
    assert status["status"] == "issued"
    assert status["acceptance_reference"] == acceptance
    h.accuracy.issue.assert_not_awaited()
    h.accuracy.require_record.assert_awaited_once_with(
        h.context.tenant_id, acceptance, "catalog", index_version="semantic"
    )
    assert h.artifacts.writes == writes
    assert_no_publication(h)


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "checksum",
        "runtime",
        "preview",
        "tenant",
        "gold",
        "document_checksum",
    ],
)
async def test_per_run_binding_load_and_verify_current(harness, failure):
    h = harness
    ref = (await preview(h))["preview_reference"]
    result = await start(h, ref)
    run_id = result["run_id"]
    snapshot = next(iter(h.artifacts.bindings.values()))["binding"]
    if failure == "checksum":
        checksum = "e" * 64
    else:
        checksum = "d" * 64
    if failure == "runtime":
        h.bindings._runtime_versions = {"schema_version": "old"}
    elif failure == "preview":
        h.artifacts.acceptances.clear()
    elif failure == "gold":
        h.gold_payload["gold_checksum"] = "changed"
    elif failure == "document_checksum":
        with Session(h.engine) as session, session.begin():
            session.get(DocumentRow, "document").checksum = "e" * 64
    tenant = "tenant-b" if failure == "tenant" else h.context.tenant_id
    if failure == "tenant":
        h.artifacts.bindings[(tenant, "document", run_id)] = deepcopy(
            next(iter(h.artifacts.bindings.values()))
        )
    if failure:
        with pytest.raises(ResourceConflictError):
            await h.bindings.load(tenant, "document", run_id, checksum)
        if failure in {"runtime", "preview", "gold", "document_checksum"}:
            with isolated_binding_scope(snapshot), pytest.raises(ResourceConflictError):
                await h.bindings.verify_current(tenant)
    else:
        assert await h.bindings.snapshot(tenant) is None
        assert await h.bindings.load(tenant, "document", run_id, checksum) == snapshot
        with isolated_binding_scope(snapshot):
            await h.bindings.verify_current(tenant)


async def test_old_configured_binding_and_unconfigured_load_are_unchanged(harness):
    h = harness
    bindings = IsolatedExtractionBindingService(
        h.artifacts,
        SimpleNamespace(),
        {},
        (),
        h.accuracy.runtime_versions,
        accuracy_publication=h.accuracy,
        accuracy_validation_bindings={
            "tenant-a": {
                "validation_kind": "catalog",
                "catalog_version": "catalog",
                "semantic_checksum": "s" * 64,
            }
        },
    )
    snapshot = await bindings.snapshot("tenant-a")
    assert "catalog_validation_version" not in snapshot
    await bindings.store("tenant-a", "document", "legacy-run", "d" * 64, snapshot)
    assert await bindings.load("tenant-a", "document", "legacy-run", "d" * 64) == snapshot
    with isolated_binding_scope(snapshot):
        await bindings.verify_current("tenant-a")
    bindings._accuracy_bindings["tenant-a"]["catalog_version"] = "changed"
    with pytest.raises(ResourceConflictError):
        await bindings.load("tenant-a", "document", "legacy-run", "d" * 64)
    with isolated_binding_scope(snapshot), pytest.raises(ResourceConflictError):
        await bindings.verify_current("tenant-a")
    assert await bindings.load("unconfigured", "document", "missing-run", "d" * 64) is None
    await bindings.verify_current("unconfigured")


@pytest.mark.parametrize("field", TARGETS)
@pytest.mark.parametrize("failure", ["missing", "not_present", "null"])
async def test_target_gold_requires_present_non_null_before_artifact(harness, field, failure):
    h = harness
    if failure == "missing":
        del h.gold_payload["fields"][field]
    elif failure == "not_present":
        h.gold_payload["fields"][field]["state"] = "missing"
    else:
        h.gold_payload["fields"][field]["value"] = None
    result = await preview(h)
    assert result["status"] == "blocked"
    assert {check["code"] for check in result["checks"] if not check["passed"]} == {
        "targets_gold_supported"
    }
    assert result["preview_reference"] is None
    assert h.artifacts.writes == []
    h.accuracy.verify_pins.assert_not_awaited()


async def test_same_header_different_preview_rejected_without_second_run(harness):
    h = harness
    first = (await preview(h))["preview_reference"]
    await start(h, first)
    second = (await preview(h, ("is_seal",)))["preview_reference"]
    assert second != first
    writes = deepcopy(h.artifacts.writes)
    audits = h.audit.save_audit.await_count
    with pytest.raises(IdempotencyConflictError):
        await start(h, second)
    assert len(h.queue.enqueued) == 1
    assert h.artifacts.writes == writes
    assert h.audit.save_audit.await_count == audits
    assert (
        await h.repository.get_idempotency(
            h.service._scope(h.context, "semantic", "run"), second["checksum"]
        )
        is None
    )


async def test_completed_start_short_circuits_audit_and_enqueue(harness):
    h = harness
    ref = (await preview(h))["preview_reference"]
    first = await start(h, ref)
    assert h.audit.save_audit.await_count == 1
    writes = deepcopy(h.artifacts.writes)
    for key in ("key-one", "different-key"):
        result = await start(h, ref, key)
        assert result["run_id"] == first["run_id"]
    assert h.audit.save_audit.await_count == 1
    assert h.queue.enqueued == [first["run_id"]]
    assert h.artifacts.writes == writes


@pytest.mark.parametrize("keys", [("same", "same", "same"), ("first", "second", "third")])
async def test_concurrent_starts_share_run_and_durable_requests(harness, keys):
    h = harness
    ref = (await preview(h))["preview_reference"]
    results = await asyncio.gather(*(start(h, ref, key) for key in keys))
    run_ids = {result["run_id"] for result in results}
    assert len(run_ids) == 1
    assert h.queue.enqueued == list(run_ids)
    assert len(h.artifacts.bindings) == 1
    request_rows = await h.repository.list_idempotency(
        h.service._scope(h.context, "semantic", "request"), limit=10
    )
    assert len(request_rows) == len(set(keys))
    assert {row.key for row in request_rows} == {sha256(key.encode()).hexdigest() for key in keys}
    assert {row.resource_id for row in request_rows} == run_ids
    with Session(h.engine) as session:
        assert len(session.scalars(select(ExtractionRunRow)).all()) == 1
    assert_no_publication(h)
