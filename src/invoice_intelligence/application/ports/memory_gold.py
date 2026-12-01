"""Private gold objects and immutable annotation facts."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class GoldAnnotationFact:
    actor_id: str
    slot: str
    object_ref: str
    checksum: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class GoldCaseFact:
    document_id: str
    document_checksum: str
    template_group: str
    versions: dict[str, str]
    status: str
    annotations: tuple[GoldAnnotationFact, ...]
    gold_ref: str | None
    gold_checksum: str | None
    adjudicator_id: str | None
    field_choices: dict[str, str] | None
    frozen_at: datetime | None


class GoldObjectStore(Protocol):
    async def put(self, tenant_id: str, content: bytes, checksum: str) -> str: ...

    async def get(self, tenant_id: str, object_ref: str, checksum: str) -> bytes: ...


class GoldAnnotationRepository(Protocol):
    async def list_sources(
        self, tenant_id: str, offset: int, limit: int,
        run_id: str | None, document_id: str | None,
        created_from: datetime | None, created_to: datetime | None,
        gold_status: str | None = None, template_group: str | None = None,
    ) -> tuple[list[dict[str, object]], bool]: ...

    async def list_frozen_groups(self, tenant_id: str) -> list[dict[str, object]]: ...

    async def get_case(self, tenant_id: str, document_id: str) -> GoldCaseFact | None: ...

    async def add_annotation(
        self, tenant_id: str, document_id: str, document_checksum: str,
        template_group: str, versions: dict[str, str], actor_id: str,
        object_ref: str, checksum: str,
    ) -> GoldCaseFact: ...

    async def add_draft_revision(
        self, tenant_id: str, source_document_id: str, annotation_checksums: tuple[str, ...],
        document_id: str, document_checksum: str, template_group: str,
        versions: dict[str, str], actor_id: str, object_ref: str, checksum: str,
    ) -> GoldCaseFact:
        """锁定来源快照后创建独立标注；禁止覆盖来源或伪造第二位标注人。"""
        ...

    async def freeze(
        self, tenant_id: str, document_id: str,
        expected_checksums: tuple[str] | tuple[str, str],
        adjudicator_id: str, field_choices: dict[str, str],
        gold_ref: str, gold_checksum: str,
    ) -> GoldCaseFact: ...
