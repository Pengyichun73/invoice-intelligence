import json

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from invoice_intelligence.application.errors import CorrectionMemoryError, RemoteInferenceError
from invoice_intelligence.application.ports.capabilities import ProviderCapability
from invoice_intelligence.application.ports.field_semantics import FieldSemanticRerankCandidate
from invoice_intelligence.config.settings import Settings
from invoice_intelligence.infrastructure.security.capabilities import require_builtin_capability
from invoice_intelligence.infrastructure.siliconflow import SiliconFlowProvider


def provider(handler, **kwargs):
    return SiliconFlowProvider(
        api_key="test-" * 3, base_url="https://api.siliconflow.cn/v1",
        embedding_model="Qwen/Qwen3-Embedding-0.6B", rerank_model="Qwen/Qwen3-Reranker-0.6B",
        transport=httpx.MockTransport(handler), **kwargs,
    )


def vector(index=0, dimension=1024):
    return {"index": index, "embedding": [0.25] * dimension}


@pytest.mark.asyncio
async def test_embedding_orders_batches_and_checks_contract():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.url.path == "/v1/embeddings"
        assert body["dimensions"] == 1024
        return httpx.Response(200, json={
            "model": body["model"],
            "data": list(reversed([vector(index) for index in range(len(body["input"]))])),
        })

    client = provider(handler, batch_size=2)
    try:
        assert await client.embed([]) == ()
        assert len(await client.embed(["first", "second", "third"])) == 3
        assert [len(call["input"]) for call in calls] == [2, 1]
        require_builtin_capability(client, ProviderCapability.DENSE_EMBEDDING)
        require_builtin_capability(client, ProviderCapability.RERANKING)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"model": "wrong", "data": [vector()]},
    {"model": "Qwen/Qwen3-Embedding-0.6B", "data": [vector(dimension=768)]},
    {"model": "Qwen/Qwen3-Embedding-0.6B", "data": []},
    {"model": "Qwen/Qwen3-Embedding-0.6B", "data": [vector(1)]},
])
async def test_embedding_rejects_invalid_model_dimensions_and_indexes(payload):
    client = provider(lambda request: httpx.Response(200, json=payload))
    try:
        with pytest.raises(CorrectionMemoryError):
            await client.embed(["synthetic field"])
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_rerank_maps_response_without_model_or_document_text():
    def handler(request):
        body = json.loads(request.content)
        assert request.url.path == "/v1/rerank"
        assert "instruction" in body and "instruct" not in body
        assert body["return_documents"] is False
        return httpx.Response(200, json={"id": "synthetic", "results": [
            {"index": 1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.1},
        ]})

    client = provider(handler)
    try:
        result = await client.rerank_field_semantics("issue date", [
            FieldSemanticRerankCandidate("seller", "seller_name", "Seller name"),
            FieldSemanticRerankCandidate("date", "invoice_date", "Issue date"),
        ], 2)
        assert result == (("date", 0.8), ("seller", 0.1))
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("indexes", [[0, 0], [0, 5], [-1, 0], [0], [True, 1]])
async def test_rerank_rejects_invalid_indexes(indexes):
    client = provider(lambda request: httpx.Response(200, json={
        "id": "synthetic", "results": [
            {"index": index, "relevance_score": 0.5} for index in indexes
        ],
    }))
    try:
        with pytest.raises(RemoteInferenceError):
            await client.rerank_field_semantics("query", [
                FieldSemanticRerankCandidate("one", "invoice_date", "Date"),
                FieldSemanticRerankCandidate("two", "seller_name", "Seller"),
            ], 2)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,retries", [(401, 1), (403, 1), (429, 3), (503, 3)])
async def test_retries_are_bounded_and_errors_do_not_expose_body(status, retries, monkeypatch):
    calls = []

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr("invoice_intelligence.infrastructure.siliconflow.asyncio.sleep", no_sleep)

    def handler(request):
        calls.append(request)
        return httpx.Response(status, text="synthetic-confidential-body")

    client = provider(handler)
    try:
        with pytest.raises(CorrectionMemoryError) as caught:
            await client.embed(["synthetic"])
        assert len(calls) == retries
        assert "synthetic-confidential-body" not in str(caught.value)
        assert "synthetic-only" not in str(caught.value)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["", " ", "data:image/png;base64,synthetic", "x" * 65_536],
    ids=["empty", "blank", "binary", "overlong"],
)
async def test_invalid_inputs_never_send(text):
    def handler(request):
        raise AssertionError("Invalid input must not be transmitted")

    client = provider(handler)
    try:
        with pytest.raises(CorrectionMemoryError):
            await client.embed([text])
    finally:
        await client.aclose()


def test_settings_require_separate_secret_and_accept_secret_file(tmp_path):
    options = {
        "_env_file": None, "embedding_provider": "siliconflow",
        "reranking_provider": "siliconflow", "correction_memory_backend": "disabled",
        "business_database_url": "sqlite+pysqlite:///.data/synthetic.sqlite",
    }
    with pytest.raises(ValidationError, match="SiliconFlow API key is required"):
        Settings(**options)
    keyfile = tmp_path / "key.txt"
    keyfile.write_text("synthetic-only\n", encoding="utf-8")
    settings = Settings(**options, siliconflow_api_key_file=keyfile)
    assert settings.siliconflow_api_key.get_secret_value() == "synthetic-only"
    assert "synthetic-only" not in repr(settings)
    with pytest.raises(ValidationError, match="HTTPS"):
        Settings(**options, siliconflow_api_key=SecretStr("synthetic-only"),
                 siliconflow_base_url="http://insecure.invalid/v1")
