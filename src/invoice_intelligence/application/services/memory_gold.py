"""Current-image gold annotation and authorized confirmation."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
from typing import Any, cast
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
    UnprocessableEntityError,
)
from invoice_intelligence.application.ports.document_processor import DocumentProcessor
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.examples import IndexProjectionRepository
from invoice_intelligence.application.ports.file_storage import FileStorage
from invoice_intelligence.application.ports.memory_gold import (
    GoldAnnotationRepository,
    GoldCaseFact,
    GoldObjectStore,
)
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.memory_benefit_evaluation import (
    FIELD_PATHS,
    VERSION_KEYS,
    FrozenInvoiceGold,
)
from invoice_intelligence.domain.document import (
    DocumentProcessingLimits,
    DocumentReference,
    UploadDocument,
    VisionImage,
)
from invoice_intelligence.domain.examples import ExampleProjectionContract
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.json_types import JsonValue
from invoice_intelligence.domain.temporal import parse_current_date


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


class MemoryGoldService:
    def __init__(
        self, documents: DocumentReferenceRepository,
        repository: GoldAnnotationRepository,
        objects: GoldObjectStore,
        storage: FileStorage | None = None,
        processor: DocumentProcessor | None = None,
        limits: DocumentProcessingLimits | None = None,
        index_versions: IndexProjectionRepository | None = None,
        artifacts: DocumentArtifactService | None = None,
    ) -> None:
        self._documents = documents
        self._repository = repository
        self._objects = objects
        self._storage = storage
        self._processor = processor
        self._limits = limits
        self._index_versions = index_versions
        self._artifacts = artifacts

    async def sources(
        self, context: TrustedTenantContext, offset: int, limit: int,
        run_id: str | None, document_id: str | None,
        created_from: datetime | None, created_to: datetime | None,
        gold_status: str | None = None, template_group: str | None = None,
    ) -> tuple[list[dict[str, object]], bool]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        return await self._repository.list_sources(
            context.tenant_id, offset, limit, run_id, document_id, created_from, created_to,
            gold_status, template_group,
        )

    async def frozen_groups(self, context: TrustedTenantContext) -> list[dict[str, object]]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        return await self._repository.list_frozen_groups(context.tenant_id)

    async def frozen_detail(
        self, context: TrustedTenantContext, document_id: str,
    ) -> dict[str, object]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        document = await self._documents.get_document(document_id, context.tenant_id)
        case = await self._repository.get_case(context.tenant_id, document_id)
        if document is None or case is None or case.status != "frozen":
            raise ResourceNotFoundError("Frozen Gold case was not found")
        if case.gold_ref is None or case.gold_checksum is None:
            raise ResourceConflictError("Frozen Gold object is missing")
        try:
            payload = json.loads(await self._objects.get(
                context.tenant_id, case.gold_ref, case.gold_checksum,
            ))
            if not isinstance(payload, dict):
                raise ValueError("Invalid frozen Gold payload")
            FrozenInvoiceGold.from_row(payload, document)
        except (ValueError, UnicodeError) as exc:
            raise ResourceConflictError("Frozen Gold object is invalid") from exc
        if payload["document_checksum"] != case.document_checksum or (
            payload["template_group"] != case.template_group
        ) or any(
            payload.get(key, "") != value for key, value in case.versions.items()
        ):
            raise ResourceConflictError("Frozen Gold binding changed")
        return {**self._public_case(case), "fields": payload["fields"]}

    async def page(
        self, context: TrustedTenantContext, document_id: str, page_number: int,
    ) -> tuple[VisionImage, int]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        if self._storage is None or self._processor is None or self._limits is None:
            raise ServiceUnavailableError("Gold preview is not configured")
        document = await self._documents.get_document(document_id, context.tenant_id)
        if document is None or document.storage_status != "available":
            raise ResourceNotFoundError("Document was not found")
        content = await self._storage.read(document.storage_uri)
        if not compare_digest(sha256(content).hexdigest(), document.checksum):
            raise ResourceConflictError("Source document checksum changed")
        inspected = await self._processor.inspect(
            UploadDocument(None, document.mime_type, content), self._limits,
        )
        if page_number < 1 or page_number > inspected.page_count:
            raise BadRequestError("Page is outside the document")
        images = await self._processor.to_vision_images(content, inspected, self._limits)
        return images[page_number - 1], inspected.page_count

    async def source(self, context: TrustedTenantContext, document_id: str) -> dict[str, object]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        if self._storage is None or self._processor is None or self._limits is None:
            raise ServiceUnavailableError("Gold preview is not configured")
        document = await self._documents.get_document(document_id, context.tenant_id)
        if document is None or document.storage_status != "available":
            raise ResourceNotFoundError("Document was not found")
        content = await self._storage.read(document.storage_uri)
        if not compare_digest(sha256(content).hexdigest(), document.checksum):
            raise ResourceConflictError("Source document checksum changed")
        inspected = await self._processor.inspect(
            UploadDocument(None, document.mime_type, content), self._limits,
        )
        return {"document_id": document_id, "page_count": inspected.page_count,
                "document_checksum": document.checksum}

    async def submit(
        self, context: TrustedTenantContext, document_id: str,
        template_group: str, versions: dict[str, str],
        fields: dict[str, Any],
    ) -> dict[str, object]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        document = await self._documents.get_document(document_id, context.tenant_id)
        if document is None:
            raise ResourceNotFoundError("Document was not found")
        self._validate_bindings(template_group, versions)
        existing = await self._repository.get_case(context.tenant_id, document_id)
        if existing is None:
            active = (
                await self._index_versions.get_active_version(context.tenant_id)
                if self._index_versions is not None else None
            )
            active_record = (
                await self._index_versions.get_index_governance(context.tenant_id, active)
                if active is not None and self._index_versions is not None else None
            )
            bound_index = (
                active.value if active is not None and active_record is not None
                and active_record.schema_version == versions["schema_version"]
                and active_record.projection_contract is ExampleProjectionContract.FIELD_PATTERN_V1
                else ""
            )
        else:
            bound_index = existing.versions["index_version"]
        if versions["index_version"] and versions["index_version"] != bound_index:
            raise ResourceConflictError("Gold index version differs from the server binding")
        versions = {**versions, "index_version": bound_index}
        content = await self._annotation_content(
            context, document, template_group, versions, fields,
        )
        checksum = sha256(content).hexdigest()
        object_ref = await self._objects.put(context.tenant_id, content, checksum)
        case = await self._repository.add_annotation(
            context.tenant_id, document_id, document.checksum,
            template_group, versions, context.actor_id, object_ref, checksum,
        )
        return self._public_case(case)

    async def _annotation_content(
        self, context: TrustedTenantContext, document: DocumentReference,
        template_group: str, versions: dict[str, str], fields: dict[str, Any],
    ) -> bytes:
        self._validate_bindings(template_group, versions)
        document_id = document.document_id
        date_paths = ("invoice_date", "bookkeeping_datetime") if (
            versions["schema_version"] == "5.0.0"
        ) else ("invoice_date",)
        fields = {path: dict(item) for path, item in fields.items()}
        for path in date_paths:
            item = fields.get(path)
            if not isinstance(item, dict) or item.get("state") != "present":
                continue
            value = item.get("value")
            if value is None:
                continue
            if not isinstance(value, str) or not re.fullmatch(
                r"\d{4}([-/])\d{2}\1\d{2}", value,
            ):
                raise UnprocessableEntityError(f"Gold field validation failed:{path}:date_format")
            parsed = parse_current_date(value)
            if parsed is None:
                raise UnprocessableEntityError(
                    f"Gold field validation failed:{path}:date_format"
                )
            item["value"] = parsed.isoformat()
        row = {
            "case_id": document_id, "document_checksum": document.checksum,
            "template_group": template_group, "gold_complete": True,
            "fields": fields, **versions,
        }
        try:
            FrozenInvoiceGold.from_row(row, document)
        except ValidationError as exc:
            errors = exc.errors(include_input=False, include_context=False, include_url=False)
            diagnostics = ";".join(
                f"{issue['loc'][0]}:{issue['type']}" for issue in errors[:18]
                if issue["loc"] and issue["loc"][0] in FIELD_PATHS
            )
            raise UnprocessableEntityError(
                f"Gold field validation failed:{diagnostics}"
                if diagnostics else "Gold annotation is incomplete or invalid"
            ) from exc
        except ValueError as exc:
            prefix = "Gold field validation failed:"
            parts = str(exc).removeprefix(prefix).split(":")
            if (str(exc).startswith(prefix) and len(parts) == 2 and parts[0] in FIELD_PATHS
                    and parts[1] in {"invalid_state", "state_value_conflict", "evidence_missing"}):
                raise UnprocessableEntityError(str(exc)) from exc
            raise UnprocessableEntityError("Gold annotation is incomplete or invalid") from exc
        if self._storage is not None:
            source = await self.source(context, document_id)
            page_count = source["page_count"]
            if not isinstance(page_count, int):
                raise ResourceConflictError("Source page count is invalid")
            if any(
                item.get("state") == "present" and item.get("page_number", 0) > page_count
                for item in fields.values()
            ):
                raise UnprocessableEntityError("Gold evidence page is outside the source document")
        try:
            content = _canonical(fields)
        except (TypeError, ValueError) as exc:
            raise UnprocessableEntityError("Gold annotation JSON is invalid") from exc
        if len(content) > 262_144:
            raise UnprocessableEntityError("Gold annotation exceeds the size limit")
        return content

    async def draft_open_revision(
        self, context: TrustedTenantContext, source_document_id: str,
        document_checksum: str, annotation_checksums: list[str], fields: dict[str, Any],
    ) -> dict[str, object]:
        self._require(context, MemoryPermission.ADJUDICATE_GOLD)
        if self._storage is None or self._artifacts is None:
            raise ServiceUnavailableError("Gold revision storage is not configured")
        source = await self._repository.get_case(context.tenant_id, source_document_id)
        original = await self._documents.get_document(source_document_id, context.tenant_id)
        if source is None or original is None:
            raise ResourceNotFoundError("Gold revision source was not found")
        if source.status != "open":
            raise ResourceConflictError("Gold revision source is frozen")
        expected = tuple(a.checksum for a in source.annotations)
        expiry = original.retention_until
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if (original.storage_status != "available"
                or (expiry is not None and expiry <= datetime.now(UTC))
                or source.document_checksum != original.checksum
                or original.checksum != document_checksum
                or len(expected) not in {1, 2} or tuple(annotation_checksums) != expected):
            raise ResourceConflictError("Gold revision source snapshot changed")
        try:
            for annotation in source.annotations:
                saved = await self._objects.get(
                    context.tenant_id, annotation.object_ref, annotation.checksum,
                )
                if not compare_digest(sha256(saved).hexdigest(), annotation.checksum):
                    raise ValueError("Annotation checksum changed")
                FrozenInvoiceGold.from_row({
                    "case_id": source_document_id, "document_checksum": document_checksum,
                    "template_group": source.template_group, "gold_complete": True,
                    "fields": json.loads(saved), **source.versions,
                }, original)
        except (ValueError, UnicodeError) as exc:
            raise ResourceConflictError("Annotation objects are invalid") from exc
        content = await self._annotation_content(
            context, original, source.template_group, source.versions, fields,
        )
        digest = sha256(content).hexdigest()
        identity = {"version": "gold-draft-revision-v1", "tenant_id": context.tenant_id,
                    "actor_id": context.actor_id, "source_document_id": source_document_id,
                    "document_checksum": document_checksum, "annotation_checksums": list(expected),
                    "versions": source.versions, "source_template_group": source.template_group,
                    "annotation_checksum": digest}
        target_id = str(uuid5(NAMESPACE_URL, sha256(_canonical(identity)).hexdigest()))
        target = await self._documents.get_document(target_id, context.tenant_id)
        original_bytes = await self._storage.read(original.storage_uri)
        if not compare_digest(sha256(original_bytes).hexdigest(), document_checksum):
            raise ResourceConflictError("Source document checksum changed")
        if target is None:
            uri = await self._storage.save(target_id, original_bytes, original.mime_type)
            await self._documents.save_document(
                replace(original, document_id=target_id, storage_uri=uri), context.tenant_id,
            )
        elif (target.checksum != document_checksum or target.mime_type != original.mime_type
              or target.storage_status != "available"):
            raise ResourceConflictError("Gold revision target binding changed")
        snapshot = cast(dict[str, JsonValue], {**identity, "target_document_id": target_id})
        reference = await self._artifacts.store_gold_revision(
            context.tenant_id, target_id, snapshot,
        )
        object_ref = await self._objects.put(context.tenant_id, content, digest)
        case = await self._repository.add_draft_revision(
            context.tenant_id, source_document_id, expected, target_id, document_checksum,
            f"draft-revision:{source_document_id}", source.versions,
            context.actor_id, object_ref, digest,
        )
        return {**self._public_case(case), "source_document_id": source_document_id,
                "revision_reference": {"object_id": reference[0], "checksum": reference[1]}}

    async def verify_revision_source(
        self, context: TrustedTenantContext, target_document_id: str, source_document_id: str,
    ) -> None:
        """发布只能显式引用受控修订链，不能按最近创建时间选取Gold。"""
        self._require(context, MemoryPermission.READ_EVALUATION)
        if self._artifacts is None:
            raise ResourceConflictError("Gold revision snapshot is unavailable")
        current = target_document_id
        seen: set[str] = set()
        for _ in range(16):
            if current in seen:
                break
            seen.add(current)
            snapshot = await self._artifacts.load_gold_revision(context.tenant_id, current)
            case = await self._repository.get_case(context.tenant_id, current)
            if (snapshot is None or case is None
                    or snapshot.get("version") != "gold-draft-revision-v1"
                    or snapshot.get("tenant_id") != context.tenant_id
                    or snapshot.get("target_document_id") != current
                    or snapshot.get("document_checksum") != case.document_checksum
                    or snapshot.get("versions") != case.versions or not case.annotations
                    or snapshot.get("actor_id") != case.annotations[0].actor_id
                    or snapshot.get("annotation_checksum") != case.annotations[0].checksum):
                break
            parent_id = snapshot.get("source_document_id")
            if not isinstance(parent_id, str):
                break
            parent = await self._repository.get_case(context.tenant_id, parent_id)
            expected = snapshot.get("annotation_checksums")
            if (parent is None or not isinstance(expected, list) or not 1 <= len(expected) <= 2
                    or parent.document_checksum != case.document_checksum
                    or parent.versions != case.versions
                    or parent.template_group != snapshot.get("source_template_group")
                    or [a.checksum for a in parent.annotations][:len(expected)] != expected):
                break
            if parent_id == source_document_id:
                return
            current = parent_id
        raise ResourceConflictError("Gold revision source lineage is invalid")

    async def draft_calendar_day_version(
        self, context: TrustedTenantContext, source_document_id: str, versions: dict[str, str],
    ) -> dict[str, object]:
        self._require(context, MemoryPermission.ADJUDICATE_GOLD)
        if versions.get("schema_version") != "5.0.0":
            raise ResourceConflictError("Calendar day Gold requires Schema 5")
        source = await self.frozen_detail(context, source_document_id)
        document = await self._documents.get_document(source_document_id, context.tenant_id)
        if (document is None or not isinstance(source["versions"], dict)
                or source["versions"]["schema_version"] != "4.0.0"):
            raise ResourceConflictError("Calendar day Gold source is incompatible")
        fields = source["fields"]
        if not isinstance(fields, dict):
            raise ResourceConflictError("Calendar day Gold fields invalid")
        date_field = fields["bookkeeping_datetime"]
        parsed = parse_current_date(date_field.get("observed_text"))
        if parsed is None or date_field.get("state") != "present":
            return {"gold_blocker": "date_evidence_requires_annotation"}
        target_id = str(uuid5(NAMESPACE_URL,
            f"{context.tenant_id}:{source_document_id}:{source['gold_checksum']}:schema5"))
        target = await self._documents.get_document(target_id, context.tenant_id)
        if target is None:
            if self._storage is None or document.storage_status != "available":
                raise ResourceConflictError("Calendar day Gold source storage unavailable")
            content = await self._storage.read(document.storage_uri)
            if not compare_digest(sha256(content).hexdigest(), document.checksum):
                raise ResourceConflictError("Calendar day Gold source checksum changed")
            # 独立原件地址避免重复对象登记及旧原件生命周期耦合。
            uri = await self._storage.save(target_id, content, document.mime_type)
            await self._documents.save_document(
                replace(document, document_id=target_id, storage_uri=uri), context.tenant_id,
            )
        elif (target.checksum != document.checksum or target.mime_type != document.mime_type
              or target.storage_status != "available"):
            raise ResourceConflictError("Calendar day Gold target document changed")
        existing = await self._repository.get_case(context.tenant_id, target_id)
        revised = {**fields, "bookkeeping_datetime": {**date_field, "value": parsed.isoformat()}}
        if existing is None:
            await self.submit(context, target_id, f"schema5-revision:{source_document_id}",
                              versions, revised)
        elif (existing.versions != {**versions, "index_version": existing.versions["index_version"]}
              or existing.document_checksum != source["document_checksum"]):
            raise ResourceConflictError("Calendar day Gold draft binding changed")
        return {"gold_document_id": target_id,
                "gold_status": existing.status if existing is not None else "open"}

    async def draft_revision(
        self, context: TrustedTenantContext, source_document_id: str,
        target_document_id: str, expected_gold_checksum: str,
        field_path: str, value: str,
    ) -> dict[str, object]:
        self._require(context, MemoryPermission.ADJUDICATE_GOLD)
        if source_document_id == target_document_id:
            raise ResourceConflictError("Gold revision requires a new document")
        source = await self.frozen_detail(context, source_document_id)
        target = await self._documents.get_document(target_document_id, context.tenant_id)
        if target is None:
            raise ResourceNotFoundError("Document was not found")
        if target.checksum != source["document_checksum"]:
            raise ResourceConflictError("Gold revision source checksum differs")
        if source["gold_checksum"] != expected_gold_checksum:
            raise ResourceConflictError("Frozen Gold changed; reload before revision")
        if await self._repository.get_case(context.tenant_id, target_document_id) is not None:
            raise ResourceConflictError("Target Gold case already exists")
        fields = source["fields"]
        if not isinstance(fields, dict) or field_path not in fields:
            raise UnprocessableEntityError("Gold revision field is invalid")
        original = fields[field_path]
        if not isinstance(original, dict) or original.get("state") != "present":
            raise UnprocessableEntityError("Gold revision requires existing visible evidence")
        # 同 checksum 原件可沿用冻结框位；这里只生成标注，不执行冻结裁决。
        revised = {**fields, field_path: {**original, "value": value, "observed_text": value}}
        versions = source["versions"]
        if not isinstance(versions, dict):
            raise ResourceConflictError("Frozen Gold versions are invalid")
        return await self.submit(
            context, target_document_id,
            f"revision:{source_document_id}:{expected_gold_checksum}",
            {**versions, "index_version": ""}, revised,
        )

    async def adjudicate(
        self, context: TrustedTenantContext, document_id: str,
        field_choices: dict[str, str],
        document_checksum: str, annotation_checksums: list[str],
    ) -> dict[str, object]:
        self._require(context, MemoryPermission.ADJUDICATE_GOLD)
        document = await self._documents.get_document(document_id, context.tenant_id)
        if document is None:
            raise ResourceNotFoundError("Document was not found")
        case = await self._repository.get_case(context.tenant_id, document_id)
        if case is None:
            raise ResourceNotFoundError("Gold case was not found")
        if case.status != "open" or len(case.annotations) not in {1, 2}:
            raise ResourceConflictError("Gold case is not ready for adjudication")
        if case.document_checksum != document.checksum:
            raise ResourceConflictError("Source document checksum changed")
        if document_checksum != case.document_checksum or annotation_checksums != [
            item.checksum for item in case.annotations
        ]:
            raise ResourceConflictError("Gold annotations changed; reload before adjudication")
        first = next(item for item in case.annotations if item.slot == "first")
        second = next((item for item in case.annotations if item.slot == "second"), None)
        try:
            first_fields = json.loads(await self._objects.get(
                context.tenant_id, first.object_ref, first.checksum
            ))
            second_fields = json.loads(await self._objects.get(
                context.tenant_id, second.object_ref, second.checksum
            )) if second is not None else first_fields
        except (ValueError, UnicodeError) as exc:
            raise ResourceConflictError("Annotation objects are invalid") from exc
        if not isinstance(first_fields, dict) or not isinstance(second_fields, dict):
            raise ResourceConflictError("Annotation objects are invalid")
        try:
            for fields in (first_fields, second_fields):
                FrozenInvoiceGold.from_row({
                    "case_id": document_id, "document_checksum": document.checksum,
                    "template_group": case.template_group, "gold_complete": True,
                    "fields": fields, **case.versions,
                }, document)
        except ValueError as exc:
            raise ResourceConflictError("Annotation objects are invalid") from exc
        disagreements = {
            path for path in FIELD_PATHS
            if _canonical(first_fields[path]) != _canonical(second_fields[path])
        }
        if set(field_choices) != disagreements or any(
            choice not in {"first", "second"} for choice in field_choices.values()
        ):
            raise ResourceConflictError("Every disagreement requires an explicit choice")
        selected = {
            path: (first_fields if field_choices.get(path) != "second" else second_fields)[path]
            for path in sorted(FIELD_PATHS)
        }
        frozen = {
            "case_id": document_id, "document_checksum": document.checksum,
            "template_group": case.template_group, "gold_complete": True,
            "fields": selected, **case.versions,
        }
        try:
            FrozenInvoiceGold.from_row(frozen, document)
        except ValueError as exc:
            raise ResourceConflictError("Adjudicated gold is invalid") from exc
        content = _canonical(frozen)
        checksum = sha256(content).hexdigest()
        object_ref = await self._objects.put(context.tenant_id, content, checksum)
        result = await self._repository.freeze(
            context.tenant_id, document_id,
            (first.checksum,) if second is None else (first.checksum, second.checksum),
            context.actor_id, field_choices, object_ref, checksum,
        )
        return self._public_case(result)

    async def get(self, context: TrustedTenantContext, document_id: str) -> dict[str, object]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        case = await self._repository.get_case(context.tenant_id, document_id)
        if case is None:
            raise ResourceNotFoundError("Gold case was not found")
        payload = self._public_case(case)
        if case.template_group.startswith("draft-revision:") and self._artifacts is not None:
            snapshot = await self._artifacts.load_gold_revision(context.tenant_id, document_id)
            if (snapshot is not None and snapshot.get("tenant_id") == context.tenant_id
                    and snapshot.get("target_document_id") == document_id
                    and snapshot.get("document_checksum") == case.document_checksum):
                payload["source_document_id"] = snapshot.get("source_document_id")
        return payload

    async def comparison(
        self, context: TrustedTenantContext, document_id: str,
    ) -> dict[str, object]:
        self._require(context, MemoryPermission.READ_EVALUATION)
        case = await self._repository.get_case(context.tenant_id, document_id)
        if case is None:
            raise ResourceNotFoundError("Gold case was not found")
        if case.status != "open" or len(case.annotations) not in {1, 2}:
            raise ResourceConflictError("Gold case is not ready for comparison")
        first = next(item for item in case.annotations if item.slot == "first")
        second = next((item for item in case.annotations if item.slot == "second"), None)
        try:
            first_fields = json.loads(await self._objects.get(
                context.tenant_id, first.object_ref, first.checksum
            ))
            second_fields = json.loads(await self._objects.get(
                context.tenant_id, second.object_ref, second.checksum
            )) if second is not None else None
        except (ValueError, UnicodeError) as exc:
            raise ResourceConflictError("Annotation objects are invalid") from exc
        if not isinstance(first_fields, dict) or (
            second_fields is not None and not isinstance(second_fields, dict)
        ):
            raise ResourceConflictError("Annotation objects are invalid")
        return {
            "document_id": document_id,
            "first_fields": first_fields,
            "second_fields": second_fields,
            "disagreements": [
                path for path in sorted(FIELD_PATHS)
                if second_fields is not None and (
                    _canonical(first_fields.get(path)) != _canonical(second_fields.get(path))
                )
            ],
            "document_checksum": case.document_checksum,
            "annotation_checksums": [item.checksum for item in case.annotations],
        }

    @staticmethod
    def _validate_bindings(template_group: str, versions: dict[str, str]) -> None:
        if not template_group.strip() or template_group != template_group.strip():
            raise BadRequestError("Template group is required")
        if set(versions) != {*VERSION_KEYS, "index_version"} or any(
            not isinstance(versions[key], str) or not versions[key].strip()
            for key in VERSION_KEYS
        ) or not isinstance(versions["index_version"], str):
            raise BadRequestError("Gold case requires source and runtime version bindings")
        if versions["schema_version"] not in {"4.0.0", "5.0.0"}:
            raise BadRequestError("Gold case Schema version is not supported")

    @staticmethod
    def _public_case(case: GoldCaseFact) -> dict[str, object]:
        return {
            "document_id": case.document_id,
            "status": case.status,
            "annotation_count": len(case.annotations),
            "annotator_ids": [item.actor_id for item in case.annotations],
            "adjudicator_id": case.adjudicator_id,
            "document_checksum": case.document_checksum,
            "template_group": case.template_group,
            "versions": case.versions,
            "gold_checksum": case.gold_checksum,
            "frozen_at": case.frozen_at,
        }

    @staticmethod
    def _require(context: TrustedTenantContext, permission: MemoryPermission) -> None:
        if not context.permits(permission):
            raise ForbiddenError("Gold operation permission is required")
