"""Run queued invoice workflows outside the HTTP request lifecycle."""

import argparse
import asyncio
import logging
import os
import signal
import socket
from contextlib import AsyncExitStack
from types import FrameType

from invoice_intelligence.application.errors import HumanCorrectionError, ResourceConflictError
from invoice_intelligence.application.ports.extraction_fence import extraction_lease_scope
from invoice_intelligence.application.ports.extraction_queue import (
    ExtractionQueueRepository,
    ExtractionWorkLease,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.bootstrap import (
    build_container,
    close_application_container,
    open_invoice_workflow_runner,
)
from invoice_intelligence.config.logging import configure_logging
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.workflow import WorkflowStatus

_LOGGER = logging.getLogger(__name__)
_LEASE_SECONDS = 900
_MAX_ATTEMPTS = 3


async def _run(*, once: bool = False) -> None:
    settings = get_settings()
    if not settings.resolved_business_database_url.get_secret_value().startswith(
        "postgresql+psycopg://"
    ):
        raise RuntimeError("Extraction Worker requires PostgreSQL business storage")
    if settings.checkpoint_backend != "postgres":
        raise RuntimeError("Extraction Worker requires a shared PostgreSQL checkpointer")
    configure_logging(settings, component="extraction")
    container = build_container(settings)
    repository = container.extraction_queue_repository
    worker_id = os.getenv("INVOICE_INTELLIGENCE_EXTRACTION_WORKER_ID") or (
        f"extraction:{socket.gethostname()}:{os.getpid()}"
    )
    stop = asyncio.Event()

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        stop.set()

    for name in ("SIGINT", "SIGTERM"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, request_stop)
    try:
        async with AsyncExitStack() as runtime_scope:
            if container.catalog_publication_runtime is not None:
                await runtime_scope.enter_async_context(
                    container.catalog_publication_runtime.serve("extraction-worker"),
                )
            runner = await runtime_scope.enter_async_context(
                open_invoice_workflow_runner(container)
            )
            if runner is None:
                raise RuntimeError("Vision extraction is not configured")
            while not stop.is_set():
                lease = await repository.claim(worker_id, _LEASE_SECONDS)
                if lease is None:
                    if once:
                        break
                    if await container.field_alias_annotation_service.process_one():
                        continue
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=2.0)
                    except TimeoutError:
                        pass
                    continue
                heartbeat_stop = asyncio.Event()
                lost = asyncio.Event()
                heartbeat = asyncio.create_task(
                    _renew_lease(repository, lease, heartbeat_stop, lost)
                )
                execution_scope = AsyncExitStack()
                try:
                    execution_scope.enter_context(extraction_lease_scope(lease))
                    await execution_scope.enter_async_context(
                        container.execution_optimization_service.scope(
                            lease.tenant_id,
                            lease.identity.run_id,
                        ),
                    )
                    bound_document = await container.business_repository.get_document(
                        lease.identity.document_id,
                        lease.tenant_id,
                    )
                    if bound_document is None:
                        raise ResourceConflictError("Queued document unavailable")
                    binding = await container.isolated_extraction_binding_service.load(
                        lease.tenant_id,
                        bound_document.document_id,
                        lease.identity.run_id,
                        bound_document.checksum,
                    )
                    execution_scope.enter_context(isolated_binding_scope(binding))
                    if lease.kind == "start":
                        document = await container.business_repository.get_document(
                            lease.identity.document_id, lease.tenant_id
                        )
                        if document is None:
                            raise RuntimeError("queued_document_missing")
                        async with container.model_call_recorder.bind(
                            lease.tenant_id,
                            "extraction",
                            lease.task_id,
                            run_id=lease.identity.run_id,
                            trace_id=lease.trace_id,
                        ):
                            state = await runner.start_or_continue(
                                lease.identity, document, lease.tenant_id, lease.trace_id
                            )
                    elif lease.kind == "resume" and lease.correction is not None:
                        if lease.checkpoint_id is None:
                            raise RuntimeError("queued_review_checkpoint_missing")
                        async with container.model_call_recorder.bind(
                            lease.tenant_id,
                            "review_resume",
                            lease.task_id,
                            run_id=lease.identity.run_id,
                            trace_id=lease.trace_id,
                        ):
                            state = await runner.resume_or_continue(
                                lease.identity, lease.correction, lease.checkpoint_id
                            )
                    else:
                        raise RuntimeError("queued_work_kind_invalid")
                    if state.get("review_fact_persistence_failed") is True:
                        raise HumanCorrectionError("Review correction failed validation")
                    if state.get("status") not in {
                        WorkflowStatus.PENDING_REVIEW.value,
                        WorkflowStatus.COMPLETED.value,
                        WorkflowStatus.FAILED.value,
                    }:
                        raise RuntimeError("workflow_not_terminal")
                    if not lost.is_set():
                        await repository.finish(lease)
                except Exception as exc:
                    _LOGGER.error(
                        "Extraction task failed",
                        extra={
                            "run_id": lease.identity.run_id,
                            "task_id": lease.task_id,
                            "error_type": type(exc).__name__,
                        },
                    )
                    if not lost.is_set():
                        invalid_review = isinstance(exc, HumanCorrectionError)
                        await repository.retry(
                            lease,
                            error_code=(
                                "human_correction_invalid"
                                if invalid_review
                                else type(exc).__name__[:128]
                            ),
                            max_attempts=(
                                1
                                if once or invalid_review or isinstance(exc, ResourceConflictError)
                                else _MAX_ATTEMPTS
                            ),
                            delay_seconds=min(60, 2**lease.attempt_count),
                        )
                finally:
                    await execution_scope.aclose()
                    heartbeat_stop.set()
                    await heartbeat
                    if once:
                        stop.set()
    finally:
        await close_application_container(container)


async def _renew_lease(
    repository: ExtractionQueueRepository,
    lease: ExtractionWorkLease,
    stop: asyncio.Event,
    lost: asyncio.Event,
) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=_LEASE_SECONDS / 3)
            return
        except TimeoutError:
            try:
                if not await repository.renew(lease, _LEASE_SECONDS):
                    lost.set()
                    return
            except Exception:
                lost.set()
                return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="最多领取一次任务，失败不重试")
    asyncio.run(_run(once=parser.parse_args().once))


if __name__ == "__main__":
    main()
