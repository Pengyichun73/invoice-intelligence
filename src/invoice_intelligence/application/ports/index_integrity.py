"""索引激活前的派生投影完整性边界。"""

from typing import Protocol

from invoice_intelligence.domain.examples import IndexVersion


class IndexIntegrityVerifier(Protocol):
    async def verified_field_digest(
        self, tenant_id: str, index_version: IndexVersion,
        expected_sources: dict[str, str],
    ) -> str | None: ...

    async def verify_examples(self, tenant_id: str, index_version: IndexVersion) -> bool: ...

    async def verified_example_digest(
        self, tenant_id: str, index_version: IndexVersion,
    ) -> str | None:
        """核对隔离投影全集及准入状态，返回不可变内容摘要；不要求覆盖所有租户案例。"""
        ...

    async def verify_field_semantics(
        self,
        tenant_id: str,
        index_version: IndexVersion,
        expected_sources: dict[str, str],
    ) -> bool: ...
