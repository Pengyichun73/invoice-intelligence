"""Best-effort persistence for rebuildable document artifacts."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal, cast
from uuid import NAMESPACE_URL, uuid5

from invoice_intelligence.application.errors import (
    ResourceConflictError,
    StorageChecksumMismatchError,
    StorageInvalidReferenceError,
    StorageObjectNotFoundError,
    StoragePermissionDeniedError,
)
from invoice_intelligence.application.ports.file_storage import FileStorage
from invoice_intelligence.application.ports.stored_objects import StoredObjectRepository
from invoice_intelligence.application.ports.workflow import ExtractionStateCodec
from invoice_intelligence.application.services.execution_optimization import (
    execution_timer,
    optimization_enabled,
    reuse_evidence,
)
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import ExtractionResult, RawOCRObservation, RawOCRResult
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.storage import (
    ObjectKind,
    StorageObjectMetadata,
    StorageWriteRequest,
    StoredObjectRecord,
    StoredObjectStatus,
)


def evaluation_extraction_payload[InvoiceT](
    codec: ExtractionStateCodec,
    result: ExtractionResult[InvoiceT],
) -> dict[str, JsonValue]:
    """原始OCR仅进入受控评估对象，不改变Workflow Codec或GraphState。"""
    return {
        **codec.dump(result),
        "raw_ocr_observations": cast(
            list[JsonValue],
            json.loads(json.dumps([asdict(item) for item in result.raw_ocr_observations])),
        ),
    }


INDEX_SOURCE_REPORT_MAX_BYTES = 1024 * 1024


def _copy_json(value: object) -> object:
    """解析器只产生无环 JSON 树，无需通用 deepcopy 的对象协议和引用备忘。"""
    if isinstance(value, dict):
        return {key: _copy_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_json(item) for item in value]
    return value


@dataclass
class _ArtifactReadScope:
    tasks: dict[tuple[StoredObjectRecord, bool], asyncio.Task[bytes]] = field(default_factory=dict)
    reserved_bytes: int = 0


@dataclass
class _PublicationEvidenceScope:
    tenant_id: str
    recover_expired: bool
    records: dict[str, StoredObjectRecord] = field(default_factory=dict)


class DocumentArtifactService:
    def __init__(
        self,
        storage: FileStorage,
        repository: StoredObjectRepository,
        rendered_retention_days: int,
        derived_retention_days: int,
    ) -> None:
        self._storage = storage
        self._repository = repository
        self._rendered_retention_days = rendered_retention_days
        self._derived_retention_days = derived_retention_days
        self._publication_evidence: ContextVar[_PublicationEvidenceScope | None] = ContextVar(
            "publication_evidence_retention",
            default=None,
        )
        self._ocr_read_scope: ContextVar[_ArtifactReadScope | None] = ContextVar(
            "saved_artifact_read_scope",
            default=None,
        )

    @contextmanager
    def publication_evidence_scope(
        self,
        tenant_id: str,
        *,
        recover_expired: bool = False,
    ) -> Iterator[_PublicationEvidenceScope]:
        if self._publication_evidence.get() is not None:
            raise ResourceConflictError("Publication retention scope already active")
        scope = _PublicationEvidenceScope(tenant_id, recover_expired)
        token = self._publication_evidence.set(scope)
        try:
            yield scope
        finally:
            self._publication_evidence.reset(token)

    def _publication_record(self, record: StoredObjectRecord | None) -> StoredObjectRecord | None:
        scope = self._publication_evidence.get()
        if record is None or scope is None:
            return record
        if record.tenant_id != scope.tenant_id:
            raise ResourceConflictError("Publication retention tenant mismatch")
        if record.kind is not ObjectKind.DERIVED_TEXT:
            return record
        if len(scope.records) >= 4096 and record.object_id not in scope.records:
            raise ResourceConflictError("Publication evidence retention exceeds bounds")
        scope.records[record.object_id] = record
        expiry = record.retention_until
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        retention_expired = expiry is not None and expiry <= datetime.now(UTC)
        if (
            scope.recover_expired
            and record.status in {StoredObjectStatus.AVAILABLE, StoredObjectStatus.DELETE_PENDING}
            and (record.status is StoredObjectStatus.AVAILABLE or retention_expired)
            and record.delete_after is None
        ):
            return replace(
                record,
                status=StoredObjectStatus.AVAILABLE,
                retention_until=datetime.max.replace(tzinfo=UTC),
            )
        return record

    async def _get_record(self, tenant_id: str, object_id: str) -> StoredObjectRecord | None:
        return self._publication_record(await self._repository.get(tenant_id, object_id))

    async def retain_publication_evidence(
        self,
        scope: _PublicationEvidenceScope,
        reference: dict[str, str],
        actor_id: str,
        reason: str,
    ) -> int:
        total = 0
        for record in scope.records.values():
            if record.size_bytes is None or not 0 < record.size_bytes <= 8 * 1024 * 1024:
                raise ResourceConflictError("Publication retention object size invalid")
            total += record.size_bytes
            if total > 256 * 1024 * 1024:
                raise ResourceConflictError("Publication retention byte budget exceeded")
            content = await self._storage.read(record.storage_uri)
            if len(content) != record.size_bytes or sha256(content).hexdigest() != record.checksum:
                raise ResourceConflictError("Publication retention object checksum changed")
        await self._repository.retain_publication_evidence(
            scope.tenant_id,
            tuple(scope.records.values()),
            reference,
            actor_id,
            reason,
        )
        return len(scope.records)

    @contextmanager
    def saved_ocr_read_scope(self) -> Iterator[None]:
        """仅同次复核共享不可变内容；准入、修订及对象状态仍实时读取。"""
        if self._ocr_read_scope.get() is not None:
            yield
            return
        token = self._ocr_read_scope.set(_ArtifactReadScope())
        try:
            yield
        finally:
            scope = self._ocr_read_scope.get()
            if scope is not None:
                for task in scope.tasks.values():
                    if not task.done():
                        task.cancel()
                    elif not task.cancelled():
                        task.exception()
            self._ocr_read_scope.reset(token)

    async def _read_artifact_content(
        self,
        record: StoredObjectRecord,
        *,
        verify_metadata: bool = True,
    ) -> bytes:
        scope = self._ocr_read_scope.get()
        key = (record, verify_metadata)
        if scope is not None:
            task = scope.tasks.get(key)
            if task is not None:
                try:
                    return await asyncio.shield(task)
                except BaseException:
                    if (
                        optimization_enabled(record.tenant_id)
                        and task.done()
                        and (task.cancelled() or task.exception() is not None)
                    ):
                        scope.tasks.pop(key, None)
                    raise

        async def read() -> bytes:
            with execution_timer(record.tenant_id, "artifact_read"):
                metadata = await self._storage.head(record.storage_uri) if verify_metadata else None
                content = await self._storage.read(record.storage_uri)
            if metadata is not None and (
                metadata.checksum != record.checksum
                or metadata.kind != record.kind
                or metadata.media_type != record.media_type
                or metadata.size_bytes != record.size_bytes
                or len(content) != record.size_bytes
                or sha256(content).hexdigest() != record.checksum
            ):
                raise ResourceConflictError("Saved OCR integrity mismatch")
            return content

        size = record.size_bytes or 0
        item_limit = 512 if optimization_enabled(record.tenant_id) else 128
        if (
            scope is None
            or len(scope.tasks) >= item_limit
            or scope.reserved_bytes + size > 32 * 1024 * 1024
        ):
            return await read()
        scope.reserved_bytes += size
        task = asyncio.create_task(read())
        scope.tasks[key] = task
        try:
            return await asyncio.shield(task)
        except BaseException:
            if (
                optimization_enabled(record.tenant_id)
                and task.done()
                and (task.cancelled() or task.exception() is not None)
            ):
                scope.tasks.pop(key, None)
            raise

    @staticmethod
    def _verified_json_key(record: StoredObjectRecord) -> tuple[object, ...]:
        return (
            "artifact_json",
            record.object_id,
            record.parent_document_id,
            record.checksum,
            record.size_bytes,
            record.storage_uri,
        )

    async def _parse_verified_json(
        self,
        record: StoredObjectRecord,
        content: bytes,
        *,
        read_only: bool = False,
    ) -> object:
        async def parse() -> object:
            return json.loads(content)

        return await reuse_evidence(
            record.tenant_id,
            self._verified_json_key(record),
            parse,
            copy_result=(lambda value: value) if read_only else _copy_json,
        )

    async def _load_source_json(self, record: StoredObjectRecord) -> object:
        """调用方已重查当前对象状态；已核验的解析内容不依赖字节缓存是否还有容量。"""

        async def read_parse() -> object:
            content = await self._read_artifact_content(record, verify_metadata=False)
            if len(content) != record.size_bytes or sha256(content).hexdigest() != record.checksum:
                raise ResourceConflictError("Source revalidation evidence damaged")
            return json.loads(content)

        return await reuse_evidence(
            record.tenant_id,
            self._verified_json_key(record),
            read_parse,
            copy_result=_copy_json,
        )

    async def verify_original_content(self, storage_uri: str, checksum: str) -> bool:
        try:
            metadata = await self._storage.head(storage_uri)
            if metadata.checksum != checksum or metadata.kind is not ObjectKind.ORIGINAL:
                return False
            content = await self._storage.read(storage_uri)
        except (
            StorageObjectNotFoundError,
            StorageChecksumMismatchError,
            StorageInvalidReferenceError,
        ):
            return False
        return len(content) == metadata.size_bytes and sha256(content).hexdigest() == checksum

    @staticmethod
    def _pattern_manifest_id(
        tenant_id: str,
        index_version: str,
        stage: Literal["definition", "ready"] = "definition",
    ) -> str:
        if not tenant_id.strip() or not index_version.strip() or len(index_version) > 256:
            raise ValueError("Invalid pattern manifest identity")
        return str(
            uuid5(NAMESPACE_URL, f"{tenant_id}:pattern-index-manifest-v1:{index_version}:{stage}")
        )

    async def store_run_binding(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        payload: dict[str, JsonValue],
    ) -> None:
        object_id = str(uuid5(NAMESPACE_URL, f"{tenant_id}:{run_id}:isolated-run-binding-v1"))
        content = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        if len(content) > 65_536:
            raise ValueError("Run binding exceeds bounds")
        existing = await self.load_run_binding(tenant_id, document_id, run_id)
        if existing is not None:
            if existing != payload:
                raise ResourceConflictError("Run binding is immutable")
            return
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version="isolated-run-binding-v1",
            retention_days=self._derived_retention_days,
            object_id=object_id,
        )
        if await self.load_run_binding(tenant_id, document_id, run_id) != payload:
            raise ResourceConflictError("Run binding registration incomplete")

    async def load_run_binding(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
    ) -> dict[str, JsonValue] | None:
        object_id = str(uuid5(NAMESPACE_URL, f"{tenant_id}:{run_id}:isolated-run-binding-v1"))
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        payload = await self.load_pattern_acceptance(tenant_id, object_id, record.checksum)
        if payload is None:
            raise ResourceConflictError("Source qualification unavailable or damaged")
        if payload is None or record.parent_document_id != document_id:
            raise ResourceConflictError("Run binding integrity mismatch")
        return payload

    async def store_pattern_index_manifest(
        self,
        tenant_id: str,
        document_id: str | None,
        index_version: str,
        payload: dict[str, JsonValue],
        *,
        stage: Literal["definition", "ready"] = "definition",
    ) -> str:
        object_id = self._pattern_manifest_id(tenant_id, index_version, stage)
        if (
            payload.get("tenant_id") != tenant_id
            or payload.get("index_version") != index_version
            or payload.get("document_id") != document_id
        ):
            raise ResourceConflictError("Pattern manifest scope mismatch")
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if len(content) > 65_536:
            raise ValueError("Pattern manifest exceeds bounds")
        digest = sha256(content).hexdigest()
        existing = await self.load_pattern_index_manifest(tenant_id, index_version, stage=stage)
        if existing is not None:
            if existing != (payload, digest):
                raise ResourceConflictError("Pattern index manifest is immutable")
            return digest
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version="pattern-index-manifest-v1",
            retention_days=self._derived_retention_days,
            object_id=object_id,
        )
        if await self.load_pattern_index_manifest(tenant_id, index_version, stage=stage) != (
            payload,
            digest,
        ):
            raise ResourceConflictError("Pattern manifest registration incomplete")
        return digest

    async def store_isolated_run_stage(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        stage: Literal["baseline", "memory", "suggestion"],
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        producer = f"isolated-extraction-stage-v1:{run_id}:{stage}"
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}",
            )
        )
        content = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        if len(content) > 8 * 1024 * 1024:
            raise ValueError("Isolated extraction evidence exceeds bounds")
        digest = sha256(content).hexdigest()
        existing = await self._get_record(tenant_id, object_id)
        if existing is not None:
            if (
                existing.checksum != digest
                or existing.parent_document_id != document_id
                or existing.status is not StoredObjectStatus.AVAILABLE
                or sha256(await self._storage.read(existing.storage_uri)).hexdigest() != digest
            ):
                raise ResourceConflictError("Isolated extraction evidence changed")
        else:
            await self._store(
                tenant_id=tenant_id,
                document_id=document_id,
                kind=ObjectKind.DERIVED_TEXT,
                content=content,
                media_type="application/json",
                page_number=None,
                producer_version=producer,
                retention_days=self._derived_retention_days,
            )
        return {"object_id": object_id, "checksum": digest, "stage": stage}

    async def has_isolated_run_stage(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        stage: Literal["baseline", "memory", "suggestion"],
    ) -> bool:
        producer = f"isolated-extraction-stage-v1:{run_id}:{stage}"
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}",
            )
        )
        return await self._get_record(tenant_id, object_id) is not None

    async def load_isolated_run_stage(
        self,
        tenant_id: str,
        document_id: str,
        run_id: str,
        stage: Literal["baseline", "memory", "suggestion"],
    ) -> dict[str, JsonValue]:
        producer = f"isolated-extraction-stage-v1:{run_id}:{stage}"
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}",
            )
        )
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            raise ResourceConflictError("Isolated extraction stage missing")
        expiry = record.retention_until
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if (
            record.tenant_id != tenant_id
            or record.parent_document_id != document_id
            or record.kind is not ObjectKind.DERIVED_TEXT
            or record.status is not StoredObjectStatus.AVAILABLE
            or record.media_type != "application/json"
            or expiry is None
            or expiry <= datetime.now(UTC)
            or record.size_bytes is None
            or not 0 < record.size_bytes <= 8 * 1024 * 1024
        ):
            raise ResourceConflictError("Isolated extraction stage unavailable")
        try:
            content = await self._read_artifact_content(record, verify_metadata=False)
            if len(content) != record.size_bytes or sha256(content).hexdigest() != record.checksum:
                raise ResourceConflictError("Isolated extraction stage damaged")
            payload = await self._parse_verified_json(record, content)
        except (
            StorageChecksumMismatchError,
            StorageInvalidReferenceError,
            StorageObjectNotFoundError,
            StoragePermissionDeniedError,
            ValueError,
            UnicodeDecodeError,
        ) as exc:
            raise ResourceConflictError("Isolated extraction stage cannot be read") from exc
        if not isinstance(payload, dict):
            raise ResourceConflictError("Isolated extraction stage incompatible")
        return cast(dict[str, JsonValue], payload)

    async def load_pattern_index_manifest(
        self,
        tenant_id: str,
        index_version: str,
        *,
        stage: Literal["definition", "ready"] = "definition",
    ) -> tuple[dict[str, JsonValue], str] | None:
        object_id = self._pattern_manifest_id(tenant_id, index_version, stage)
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        try:
            payload = await self.load_pattern_acceptance(tenant_id, object_id, record.checksum)
        except (ValueError, TypeError) as exc:
            raise ResourceConflictError("Pattern manifest contract invalid") from exc
        if (
            payload is None
            or payload.get("tenant_id") != tenant_id
            or payload.get("index_version") != index_version
            or payload.get("document_id") != record.parent_document_id
        ):
            raise ResourceConflictError("Pattern manifest integrity or scope mismatch")
        metadata = await self._storage.head(record.storage_uri)
        if (
            metadata.checksum != record.checksum
            or metadata.kind != record.kind
            or metadata.size_bytes != record.size_bytes
            or metadata.media_type != record.media_type
        ):
            raise ResourceConflictError("Pattern manifest storage metadata mismatch")
        return payload, record.checksum

    async def store_reviewed_source_validation(
        self,
        tenant_id: str,
        document_id: str,
        fingerprint: str,
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        producer = f"reviewed_source_validation_v1:{fingerprint}"
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}",
            )
        )
        existing = await self._get_record(tenant_id, object_id)
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if len(content) > 65_536:
            raise ValueError("Reviewed source validation exceeds bounds")
        digest = sha256(content).hexdigest()
        if existing is not None:
            loaded = await self.load_pattern_acceptance(tenant_id, object_id, digest)
            if existing.parent_document_id != document_id or loaded != payload:
                raise ResourceConflictError("Reviewed source validation changed")
        else:
            await self._store(
                tenant_id=tenant_id,
                document_id=document_id,
                kind=ObjectKind.DERIVED_TEXT,
                content=content,
                media_type="application/json",
                page_number=None,
                producer_version=producer,
                retention_days=self._derived_retention_days,
            )
        return {
            "object_id": object_id,
            "checksum": digest,
            "version": "reviewed_source_validation_v1",
        }

    async def load_reviewed_source_validation(
        self,
        tenant_id: str,
        document_id: str,
        fingerprint: str,
    ) -> dict[str, JsonValue] | None:
        producer = f"reviewed_source_validation_v1:{fingerprint}"
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}",
            )
        )
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        if record.parent_document_id != document_id:
            raise ResourceConflictError("Source qualification document mismatch")
        payload = await self.load_pattern_acceptance(tenant_id, object_id, record.checksum)
        return {
            **payload,
            "artifact_reference": {
                "object_id": object_id,
                "checksum": record.checksum,
            },
        }

    async def store_source_evidence_revision(
        self,
        tenant_id: str,
        document_id: str,
        example_id: str,
        fingerprint: str,
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """Persist an immutable human-selected source box without changing review facts."""

        version = "v2" if payload.get("version") == "source_evidence_revision_v2" else "v1"
        producer = f"source_evidence_revision_{version}:{example_id}:{fingerprint}"
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:source-evidence-{version}:{example_id}:{payload['admission_revision']}",
            )
        )
        revalidation_scope = payload.get("revalidation_scope_checksum")
        if revalidation_scope is not None:
            if (
                version != "v2"
                or not isinstance(revalidation_scope, str)
                or len(revalidation_scope) != 64
                or any(c not in "0123456789abcdef" for c in revalidation_scope)
            ):
                raise ResourceConflictError("Source revision revalidation scope invalid")
            object_id = str(
                uuid5(
                    NAMESPACE_URL,
                    f"{tenant_id}:{document_id}:source-evidence-v2-scope:{example_id}:{payload['admission_revision']}:{revalidation_scope}",
                )
            )
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if len(content) > 65_536:
            raise ValueError("Source evidence revision exceeds bounds")
        digest = sha256(content).hexdigest()
        existing = await self._get_record(tenant_id, object_id)
        if existing is not None:
            loaded = await self.load_pattern_acceptance(tenant_id, object_id, digest)
            if existing.parent_document_id != document_id or loaded != payload:
                raise ResourceConflictError("Source evidence revision changed")
        else:
            await self._store(
                tenant_id=tenant_id,
                document_id=document_id,
                kind=ObjectKind.DERIVED_TEXT,
                content=content,
                media_type="application/json",
                page_number=None,
                producer_version=producer,
                retention_days=self._derived_retention_days,
                object_id=object_id,
            )
        return {
            "object_id": object_id,
            "checksum": digest,
            "version": f"source_evidence_revision_{version}",
        }

    async def store_value_revision(
        self,
        tenant_id: str,
        document_id: str,
        example_id: str,
        admission_revision: int,
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """保存独立值更正事实；不覆盖 HumanCorrection 或准入记录。"""
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:value-revision-v1:{example_id}:{admission_revision}",
            )
        )
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if len(content) > 65_536:
            raise ValueError("Value revision exceeds bounds")
        digest = sha256(content).hexdigest()
        existing = await self._get_record(tenant_id, object_id)
        if existing is not None:
            loaded = await self.load_pattern_acceptance(tenant_id, object_id, digest)
            if existing.parent_document_id != document_id or loaded != payload:
                raise ResourceConflictError("Value revision changed")
        else:
            await self._store(
                tenant_id=tenant_id,
                document_id=document_id,
                kind=ObjectKind.DERIVED_TEXT,
                content=content,
                media_type="application/json",
                page_number=None,
                producer_version="value-revision-v1",
                retention_days=self._derived_retention_days,
                object_id=object_id,
            )
        return {"object_id": object_id, "checksum": digest, "version": "value-revision-v1"}

    async def load_value_revision(
        self,
        tenant_id: str,
        document_id: str,
        example_id: str,
        admission_revision: int,
    ) -> dict[str, JsonValue] | None:
        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:value-revision-v1:{example_id}:{admission_revision}",
            )
        )
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        payload = await self.load_pattern_acceptance(tenant_id, object_id, record.checksum)
        if (
            record.parent_document_id != document_id
            or payload is None
            or payload.get("version") != "value_revision_v1"
            or payload.get("tenant_id") != tenant_id
            or payload.get("document_id") != document_id
            or payload.get("example_id") != example_id
            or payload.get("admission_revision") != admission_revision
        ):
            raise ResourceConflictError("Value revision unavailable or damaged")
        return {
            **payload,
            "artifact_reference": {"object_id": object_id, "checksum": record.checksum},
        }

    async def store_admission_alias_outcome(
        self,
        tenant_id: str,
        document_id: str,
        key: str,
        payload: dict[str, JsonValue],
    ) -> None:
        object_id = str(uuid5(NAMESPACE_URL, f"{tenant_id}:{document_id}:admission-alias-v1:{key}"))
        content = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        if not 0 < len(content) <= 65_536:
            raise ValueError("Admission alias outcome exceeds bounds")
        existing = await self.load_admission_alias_outcome(tenant_id, document_id, key)
        if existing is not None:
            if existing != payload:
                raise ResourceConflictError("Admission alias outcome is immutable")
            return
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version=f"admission-alias-v1:{key}",
            retention_days=self._derived_retention_days,
            object_id=object_id,
        )

    async def load_admission_alias_outcome(
        self,
        tenant_id: str,
        document_id: str,
        key: str,
    ) -> dict[str, JsonValue] | None:
        object_id = str(uuid5(NAMESPACE_URL, f"{tenant_id}:{document_id}:admission-alias-v1:{key}"))
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        if record.parent_document_id != document_id:
            raise ResourceConflictError("Admission alias document mismatch")
        payload = await self.load_pattern_acceptance(tenant_id, object_id, record.checksum)
        if payload is None:
            raise ResourceConflictError("Admission alias outcome unavailable")
        return payload

    async def store_source_revalidation(
        self, tenant_id: str, document_id: str, key: str, payload: dict[str, JsonValue]
    ) -> None:
        object_id = str(
            uuid5(NAMESPACE_URL, f"{tenant_id}:{document_id}:source-revalidation-v1:{key}")
        )
        content = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
        if not 0 < len(content) <= 8 * 1024 * 1024:
            raise ResourceConflictError("Source revalidation evidence exceeds bounds")
        existing = await self.load_source_revalidation(tenant_id, document_id, key)
        if existing is not None:
            if {k: v for k, v in existing.items() if k != "artifact_reference"} != payload:
                raise ResourceConflictError("Source revalidation is immutable")
            return
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version=f"source-revalidation-v1:{key}",
            retention_days=self._derived_retention_days,
            object_id=object_id,
        )

    async def load_source_revalidation(
        self, tenant_id: str, document_id: str, key: str
    ) -> dict[str, JsonValue] | None:
        object_id = str(
            uuid5(NAMESPACE_URL, f"{tenant_id}:{document_id}:source-revalidation-v1:{key}")
        )
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        expiry = record.retention_until
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if (
            record.parent_document_id != document_id
            or record.tenant_id != tenant_id
            or record.kind is not ObjectKind.DERIVED_TEXT
            or record.status is not StoredObjectStatus.AVAILABLE
            or expiry is None
            or expiry <= datetime.now(UTC)
            or record.size_bytes is None
            or not 0 < record.size_bytes <= 8 * 1024 * 1024
        ):
            raise ResourceConflictError("Source revalidation evidence unavailable")
        if optimization_enabled(tenant_id):
            payload = await self._load_source_json(record)
        else:
            content = await self._read_artifact_content(record, verify_metadata=False)
            if len(content) != record.size_bytes or sha256(content).hexdigest() != record.checksum:
                raise ResourceConflictError("Source revalidation evidence damaged")
            payload = await self._parse_verified_json(record, content)
        if not isinstance(payload, dict):
            raise ResourceConflictError("Source revalidation evidence invalid")
        return {
            **payload,
            "artifact_reference": {"object_id": object_id, "checksum": record.checksum},
        }

    async def store_index_source_report(
        self,
        tenant_id: str,
        document_id: str | None,
        index_version: str,
        payload: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        object_id = str(uuid5(NAMESPACE_URL, f"{tenant_id}:index-source-report-v1:{index_version}"))
        content = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
        if len(content) > INDEX_SOURCE_REPORT_MAX_BYTES:
            raise ResourceConflictError("Index source report exceeds bounds")
        checksum = sha256(content).hexdigest()
        existing = await self._get_record(tenant_id, object_id)
        if existing is not None:
            if (
                await self._load_json_artifact(
                    tenant_id,
                    object_id,
                    checksum,
                    max_bytes=INDEX_SOURCE_REPORT_MAX_BYTES,
                )
                != payload
            ):
                raise ResourceConflictError("Index source membership changed; use a new index")
        else:
            await self._store(
                tenant_id=tenant_id,
                document_id=document_id,
                kind=ObjectKind.DERIVED_TEXT,
                content=content,
                media_type="application/json",
                page_number=None,
                producer_version="index-source-report-v1",
                retention_days=self._derived_retention_days,
                object_id=object_id,
            )
        return {"object_id": object_id, "checksum": checksum}

    async def load_latest_source_evidence_revision(
        self,
        tenant_id: str,
        document_id: str,
        example_id: str,
        *,
        admission_revision: int,
        revalidation_scope_checksum: str | None = None,
    ) -> dict[str, JsonValue] | None:
        """读取绑定当前准入 revision 的不可变来源确认。"""

        object_id = str(
            uuid5(
                NAMESPACE_URL,
                f"{tenant_id}:{document_id}:source-evidence-v2:{example_id}:{admission_revision}",
            )
        )
        record = await self._get_record(tenant_id, object_id)
        if revalidation_scope_checksum is not None:
            scoped_id = str(
                uuid5(
                    NAMESPACE_URL,
                    f"{tenant_id}:{document_id}:source-evidence-v2-scope:{example_id}:{admission_revision}:{revalidation_scope_checksum}",
                )
            )
            scoped = await self._get_record(tenant_id, scoped_id)
            if scoped is not None:
                object_id, record = scoped_id, scoped
        if record is None:
            object_id = str(
                uuid5(
                    NAMESPACE_URL,
                    f"{tenant_id}:{document_id}:source-evidence-v1:{example_id}:{admission_revision}",
                )
            )
            record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        try:
            payload = await self.load_pattern_acceptance(tenant_id, object_id, record.checksum)
        except (ValueError, StorageObjectNotFoundError, StorageChecksumMismatchError) as exc:
            raise ResourceConflictError("Source evidence revision unavailable or damaged") from exc
        if (
            payload is None
            or payload.get("version")
            not in {"source_evidence_revision_v1", "source_evidence_revision_v2"}
            or payload.get("example_id") != example_id
            or payload.get("document_id") != document_id
            or payload.get("tenant_id") != tenant_id
            or record.parent_document_id != document_id
        ):
            raise ResourceConflictError("Source evidence revision unavailable or damaged")
        if (
            payload.get("revalidation_scope_checksum") is not None
            and payload.get("revalidation_scope_checksum") != revalidation_scope_checksum
        ):
            raise ResourceConflictError("Source revision revalidation scope changed")
        return {
            **payload,
            "artifact_reference": {"object_id": object_id, "checksum": record.checksum},
        }

    async def load_index_source_report(
        self, tenant_id: str, index_version: str
    ) -> dict[str, JsonValue] | None:
        object_id = str(uuid5(NAMESPACE_URL, f"{tenant_id}:index-source-report-v1:{index_version}"))
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        try:
            payload = await self._load_json_artifact(
                tenant_id,
                object_id,
                record.checksum,
                max_bytes=INDEX_SOURCE_REPORT_MAX_BYTES,
            )
        except (ValueError, StorageObjectNotFoundError, StorageChecksumMismatchError) as exc:
            raise ResourceConflictError("Index source report unavailable or damaged") from exc
        if (
            payload is None
            or payload.get("tenant_id") != tenant_id
            or payload.get("index_version") != index_version
            or payload.get("version") != "index-source-report-v1"
        ):
            raise ResourceConflictError("Index source report unavailable or damaged")
        return {
            **payload,
            "artifact_reference": {"object_id": object_id, "checksum": record.checksum},
        }

    async def load_saved_ocr(
        self,
        tenant_id: str,
        document_id: str,
        *,
        created_before: datetime,
    ) -> tuple[tuple[RawOCRObservation, ...], tuple[dict[str, JsonValue], ...]]:
        """仅读取审核前已登记的受控OCR；完整性失败不重新识别。"""
        records = await self._repository.list_for_document(
            tenant_id,
            document_id,
            limit=64,
            created_before=created_before,
        )
        observations: dict[str, RawOCRObservation] = {}
        references: list[dict[str, JsonValue]] = []
        from invoice_intelligence.application.services.current_layout import reference

        for record in records:
            record = self._publication_record(record)
            assert record is not None
            if record.tenant_id != tenant_id or record.parent_document_id != document_id:
                raise ResourceConflictError("Saved OCR scope mismatch")
            expiry = record.retention_until
            if expiry is not None and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            if (
                record.kind is not ObjectKind.DERIVED_TEXT
                or record.status is not StoredObjectStatus.AVAILABLE
                or record.media_type != "application/json"
                or record.size_bytes is None
                or not 0 < record.size_bytes <= 8 * 1024 * 1024
                or expiry is None
                or expiry <= datetime.now(UTC)
            ):
                continue
            content = await self._read_artifact_content(record)
            try:
                # 此扫描不修改解析树；下面先复制单个 observation，再构建不可变 DTO。
                data = await self._parse_verified_json(record, content, read_only=True)
                if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                    continue
                current = []
                for result in data["results"]:
                    if not isinstance(result, dict) or not isinstance(
                        result.get("observations"), list
                    ):
                        raise ValueError("Invalid OCR artifact")
                    for item in result["observations"]:
                        if not isinstance(item, dict):
                            raise ValueError("Invalid OCR observation")
                        item = dict(item)
                        if isinstance(item.get("bounding_box"), list):
                            item["bounding_box"] = tuple(item["bounding_box"])
                        item["anomalies"] = tuple(item.get("anomalies", ()))
                        current.append(RawOCRObservation(**item))
                        if len(current) > 4096:
                            raise ValueError("OCR artifact exceeds bounds")
                for item in current:
                    observations[reference(item)] = item
                if len(observations) > 4096:
                    raise ValueError("Saved OCR exceeds bounds")
                references.append({"object_id": record.object_id, "checksum": record.checksum})
            except (ValueError, TypeError, KeyError) as exc:
                raise ResourceConflictError("Saved OCR contract invalid") from exc
        return tuple(observations.values()), tuple(references)

    @staticmethod
    def _evaluation_object_id(tenant_id: str, document_id: str, job_id: str, stage: str) -> str:
        if (
            not tenant_id.strip()
            or not document_id.strip()
            or not job_id.strip()
            or len(job_id) > 64
        ):
            raise ValueError("Evaluation evidence identity is invalid")
        identity = (
            f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:"
            f"paired-evidence-v1:{job_id}:{stage}"
        )
        return str(uuid5(NAMESPACE_URL, identity))

    async def store_pattern_acceptance(
        self,
        tenant_id: str,
        document_id: str | None,
        payload: dict[str, JsonValue],
    ) -> tuple[str, str]:
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        digest = sha256(content).hexdigest()
        producer = f"pattern-acceptance-v1:{digest}"
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version=producer,
            retention_days=self._derived_retention_days,
        )
        identity = f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}"
        return str(uuid5(NAMESPACE_URL, identity)), digest

    async def store_schema_copy_snapshot(
        self,
        tenant_id: str,
        document_id: str,
        payload: dict[str, JsonValue],
    ) -> tuple[str, str]:
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        if not 0 < len(content) <= 65_536:
            raise ResourceConflictError("Schema copy snapshot exceeds bounds")
        digest = sha256(content).hexdigest()
        producer = f"schema-copy-v1:{digest}"
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version=producer,
            retention_days=self._derived_retention_days,
        )
        identity = f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}"
        return str(uuid5(NAMESPACE_URL, identity)), digest

    async def store_gold_revision(
        self,
        tenant_id: str,
        document_id: str,
        payload: dict[str, JsonValue],
    ) -> tuple[str, str]:
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        if not 0 < len(content) <= 65_536:
            raise ResourceConflictError("Gold revision snapshot exceeds bounds")
        producer = "gold-draft-revision-v1"
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version=producer,
            retention_days=self._derived_retention_days,
        )
        identity = f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}"
        return str(uuid5(NAMESPACE_URL, identity)), sha256(content).hexdigest()

    async def load_gold_revision(
        self,
        tenant_id: str,
        document_id: str,
    ) -> dict[str, JsonValue] | None:
        identity = (
            f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:gold-draft-revision-v1"
        )
        object_id = str(uuid5(NAMESPACE_URL, identity))
        record = await self._get_record(tenant_id, object_id)
        if record is None or record.parent_document_id != document_id:
            return None
        return await self.load_pattern_acceptance(tenant_id, object_id, record.checksum)

    async def load_pattern_acceptance(
        self,
        tenant_id: str,
        object_id: str,
        checksum: str,
    ) -> dict[str, JsonValue] | None:
        return await self._load_json_artifact(tenant_id, object_id, checksum, max_bytes=65_536)

    async def _load_json_artifact(
        self,
        tenant_id: str,
        object_id: str,
        checksum: str,
        *,
        max_bytes: int,
    ) -> dict[str, JsonValue] | None:
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        expiry = record.retention_until
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if (
            record.tenant_id != tenant_id
            or record.checksum != checksum
            or record.kind is not ObjectKind.DERIVED_TEXT
            or record.status is not StoredObjectStatus.AVAILABLE
            or record.media_type != "application/json"
            or record.size_bytes is None
            or not 0 < record.size_bytes <= max_bytes
            or expiry is None
            or expiry <= datetime.now(UTC)
        ):
            return None
        content = await self._read_artifact_content(record, verify_metadata=False)
        if len(content) != record.size_bytes or sha256(content).hexdigest() != checksum:
            return None
        payload = await self._parse_verified_json(record, content)
        return payload if isinstance(payload, dict) else None

    async def load_schema_copy_snapshot(
        self,
        tenant_id: str,
        document_id: str,
        checksum: str,
    ) -> dict[str, JsonValue] | None:
        producer = f"schema-copy-v1:{checksum}"
        identity = f"{tenant_id}:{document_id}:{ObjectKind.DERIVED_TEXT.value}:None:{producer}"
        return await self.load_pattern_acceptance(
            tenant_id, str(uuid5(NAMESPACE_URL, identity)), checksum
        )

    async def load_evaluation_baseline(
        self,
        *,
        tenant_id: str,
        document_id: str,
        job_id: str,
    ) -> tuple[dict[str, JsonValue], dict[str, JsonValue]] | None:
        return await self.load_evaluation_evidence(
            tenant_id=tenant_id,
            document_id=document_id,
            job_id=job_id,
            stage="baseline",
        )

    async def load_evaluation_evidence(
        self,
        *,
        tenant_id: str,
        document_id: str,
        job_id: str,
        stage: Literal["baseline", "result"],
    ) -> tuple[dict[str, JsonValue], dict[str, JsonValue]] | None:
        """按确定性身份读取受控对象；不存在由调用方裁决，不提供远程回退。"""
        if stage not in {"baseline", "result"}:
            raise ValueError("Unsupported evaluation evidence stage")
        object_id = self._evaluation_object_id(tenant_id, document_id, job_id, stage)
        record = await self._get_record(tenant_id, object_id)
        if record is None:
            return None
        expiry = record.retention_until
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if (
            record.tenant_id != tenant_id
            or record.parent_document_id != document_id
            or record.kind is not ObjectKind.DERIVED_TEXT
            or record.status is not StoredObjectStatus.AVAILABLE
            or record.media_type != "application/json"
            or record.size_bytes is None
            or not 0 < record.size_bytes <= 8 * 1024 * 1024
            or (expiry is not None and expiry <= datetime.now(UTC))
        ):
            raise ResourceConflictError("Evaluation baseline is unavailable")
        try:
            metadata = await self._storage.head(record.storage_uri)
        except (
            StorageChecksumMismatchError,
            StorageInvalidReferenceError,
            StorageObjectNotFoundError,
            StoragePermissionDeniedError,
        ) as exc:
            raise ResourceConflictError("Evaluation baseline cannot be read") from exc
        if (
            metadata.checksum != record.checksum
            or metadata.size_bytes != record.size_bytes
            or metadata.kind != record.kind
            or metadata.media_type != record.media_type
        ):
            raise ResourceConflictError("Evaluation baseline metadata changed")
        try:
            content = await self._storage.read(record.storage_uri)
        except (
            StorageChecksumMismatchError,
            StorageInvalidReferenceError,
            StorageObjectNotFoundError,
            StoragePermissionDeniedError,
        ) as exc:
            raise ResourceConflictError("Evaluation baseline cannot be read") from exc
        if len(content) != record.size_bytes or sha256(content).hexdigest() != record.checksum:
            raise ResourceConflictError("Evaluation baseline checksum changed")
        try:
            payload = json.loads(content)
        except (ValueError, UnicodeError) as exc:
            raise ResourceConflictError("Evaluation baseline is invalid") from exc
        if not isinstance(payload, dict):
            raise ResourceConflictError("Evaluation baseline is invalid")
        if stage == "baseline" and any(
            payload.get(key) != value
            for key, value in {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "job_id": job_id,
            }.items()
            if key in payload
        ):
            raise ResourceConflictError("Evaluation evidence identity changed")
        return payload, {
            "storage_uri": metadata.storage_uri,
            "checksum": metadata.checksum,
            "size_bytes": metadata.size_bytes,
            "version": "paired-evidence-v1",
        }

    async def store_evaluation_evidence(
        self,
        *,
        tenant_id: str,
        document_id: str,
        job_id: str,
        payload: dict[str, JsonValue],
        stage: Literal["baseline", "result"] = "result",
    ) -> dict[str, JsonValue]:
        """保存配对实际证据；报告仅保留引用，不将原文放入日志或 Graph。"""
        if not job_id.strip() or len(job_id) > 64:
            raise ValueError("Evaluation evidence job identity is invalid")
        content = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if len(content) > 8 * 1024 * 1024:
            raise ValueError("Evaluation evidence exceeds its storage bound")
        metadata = await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version=f"paired-evidence-v1:{job_id}:{stage}",
            retention_days=self._derived_retention_days,
        )
        return {
            "storage_uri": metadata.storage_uri,
            "checksum": metadata.checksum,
            "size_bytes": metadata.size_bytes,
            "version": "paired-evidence-v1",
        }

    async def store_rendered(
        self,
        tenant_id: str,
        document_id: str,
        images: tuple[VisionImage, ...],
        producer_version: str,
    ) -> None:
        for image in images:
            await self._store(
                tenant_id=tenant_id,
                document_id=document_id,
                kind=ObjectKind.RENDERED,
                content=image.content,
                media_type=image.mime_type,
                page_number=image.page_number,
                producer_version=producer_version,
                retention_days=self._rendered_retention_days,
            )

    async def store_ocr(
        self,
        tenant_id: str,
        document_id: str,
        results: tuple[RawOCRResult, ...],
        generation: str,
    ) -> None:
        payload = {
            "generation": generation,
            "results": [
                {
                    "status": result.status.value,
                    "observations": [
                        {
                            "source_id": item.source_id,
                            "provider_name": item.provider_name,
                            "provider_version": item.provider_version,
                            "model_version": item.model_version,
                            "page_number": item.page_number,
                            "bounding_box": item.bounding_box,
                            "source_reference": item.source_reference,
                            "provider_score": item.provider_score,
                            "observed_text": item.observed_text,
                            "normalized_text": item.normalized_text,
                            "anomalies": list(item.anomalies),
                        }
                        for item in result.observations
                    ],
                    "anomalies": list(result.anomalies),
                }
                for result in results
            ],
        }
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        await self._store(
            tenant_id=tenant_id,
            document_id=document_id,
            kind=ObjectKind.DERIVED_TEXT,
            content=content,
            media_type="application/json",
            page_number=None,
            producer_version=generation,
            retention_days=self._derived_retention_days,
        )

    async def _store(
        self,
        *,
        tenant_id: str,
        document_id: str | None,
        kind: ObjectKind,
        content: bytes,
        media_type: str,
        page_number: int | None,
        producer_version: str,
        retention_days: int,
        object_id: str | None = None,
    ) -> StorageObjectMetadata:
        identity = f"{tenant_id}:{document_id}:{kind.value}:{page_number}:{producer_version}"
        object_id = object_id or str(uuid5(NAMESPACE_URL, identity))
        checksum = sha256(content).hexdigest()
        metadata = await self._storage.save_object(
            StorageWriteRequest(
                object_id=object_id,
                tenant_id=tenant_id,
                kind=kind,
                content=content,
                media_type=media_type,
                checksum=checksum,
                page_number=page_number,
                producer_version=producer_version,
            )
        )
        await self._repository.register_available(
            StoredObjectRecord(
                object_id=object_id,
                tenant_id=tenant_id,
                parent_document_id=document_id,
                kind=kind,
                storage_uri=metadata.storage_uri,
                checksum=checksum,
                media_type=media_type,
                size_bytes=len(content),
                status=StoredObjectStatus.AVAILABLE,
                revision=1,
                retention_until=datetime.now(UTC) + timedelta(days=retention_days),
            )
        )
        return metadata
