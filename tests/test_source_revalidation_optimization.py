"""摘要复用不得复用动态来源资格或遗漏同版本内容变化。"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from test_source_revalidation import fixture

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services import source_revalidation as module
from invoice_intelligence.application.services.execution_optimization import (
    execution_optimization_scope,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    OCRComparisonPolicy,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion


@dataclass(frozen=True)
class Definition:
    catalog_version: FieldSemanticCatalogVersion
    is_valid: bool = True
    description: str = "synthetic"


def optimized_fixture():
    service, example, *_ = fixture()
    version = FieldSemanticCatalogVersion("catalog")
    service._catalog.list_definitions.return_value = [Definition(version) for _ in range(18)]
    service._projections.get_active_version.return_value = SimpleNamespace(
        ready_for_activation=True,
        catalog_version=version,
        index_version=IndexVersion("semantics"),
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    service._comparison._policy = OCRComparisonPolicy(
        version="comparison",
        provider_score_thresholds={"synthetic": 0.7},
        covered_field_paths=frozenset({"invoice_number", "invoice_date"}),
    )
    return service, example


@pytest.mark.asyncio
async def test_source_scope_reads_independent_facts_concurrently():
    service, example = optimized_fixture()
    entered = set()
    ready = asyncio.Event()
    readers = (service._admissions.get, service._queries.get_result,
               service._queries.get_run, service._documents.get_document)
    for number, reader in enumerate(readers):
        value = reader.return_value

        async def read(*args, number=number, value=value):
            entered.add(number)
            if len(entered) == len(readers):
                ready.set()
            await ready.wait()
            return value

        reader.side_effect = read
    scope, _ = await asyncio.wait_for(service._scope(example), timeout=2)
    assert entered == set(range(4))
    assert scope["tenant_id"] == example.tenant_id


@pytest.mark.asyncio
async def test_digest_reuse_matches_original_and_keeps_all_live_reads():
    service, example = optimized_fixture()
    expected, _ = await service._scope(example)
    async with execution_optimization_scope("tenant", "test", enabled=True) as scope:
        with patch.object(module, "_technical_digest", wraps=module._technical_digest) as digest:
            first, _ = await service._scope(example)
            second, _ = await service._scope(example)
        assert first == second == expected
        assert digest.call_count == 0
        assert scope.metrics["evidence_misses"] == 1
        assert scope.metrics["evidence_hits"] == 1
    for reader in (
        service._admissions.get,
        service._queries.get_result,
        service._queries.get_run,
        service._documents.get_document,
        service._catalog.list_definitions,
        service._projections.get_active_version,
    ):
        assert reader.await_count == 3
    service._artifacts.store_source_revalidation.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_does_not_build_snapshots_or_reuse():
    service, example = optimized_fixture()
    with (
        patch.object(module, "_technical_content", side_effect=AssertionError),
        patch.object(
            module,
            "reuse_evidence",
            side_effect=AssertionError,
        ),
    ):
        async with execution_optimization_scope("tenant", "test", enabled=False):
            assert await service._scope(example) == await service._scope(example)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["revision", "document", "payload", "catalog", "policy", "index"]
)
async def test_live_changes_are_never_hidden_by_digest_reuse(change):
    service, example = optimized_fixture()
    async with execution_optimization_scope("tenant", "test", enabled=True):
        before, _ = await service._scope(example)
        if change == "revision":
            service._admissions.get.return_value.revision += 1
        elif change == "document":
            service._documents.get_document.return_value.checksum = "b" * 64
        elif change == "payload":
            service._queries.get_result.return_value.payload["invoice"]["invoice_number"] = (
                "changed"
            )
        elif change == "catalog":
            service._catalog.list_definitions.return_value[0] = Definition(
                FieldSemanticCatalogVersion("catalog"),
                description="changed",
            )
        elif change == "policy":
            service._comparison._policy.provider_score_thresholds["synthetic"] = 0.8
        elif change == "index":
            service._projections.get_active_version.return_value.created_at += timedelta(seconds=1)
        after, _ = await service._scope(example)
        assert after != before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["admission", "result", "run", "document", "retention", "index", "catalog"]
)
async def test_cached_digest_does_not_bypass_dynamic_gates(change):
    service, example = optimized_fixture()
    async with execution_optimization_scope("tenant", "test", enabled=True):
        await service._scope(example)
        if change == "admission":
            service._admissions.get.return_value.status = MemoryAdmissionStatus.REJECTED
        elif change == "result":
            service._queries.get_result.return_value = None
        elif change == "run":
            service._queries.get_run.return_value.status.value = "failed"
        elif change == "document":
            service._documents.get_document.return_value.storage_status = "deleted"
        elif change == "retention":
            service._documents.get_document.return_value.retention_until = datetime(
                2000, 1, 1, tzinfo=UTC
            )
        elif change == "index":
            service._projections.get_active_version.return_value.ready_for_activation = False
        elif change == "catalog":
            service._catalog.list_definitions.return_value.pop()
        with pytest.raises(ResourceConflictError):
            await service._scope(example)


@pytest.mark.asyncio
async def test_digest_results_are_independent_and_scope_exit_discards_reuse():
    service, example = optimized_fixture()
    definitions = service._catalog.list_definitions.return_value
    index = service._projections.get_active_version.return_value
    for execution in ("first", "second"):
        async with execution_optimization_scope("tenant", execution, enabled=True) as scope:
            first = await service._scope_checksums("tenant", definitions, index, None)
            expected = first["catalog_checksum"]
            first["catalog_checksum"] = "tampered"
            second = await service._scope_checksums("tenant", definitions, index, None)
            assert second["catalog_checksum"] == expected
            assert scope.metrics["evidence_misses"] == 1


@pytest.mark.asyncio
async def test_unknown_snapshot_type_falls_back_without_caching():
    service, example, *_ = fixture()
    expected, _ = await service._scope(example)
    async with execution_optimization_scope("tenant", "test", enabled=True) as scope:
        assert (await service._scope(example))[0] == expected
        assert scope.metrics["evidence_misses"] == 0


@pytest.mark.asyncio
async def test_publication_skips_discarded_index_digest_but_keeps_projection_verification():
    service, example = optimized_fixture()
    publication = dict(
        tenant_id="tenant",
        schema_version=example.schema_version,
        catalog_version="catalog",
        semantic_index_version="semantics",
        semantic_checksum="c" * 64,
    )
    index = service._projections.get_active_version.return_value
    service._projections.get_version = AsyncMock(return_value=index)
    service._preview_verifier = AsyncMock(return_value="c" * 64)
    with patch.object(module, "_technical_digest", wraps=module._technical_digest) as digest:
        expected, _ = await service._scope(example, publication)
        assert all(call.args[0] is not index for call in digest.call_args_list)
    async with execution_optimization_scope("tenant", "test", enabled=True):
        assert (await service._scope(example, publication))[0] == expected
        service._preview_verifier.return_value = "d" * 64
        with pytest.raises(ResourceConflictError, match="index changed"):
            await service._scope(example, publication)
    assert service._preview_verifier.await_count == 3


@pytest.mark.parametrize(
    "left,right",
    [
        (True, 1),
        (0.0, -0.0),
        (Decimal("1.0"), Decimal("1.00")),
        (
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC).astimezone(timezone(timedelta(hours=1))),
        ),
    ],
)
def test_snapshot_keys_preserve_serialized_scalar_representation(left, right):
    assert module._content_key(left) != module._content_key(right)
