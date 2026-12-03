import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.domain.examples import IndexVersion, ModelVersion

ROOT = Path(__file__).resolve().parents[1]


def module():
    spec = importlib.util.spec_from_file_location(
        "controlled_siliconflow_rebuild", ROOT / "scripts/rebuild-siliconflow-indexes.py",
    )
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture
def harness(monkeypatch):
    loaded = module()
    active_field = SimpleNamespace(
        is_valid=True, index_version=IndexVersion("old-fields"), catalog_version="catalog",
        sparse_model_version=ModelVersion("milvus-bm25"),
    )
    settings = SimpleNamespace(
        embedding_provider="siliconflow", reranking_provider="siliconflow",
        invoice_schema_version="5.0.0", siliconflow_embedding_model="Qwen/Qwen3-Embedding-0.6B",
        siliconflow_rerank_model="Qwen/Qwen3-Reranker-0.6B", siliconflow_dimensions=1024,
        vision_prompt_version="prompt-v1",
    )
    batch = SimpleNamespace(claimed=1, indexed=1, failed=0)
    container = SimpleNamespace(
        reviewed_example_repository=SimpleNamespace(
            get_active_version=AsyncMock(return_value=IndexVersion("old-cases")),
            get_index_governance=AsyncMock(return_value=None),
        ),
        field_semantic_projection_repository=SimpleNamespace(
            get_active_version=AsyncMock(return_value=active_field),
            get_version=AsyncMock(return_value=None),
        ),
        field_semantic_index_projection_service=SimpleNamespace(
            register_index_version=AsyncMock(), project_pending=AsyncMock(return_value=batch),
            verified_index_digest=AsyncMock(return_value="verified"),
        ),
        example_index_projection_service=SimpleNamespace(
            register_index_version=AsyncMock(), project_pending=AsyncMock(return_value=batch),
            verify_index_version=AsyncMock(return_value=True),
        ),
    )
    closed = AsyncMock()
    monkeypatch.setattr(loaded, "get_settings", lambda: settings)
    monkeypatch.setattr(loaded, "build_container", lambda settings: container)
    monkeypatch.setattr(loaded, "close_application_container", closed)
    args = SimpleNamespace(
        tenant="synthetic", field_index="new-fields", case_index="new-cases", limit=16,
        write=False,
    )
    return loaded, args, container, closed


@pytest.mark.asyncio
async def test_default_preflight_never_registers_or_projects(harness):
    loaded, args, container, closed = harness
    report = await loaded.rebuild(args)
    assert not report["written"] and not report["activated"]
    container.field_semantic_index_projection_service.register_index_version.assert_not_awaited()
    container.example_index_projection_service.project_pending.assert_not_awaited()
    closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_write_uses_new_model_bindings_and_checks_original_active_versions(harness):
    loaded, args, container, closed = harness
    args.write = True
    report = await loaded.rebuild(args)
    assert report["field_verified"] and report["case_verified"] and not report["activated"]
    call = container.example_index_projection_service.register_index_version.await_args
    assert call.args[3] == ModelVersion("Qwen/Qwen3-Embedding-0.6B")
    assert call.args[5] == ModelVersion("Qwen/Qwen3-Reranker-0.6B")
    assert container.reviewed_example_repository.get_active_version.await_count == 2
    closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_active_target_is_rejected_before_writes(harness):
    loaded, args, container, closed = harness
    args.field_index = "old-fields"
    args.write = True
    with pytest.raises(ValueError, match="must not be active"):
        await loaded.rebuild(args)
    container.field_semantic_index_projection_service.register_index_version.assert_not_awaited()
    closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_existing_wrong_model_target_is_rejected(harness):
    loaded, args, container, closed = harness
    container.field_semantic_projection_repository.get_version.return_value = SimpleNamespace(
        is_active=False, is_valid=True, schema_version="5.0.0", catalog_version="catalog",
        dense_model_version=ModelVersion("BAAI/bge-large-zh-v1.5"),
        sparse_model_version=ModelVersion("milvus-bm25"),
    )
    with pytest.raises(ValueError, match="incompatible immutable binding"):
        await loaded.rebuild(args)
    container.example_index_projection_service.register_index_version.assert_not_awaited()
    closed.assert_awaited_once()
