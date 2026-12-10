"""过期Worker不得在队列拒绝finish前先写入业务结果或审核事实。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.extraction_fence import extraction_lease_scope
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import CorrectionEvent, WorkflowIdentity, WorkflowStatus
from invoice_intelligence.infrastructure.persistence.sqlalchemy_extraction_queue import (
    SQLAlchemyExtractionQueueRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    Base,
    CorrectionEventRow,
    DocumentRow,
    ExtractionResultRow,
    ExtractionWorkItemRow,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_repository import (
    SQLAlchemyBusinessRepository,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


@pytest.fixture
async def fenced(tmp_path):
    engine = create_engine(
        "sqlite:///" + (tmp_path / "fencing.sqlite").as_posix(),
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        session.add(
            DocumentRow(
                document_id="doc",
                tenant_id="tenant",
                storage_uri="synthetic://doc",
                mime_type="image/png",
                checksum="a" * 64,
                created_at=datetime.now(UTC),
            )
        )
    queue = SQLAlchemyExtractionQueueRepository(engine)
    identity = WorkflowIdentity("thread", "run", "doc")
    await queue.enqueue_start(
        identity, "tenant", idempotency_hash="synthetic", request_hash="synthetic", trace_id=None
    )
    first = await queue.claim("old-worker", 60)
    with engine.begin() as connection:
        connection.execute(
            update(ExtractionWorkItemRow)
            .where(ExtractionWorkItemRow.task_id == first.task_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=2))
        )
    second = await queue.claim("new-worker", 60)
    repository = SQLAlchemyBusinessRepository(engine, PydanticExtractionStateCodec())
    yield engine, repository, first, second
    engine.dispose()


@pytest.mark.asyncio
async def test_progress_queue_read_is_tenant_scoped_and_does_not_claim(fenced):
    engine, _, _, lease = fenced
    queue = SQLAlchemyExtractionQueueRepository(engine)
    assert await queue.latest_work_status("tenant", lease.identity.run_id) == "leased"
    assert await queue.latest_work_status("foreign", lease.identity.run_id) is None
    with Session(engine) as session:
        row = session.get(ExtractionWorkItemRow, lease.task_id)
        assert (row.claim_token, row.attempt_count) == (lease.claim_token, lease.attempt_count)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "result", "correction"])
async def test_reclaimed_worker_cannot_commit_business_facts(fenced, action):
    engine, repository, old, new = fenced
    with extraction_lease_scope(old), pytest.raises(ResourceConflictError, match="lease"):
        if action == "status":
            await repository.upsert_status(old.identity, WorkflowStatus.COMPLETED, "tenant")
        elif action == "result":
            result = ExtractionResult(
                InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields)),
                (),
                (),
            )
            await repository.upsert_result(old.identity, result)
        else:
            document = await repository.get_document("doc", "tenant")
            event = CorrectionEvent(
                "InvoiceExtraction",
                "invoice_number",
                "synthetic-old",
                "synthetic-new",
                "synthetic review",
                {},
                {},
                "doc",
                None,
                "5.0.0",
                datetime.now(UTC),
                True,
                True,
            )
            await repository.save_correction_events("tenant", old.identity, document, (event,))
    with engine.connect() as connection:
        assert not connection.scalar(select(ExtractionResultRow.run_id))
        assert not connection.scalar(select(CorrectionEventRow.event_id))
    with extraction_lease_scope(new):
        await repository.upsert_status(new.identity, WorkflowStatus.PROCESSING, "tenant")
    assert (await repository.get_run("run", "tenant")).status is WorkflowStatus.PROCESSING


@pytest.mark.asyncio
async def test_real_graph_stale_node_cannot_poison_checkpoint_and_successor_continues(fenced):
    import asyncio
    from types import SimpleNamespace

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    from invoice_intelligence.application.errors import ExtractionLeaseLostError
    from invoice_intelligence.infrastructure.checkpointing.fenced import FencedCheckpointSaver
    from invoice_intelligence.workflow.nodes import InvoiceWorkflowNodes
    from invoice_intelligence.workflow.runner import InvoiceWorkflowRunner
    from invoice_intelligence.workflow.state import GraphState

    engine, repository, _, current = fenced
    entered, release = asyncio.Event(), asyncio.Event()
    result = ExtractionResult(
        InvoiceExtraction.model_validate(dict.fromkeys(InvoiceExtraction.model_fields)), (), ()
    )
    codec = PydanticExtractionStateCodec()

    class DelayedResults:
        async def upsert_result(self, identity, value):
            entered.set()
            await release.wait()
            await repository.upsert_result(identity, value)

    nodes = InvoiceWorkflowNodes(
        SimpleNamespace(
            extraction_codec=codec,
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
    saver = FencedCheckpointSaver(InMemorySaver(), repository.checkpoint_write_scope)
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": current.identity.thread_id}}
    state = {
        "thread_id": current.identity.thread_id,
        "run_id": current.identity.run_id,
        "document_id": current.identity.document_id,
        "tenant_id": current.tenant_id,
        "status": "processing",
        "result_persisted": False,
        "extraction": codec.dump(result),
        "correction_memory_saved": False,
    }
    with extraction_lease_scope(current):
        task = asyncio.create_task(graph.ainvoke(state, config=config))
    await asyncio.wait_for(entered.wait(), timeout=3)
    for _ in range(100):
        snapshot = await graph.aget_state(config)
        if (snapshot.metadata or {}).get("source") == "loop" and snapshot.metadata.get("step") == 0:
            break
        await asyncio.sleep(0.01)
    if (snapshot.metadata or {}).get("source") != "loop":
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pytest.fail("Expected durable processing checkpoint before lease takeover")
    with engine.begin() as connection:
        connection.execute(
            update(ExtractionWorkItemRow)
            .where(ExtractionWorkItemRow.task_id == current.task_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=2))
        )
    successor = await SQLAlchemyExtractionQueueRepository(engine).claim("successor", 60)
    release.set()
    with pytest.raises(ExtractionLeaseLostError):
        await asyncio.wait_for(task, timeout=3)
    saved = await graph.aget_state(config)
    assert saved.values["status"] == "processing"
    assert saved.next == ("persist_result",), {
        "tasks": [(item.name, str(item.error)) for item in saved.tasks],
        "metadata": saved.metadata,
        "versions": (await saver.aget_tuple(config)).checkpoint["channel_versions"],
        "seen": (await saver.aget_tuple(config)).checkpoint["versions_seen"],
    }
    assert await repository.get_result(current.identity.run_id, current.tenant_id) is None
    with extraction_lease_scope(successor):
        # 实际Runner从同一checkpoint恢复，同一持久化节点由新租约完成。
        final = await InvoiceWorkflowRunner(graph).start_or_continue(
            successor.identity, await repository.get_document("doc", "tenant"), "tenant"
        )
    assert final["status"] == "completed"
    assert (await graph.aget_state(config)).values["status"] == "completed"
    assert await repository.get_result("run", "tenant") is not None


@pytest.mark.asyncio
async def test_old_checkpoint_writer_is_rejected_even_without_a_business_node(fenced):
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.memory import InMemorySaver

    from invoice_intelligence.application.errors import ExtractionLeaseLostError
    from invoice_intelligence.infrastructure.checkpointing.fenced import FencedCheckpointSaver

    _, repository, old, _ = fenced
    saver = FencedCheckpointSaver(InMemorySaver(), repository.checkpoint_write_scope)
    config = {"configurable": {"thread_id": old.identity.thread_id, "checkpoint_ns": ""}}
    with extraction_lease_scope(old), pytest.raises(ExtractionLeaseLostError):
        await saver.aput(
            config, empty_checkpoint(), {"source": "loop", "step": 1, "parents": {}}, {}
        )
    assert await saver.aget_tuple(config) is None
