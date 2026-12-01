"""运维发布边界；暂停入口和跨进程配置不可由浏览器声明为可信事实。"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from typing import Any, Protocol, runtime_checkable

_admitted_batch: ContextVar[tuple[str, str] | None] = ContextVar("admitted_batch", default=None)


def current_admitted_batch() -> tuple[str, str] | None:
    return _admitted_batch.get()


@contextmanager
def admitted_batch_scope(tenant_id: str, batch_id: str) -> Iterator[None]:
    token = _admitted_batch.set((tenant_id, batch_id))
    try:
        yield
    finally:
        _admitted_batch.reset(token)


def catalog_publication_scope(tenant_id: str, suffix: str) -> str:
    value = json.dumps(
        [tenant_id, suffix], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return "catalog-publication:" + sha256(value.encode()).hexdigest()


class CatalogPublicationRuntime(Protocol):
    async def inspect(self, tenant_id: str) -> dict[str, Any]:
        """返回可信的 paused、in_flight、release_reference 和 services_consistent。"""
        ...

    async def set_release_reference(
        self, tenant_id: str, reference: dict[str, str] | None, publication_id: str,
    ) -> None:
        """幂等同步正式引用；失败必须抛出异常。"""
        ...


class CatalogReleaseReader(Protocol):
    async def resolve_release(self, tenant_id: str) -> tuple[str, str] | None: ...


@runtime_checkable
class CatalogPublicationControl(CatalogPublicationRuntime, Protocol):
    async def pause(self, tenant_id: str, publication_id: str) -> None: ...

    async def resume(self, tenant_id: str, publication_id: str) -> None: ...

