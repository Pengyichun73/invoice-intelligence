"""独立重新审核的持久化边界。"""

from typing import Any, Protocol


class ReviewRevisionRepository(Protocol):
    async def context(self, tenant_id: str, run_id: str) -> dict[str, Any]: ...

    async def begin(
        self,
        tenant_id: str,
        run_id: str,
        *,
        actor_id: str,
        trace_id: str | None,
        fields: tuple[str, ...],
        reason: str,
        snapshot: str,
        key_hash: str,
    ) -> dict[str, Any]: ...

    async def submit(
        self,
        tenant_id: str,
        run_id: str,
        task_id: str,
        *,
        actor_id: str,
        revision: int,
        request_hash: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]: ...

    async def complete(
        self,
        tenant_id: str,
        task_id: str,
        recovery_id: str,
        example_ids: tuple[str, ...],
    ) -> None: ...
