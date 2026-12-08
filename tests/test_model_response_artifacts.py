import json
import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.application.services.model_response_artifacts import (
    ModelResponseArtifactService,
)
from invoice_intelligence.config.logging import JsonFormatter
from invoice_intelligence.diagnostics.report import _safe_event, build_packet
from invoice_intelligence.domain.storage import ObjectKind, StorageObjectMetadata
from invoice_intelligence.infrastructure.qwen.client import QwenRemoteClient


def service():
    async def save(request):
        return StorageObjectMetadata(
            "memory://response", ObjectKind.DERIVED_TEXT, "application/json",
            len(request.content), request.checksum,
        )
    storage = SimpleNamespace(save_object=AsyncMock(side_effect=save))
    repository = SimpleNamespace(register_available=AsyncMock())
    return ModelResponseArtifactService(storage, repository, 7), storage, repository


def payload(**overrides):
    return dict(tenant_id="tenant-a", source_type="extraction", source_id="source-a",
                run_id="run-a", batch_id=None, trace_id="trace-a", response_key="response-a",
                operation="vision_extraction", provider="local_codex", model="synthetic",
                content='{"invoice":null}', usage={"input_tokens": 4}, request_id="req-a",
                **overrides)


async def test_store_raw_final_content_checksum_and_existing_lifecycle():
    artifacts, storage, repository = service()
    arguments = payload()
    arguments["usage"] = {"input_tokens": 4, "output_tokens": 2,
                          "reasoning": "PRIVATE_REASONING", "headers": "PRIVATE_KEY",
                          "prompt_tokens": True}
    before = datetime.now(UTC)
    reference = await artifacts.store_response(**arguments)
    request = storage.save_object.await_args.args[0]
    saved = json.loads(request.content)
    assert saved["content"] == arguments["content"]
    assert saved["usage"] == {"input_tokens": 4, "output_tokens": 2}
    assert "PRIVATE" not in request.content.decode()
    assert reference.checksum == sha256(request.content).hexdigest() == request.checksum
    record = repository.register_available.await_args.args[0]
    assert record.object_id == reference.object_id
    assert record.tenant_id == "tenant-a"
    assert record.parent_document_id is None
    assert record.retention_until >= before + timedelta(days=7)
    other = payload()
    other["tenant_id"] = "tenant-b"
    assert (await artifacts.store_response(**other)).object_id != reference.object_id


@pytest.mark.parametrize("content", ["data:image/png;base64,AAAA", "A" * 1200])
async def test_base64_is_not_retained(content):
    artifacts, storage, _ = service()
    arguments = payload()
    arguments["content"] = content
    with pytest.raises(ValueError):
        await artifacts.store_response(**arguments)
    storage.save_object.assert_not_awaited()


async def test_untrusted_scope_never_writes_and_failure_only_records_gap(caplog):
    store = SimpleNamespace(store_response=AsyncMock(side_effect=RuntimeError("PRIVATE")))
    recorder = ModelCallRecorder(SimpleNamespace(save_events=AsyncMock()), store)
    arguments = dict(operation="vision_extraction", provider="synthetic", model="synthetic",
                     content="synthetic", usage=None, request_id=None)
    assert await recorder.retain_response(**arguments) is None
    store.store_response.assert_not_awaited()
    async with recorder.bind("trusted-tenant", "extraction", "trusted-source", run_id="run-a"):
        assert await recorder.retain_response(**arguments) is None
    assert store.store_response.await_args.kwargs["tenant_id"] == "trusted-tenant"
    assert store.store_response.await_args.kwargs["run_id"] == "run-a"
    assert "PRIVATE" not in caplog.text
    assert "model_response_artifact_gap" in caplog.text


async def test_storage_failure_never_resends_successful_remote_request():
    artifacts, storage, _ = service()
    storage.save_object.side_effect = RuntimeError("PRIVATE")
    repository = SimpleNamespace(reserve_request=AsyncMock(return_value=1), save_events=AsyncMock())
    recorder = ModelCallRecorder(repository, artifacts)
    client = QwenRemoteClient(
        api_key="synthetic", compatible_base_url=None, rerank_base_url=None,
        timeout_seconds=1, max_retries=2, max_concurrency=1, requests_per_minute=1000,
        backoff_base_seconds=1, backoff_max_seconds=2,
        circuit_failure_threshold=5, circuit_recovery_seconds=1,
        audit_enabled=False, model_calls=recorder,
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="synthetic",
                                                          reasoning_content="PRIVATE"))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2), model="synthetic",
        _request_id="req-a",
    )
    request = AsyncMock(return_value=response)
    async with recorder.bind("tenant-a", "extraction", "source-a", run_id="run-a"):
        assert await client._execute("vision_extraction", "synthetic", request) is response
    request.assert_awaited_once()
    storage.save_object.assert_awaited_once()


async def test_transport_and_artifact_share_scope_and_trace_without_content_logs(caplog):
    caplog.set_level(logging.INFO)
    artifacts, storage, _ = service()
    repository = SimpleNamespace(reserve_request=AsyncMock(return_value=1), save_events=AsyncMock())
    recorder = ModelCallRecorder(repository, artifacts)
    client = QwenRemoteClient(
        api_key="synthetic", compatible_base_url=None, rerank_base_url=None,
        timeout_seconds=1, max_retries=0, max_concurrency=1, requests_per_minute=1000,
        backoff_base_seconds=1, backoff_max_seconds=2,
        circuit_failure_threshold=5, circuit_recovery_seconds=1,
        audit_enabled=True, model_calls=recorder,
    )
    content = '{"buyer_name":"PRIVATE_BUSINESS_VALUE"}\n  '
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content,
                                                          reasoning_content="PRIVATE_REASONING"))],
        usage={"input_tokens": 3, "output_tokens": 4}, model="actual-model", _request_id="req-a",
    )
    async with recorder.bind("tenant-a", "extraction", "source-a", run_id="run-a",
                             trace_id="scope-trace"):
        assert client.diagnostic_context() == {
            "tenant_id": "tenant-a", "source_type": "extraction", "source_id": "source-a",
            "run_id": "run-a", "batch_id": None, "trace_id": "scope-trace", "protocol": "qwen",
        }
        await client._execute(
            "vision_extraction", "requested-model", AsyncMock(return_value=response),
            trace_id="transport-trace",
        )
    saved = json.loads(storage.save_object.await_args.args[0].content)
    assert saved["content"] == content
    assert saved["model"] == "actual-model"
    assert saved["request_id"] == "req-a"
    assert saved["trace_id"] == "transport-trace"
    assert saved["call_number"] == 1
    assert saved["attempt_number"] == 1
    assert saved["execution_id"]
    events = [json.loads(JsonFormatter().format(record)) for record in caplog.records]
    for name in ("model_http_response_completed", "model_response_artifact_saved"):
        event = next(item for item in events if item["message"] == name)
        assert event["tenant_id"] == "tenant-a"
        assert event["run_id"] == "run-a"
        assert event["trace_id"] == "transport-trace"
    assert "PRIVATE" not in json.dumps(events)


def test_success_stage_and_content_diagnostics_are_preserved():
    record = logging.LogRecord("invoice_intelligence.synthetic", logging.INFO,
                               __file__, 1, "synthetic", (), None)
    record.failure_stage = "response_validation"
    record.response_contract_valid = True
    record.schema_diagnostics = ["content:missing", "content:invalid_json"]
    event = _safe_event(json.loads(JsonFormatter().format(record)))
    assert event["failure_stage"] == "response_validation"
    assert event["response_contract_valid"] is True
    assert event["schema_diagnostics"] == ["content:missing", "content:invalid_json"]


def test_formatter_and_packet_keep_bounded_contract_diagnostics_and_flags():
    diagnostic = ("contract:rule=readable_without_candidate:path=evidence.2.candidate_values:"
                  "expected=nonempty_candidates:field=buyer_name")
    record = logging.LogRecord("invoice_intelligence.synthetic", logging.WARNING,
                               __file__, 1, "vision_response_validation_failed", (), None)
    record.failure_stage = "structured_response_validation"
    record.schema_diagnostics = [diagnostic] * 22 + ["PRIVATE"]
    record.retry_exhausted = True
    record.response_contract_valid = False
    event = _safe_event(json.loads(JsonFormatter().format(record)))
    assert event["schema_diagnostics"] == [diagnostic] * 20
    assert event["response_contract_valid"] is False
    assert event["retry_exhausted"] is True
    assert "PRIVATE" not in json.dumps(event)
    packet = build_packet(trace_id="trace-a", tenant_id="tenant-a", events=[event],
                          matched=1, events_omitted=False, max_chars=20000)
    assert packet["events"][0]["schema_diagnostics"][0] == diagnostic


def test_diagnostics_drop_payloads_and_overlong_entries():
    event = _safe_event({"schema_diagnostics": ["PRIVATE", "response:" + "A" * 1000,
                                             "schema:type=evidence.1.page_number:int_type"]})
    assert event["schema_diagnostics"] == ["schema:type=evidence.1.page_number:int_type"]
