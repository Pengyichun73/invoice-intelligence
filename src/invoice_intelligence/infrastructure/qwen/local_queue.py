"""本地模型进程内有限排队，不承担跨进程账号调度。"""

import asyncio
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic


class LocalRequestQueueFull(Exception):
    """等待容量已满，尚未发送模型请求。"""


class LocalRequestQueueTimeout(Exception):
    """等待执行位置或启动间隔超时，尚未发送模型请求。"""


class LocalRequestQueue:
    def __init__(
        self,
        *,
        capacity: int,
        wait_seconds: float,
        min_interval_seconds: float,
    ) -> None:
        if isinstance(capacity, bool) or not isinstance(capacity, int) or not 0 <= capacity <= 1000:
            raise ValueError("Local queue capacity must be between zero and 1000")
        if not math.isfinite(wait_seconds) or not 0 < wait_seconds <= 3600:
            raise ValueError("Local queue wait must be within one hour")
        if not math.isfinite(min_interval_seconds) or not 0 <= min_interval_seconds <= 120:
            raise ValueError("Local queue interval must be between zero and 120 seconds")
        self._capacity = capacity
        self._wait_seconds = wait_seconds
        self._min_interval_seconds = min_interval_seconds
        self._semaphore = asyncio.Semaphore(1)
        self._participants = 0
        self._last_started: float | None = None

    @asynccontextmanager
    async def enter(self) -> AsyncIterator[float]:
        if self._participants >= self._capacity + 1:
            raise LocalRequestQueueFull("Local model queue is full")
        self._participants += 1
        started = monotonic()
        acquired = False
        try:
            try:
                async with asyncio.timeout(self._wait_seconds):
                    await self._semaphore.acquire()
                    acquired = True
                    if self._last_started is not None:
                        delay = self._min_interval_seconds - (monotonic() - self._last_started)
                        while delay > 0:
                            await asyncio.sleep(delay)
                            delay = self._min_interval_seconds - (monotonic() - self._last_started)
            except TimeoutError as exc:
                raise LocalRequestQueueTimeout("Local model queue wait expired") from exc
            self._last_started = monotonic()
            yield round((self._last_started - started) * 1000, 2)
        finally:
            if acquired:
                self._semaphore.release()
            self._participants -= 1
