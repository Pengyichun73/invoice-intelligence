"""在业务事务内锁定租约并校验当前持有者，阻止旧Worker迟到提交。"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from invoice_intelligence.application.errors import ExtractionLeaseLostError
from invoice_intelligence.application.ports.extraction_fence import current_extraction_lease
from invoice_intelligence.domain.workflow import WorkflowIdentity
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ExtractionWorkItemRow


def require_extraction_lease(
    session: Session,
    identity: WorkflowIdentity,
    tenant_id: str | None = None,
) -> None:
    lease = current_extraction_lease()
    if lease is None:
        return
    if lease.identity != identity or tenant_id is not None and tenant_id != lease.tenant_id:
        raise ExtractionLeaseLostError("Extraction work lease scope changed")
    row = session.scalar(
        select(ExtractionWorkItemRow)
        .where(
            ExtractionWorkItemRow.task_id == lease.task_id,
            ExtractionWorkItemRow.run_id == identity.run_id,
            ExtractionWorkItemRow.tenant_id == lease.tenant_id,
        )
        .with_for_update()
    )
    expiry = row.lease_expires_at if row is not None else None
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    if (
        row is None
        or row.status != "leased"
        or row.claim_token != lease.claim_token
        or expiry is None
        or expiry <= datetime.now(UTC)
    ):
        raise ExtractionLeaseLostError("Extraction work lease is stale")
