"""执行内证据复用不得跨租户、重试或授权边界。"""

import asyncio

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.execution_optimization import (
    execution_optimization_scope,
    reuse_evidence,
    verification_batch,
    verify_in_batch,
)


@pytest.mark.asyncio
async def test_source_projection_batch_keeps_per_member_live_qualification():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from tests.test_source_revalidation import fixture

    service, example, _, _, _, _ = fixture()
    service._preview_verifier = AsyncMock(return_value="digest")
    service._projections.get_version = AsyncMock(
        return_value=service._projections.get_active_version.return_value,
    )
    publication = {"tenant_id": "tenant", "schema_version": "5.0.0",
                   "catalog_version": "catalog", "semantic_index_version": "semantics",
                   "semantic_checksum": "digest"}
    async with execution_optimization_scope("tenant", "run", enabled=True):
        async with verification_batch("tenant"):
            for _ in range(5):
                await service._scope(example, publication)
            service._preview_verifier.assert_awaited_once()
            assert service._admissions.get.await_count == 5
            service._admissions.get.return_value = SimpleNamespace(status="suspended")
            with pytest.raises(ResourceConflictError):
                await service._scope(example, publication)
        assert service._preview_verifier.await_count == 2


@pytest.mark.asyncio
async def test_concurrent_reads_and_nested_scope_share_only_immutable_copy():
    calls = 0

    async def read():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return {"items": [1]}

    async with execution_optimization_scope("tenant", "run", enabled=True) as scope:
        first, second = await asyncio.gather(*(
            reuse_evidence("tenant", ("source", "checksum", "revision"), read)
            for _ in range(2)
        ))
        first["items"].append(2)
        assert second == {"items": [1]}
        async with execution_optimization_scope("tenant", "run", enabled=True):
            actual = await reuse_evidence("tenant", ("source", "checksum", "revision"), read)
            assert actual == second
        assert scope.metrics["evidence_misses"] == 1
    assert calls == 1
    async with execution_optimization_scope("tenant", "run", enabled=True):
        await reuse_evidence("tenant", ("source", "checksum", "revision"), read)
    assert calls == 2


@pytest.mark.asyncio
async def test_off_capacity_failure_and_tenant_isolation():
    calls = 0

    async def read():
        nonlocal calls
        calls += 1
        return calls

    async with execution_optimization_scope("tenant", "run", enabled=False):
        await reuse_evidence("tenant", ("a",), read)
        await reuse_evidence("tenant", ("a",), read)
    assert calls == 2
    async with execution_optimization_scope("tenant", "run", enabled=True, max_entries=1):
        assert await reuse_evidence("tenant", ("a",), read) == 3
        assert await reuse_evidence("tenant", ("a",), read) == 3
        assert await reuse_evidence("tenant", ("b",), read) == 4
        assert await reuse_evidence("tenant", ("b",), read) == 5
        with pytest.raises(ResourceConflictError):
            await reuse_evidence("other", ("a",), read)
    async with execution_optimization_scope("tenant", "run", enabled=True):
        async def fail():
            raise ValueError("unavailable")

        with pytest.raises(ValueError):
            await reuse_evidence("tenant", ("a",), fail)
        assert await reuse_evidence("tenant", ("a",), read) == 6


@pytest.mark.asyncio
async def test_cancelled_scope_releases_pending_tasks():
    started = asyncio.Event()
    finished = asyncio.Event()

    async def read():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async with execution_optimization_scope("tenant", "run", enabled=True):
        task = asyncio.create_task(reuse_evidence("tenant", ("a",), read))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert finished.is_set()


@pytest.mark.asyncio
async def test_projection_checks_are_per_batch_and_fail_on_exit_drift():
    calls = 0
    digest = "original"

    async def verify():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return digest

    async with execution_optimization_scope("tenant", "run", enabled=True):
        async with verification_batch("tenant"):
            values = await asyncio.gather(*(
                verify_in_batch("tenant", ("semantic", "checksum"), verify) for _ in range(85)
            ))
            assert set(values) == {"original"}
            assert calls == 1
        assert calls == 2
        with pytest.raises(ResourceConflictError, match="projection changed"):
            async with verification_batch("tenant"):
                await verify_in_batch("tenant", ("semantic", "checksum"), verify)
                digest = "changed"
        assert calls == 4


def test_safe_metrics_survive_json_formatter_without_evidence_text():
    import json
    import logging

    from invoice_intelligence.config.logging import JsonFormatter

    record = logging.LogRecord("invoice_intelligence.execution", logging.INFO, "", 0,
                               "execution_evidence_scope_completed", (), None)
    record.evidence_hits = 8
    record.artifact_parse_ms = 1.25
    record.source_resolution_calls = 85
    record.ocr_text = "PRIVATE-SYNTHETIC"
    record.query = "PRIVATE-SYNTHETIC"
    payload = JsonFormatter().format(record)
    parsed = json.loads(payload)
    assert parsed["evidence_hits"] == 8
    assert parsed["artifact_parse_ms"] == 1.25
    assert parsed["source_resolution_calls"] == 85
    assert "PRIVATE" not in payload


@pytest.mark.asyncio
async def test_json_copy_reuses_parse_without_sharing_mutable_children():
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService

    service = DocumentArtifactService(None, None, 1, 1)
    record = SimpleNamespace(tenant_id="tenant", object_id="object", parent_document_id="document",
                             checksum="checksum", size_bytes=100, storage_uri="local")
    content = b'{"items":[{"value":[null,true,1,1.25,"text"]}],"empty":[]}'
    with patch(
        "invoice_intelligence.application.services.document_artifacts.json.loads", wraps=json.loads,
    ) as parse:
        async with execution_optimization_scope("tenant", "run", enabled=True):
            first = await service._parse_verified_json(record, content)
            first["items"][0]["value"].append("mutated")
            first["empty"].append(1)
            second = await service._parse_verified_json(record, content)
            assert second == {"items": [{"value": [None, True, 1, 1.25, "text"]}], "empty": []}
            assert parse.call_count == 1
