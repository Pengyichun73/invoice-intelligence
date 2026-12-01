"""共享发布控制与入口围栏；复用现有技术幂等存储，不改业务事实。"""

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.catalog_publication import (
    catalog_publication_scope,
    current_admitted_batch,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    ExtractionWorkItemRow,
    IdempotencyRequestRow,
    InvoiceBatchRow,
)

PROTOCOL = "catalog-runtime-v1"
ROLES = frozenset({"api", "extraction-worker", "invoice-segmentation-worker"})


def runtime_lock(session: Session, tenant_id: str) -> None:
    if session.get_bind().dialect.name == "postgresql":
        value = int(sha256((PROTOCOL + tenant_id).encode()).hexdigest()[:16], 16)
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": value if value < 2**63 else value - 2**64},
        )


def runtime_row(session: Session, tenant_id: str) -> IdempotencyRequestRow | None:
    return session.scalar(
        select(IdempotencyRequestRow).where(
            IdempotencyRequestRow.operation == catalog_publication_scope(tenant_id, "runtime"),
            IdempotencyRequestRow.idempotency_key == "current",
        )
    )


def require_admission(session: Session, tenant_id: str) -> None:
    """与暂停操作使用同一事务锁，避免先检查再入队的竞态。"""
    runtime_lock(session, tenant_id)
    row = runtime_row(session, tenant_id)
    if row is not None:
        state = row.response_json
        if not state or state.get("protocol") != PROTOCOL or state.get("paused") is not False:
            batch = current_admitted_batch()
            if state and state.get("protocol") == PROTOCOL and batch and batch[0] == tenant_id:
                accepted = session.scalar(
                    select(InvoiceBatchRow.batch_id).where(
                        InvoiceBatchRow.tenant_id == tenant_id,
                        InvoiceBatchRow.batch_id == batch[1],
                        InvoiceBatchRow.status == "extracting",
                    )
                )
                if accepted:
                    return
            raise ResourceConflictError("Catalog publication admission is paused")


class SQLAlchemyCatalogPublicationRuntime:
    def __init__(
        self, engine: Engine, initial: dict[str, tuple[str, str]], versions: dict[str, str]
    ) -> None:
        self._sessions = sessionmaker(engine, expire_on_commit=False)
        self._initial = initial
        self._fingerprint = sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest()
        self._instance = sha256(f"{socket.gethostname()}:{os.getpid()}".encode()).hexdigest()

    def _state(self, session: Session, tenant: str) -> dict[str, Any]:
        row = runtime_row(session, tenant)
        if row is None:
            ref = self._initial.get(tenant)
            return {
                "protocol": PROTOCOL,
                "paused": False,
                "owner": None,
                "revision": 0,
                "release_reference": {"object_id": ref[0], "checksum": ref[1]} if ref else None,
            }
        state = row.response_json
        if (
            not state
            or state.get("protocol") != PROTOCOL
            or type(state.get("paused")) is not bool
            or type(state.get("revision")) is not int
            or state["revision"] < 0
            or (state["paused"] and (not isinstance(state.get("owner"), str) or not state["owner"]))
            or (not state["paused"] and state.get("owner") is not None)
        ):
            raise ResourceConflictError("Catalog runtime state unavailable")
        ref = state.get("release_reference")
        if ref is not None and (
            not isinstance(ref, dict)
            or set(ref) != {"object_id", "checksum"}
            or not all(isinstance(v, str) and v for v in ref.values())
        ):
            raise ResourceConflictError("Catalog runtime release invalid")
        return dict(state)

    def _save(self, session: Session, tenant: str, state: dict[str, Any]) -> None:
        now = datetime.now(UTC)
        row = runtime_row(session, tenant)
        if row is None:
            row = IdempotencyRequestRow(
                operation=catalog_publication_scope(tenant, "runtime"),
                idempotency_key="current",
                request_hash=sha256(PROTOCOL.encode()).hexdigest(),
                resource_id=sha256(tenant.encode()).hexdigest(),
                status="completed",
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        row.response_json, row.updated_at = state, now

    async def resolve_release(self, tenant_id: str) -> tuple[str, str] | None:
        def read() -> tuple[str, str] | None:
            with self._sessions() as session:
                ref = self._state(session, tenant_id)["release_reference"]
                return (ref["object_id"], ref["checksum"]) if ref else None

        return await asyncio.to_thread(read)

    async def pause(self, tenant_id: str, publication_id: str) -> None:
        await asyncio.to_thread(self._pause, tenant_id, publication_id)

    def _pause(self, tenant: str, owner: str) -> None:
        with self._sessions.begin() as session:
            runtime_lock(session, tenant)
            state = self._state(session, tenant)
            if state["owner"] not in {None, owner}:
                raise ResourceConflictError("Another catalog publication owns admission pause")
            self._save(session, tenant, {**state, "paused": True, "owner": owner})

    async def resume(self, tenant_id: str, publication_id: str) -> None:
        await asyncio.to_thread(self._resume, tenant_id, publication_id)

    def _resume(self, tenant: str, owner: str) -> None:
        with self._sessions.begin() as session:
            runtime_lock(session, tenant)
            state = self._state(session, tenant)
            if (
                state.get("last_owner") == owner
                and state["paused"] is False
                and state["owner"] is None
            ):
                return
            if state["owner"] != owner or not self._consistent(session, tenant, state):
                raise ResourceConflictError("Catalog runtime cannot safely resume admission")
            self._save(
                session, tenant, {**state, "paused": False, "owner": None, "last_owner": owner}
            )

    async def heartbeat(self, role: str) -> None:
        if role not in ROLES:
            raise ValueError("Unknown catalog runtime role")
        await asyncio.to_thread(self._heartbeat, role)

    def _heartbeat(self, role: str) -> None:
        with self._sessions.begin() as session:
            # 全局角色心跳仅证明进程支持共享协议；各请求始终直接读取共享引用，无本地授权缓存。
            operation = "catalog-runtime-services"
            key = role + ":" + self._instance
            row = session.scalar(
                select(IdempotencyRequestRow).where(
                    IdempotencyRequestRow.operation == operation,
                    IdempotencyRequestRow.idempotency_key == key,
                )
            )
            now = datetime.now(UTC)
            payload = {"role": role, "protocol": PROTOCOL, "fingerprint": self._fingerprint}
            if row is None:
                session.add(
                    IdempotencyRequestRow(
                        operation=operation,
                        idempotency_key=key,
                        request_hash=self._fingerprint,
                        resource_id=self._instance,
                        status="completed",
                        response_json=payload,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                row.response_json, row.updated_at = payload, now

    def _consistent(self, session: Session, tenant: str, state: dict[str, Any]) -> bool:
        rows = session.scalars(
            select(IdempotencyRequestRow).where(
                IdempotencyRequestRow.operation == "catalog-runtime-services",
                IdempotencyRequestRow.updated_at >= datetime.now(UTC) - timedelta(seconds=20),
            )
        ).all()
        payloads = [row.response_json or {} for row in rows]
        return ROLES <= {p.get("role") for p in payloads} and all(
            p.get("protocol") == PROTOCOL and p.get("fingerprint") == self._fingerprint
            for p in payloads
        )

    async def inspect(self, tenant_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._inspect, tenant_id)

    def _inspect(self, tenant: str) -> dict[str, Any]:
        with self._sessions.begin() as session:
            runtime_lock(session, tenant)
            state = self._state(session, tenant)
            work = (
                session.scalar(
                    select(func.count())
                    .select_from(ExtractionWorkItemRow)
                    .where(
                        ExtractionWorkItemRow.tenant_id == tenant,
                        ExtractionWorkItemRow.status.in_(("pending", "leased")),
                    )
                )
                or 0
            )
            batches = (
                session.scalar(
                    select(func.count())
                    .select_from(InvoiceBatchRow)
                    .where(
                        InvoiceBatchRow.tenant_id == tenant,
                        InvoiceBatchRow.status.in_(("segmenting", "extracting")),
                    )
                )
                or 0
            )
            return {
                **state,
                "in_flight": work + batches,
                "services_consistent": self._consistent(session, tenant, state),
            }

    async def set_release_reference(
        self, tenant_id: str, reference: dict[str, str] | None, publication_id: str
    ) -> None:
        await asyncio.to_thread(self._set_reference, tenant_id, reference, publication_id)

    def _set_reference(self, tenant: str, reference: dict[str, str] | None, owner: str) -> None:
        with self._sessions.begin() as session:
            runtime_lock(session, tenant)
            state = self._state(session, tenant)
            if not state["paused"] or state["owner"] != owner.removesuffix(":rollback"):
                raise ResourceConflictError("Catalog publication pause ownership changed")
            if state["release_reference"] == reference:
                return
            if not self._consistent(session, tenant, state):
                raise ResourceConflictError("Catalog runtime services are not compatible")
            self._save(
                session,
                tenant,
                {**state, "release_reference": reference, "revision": state["revision"] + 1},
            )

    @asynccontextmanager
    async def serve(self, role: str) -> AsyncIterator[None]:
        await self.heartbeat(role)
        stopped = asyncio.Event()

        async def pulse() -> None:
            while not stopped.is_set():
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=4)
                except TimeoutError:
                    try:
                        await self.heartbeat(role)
                    except Exception:
                        # 心跳失效后发布检查关闭；不假造健康，不触发任何模型调用。
                        continue

        task = asyncio.create_task(pulse())
        try:
            yield
        finally:
            stopped.set()
            await task
