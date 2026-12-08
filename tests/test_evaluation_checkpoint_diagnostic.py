"""离线诊断只能读取同租户原始快照，不能启动节点或执行setup。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from scripts import evaluation_checkpoint_snapshot as diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [None, "document", "tenant", "human", "missing"])
async def test_checkpoint_diagnostic_is_read_only_and_source_bound(monkeypatch, blocked):
    identity = SimpleNamespace(document_id="wrong" if blocked == "document" else "document")
    payload = {"synthetic": None}
    state = {"tenant_id": "other" if blocked == "tenant" else "tenant",
             "extraction": None if blocked == "missing" else payload}
    gateway = SimpleNamespace(get_state=AsyncMock(return_value=state))
    connection = SimpleNamespace(execute=AsyncMock())

    class ConnectionContext:
        async def __aenter__(self):
            return connection

        async def __aexit__(self, *_):
            return False

    connect = AsyncMock(return_value=ConnectionContext())
    monkeypatch.setattr(diagnostic, "AsyncConnection", SimpleNamespace(connect=connect))
    monkeypatch.setattr(diagnostic, "AsyncPostgresSaver", lambda _: object())
    monkeypatch.setattr(diagnostic, "build_workflow_dependencies", lambda _: object())
    monkeypatch.setattr(diagnostic, "build_invoice_workflow", lambda *_: object())
    monkeypatch.setattr(diagnostic, "InvoiceWorkflowRunner", lambda _: gateway)
    result = SimpleNamespace(field_evidence=(SimpleNamespace(source=SimpleNamespace(
        value="human_correction" if blocked == "human" else "visual",
    )),))
    container = SimpleNamespace(
        settings=SimpleNamespace(checkpoint_backend="postgres",
                                 resolved_postgres_checkpoint_dsn=SecretStr("synthetic")),
        business_repository=SimpleNamespace(
            get_run=AsyncMock(return_value=SimpleNamespace(identity=identity)),
            get_document=AsyncMock(return_value=object()),
        ),
        extraction_state_codec=SimpleNamespace(load=lambda *_: result),
    )
    if blocked:
        with pytest.raises(ValueError):
            await diagnostic.read_snapshot(container, "tenant", "run", "document")
    else:
        actual, checksum = await diagnostic.read_snapshot(container, "tenant", "run", "document")
        assert actual is result and len(checksum) == 64
    if blocked == "document":
        connect.assert_not_awaited()
        gateway.get_state.assert_not_awaited()
    else:
        connection.execute.assert_awaited_once_with("SET default_transaction_read_only = on")
        gateway.get_state.assert_awaited_once_with(identity)
        assert connect.await_args.kwargs["autocommit"] is True
