"""单次运维Worker不处理额外任务、不自动重试发送。"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from invoice_intelligence.application.services.execution_optimization import (
    ExecutionOptimizationService,
)
from invoice_intelligence.workers import extraction


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_once_claims_only_one_job_and_never_retries(failure, monkeypatch):
    lease = SimpleNamespace(
        tenant_id="tenant",
        task_id="task",
        trace_id="trace",
        kind="start",
        attempt_count=1,
        identity=SimpleNamespace(document_id="doc", run_id="run"),
    )
    repository = SimpleNamespace(
        claim=AsyncMock(return_value=lease), finish=AsyncMock(), retry=AsyncMock()
    )
    document = SimpleNamespace(document_id="doc", checksum="a" * 64)
    runner = SimpleNamespace(start_or_continue=AsyncMock(return_value={"status": "completed"}))
    if failure:
        runner.start_or_continue.side_effect = RuntimeError("synthetic failure")

    @asynccontextmanager
    async def context(*args, **kwargs):
        yield runner

    settings = SimpleNamespace(
        resolved_business_database_url=SimpleNamespace(
            get_secret_value=lambda: "postgresql+psycopg://synthetic"
        ),
        checkpoint_backend="postgres",
    )
    container = SimpleNamespace(
        catalog_publication_runtime=None,
        extraction_queue_repository=repository,
        business_repository=SimpleNamespace(get_document=AsyncMock(return_value=document)),
        isolated_extraction_binding_service=SimpleNamespace(load=AsyncMock(return_value=None)),
        model_call_recorder=SimpleNamespace(bind=context),
        execution_optimization_service=ExecutionOptimizationService(enabled=True),
    )
    monkeypatch.setattr(extraction, "get_settings", lambda: settings)
    monkeypatch.setattr(extraction, "configure_logging", Mock())
    monkeypatch.setattr(extraction, "build_container", lambda _: container)
    monkeypatch.setattr(extraction, "close_application_container", AsyncMock())
    monkeypatch.setattr(extraction, "open_invoice_workflow_runner", context)
    monkeypatch.setattr(extraction.signal, "signal", Mock())
    await extraction._run(once=True)
    repository.claim.assert_awaited_once()
    runner.start_or_continue.assert_awaited_once()
    if failure:
        assert repository.retry.call_args.kwargs["max_attempts"] == 1
        repository.finish.assert_not_awaited()
    else:
        repository.finish.assert_awaited_once()
        repository.retry.assert_not_awaited()
