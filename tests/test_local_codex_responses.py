import json
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, ValidationError

from invoice_intelligence.config.settings import Settings
from invoice_intelligence.infrastructure.qwen.client import (
    QwenRemoteClient,
    QwenRemoteRequestError,
    QwenRemoteUnavailableError,
    QwenRequestBudget,
)
from invoice_intelligence.infrastructure.qwen.responses import (
    compatible_completion,
    responses_input,
)


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str


def remote(protocol="openai_responses", **overrides):
    return QwenRemoteClient(
        api_key="synthetic-key",
        compatible_base_url=None,
        rerank_base_url=None,
        timeout_seconds=1,
        max_retries=0,
        max_concurrency=1,
        requests_per_minute=1000,
        backoff_base_seconds=0.001,
        backoff_max_seconds=0.001,
        circuit_failure_threshold=3,
        circuit_recovery_seconds=1,
        audit_enabled=False,
        chat_protocol=protocol,
        **overrides,
    )


def response_payload(text='{"status":"ok"}', status="completed"):
    return {
        "id": "resp_synthetic",
        "object": "response",
        "created_at": 1,
        "model": "gpt-6.1-sol",
        "status": status,
        "output": [
            {
                "id": "msg_synthetic",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {"type": "output_text", "text": text, "annotations": []},
                ],
            }
        ],
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("parsed", [True, False])
async def test_responses_sdk_roundtrip_preserves_contract_image_and_usage(parsed):
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        assert request.url.path == "/v1/responses"
        return httpx.Response(200, json=response_payload())

    service = remote()
    service._compatible = AsyncOpenAI(
        api_key="synthetic-key",
        base_url="http://localhost:11341/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "synthetic input"},
                {"type": "image_url", "image_url": {"url": "synthetic-image", "detail": "high"}},
            ],
        }
    ]
    args = dict(operation="synthetic", model="gpt-6.1-sol", messages=messages)
    try:
        if parsed:
            result = await service.parse_chat(**args, response_format=Output)
            assert result.choices[0].message.parsed == Output(status="ok")
        else:
            result = await service.create_chat(
                **args,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "Output",
                        "strict": True,
                        "schema": Output.model_json_schema(),
                    },
                },
            )
            assert json.loads(result.choices[0].message.content) == {"status": "ok"}
        assert service._usage(result) == (10, 5)
        assert len(requests) == 1
        sent = requests[0]
        assert sent["model"] == "gpt-6.1-sol"
        assert sent["reasoning"] == {"effort": "medium"}
        assert sent["store"] is False
        assert "enable_thinking" not in sent
        assert sent["text"]["format"]["type"] == "json_schema"
        assert sent["input"][0]["content"][1] == {
            "type": "input_image",
            "image_url": "synthetic-image",
            "detail": "high",
        }
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("parsed", [True, False])
async def test_chat_sdk_roundtrip_preserves_contract_image_and_usage(parsed):
    requests = []

    def handle(request):
        assert request.url.path == "/v1/chat/completions"
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "chat_synthetic",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-6.1-sol",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": '{"status":"ok"}',
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    service = remote(protocol="openai_chat")
    service._compatible = AsyncOpenAI(
        api_key="synthetic-key",
        base_url="http://localhost:11341/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "synthetic input"},
                {"type": "image_url", "image_url": {"url": "synthetic-image"}},
            ],
        }
    ]
    args = dict(operation="synthetic", model="gpt-6.1-sol", messages=messages)
    budget = QwenRequestBudget(1)
    try:
        if parsed:
            result = await service.parse_chat(
                **args,
                response_format=Output,
                request_budget=budget,
            )
            assert result.choices[0].message.parsed == Output(status="ok")
        else:
            result = await service.create_chat(
                **args,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "Output",
                        "strict": True,
                        "schema": Output.model_json_schema(),
                    },
                },
                request_budget=budget,
            )
            assert json.loads(result.choices[0].message.content) == {"status": "ok"}
        assert service._usage(result) == (10, 5)
        assert service.provider_name == "local_codex"
        assert len(requests) == 1
        sent = requests[0]
        assert sent["reasoning_effort"] == "medium"
        assert sent["store"] is False
        assert sent.get("stream", False) is False
        assert "enable_thinking" not in sent
        assert sent["response_format"]["type"] == "json_schema"
        assert sent["messages"] == messages
        assert service._chat_identity("synthetic", "gpt-6.1-sol", messages) != remote(
            protocol="openai_chat",
            reasoning_effort="low",
        )._chat_identity("synthetic", "gpt-6.1-sol", messages)
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "purpose,prompt",
    [
        ("released_memory", "invoice-vision-extraction-v4-date-only"),
        ("accuracy_validation", "invoice-vision-extraction-v5-evidence-keys"),
    ],
)
@pytest.mark.parametrize("status", [200, 403])
async def test_extraction_and_validation_send_image_understanding_only(purpose, prompt, status):
    from unittest.mock import Mock

    from test_vision_structured_contract import _image, _response_payload

    from invoice_intelligence.application.errors import VisionExtractionError
    from invoice_intelligence.application.services.extraction_binding_context import (
        isolated_binding_scope,
    )
    from invoice_intelligence.domain.extraction import VisionPromptContext
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from invoice_intelligence.infrastructure.qwen.vision import QwenVisionExtractionProvider

    requests = []
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    if purpose == "accuracy_validation":
        payload["evidence"] = {
            item["field_path"]: {k: v for k, v in item.items() if k != "field_path"}
            for item in payload["evidence"]
        }

    def handle(request):
        assert request.method == "POST"
        assert request.url.path == "/v1/chat/completions"
        requests.append(json.loads(request.content))
        if status == 403:
            return httpx.Response(
                403,
                json={
                    "error": {
                        "type": "permission_error",
                        "message": "synthetic access denial",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "chat_synthetic",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-6.1-sol",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(payload)},
                    }
                ],
            },
        )

    service = remote(protocol="openai_chat")
    service._compatible = AsyncOpenAI(
        api_key="synthetic-key",
        base_url="http://localhost:11341/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    provider = QwenVisionExtractionProvider(
        client=service,
        payload_guard=Mock(),
        model="gpt-6.1-sol",
        schema_max_retries=1,
    )
    try:
        with isolated_binding_scope(
            {
                "tenant_id": "tenant",
                "purpose": purpose,
                "runtime_versions": {"vision_prompt": prompt},
            }
        ):
            if status == 403:
                with pytest.raises(VisionExtractionError) as error:
                    await provider.extract(
                        (_image(),), InvoiceExtraction, VisionPromptContext(), "synthetic"
                    )
                assert error.value.reason_code == "vision.remote.access_denied"
            else:
                result = await provider.extract(
                    (_image(),),
                    InvoiceExtraction,
                    VisionPromptContext(),
                    "synthetic",
                )
                assert result.invoice is not None
        assert len(requests) == 1
        sent = requests[0]
        assert set(sent) == {"model", "messages", "response_format", "reasoning_effort", "store"}
        assert sent["model"] == "gpt-6.1-sol"
        assert sent["reasoning_effort"] == "medium"
        assert sent["response_format"]["type"] == "json_schema"
        parts = sent["messages"][1]["content"]
        assert {item["type"] for item in parts} == {"text", "image_url"}
        assert sum(item["type"] == "image_url" for item in parts) == 1
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_local_transient_failure_is_one_send_when_retries_disabled():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(503, json={"error": {"code": "no_available_account"}})

    service = remote()
    service._compatible = AsyncOpenAI(
        api_key="synthetic-key",
        base_url="http://localhost:11341/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    try:
        with pytest.raises(QwenRemoteUnavailableError):
            await service.parse_chat(
                operation="synthetic",
                model="gpt-6.1-sol",
                messages=[],
                response_format=Output,
            )
        assert len(requests) == 1
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_local_resume_uses_same_durable_budget_without_resending():
    service = remote()
    budget = QwenRequestBudget(1)
    budget.used = 1
    service._compatible = SimpleNamespace()
    with pytest.raises(QwenRemoteUnavailableError):
        await service.parse_chat(
            operation="synthetic",
            model="gpt-6.1-sol",
            messages=[],
            response_format=Output,
            request_budget=budget,
        )


@pytest.mark.asyncio
async def test_qwen_protocol_still_uses_original_chat_parameters():
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            json={
                "id": "synthetic",
                "object": "chat.completion",
                "created": 1,
                "model": "mock",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"status":"ok"}'},
                    }
                ],
            },
        )

    service = remote("qwen")
    service._compatible = AsyncOpenAI(
        api_key="synthetic-key",
        base_url="https://model.example/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    try:
        result = await service.parse_chat(
            operation="synthetic",
            model="mock",
            messages=[],
            response_format=Output,
        )
        assert result.choices[0].message.parsed == Output(status="ok")
        assert requests[0]["enable_thinking"] is False
        assert "reasoning" not in requests[0]
    finally:
        await service.aclose()


@pytest.mark.parametrize("status", ["incomplete", "failed", "in_progress"])
def test_noncompleted_responses_never_become_success(status):
    with pytest.raises(ValueError, match="incomplete"):
        compatible_completion(SimpleNamespace(status=status))


def test_refusal_and_empty_output_are_rejected():
    refused = SimpleNamespace(
        status="completed",
        output=[
            SimpleNamespace(
                type="message",
                content=[SimpleNamespace(type="refusal")],
            )
        ],
    )
    with pytest.raises(ValueError, match="refused"):
        compatible_completion(refused)
    with pytest.raises(ValueError, match="no structured"):
        compatible_completion(SimpleNamespace(status="completed", output=[], output_text=""))


@pytest.mark.parametrize(
    "part",
    [
        {"type": "unknown", "text": "ignored"},
        {"type": "image_url", "image_url": {}},
        "not-an-observation",
    ],
)
def test_unsupported_content_is_not_silently_dropped(part):
    with pytest.raises(ValueError):
        responses_input([{"role": "user", "content": [part]}])


def local_settings(monkeypatch, **overrides):
    monkeypatch.setenv("LOCAL_CODEX_API_KEY", "synthetic-key")
    options = dict(
        _env_file=None,
        correction_memory_backend="disabled",
        business_database_url="sqlite+pysqlite:///.data/test-local-settings.sqlite",
        vision_provider="qwen",
        embedding_provider="disabled",
        reranking_provider="disabled",
        qwen_chat_protocol="openai_responses",
        qwen_compatible_base_url="http://localhost:11341/v1",
    )
    options.update(overrides)
    return Settings(**options)


def test_local_settings_uses_environment_not_legacy_qwen_key(monkeypatch):
    settings = local_settings(monkeypatch, qwen_api_key="other-synthetic-key")
    assert settings.resolved_chat_api_key.get_secret_value() == "synthetic-key"
    assert settings.qwen_reasoning_effort == "medium"
    assert "synthetic-key" not in repr(settings)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://external.example/v1",
        "https://external.example/v1",
        "http://user:password@localhost:11341/v1",
        "http://localhost:11341/v1?key=secret",
    ],
)
def test_local_credentials_cannot_be_redirected_to_external_endpoints(monkeypatch, endpoint):
    with pytest.raises(ValidationError):
        local_settings(monkeypatch, qwen_compatible_base_url=endpoint)


def test_local_missing_credential_never_falls_back_to_qwen(monkeypatch):
    monkeypatch.setattr(
        "invoice_intelligence.config.local_credentials.local_codex_api_key",
        lambda: None,
    )
    with pytest.raises(ValidationError, match="configured local model API key"):
        local_settings(monkeypatch, qwen_api_key="legacy-synthetic-key")


def test_explicit_local_credential_precedes_environment_and_is_not_represented(monkeypatch):
    settings = local_settings(monkeypatch, local_model_api_key="explicit-synthetic-local-key")
    assert settings.resolved_chat_api_key.get_secret_value() == "explicit-synthetic-local-key"
    assert "explicit-synthetic-local-key" not in repr(settings)


def test_local_configuration_error_never_discloses_explicit_credential(monkeypatch):
    secret = "explicit-synthetic-credential-must-not-leak"
    with pytest.raises(ValidationError) as caught:
        local_settings(
            monkeypatch,
            local_model_api_key=secret,
            qwen_compatible_base_url="https://external.example/v1",
        )
    assert secret not in str(caught.value)


@pytest.mark.parametrize("provider", ["embedding_provider", "reranking_provider"])
def test_responses_cannot_replace_embedding_or_rerank(monkeypatch, provider):
    with pytest.raises(ValidationError):
        local_settings(monkeypatch, **{provider: "qwen"})


@pytest.mark.asyncio
async def test_local_invalid_schema_is_rejected_without_sending():
    service = remote()
    service._compatible = SimpleNamespace()
    with pytest.raises(QwenRemoteRequestError, match="JSON Schema"):
        await service.create_chat(
            operation="synthetic",
            model="gpt-6.1-sol",
            messages=[],
            response_format={"type": "json_object"},
        )
