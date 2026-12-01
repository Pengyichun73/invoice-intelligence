"""原运行模式证据的 Application 查询边界。"""

from datetime import datetime
from typing import Protocol

from invoice_intelligence.domain.examples import IndexVersion, ReviewedExample
from invoice_intelligence.domain.field_patterns import FieldPattern


class FieldPatternSource(Protocol):
    async def resolve_pattern(
        self, example: ReviewedExample, *, index_version: IndexVersion | None = None,
        persist_validation: bool = True,
    ) -> FieldPattern | None: ...

    async def document_checksum(self, tenant_id: str, document_id: str) -> str | None: ...

    async def precedes_run(
        self, example: ReviewedExample, current_run_id: str, approved_at: datetime,
    ) -> bool: ...
