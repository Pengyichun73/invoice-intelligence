import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import AsyncOpenAI


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True])
async def test_verification_captures_attempt_ids_and_replay_does_not_send(
    tmp_path, monkeypatch, recover,
):
    path = Path(__file__).parents[1] / "scripts" / "verify-local-codex.py"
    spec = importlib.util.spec_from_file_location("local_verification", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    original = module.QwenRemoteClient
    calls = []

    def handle(request):
        assert json.loads(request.content)["model"] == "gpt-5.6-luna"
        assert json.loads(request.content)["reasoning_effort"] == "medium"
        calls.append(request.url.path)
        if recover and len(calls) == 2:
            return httpx.Response(200, headers={"x-request-id": "synthetic-request-2"}, json={
                "id": "synthetic-completion", "object": "chat.completion", "created": 1,
                "model": "gpt-5.6-luna", "choices": [{
                    "index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": '{"status":"ok"}',
                    },
                }],
            })
        code = "server_is_overloaded" if len(calls) == 1 else "no_available_account"
        return httpx.Response(
            503, headers={"x-request-id": f"synthetic-request-{len(calls)}"},
            json={"error": {"code": code}},
        )

    def factory(**kwargs):
        kwargs["compatible_base_url"] = None
        client = original(**kwargs)
        client._compatible = AsyncOpenAI(
            api_key="synthetic-key", base_url="http://localhost:11341/v1", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        )
        return client

    monkeypatch.setattr(module, "QwenRemoteClient", factory)
    monkeypatch.setattr(module, "local_codex_api_key", lambda: SimpleNamespace(
        get_secret_value=lambda: "synthetic-key",
    ))
    monkeypatch.setattr(
        "invoice_intelligence.infrastructure.qwen.client.asyncio.sleep", AsyncMock(),
    )
    args = SimpleNamespace(
        report=tmp_path / "report.json", image=None, base_url="http://localhost:11341/v1",
        protocol="openai_chat", max_retries=2, timeout_seconds=1,
        model="gpt-5.6-luna",
    )
    assert await module.verify(args) == (0 if recover else 1)
    data = json.loads(args.report.read_text(encoding="utf-8"))
    assert data["model"] == "gpt-5.6-luna"
    assert data["maximum_sends"] == 3
    assert data["stages"][0]["actual_sends"] == 2
    attempts = data["stages"][0]["attempts"]
    assert [item["remote_request_id"] for item in attempts] == [
        "synthetic-request-1", "synthetic-request-2",
    ]
    assert all(item["gateway_request_id_returned"] for item in attempts)
    assert data["finished_at_ms"] >= data["started_at_ms"]
    assert "synthetic-key" not in args.report.read_text(encoding="utf-8")
    before = args.report.read_bytes()
    assert await module.verify(args) == 0
    assert len(calls) == 2
    assert args.report.read_bytes() == before
