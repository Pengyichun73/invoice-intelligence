"""进程内注入失败，业务事实、对象和索引仍通过真实Adapter处理。"""

import argparse
import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from sqlalchemy import create_engine

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.storage import (
    ObjectKind,
    StorageWriteRequest,
    StoredObjectRecord,
    StoredObjectStatus,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_stored_objects import (
    SQLAlchemyStoredObjectRepository,
)


def require_compensation_proof(records, state, target, previous):
    expected = {
        "activate": ("rolled_back", previous),
        "switch_restored": (None, previous),
        "activate_attempt_2": ("completed", target),
        "activate_attempt_2_switch_verified": (None, target),
    }
    if (
        not target or not previous or target == previous
        or state.get("release_reference") != target
        or state.get("services_consistent") is not True
        or state.get("paused") is not False
        or state.get("in_flight") != 0
    ):
        raise RuntimeError("SavedCompensationProofMismatch")
    for name, (status, reference) in expected.items():
        record = records.get(name) or {}
        payload = record.get("payload") or {}
        if (
            record.get("status") != "completed"
            or payload.get("acceptance_reference") != reference
            or (status is not None and payload.get("status") != status)
        ):
            raise RuntimeError("SavedCompensationProofMismatch")


async def verify_saved_compensation(c, context, refs):
    # 只核验精确阶段凭证；不接管锁、不重做切换、不补写完成状态。
    service = c.catalog_publication_service
    identity = refs["publication-paired"]
    snapshot = await service._load(context, identity)
    if (
        snapshot["preview"].get("release_scope") != "paired"
        or snapshot["preview"].get("validation_mode") != "governance"
        or await service._activation_stage(context, identity) != "activate_attempt_2"
    ):
        raise RuntimeError("SavedCompensationPublicationMismatch")
    target = refs["compensation_target"]
    previous = snapshot["preview"]["previous"]["release_reference"]
    accepted = await service._result(context, identity, "acceptance")
    if not accepted or accepted.get("acceptance_reference") != target:
        raise RuntimeError("SavedCompensationTargetMismatch")

    async def inspect():
        records = {}
        for name in ("activate", "switch_restored", "activate_attempt_2",
                     "activate_attempt_2_switch_verified"):
            record = await service._idempotency.get_idempotency(
                service._scope(context, identity + ":" + name), "stage"
            )
            records[name] = {
                "status": record.status if record else None,
                "payload": record.response_payload if record else None,
            }
        require_compensation_proof(
            records, await service._runtime.inspect(context.tenant_id), target, previous
        )

    await inspect()
    await service._release_verifier.require_record(
        context.tenant_id, target, "memory", require_active=True
    )
    overview = await service.overview(context)
    if overview["release_status"] != "consistent" or overview["release_reference"] != target:
        raise RuntimeError("SavedCompensationActivePairMismatch")
    await inspect()
    print(json.dumps({"compensation_passed": True, "restored_old_pair": True,
                      "explicit_retry_completed": True, "recovered_from_saved_proof": True}))


async def late_worker_probe(c, refs, dsn):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from sqlalchemy import func, select, update

    from invoice_intelligence.application.errors import ResourceConflictError
    from invoice_intelligence.application.ports.extraction_fence import extraction_lease_scope
    from invoice_intelligence.domain.extraction import ExtractionResult
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from invoice_intelligence.domain.workflow import CorrectionEvent, WorkflowStatus
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        Base,
        ExtractionWorkItemRow,
    )
    from invoice_intelligence.workers import extraction as worker

    engine = create_engine(dsn)
    started, release = asyncio.Event(), asyncio.Event()
    queue = c.extraction_queue_repository
    captured, blocked = [], []

    class RecordingQueue:
        async def claim(self, *args):
            lease = await queue.claim(*args)
            if lease is not None:
                captured.append(lease)
            return lease

        def __getattr__(self, name):
            return getattr(queue, name)

    class FixedRunner:
        async def start_or_continue(self, identity, document, tenant, trace):
            assert identity.run_id == refs["late_worker_run"]
            started.set()
            await release.wait()
            result = ExtractionResult(
                InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields)),
                (),
                (),
            )
            event = CorrectionEvent(
                "InvoiceExtraction",
                "invoice_number",
                "synthetic-old",
                "synthetic-new",
                "synthetic late review",
                {},
                {},
                document.document_id,
                None,
                "5.0.0",
                datetime.now(UTC),
                True,
                True,
            )
            for name, operation in (
                (
                    "status",
                    lambda: c.business_repository.upsert_status(
                        identity, WorkflowStatus.COMPLETED, tenant
                    ),
                ),
                ("result", lambda: c.business_repository.upsert_result(identity, result)),
                (
                    "correction",
                    lambda: c.business_repository.save_correction_events(
                        tenant, identity, document, (event,)
                    ),
                ),
            ):
                try:
                    await operation()
                except ResourceConflictError as error:
                    assert "lease" in str(error)
                    blocked.append(name)
                else:
                    raise AssertionError("Old worker committed " + name)
            return {"status": "failed"}

    @asynccontextmanager
    async def runner_scope(container):
        yield FixedRunner()

    async def close_noop(container):
        pass

    original = {
        name: getattr(worker, name)
        for name in (
            "build_container",
            "open_invoice_workflow_runner",
            "close_application_container",
        )
    }
    local = SimpleNamespace(
        catalog_publication_runtime=None,
        extraction_queue_repository=RecordingQueue(),
        business_repository=c.business_repository,
        execution_optimization_service=c.execution_optimization_service,
        isolated_extraction_binding_service=c.isolated_extraction_binding_service,
        model_call_recorder=c.model_call_recorder,
    )
    worker.build_container = lambda settings: local
    worker.open_invoice_workflow_runner = runner_scope
    worker.close_application_container = close_noop
    names = (
        "correction_events",
        "human_corrections",
        "reviewed_examples",
        "example_index_projections",
    )

    def counts():
        with engine.connect() as connection:
            return {
                name: connection.scalar(
                    select(func.count()).select_from(Base.metadata.tables[name])
                )
                for name in names
            }

    before = counts()
    task = asyncio.create_task(worker._run(once=True))
    try:
        # 真实混合拓扑在进入探针前仍需完成发布绑定核验，不能按纯内存耗时判失败。
        await asyncio.wait_for(started.wait(), timeout=600)
        assert len(captured) == 1
        first = captured[0]
        with engine.begin() as connection:
            connection.execute(
                update(ExtractionWorkItemRow)
                .where(ExtractionWorkItemRow.task_id == first.task_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=2))
            )
        replacement = await queue.claim("synthetic-replacement-worker", 60)
        assert replacement.task_id == first.task_id and replacement.claim_token != first.claim_token
        release.set()
        await asyncio.wait_for(task, timeout=30)
        assert blocked == ["status", "result", "correction"]
        assert (
            await c.business_repository.get_result(first.identity.run_id, first.tenant_id) is None
        )
        assert before == counts()
        with extraction_lease_scope(replacement):
            await c.business_repository.upsert_status(
                replacement.identity, WorkflowStatus.PROCESSING, replacement.tenant_id
            )
        assert await queue.retry(
            replacement,
            error_code="synthetic_fencing_probe_complete",
            max_attempts=replacement.attempt_count,
            delay_seconds=0,
        )
        print(
            json.dumps(
                {
                    "late_worker_passed": True,
                    "actual_worker_executed": True,
                    "blocked": blocked,
                    "no_projection_registered": True,
                }
            )
        )
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for name, value in original.items():
            setattr(worker, name, value)
        engine.dispose()


async def checkpoint_worker_probe(c, refs, dsn):
    from types import SimpleNamespace

    from langgraph.graph import END, START, StateGraph
    from sqlalchemy import update

    from invoice_intelligence.application.errors import ExtractionLeaseLostError
    from invoice_intelligence.application.ports.extraction_fence import extraction_lease_scope
    from invoice_intelligence.domain.extraction import ExtractionResult
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from invoice_intelligence.infrastructure.checkpointing.factory import open_checkpointer
    from invoice_intelligence.infrastructure.checkpointing.fenced import FencedCheckpointSaver
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        ExtractionWorkItemRow,
    )
    from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes
    from invoice_intelligence.workflow.runner import InvoiceWorkflowRunner
    from invoice_intelligence.workflow.state import GraphState, initial_graph_state

    queue, repository = c.extraction_queue_repository, c.business_repository
    old = await queue.claim("synthetic-graph-old", 60)
    assert old.identity.run_id == refs["checkpoint_worker_run"]
    document = await repository.get_document(old.identity.document_id, old.tenant_id)
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedResults:
        async def upsert_result(self, identity, result):
            entered.set()
            await release.wait()
            await repository.upsert_result(identity, result)

    nodes = InvoiceWorkflowNodes(
        SimpleNamespace(
            extraction_codec=c.extraction_state_codec,
            output_schema=InvoiceExtraction,
            result_repository=DelayedResults(),
            run_repository=repository,
        )
    )
    builder = StateGraph(GraphState)
    builder.add_node("persist_result", nodes.persist_result)
    builder.add_node("save_correction_memory", nodes.save_correction_memory)
    builder.add_edge(START, "persist_result")
    builder.add_edge("persist_result", "save_correction_memory")
    builder.add_edge("save_correction_memory", END)
    state = initial_graph_state(old.identity, document, old.tenant_id)
    state.update(
        status="processing",
        extraction=c.extraction_state_codec.dump(
            ExtractionResult(
                InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields)),
                (),
                (),
            )
        ),
    )
    engine, task = create_engine(dsn), None
    config = {"configurable": {"thread_id": old.identity.thread_id}}
    try:
        async with open_checkpointer(c.settings) as saver:
            graph = builder.compile(
                checkpointer=FencedCheckpointSaver(saver, repository.checkpoint_write_scope)
            )
            with extraction_lease_scope(old):
                task = asyncio.create_task(graph.ainvoke(state, config=config))
            await asyncio.wait_for(entered.wait(), timeout=20)
            for _ in range(100):
                checkpoint = await graph.aget_state(config)
                if (checkpoint.metadata or {}).get("source") == "loop":
                    break
                await asyncio.sleep(0.05)
            assert (checkpoint.metadata or {}).get("source") == "loop"
            with engine.begin() as connection:
                connection.execute(
                    update(ExtractionWorkItemRow)
                    .where(ExtractionWorkItemRow.task_id == old.task_id)
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=2))
                )
            successor = await queue.claim("synthetic-graph-successor", 60)
            assert successor.task_id == old.task_id and successor.claim_token != old.claim_token
            release.set()
            try:
                await asyncio.wait_for(task, timeout=20)
            except ExtractionLeaseLostError:
                pass
            else:
                raise AssertionError("Stale graph must not return a failed checkpoint")
            saved = await graph.aget_state(config)
            assert saved.values["status"] == "processing"
            assert saved.next == ("persist_result",)
            assert await repository.get_result(old.identity.run_id, old.tenant_id) is None
            with extraction_lease_scope(successor):
                final = await InvoiceWorkflowRunner(graph).start_or_continue(
                    successor.identity, document, successor.tenant_id
                )
            assert final["status"] == "completed"
            assert await queue.finish(successor)
            assert (
                await repository.get_run(old.identity.run_id, old.tenant_id)
            ).status.value == "completed"
            print(
                json.dumps(
                    {
                        "checkpoint_worker_passed": True,
                        "stale_failed_checkpoint_blocked": True,
                        "new_lease_resumes_real_graph": True,
                        "real_postgres_checkpointer": True,
                    }
                )
            )
    finally:
        release.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        engine.dispose()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=("compensation", "verify-compensation", "lifecycle", "late-worker",
                           "checkpoint-worker")
    )
    args = parser.parse_args()
    c = build_container()
    dsn = c.settings.resolved_business_database_url.get_secret_value()
    if not re.fullmatch(r"branch_acceptance_[a-f0-9]{12}", urlparse(dsn).path[1:]):
        raise RuntimeError("Owned test database required")
    refs = json.loads(Path("/evidence/references.json").read_text(encoding="utf-8"))
    context = TrustedTenantContext(
        "synthetic-a", "synthetic-fault-probe", frozenset(MemoryPermission)
    )
    try:
        if args.action == "checkpoint-worker":
            await checkpoint_worker_probe(c, refs, dsn)
        elif args.action == "late-worker":
            await late_worker_probe(c, refs, dsn)
        elif args.action == "verify-compensation":
            await verify_saved_compensation(c, context, refs)
        elif args.action == "compensation":
            service = c.catalog_publication_service
            runtime = c.catalog_publication_runtime
            before = await runtime.inspect(context.tenant_id)
            original = runtime.set_release_reference
            target = refs["compensation_target"]
            injected = False

            async def fail_after_commit(tenant, reference, operation):
                nonlocal injected
                await original(tenant, reference, operation)
                if reference == target and not injected:
                    injected = True
                    raise RuntimeError("synthetic_committed_runtime_failure")

            runtime.set_release_reference = fail_after_commit
            try:
                await service.activate(context, refs["publication-paired"])
            except RuntimeError as error:
                assert str(error) == "synthetic_committed_runtime_failure"
            else:
                raise AssertionError("Expected controlled failure after real switch")
            finally:
                runtime.set_release_reference = original
            after = await runtime.inspect(context.tenant_id)
            assert injected and after["services_consistent"] is True
            assert after["release_reference"] == before["release_reference"]
            await service._release_verifier.require_record(
                context.tenant_id, before["release_reference"], "memory", require_active=True
            )
            recovered = await service.recover(context, refs["publication-paired"])
            assert recovered["status"] == "rolled_back"
            result = await service.activate(context, refs["publication-paired"])
            assert result["status"] == "completed"
            assert (await runtime.inspect(context.tenant_id))["paused"] is False
            print(
                json.dumps(
                    {
                        "compensation_passed": True,
                        "restored_old_pair": True,
                        "explicit_retry_completed": True,
                    }
                )
            )
        else:
            from invoice_intelligence.application.errors import StorageObjectNotFoundError
            from invoice_intelligence.application.services.storage_lifecycle import (
                StorageLifecycleService,
            )

            engine = create_engine(dsn)
            repository = SQLAlchemyStoredObjectRepository(engine)
            try:
                reference = refs["paired_release"]
                protected = await repository.get(context.tenant_id, reference["object_id"])
                assert protected is not None and protected.status is StoredObjectStatus.AVAILABLE
                assert protected.retention_until is not None
                assert protected.retention_until.year == 9999
                body = b"synthetic disposable lifecycle object"
                identity = uuid4().hex
                checksum = hashlib.sha256(body).hexdigest()
                metadata = await c.file_storage.save_object(
                    StorageWriteRequest(
                        identity,
                        context.tenant_id,
                        ObjectKind.DERIVED_TEXT,
                        body,
                        "text/plain",
                        checksum,
                        producer_version="synthetic-v1",
                    )
                )
                await repository.register_available(
                    StoredObjectRecord(
                        identity,
                        context.tenant_id,
                        None,
                        ObjectKind.DERIVED_TEXT,
                        metadata.storage_uri,
                        checksum,
                        "text/plain",
                        len(body),
                        StoredObjectStatus.AVAILABLE,
                        1,
                        retention_until=datetime.now(UTC) - timedelta(seconds=1),
                    )
                )
                lifecycle = StorageLifecycleService(repository, c.file_storage)
                assert await lifecycle.process_batch("synthetic-lifecycle", 100, 60) >= 1
                assert (
                    await repository.get(context.tenant_id, identity)
                ).status is StoredObjectStatus.DELETED
                try:
                    await c.file_storage.head(metadata.storage_uri)
                except StorageObjectNotFoundError:
                    pass
                else:
                    raise AssertionError("Expired physical object must be gone")
                saved = await repository.get(context.tenant_id, protected.object_id)
                assert saved.status is StoredObjectStatus.AVAILABLE
                assert (saved.revision, saved.checksum, saved.retention_until) == (
                    protected.revision, protected.checksum, protected.retention_until
                )
                await c.file_storage.head(protected.storage_uri)
                assert await lifecycle.process_batch("synthetic-lifecycle", 100, 60) == 0
                print(
                    json.dumps(
                        {
                            "lifecycle_passed": True,
                            "expired_deleted": True,
                            "active_dependency_preserved": True,
                            "replay_no_duplicate": True,
                        }
                    )
                )
            finally:
                engine.dispose()
    finally:
        await close_application_container(c)


if __name__ == "__main__":
    asyncio.run(main())
