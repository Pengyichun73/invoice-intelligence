"""仅复用同次执行的不可变证据，不保存准入或来源授权结论。"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, cast

from invoice_intelligence.application.errors import ResourceConflictError

_LOGGER = logging.getLogger(__name__)


@dataclass
class ExecutionEvidenceScope:
    tenant_id: str
    execution_id: str
    enabled: bool
    max_entries: int = 512
    catalog: Any = None
    tasks: dict[tuple[object, ...], asyncio.Task[Any]] = field(default_factory=dict)
    metrics: dict[str, int | float] = field(default_factory=lambda: {
        "evidence_misses": 0, "evidence_hits": 0, "evidence_waits": 0,
        "evidence_bypasses": 0,
    })


_SCOPE: ContextVar[ExecutionEvidenceScope | None] = ContextVar("execution_evidence", default=None)
_VERIFY_BATCH: ContextVar[dict[tuple[object, ...], tuple[
    asyncio.Task[Any], Callable[[], Awaitable[Any]],
]] | None] = ContextVar("execution_verification_batch", default=None)


def optimization_enabled(tenant_id: str) -> bool:
    scope = _SCOPE.get()
    if scope is not None and scope.tenant_id != tenant_id:
        raise ResourceConflictError("Execution evidence tenant mismatch")
    return bool(scope is not None and scope.enabled)


@contextmanager
def execution_timer(tenant_id: str, stage: str) -> Iterator[None]:
    if not optimization_enabled(tenant_id):
        yield
        return
    if stage not in {"source_resolution", "source_database", "artifact_read", "artifact_parse",
                     "source_structure", "projection_verification"}:
        raise ValueError("Unknown execution timing stage")
    scope = _SCOPE.get()
    assert scope is not None
    started = perf_counter()
    try:
        yield
    finally:
        key = f"{stage}_ms"
        scope.metrics[key] = scope.metrics.get(key, 0.0) + (perf_counter() - started) * 1000
        key = f"{stage}_calls"
        scope.metrics[key] = scope.metrics.get(key, 0) + 1


@asynccontextmanager
async def execution_optimization_scope(
    tenant_id: str, execution_id: str, *, enabled: bool = False, max_entries: int = 512,
) -> AsyncIterator[ExecutionEvidenceScope]:
    existing = _SCOPE.get()
    if existing is not None:
        if existing.tenant_id != tenant_id or existing.execution_id != execution_id:
            raise ResourceConflictError("Execution evidence identity mismatch")
        yield existing
        return
    scope = ExecutionEvidenceScope(tenant_id, execution_id, enabled, max_entries)
    token = _SCOPE.set(scope)
    started = perf_counter()
    try:
        yield scope
    finally:
        _SCOPE.reset(token)
        pending = tuple(task for task in scope.tasks.values() if not task.done())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        # 异常任务也取回异常，避免取消等待者导致未消费的任务异常。
        for task in scope.tasks.values():
            if not task.cancelled():
                task.exception()
        scope.tasks.clear()
        if enabled:
            _LOGGER.info("execution_evidence_scope_completed", extra={
                "tenant_id": tenant_id, "request_id": execution_id,
                "stage": "execution_evidence", "duration_ms": (perf_counter() - started) * 1000,
                **scope.metrics,
            })


async def reuse_evidence[T](
    tenant_id: str, key: tuple[object, ...], factory: Callable[[], Awaitable[T]],
    *, copy_result: Callable[[T], T] = deepcopy,
) -> T:
    if not optimization_enabled(tenant_id):
        return await factory()
    scope = _SCOPE.get()
    assert scope is not None
    task = scope.tasks.get(key)
    if task is not None:
        scope.metrics["evidence_hits"] += 1
        if not task.done():
            scope.metrics["evidence_waits"] += 1
    elif len(scope.tasks) >= scope.max_entries:
        scope.metrics["evidence_bypasses"] += 1
        return await factory()
    else:
        scope.metrics["evidence_misses"] += 1
        async def compute() -> T:
            stage = {"artifact_json": "artifact_parse",
                     "reviewed-source-structure-v1": "source_structure"}.get(
                         str(key[0]) if key else "",
                     )
            if stage is None:
                return await factory()
            with execution_timer(tenant_id, stage):
                return await factory()

        task = asyncio.create_task(compute())
        scope.tasks[key] = task
    try:
        return copy_result(cast(T, await asyncio.shield(task)))
    except BaseException:
        if task.done() and (task.cancelled() or task.exception() is not None):
            if scope.tasks.get(key) is task:
                del scope.tasks[key]
        raise


@asynccontextmanager
async def verification_batch(tenant_id: str) -> AsyncIterator[None]:
    """同批投影核验合并，退出前重新读取投影，不缓存动态资格。"""
    if not optimization_enabled(tenant_id) or _VERIFY_BATCH.get() is not None:
        yield
        return
    checks: dict[tuple[object, ...], tuple[asyncio.Task[Any], Callable[[], Awaitable[Any]]]] = {}
    token = _VERIFY_BATCH.set(checks)
    try:
        async with AsyncExitStack() as stack:
            scope = _SCOPE.get()
            if scope is not None and scope.catalog is not None:
                await stack.enter_async_context(scope.catalog.read_scope())
            yield
            for task, verify in checks.values():
                original = await task
                with execution_timer(tenant_id, "projection_verification"):
                    current = await verify()
                if current != original:
                    raise ResourceConflictError("Source projection changed during verification")
    finally:
        _VERIFY_BATCH.reset(token)
        for task, _ in checks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*(task for task, _ in checks.values()), return_exceptions=True)


async def verify_in_batch[T](
    tenant_id: str, key: tuple[object, ...], verify: Callable[[], Awaitable[T]],
) -> T:
    if not optimization_enabled(tenant_id) or _VERIFY_BATCH.get() is None:
        return await verify()
    checks = _VERIFY_BATCH.get()
    assert checks is not None
    item = checks.get(key)
    if item is None:
        if len(checks) >= 512:
            return await verify()
        async def checked() -> T:
            with execution_timer(tenant_id, "projection_verification"):
                return await verify()

        item = (asyncio.create_task(checked()), verify)
        checks[key] = item
    return cast(T, await asyncio.shield(item[0]))


class ExecutionOptimizationService:
    def __init__(
        self, *, enabled: bool = False, artifacts: Any = None, catalog: Any = None,
    ) -> None:
        self.enabled = enabled
        self._artifacts = artifacts
        self._catalog = catalog

    @asynccontextmanager
    async def scope(self, tenant_id: str, execution_id: str) -> AsyncIterator[None]:
        async with execution_optimization_scope(
            tenant_id, execution_id, enabled=self.enabled,
        ) as scope, AsyncExitStack() as stack:
            scope.catalog = self._catalog
            if self.enabled and self._artifacts is not None:
                stack.enter_context(self._artifacts.saved_ocr_read_scope())
            yield
