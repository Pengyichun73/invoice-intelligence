import asyncio
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.diagnostics.remote_failure import remote_failure_kind
from invoice_intelligence.infrastructure.qwen.client import (
    QwenRemoteClient,
    QwenRemoteUnavailableError,
    QwenRequestBudget,
)
from invoice_intelligence.infrastructure.qwen.local_queue import (
    LocalRequestQueue,
    LocalRequestQueueFull,
    LocalRequestQueueTimeout,
)


def remote(**overrides):
    options = dict(
        api_key="synthetic-key",
        compatible_base_url=None,
        rerank_base_url=None,
        timeout_seconds=1,
        max_retries=2,
        max_concurrency=4,
        requests_per_minute=1000,
        backoff_base_seconds=0.01,
        backoff_max_seconds=0.02,
        circuit_failure_threshold=1,
        circuit_recovery_seconds=60,
        audit_enabled=True,
        chat_protocol="openai_chat",
        local_min_interval_seconds=0,
    )
    options.update(overrides)
    return QwenRemoteClient(**options)


@pytest.mark.asyncio
async def test_four_calls_are_serial_and_fifo():
    client = remote()
    running = 0
    peak = 0
    order = []

    async def request(index):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        order.append(index)
        await asyncio.sleep(0.001)
        running -= 1
        return index

    assert await asyncio.gather(
        *(client._execute("synthetic", "synthetic", lambda i=i: request(i)) for i in range(4))
    ) == [0, 1, 2, 3]
    assert peak == 1
    assert order == [0, 1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity,wait,kind", [(0, 1, "queue_full"), (1, 0.01, "queue_timeout")])
async def test_rejected_queue_never_sends_or_reserves(capacity, wait, kind, caplog):
    client = remote(local_queue_capacity=capacity, local_queue_wait_seconds=wait)
    recorder = AsyncMock()
    recorder.diagnostic_context = lambda: {}
    client._model_calls = recorder
    request = AsyncMock()
    budget = QwenRequestBudget(3)
    with caplog.at_level("INFO"):
        async with client._local_queue.enter():
            with pytest.raises(QwenRemoteUnavailableError) as error:
                await client._execute("synthetic", "synthetic", request, request_budget=budget)
    request.assert_not_awaited()
    recorder.reserve_request.assert_not_awaited()
    recorder.begin_call.assert_not_called()
    assert budget.used == 0
    assert remote_failure_kind({"cause_type": type(error.value.__cause__).__name__}) == kind
    record = next(r for r in caplog.records if getattr(r, "outcome", None) == kind)
    assert record.request_sent is False
    assert record.queue_wait_ms >= 0
    assert client._local_queue._participants == 0


@pytest.mark.asyncio
async def test_default_capacity_accepts_32_waiters_and_releases_cancelled():
    queue = LocalRequestQueue(capacity=32, wait_seconds=1, min_interval_seconds=0)

    async def wait():
        async with queue.enter():
            pass

    async with queue.enter():
        tasks = [asyncio.create_task(wait()) for _ in range(32)]
        await asyncio.sleep(0)
        with pytest.raises(LocalRequestQueueFull):
            async with queue.enter():
                pass
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert queue._participants == 1
    async with queue.enter():
        pass
    assert queue._participants == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("during_interval", [False, True])
async def test_cancel_execution_or_interval_does_not_leak(during_interval):
    queue = LocalRequestQueue(capacity=1, wait_seconds=1, min_interval_seconds=0)
    if during_interval:
        async with queue.enter():
            pass
        queue._min_interval_seconds = 60

    async def wait():
        async with queue.enter():
            await asyncio.Event().wait()

    task = asyncio.create_task(wait())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    queue._min_interval_seconds = 0
    async with queue.enter():
        pass
    assert queue._participants == 0


@pytest.mark.asyncio
async def test_body_timeout_is_not_queue_timeout():
    queue = LocalRequestQueue(capacity=0, wait_seconds=1, min_interval_seconds=0)
    with pytest.raises(TimeoutError) as error:
        async with queue.enter():
            raise TimeoutError("synthetic")
    assert not isinstance(error.value, LocalRequestQueueTimeout)
    assert queue._participants == 0


@pytest.mark.asyncio
async def test_start_interval_and_wait_deadline():
    queue = LocalRequestQueue(capacity=1, wait_seconds=1, min_interval_seconds=0.02)
    loop = asyncio.get_running_loop()
    async with queue.enter():
        first = loop.time()
    async with queue.enter() as waited:
        assert loop.time() - first >= 0.018
        assert waited >= 18
    queue._wait_seconds = 0.001
    with pytest.raises(LocalRequestQueueTimeout):
        async with queue.enter():
            pass
    assert queue._participants == 0


@pytest.mark.asyncio
async def test_early_timer_wakeup_rechecks_remaining_start_interval(monkeypatch):
    clock = [0.0]
    delays = []

    async def sleep(delay):
        delays.append(delay)
        # 首次模拟平台计时器提前唤醒，后续才完成剩余间隔。
        clock[0] += delay / 2 if len(delays) == 1 else delay

    monkeypatch.setattr(
        "invoice_intelligence.infrastructure.qwen.local_queue.monotonic", lambda: clock[0]
    )
    monkeypatch.setattr("invoice_intelligence.infrastructure.qwen.local_queue.asyncio.sleep", sleep)
    queue = LocalRequestQueue(capacity=1, wait_seconds=1, min_interval_seconds=0.02)
    async with queue.enter():
        first = clock[0]
    async with queue.enter() as waited:
        assert clock[0] - first >= 0.02
        assert waited >= 20
    assert len(delays) >= 2
    assert queue._participants == 0


@pytest.mark.asyncio
async def test_retries_hold_queue_and_keep_three_send_budget(monkeypatch):
    from test_local_codex_retry_policy import failure

    client = remote(circuit_failure_threshold=5)
    entered_backoff = asyncio.Event()
    release_backoff = asyncio.Event()

    async def backoff(delay):
        entered_backoff.set()
        await release_backoff.wait()

    monkeypatch.setattr("invoice_intelligence.infrastructure.qwen.client.asyncio.sleep", backoff)
    request = AsyncMock(side_effect=[failure(), failure(), "ok"])
    budget = QwenRequestBudget(3)
    first = asyncio.create_task(
        client._execute(
            "synthetic",
            "synthetic",
            request,
            request_budget=budget,
        )
    )
    await entered_backoff.wait()
    second_request = AsyncMock(return_value="second")
    second = asyncio.create_task(client._execute("synthetic", "synthetic", second_request))
    scheduled = asyncio.Event()
    asyncio.get_running_loop().call_soon(scheduled.set)
    await scheduled.wait()
    assert client._local_queue._participants == 2
    assert not second_request.called
    release_backoff.set()
    assert await first == "ok"
    assert await second == "second"
    assert request.await_count == budget.used == 3


@pytest.mark.asyncio
async def test_circuit_stops_next_call_and_recovers_without_parallel_send():
    from test_local_codex_retry_policy import failure

    client = remote(max_retries=0)
    with pytest.raises(QwenRemoteUnavailableError):
        await client._execute("synthetic", "synthetic", AsyncMock(side_effect=failure()))
    request = AsyncMock(return_value="ok")
    with pytest.raises(QwenRemoteUnavailableError):
        await client._execute("synthetic", "synthetic", request)
    request.assert_not_awaited()
    client._circuit._open_until = 0.001
    assert await client._execute("synthetic", "synthetic", request) == "ok"
    request.assert_awaited_once()


def test_qwen_does_not_use_local_queue():
    assert remote(chat_protocol="qwen")._local_queue is None


@pytest.mark.parametrize(
    "options",
    [
        {"capacity": -1},
        {"capacity": True},
        {"wait_seconds": 0},
        {"wait_seconds": float("inf")},
        {"min_interval_seconds": float("nan")},
    ],
)
def test_invalid_queue_configuration(options):
    values = dict(capacity=32, wait_seconds=120, min_interval_seconds=2)
    values.update(options)
    with pytest.raises(ValueError):
        LocalRequestQueue(**values)
