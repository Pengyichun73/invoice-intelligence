"""读取租户隔离的原始检查点快照，不运行节点或写入检查点。"""

import json
from hashlib import sha256

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from invoice_intelligence.bootstrap import ApplicationContainer, build_workflow_dependencies
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.workflow.graph import build_invoice_workflow
from invoice_intelligence.workflow.runner import InvoiceWorkflowRunner


async def read_snapshot(
    container: ApplicationContainer, tenant: str, run_id: str, document_id: str,
) -> tuple[ExtractionResult[InvoiceExtraction], str]:
    settings = container.settings
    dsn = settings.resolved_postgres_checkpoint_dsn
    if settings.checkpoint_backend != "postgres" or dsn is None:
        raise ValueError("Existing PostgreSQL checkpoint is required")
    run = await container.business_repository.get_run(run_id, tenant)
    document = await container.business_repository.get_document(document_id, tenant)
    if run is None or document is None or run.identity.document_id != document_id:
        raise ValueError("Snapshot source identity mismatch")
    async with await AsyncConnection.connect(
        dsn.get_secret_value(), autocommit=True, row_factory=dict_row,
    ) as connection:
        await connection.execute("SET default_transaction_read_only = on")
        runner = InvoiceWorkflowRunner(build_invoice_workflow(
            build_workflow_dependencies(container), AsyncPostgresSaver(connection),
        ))
        state = await runner.get_state(run.identity)
    if state.get("tenant_id") != tenant:
        raise ValueError("Checkpoint tenant mismatch")
    payload = state.get("extraction")
    if not isinstance(payload, dict):
        raise ValueError("Checkpoint extraction missing")
    result = container.extraction_state_codec.load(payload, InvoiceExtraction)
    if any(item.source.value == "human_correction" for item in result.field_evidence):
        raise ValueError("Checkpoint is not an original visual snapshot")
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"))
                    .encode("utf-8")).hexdigest()
    return result, digest
